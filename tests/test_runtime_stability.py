"""阶段 1 P1 稳定性回归：done 终止、观察屏障、frame_id、异常流、reflect unverified。"""
from __future__ import annotations

import json
import time
import unittest

from rivulet.core import LLMResponse
from rivulet.stream.runtime import StreamConfig, StreamRuntime

from tests.fakes.desktop import FakeExecutor, FakeScreen
from tests.fakes.model import FakeModelProvider
from tests.offline_guard import make_offline_egress_guard


class _ReflectLLM(FakeModelProvider):
    def __init__(self, *a, reflections=None, **kw):
        super().__init__(*a, **kw)
        self._refs = list(reflections or [])

    def reflect(self, messages, max_tokens=None):
        self.reflect_calls += 1
        item = self._refs[min(self.reflect_calls - 1, len(self._refs) - 1)] if self._refs else ""
        if isinstance(item, dict):
            return LLMResponse(content=json.dumps(item, ensure_ascii=False))
        return LLMResponse(content=str(item))


def _runtime(llm, *, exe=None, **cfg_kw):
    c = dict(max_steps=6, fast_burst_steps=8, settle_s=0.0, save_frames=False, mock=True, reflect=True)
    c.update(cfg_kw)
    return StreamRuntime(stream_config=StreamConfig(**c), llm=llm,
                         screen_source=FakeScreen(), executor=exe or FakeExecutor(), auto_watch=False, egress_guard=make_offline_egress_guard())


class TestP1Stability(unittest.TestCase):
    def test_done_stops_further_actions_in_same_stream(self):
        """done 后同一流后续动作不得执行。"""
        llm = _ReflectLLM(script=['click 10 10\ndone "完成"\nclick 999 999\n'],
                          reflections=[{"task_completed": True, "summary": "完成"}])
        exe = FakeExecutor()
        rt = _runtime(llm, exe=exe)
        tid = rt.submit("终止测试")
        self.assertTrue(rt.wait_for(tid, timeout=5))
        self.assertEqual([r["name"] for r in exe.records], ["click"])
        rt.close()

    def test_action_has_frame_id_and_barrier_refreshes(self):
        """动作关联 frame_id；GUI 动作后重新观察，frame_id 递增。"""
        llm = _ReflectLLM(script=['click 1 1\nclick 2 2\ndone "ok"\n'],
                          reflections=[{"task_completed": True, "summary": "ok"}])
        exe = FakeExecutor()
        rt = _runtime(llm, exe=exe)
        events = []
        rt.subscribe(lambda ev: events.append(ev))
        tid = rt.submit("屏障测试")
        self.assertTrue(rt.wait_for(tid, timeout=5))
        self.assertEqual(len(exe.records), 2)
        self.assertGreater(exe.records[0]["frame_id"], 0)
        self.assertGreater(exe.records[1]["frame_id"], exe.records[0]["frame_id"])
        # 每次动作都有 frame_id
        act_evs = [e for e in events if e["type"] == "action" and e["data"].get("name") == "click"]
        self.assertTrue(all("frame_id" in e["data"] for e in act_evs))
        rt.close()

    def test_screenshot_observation_barrier(self):
        """screenshot 命令建立观察屏障，产生新帧。"""
        llm = _ReflectLLM(script=['screenshot\nclick 99 99\n', 'click 5 5\ndone "ok"\n'],
                          reflections=[{"task_completed": True, "summary": "ok"}])
        screen = FakeScreen()
        exe = FakeExecutor()
        rt = _runtime(llm, exe=exe)
        rt._screen_source = screen
        tid = rt.submit("截图屏障")
        self.assertTrue(rt.wait_for(tid, timeout=5))
        self.assertEqual([r["name"] for r in exe.records], ["click"])
        self.assertEqual(llm.stream_calls, 2)
        self.assertGreater(screen.calls, 2)
        rt.close()

    def test_interrupted_stream_does_not_flush_residual(self):
        """中断流不 flush 未确认残余命令。"""
        class InterruptedLLM(FakeModelProvider):
            def stream(self, messages, on_token=None, interrupt_event=None, max_tokens=None):
                if on_token:
                    on_token("click 1 1\nclick 2 2")  # 最后一行无换行，属未确认残余
                return LLMResponse(content="", stop_reason="interrupted")

        exe = FakeExecutor()
        rt = _runtime(InterruptedLLM(), exe=exe)
        tid = rt.submit("中断流")
        self.assertTrue(rt.wait_for(tid, timeout=5))
        self.assertEqual(rt.status()["last_result"]["status"], "stopped")
        self.assertEqual(len(exe.records), 1)  # 只有带换行的 click 1 1
        rt.close()

    def test_reflect_failure_marks_unverified(self):
        """反思失败/非法 JSON 标记 unverified，禁止仅凭模型自报显示成功。"""
        llm = _ReflectLLM(script=['done "我以为成功了"\n'], reflections=["not json at all"])
        rt = _runtime(llm)
        events = []
        rt.subscribe(lambda ev: events.append(ev))
        tid = rt.submit("未验证任务")
        self.assertTrue(rt.wait_for(tid, timeout=5))
        res = rt.status()["last_result"]
        self.assertEqual(res["status"], "unverified")
        self.assertIn("task.unverified", [e["type"] for e in events])
        rt.close()

    def test_reflect_exception_marks_unverified(self):
        class BrokenReflect(_ReflectLLM):
            def reflect(self, messages, max_tokens=None):
                raise RuntimeError("reflect down")

        rt = _runtime(BrokenReflect(script=['done "ok"\n']))
        tid = rt.submit("反思异常")
        self.assertTrue(rt.wait_for(tid, timeout=5))
        self.assertEqual(rt.status()["last_result"]["status"], "unverified")
        rt.close()


if __name__ == "__main__":
    unittest.main()
