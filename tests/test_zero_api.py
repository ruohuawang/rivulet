"""阶段 0 验收：零 API 防护有效性与 fake 基础设施。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from rivulet.stream.actions import CoordMapper
from rivulet.stream.runtime import StreamConfig, StreamRuntime

from tests.fakes.clock import FakeClock
from tests.fakes.desktop import FakeExecutor, FakeScreen
from tests.fakes.model import FakeModelProvider
from tests.offline_guard import make_offline_egress_guard

FIXTURES = Path(__file__).parent / "fixtures" / "llm"


class TestZeroApiInfrastructure(unittest.TestCase):
    def test_fake_model_from_fixture(self):
        data = json.loads((FIXTURES / "normal.json").read_text(encoding="utf-8"))
        model = FakeModelProvider(script=data["stream"], reflect_queue=data["reflect"])
        got = []
        model.stream([], on_token=got.append)
        self.assertIn("done \"演示任务完成\"", "".join(got))
        self.assertEqual(model.stream_calls, 1)
        ref = json.loads(model.reflect([]).content)
        self.assertTrue(ref["task_completed"])

    def test_fake_model_failure_and_delay(self):
        model = FakeModelProvider(script=[{"broken": True}, {"error": "boom"}])
        self.assertTrue(model.stream([]).failed)
        self.assertIn("boom", model.stream([]).error)

    def test_fake_clock(self):
        c = FakeClock()
        c.advance(3.5)
        c.sleep(1.0)
        self.assertEqual(c.time(), 1_700_000_004.5)
        self.assertEqual(c.sleeps, [1.0])

    def test_runtime_with_fakes_zero_api(self):
        """用 Fake 驱动真实生产 StreamRuntime，不触碰真实模型/屏幕/执行器。"""
        model = FakeModelProvider(script=['click 10 10\ndone "fake完成"\n'],
                                  reflect_queue=[{"task_completed": True, "summary": "fake完成"}])
        screen = FakeScreen()
        exe = FakeExecutor()
        rt = StreamRuntime(stream_config=StreamConfig(max_steps=4, fast_burst_steps=4,
                                                      settle_s=0.0, save_frames=False, mock=True),
                           llm=model, screen_source=screen, executor=exe, auto_watch=False, egress_guard=make_offline_egress_guard())
        tid = rt.submit("离线任务")
        self.assertTrue(rt.wait_for(tid, timeout=5))
        self.assertEqual(rt.status()["last_result"]["status"], "completed")
        self.assertEqual([r["name"] for r in exe.records], ["click"])
        self.assertEqual(model.stream_calls, 1)
        self.assertEqual(model.reflect_calls, 1)
        self.assertGreater(screen.calls, 0)
        rt.close()


if __name__ == "__main__":
    unittest.main()
