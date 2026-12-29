"""Stream CUA 单元测试：动作 DSL、坐标映射、屏幕差分、运行时（Mock LLM）、HTTP/SSE 服务。"""
from __future__ import annotations

import json
import threading
import time
import unittest
import urllib.request

from PIL import Image, ImageDraw

from rivulet.stream.actions import CoordMapper, LineActionParser, parse_action_line
from rivulet.stream.llm import MockStreamLLM
from rivulet.stream.runtime import StreamConfig, StreamRuntime, parse_reflect_json
from rivulet.stream.screen import frame_from_image, visual_diff_ratio
from rivulet.stream.server import StreamServer
from tests.offline_guard import make_offline_egress_guard


def _mk_image(w=640, h=360, color=(240, 244, 250), label=""):
    im = Image.new("RGB", (w, h), color)
    if label:
        d = ImageDraw.Draw(im)
        d.rectangle([20, 20, w - 20, 70], fill=(30, 42, 74))
        d.text((40, 38), label, fill=(255, 255, 255))
    return im


class ScriptedScreen:
    """测试用合成屏幕：每次抓帧产生不同内容（可指定变化幅度）。"""

    def __init__(self, w=1280, h=720, change=True):
        self.w, self.h, self.change = w, h, change
        self.calls = 0

    def __call__(self, seq, label):
        self.calls += 1
        base = (240, 244, 250)
        if self.change and self.calls > 1:
            base = (200, 220, 250)
        im = _mk_image(self.w, self.h, base, f"{label} #{seq}")
        return frame_from_image(im, max_edge=1280, quality=60, seq=seq, label=label)


class TestActionDSL(unittest.TestCase):
    def test_basic_actions(self):
        self.assertEqual(parse_action_line("click 100 200").args, {"x": 100, "y": 200, "button": "left", "clicks": 1})
        r = parse_action_line("right_click 5 6")
        self.assertEqual((r.name, r.args["button"], r.args["clicks"]), ("click", "right", 1))
        r = parse_action_line("double_click 1 2")
        self.assertEqual((r.args["button"], r.args["clicks"]), ("left", 2))
        r = parse_action_line("scroll down 3 at 10 20")
        self.assertEqual(r.args, {"clicks": -3, "x": 10, "y": 20})
        r = parse_action_line("scroll up")
        self.assertEqual(r.args["clicks"], 3)
        r = parse_action_line("drag 1 2 3 4")
        self.assertEqual(r.args, {"x1": 1, "y1": 2, "x2": 3, "y2": 4})
        self.assertEqual(parse_action_line("wait 1.5").args["seconds"], 1.5)
        self.assertEqual(parse_action_line("key ctrl+c").args["keys"], "ctrl+c")
        self.assertEqual(parse_action_line("key ctrl shift s").args["keys"], "ctrl+shift+s")

    def test_strings_and_escapes(self):
        r = parse_action_line('type "hello \\"rivulet\\"\\nworld"')
        self.assertEqual(r.args["text"], 'hello "rivulet"\nworld')
        r = parse_action_line("type hello world")  # 无引号自由文本
        self.assertEqual(r.args["text"], "hello world")
        r = parse_action_line('say "你好呀"')
        self.assertEqual((r.name, r.args["text"]), ("say", "你好呀"))
        r = parse_action_line('done "已完成"')
        self.assertEqual((r.name, r.args["summary"]), ("done", "已完成"))
        r = parse_action_line("done")
        self.assertEqual(r.args["summary"], "")

    def test_tolerated_formatting(self):
        self.assertEqual(parse_action_line("**click** 7 8").name, "click")
        self.assertEqual(parse_action_line("- move 5 6").name, "move")
        self.assertEqual(parse_action_line("```").name if parse_action_line("```") else None, None)
        self.assertIsNone(parse_action_line("好的，我来点击按钮。"))
        self.assertIsNone(parse_action_line(""))

    def test_invalid_known_verb(self):
        r = parse_action_line("click 10")
        self.assertEqual(r.name, "invalid")
        self.assertFalse(r.valid)
        r = parse_action_line("type")
        self.assertEqual(r.name, "invalid")
        r = parse_action_line("scroll")
        self.assertEqual(r.name, "invalid")

    def test_incremental_line_boundary(self):
        """截断防线：坐标分两个 token 到达时，只有换行才提交整行。"""
        p = LineActionParser()
        self.assertEqual(p.feed("click 12"), [])
        self.assertEqual(p.feed("3 45"), [])
        self.assertEqual(p.feed("6"), [])
        out = p.feed("\n")
        self.assertEqual(len(out), 1)
        self.assertEqual((out[0].args["x"], out[0].args["y"]), (123, 456))

    def test_multi_line_and_flush(self):
        p = LineActionParser()
        out = p.feed('click 1 2\nsay "hi"\ntype "no newline at end')
        self.assertEqual([c.name for c in out], ["click", "say"])
        rest = p.flush()
        self.assertEqual(len(rest), 1)
        self.assertEqual(rest[0].args["text"], "no newline at end")
        self.assertEqual(p.flush(), [])

    def test_invalid_lines_recorded_not_emitted(self):
        p = LineActionParser()
        out = p.feed("click 10\n好的\nmove 1 2\n")
        self.assertEqual([c.name for c in out], ["move"])
        errs = p.drain_errors()
        self.assertEqual(len(errs), 1)
        self.assertIn("click", errs[0]["error"])

    def test_oversize_buffer_protection(self):
        p = LineActionParser()
        p.feed("a" * 20000)
        self.assertEqual(p.pending, "")
        self.assertTrue(p.drain_errors())


class TestCoordMapper(unittest.TestCase):
    def test_pixel_space(self):
        m = CoordMapper(frame_w=1280, frame_h=720, phys_w=3840, phys_h=2160)
        self.assertEqual(m.to_phys(640, 360), (1920, 1080))
        self.assertEqual(m.to_phys(0, 0), (0, 0))
        # 越界钳制
        self.assertEqual(m.to_phys(9999, 9999), (3839, 2159))
        self.assertEqual(m.to_phys(-50, -1), (0, 0))

    def test_norm1000_space(self):
        m = CoordMapper(frame_w=1000, frame_h=500, phys_w=2000, phys_h=1000, space="norm1000")
        self.assertEqual(m.to_phys(500, 500), (1000, 500))
        self.assertEqual(m.to_phys(1000, 1000), (1999, 999))


class TestScreen(unittest.TestCase):
    def test_frame_scaling_and_uri(self):
        im = _mk_image(1920, 1080, label="hello")
        f = frame_from_image(im, max_edge=1280, quality=60, seq=3, label="t")
        self.assertEqual((f.width, f.height), (1280, 720))
        self.assertEqual((f.phys_width, f.phys_height), (1920, 1080))
        self.assertTrue(f.data_uri().startswith("data:image/jpeg;base64,"))
        small = frame_from_image(_mk_image(640, 360), max_edge=1280, quality=60)
        self.assertEqual((small.width, small.height), (640, 360))  # 不放大

    def test_visual_diff(self):
        a = frame_from_image(_mk_image(640, 360, (240, 240, 240)), max_edge=640, quality=70)
        b = frame_from_image(_mk_image(640, 360, (240, 240, 240)), max_edge=640, quality=70)
        c = frame_from_image(_mk_image(640, 360, (20, 20, 20)), max_edge=640, quality=70)
        self.assertAlmostEqual(visual_diff_ratio(a, b), 0.0, places=3)
        self.assertGreater(visual_diff_ratio(a, c), 0.5)
        self.assertEqual(visual_diff_ratio(None, a), 1.0)


class TestReflectParsing(unittest.TestCase):
    def test_fenced_and_noisy_json(self):
        txt = '```json\n{"task_completed": true, "should_continue": false, "summary": "完成了", "next_instruction": ""}\n```'
        d = parse_reflect_json(txt)
        self.assertTrue(d["task_completed"])
        self.assertEqual(d["summary"], "完成了")
        d = parse_reflect_json('思考如下：{"task_completed": false, "should_continue": true, "summary": "未完成", "next_instruction": "再点一次"} 以上。')
        self.assertTrue(d["should_continue"])
        self.assertEqual(d["next_instruction"], "再点一次")
        d = parse_reflect_json("完全不是 JSON", fallback_completed=True)
        # P1：反思失败不得仅凭模型自报显示成功，标记 unverified
        self.assertFalse(d["task_completed"])
        self.assertTrue(d["unverified"])
        self.assertFalse(d["should_continue"])


class _SeqReflectLLM(MockStreamLLM):
    """按序列返回反思结果的 Mock 模型。"""

    def __init__(self, script, reflections):
        super().__init__(script=script)
        self._reflections = list(reflections)

    def reflect(self, messages, max_tokens=None):
        from rivulet.core import LLMResponse
        self.reflect_calls += 1
        idx = min(self.reflect_calls - 1, len(self._reflections) - 1)
        return LLMResponse(content=json.dumps(self._reflections[idx], ensure_ascii=False), stop_reason="stop")


class TestRuntime(unittest.TestCase):
    def test_react_does_not_pause_at_step_eight_or_recheck_done(self):
        script = [f"click {n} 20\n" for n in range(1, 8)]
        script += ['type "mail.163.com"\n', 'key enter\n',
                   'done "已进入邮箱"\nkey ctrl+shift+p\n']
        llm = MockStreamLLM(script=script, chunk_delay=0)
        rt = self._runtime(llm=llm, max_steps=12, fast_burst_steps=8, reflect=False)
        try:
            tid = rt.submit("打开 Firefox 进入邮箱")
            self.assertTrue(rt.wait_for(tid, 10))
            result = rt.status()["last_result"]
            self.assertEqual(result["stop_reason"], "agent_done")
            self.assertEqual(llm.calls, 10)
            self.assertEqual(llm.reflect_calls, 0)
            self.assertEqual([r["name"] for r in rt.executor.records][-2:], ["type", "key"])
            self.assertEqual(len(rt.executor.records), 9)
        finally:
            rt.close()

    def test_agent_stop_is_terminal_without_a_second_request(self):
        llm = MockStreamLLM(script=['stop "需要用户登录"\nkey enter\n'], chunk_delay=0)
        rt = self._runtime(llm=llm, reflect=False)
        try:
            tid = rt.submit("打开 Firefox 进入邮箱")
            self.assertTrue(rt.wait_for(tid, 5))
            self.assertEqual(rt.status()["last_result"]["stop_reason"], "agent_stopped")
            self.assertEqual(llm.calls, 1)
            self.assertFalse(rt.executor.records)
        finally:
            rt.close()

    def _runtime(self, llm=None, screen=None, **cfg_kw):
        defaults = dict(max_steps=6, fast_burst_steps=4, settle_s=0.01, save_frames=False, mock=True, reflect=True)
        defaults.update(cfg_kw)
        rt = StreamRuntime(stream_config=StreamConfig(**defaults),
                           llm=llm or MockStreamLLM(),
                           screen_source=screen or ScriptedScreen(),
                           auto_watch=False, egress_guard=make_offline_egress_guard())
        return rt

    def test_browser_homepage_uses_visual_actions(self):
        llm = MockStreamLLM(script=['click 100 200\n', 'key ctrl+l\n',
                                    'type "huggingface.co"\n', 'key enter\n',
                                    'done "已看到网页"\n'], chunk_delay=0)
        rt = self._runtime(llm=llm, reflect=False, max_steps=8)
        try:
            tid = rt.submit("打开浏览器，进入huggingface")
            self.assertTrue(rt.wait_for(tid, timeout=10))
            self.assertEqual([r["name"] for r in rt.executor.records],
                             ["click", "key", "type", "key"])
            self.assertEqual(rt.status()["last_result"]["status"], "completed")
        finally:
            rt.close()

    def test_failed_action_cannot_be_completed_by_done_or_reflection(self):
        class FailedExecutor:
            def execute(self, cmd, mapper):
                return {"ok": False, "name": cmd.name, "action": cmd.name,
                        "gui": True, "detail": "启动失败"}

        llm = _SeqReflectLLM(
            script=['click 100 200\ndone "完成"\n'] * 3,
            reflections=[{"task_completed": True, "should_continue": False,
                          "summary": "完成", "next_instruction": ""}])
        rt = StreamRuntime(stream_config=StreamConfig(max_steps=3, settle_s=0,
                           save_frames=False, mock=True), llm=llm,
                           executor=FailedExecutor(), screen_source=ScriptedScreen(),
                           auto_watch=False, egress_guard=make_offline_egress_guard())
        try:
            tid = rt.submit("打开浏览器，进入huggingface")
            self.assertTrue(rt.wait_for(tid, timeout=10))
            self.assertNotEqual(rt.status()["last_result"]["status"], "completed")
        finally:
            rt.close()

    def test_full_mock_task(self):
        rt = self._runtime()
        events = []
        rt.subscribe(lambda ev: events.append(ev))
        tid = rt.submit("演示任务")
        self.assertTrue(rt.wait_for(tid, timeout=10))
        res = rt.status()["last_result"]
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["steps"], 3)
        names = [r["name"] for r in rt.executor.records]
        self.assertEqual(names, ["click", "type", "key"])
        types = [e["type"] for e in events]
        for must in ("task.queued", "task.started", "frame", "token", "action", "action.result",
                     "say", "reflect", "task.done", "state"):
            self.assertIn(must, types)
        # 动作坐标换算：1280x720 帧 → 物理同尺寸
        self.assertEqual(rt.executor.records[0]["phys"], [320, 240])
        rt.close()

    def test_dsml_actions_execute_and_plain_text_does_not_complete(self):
        payload = ('<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="click">\n'
                   '<｜｜DSML｜｜ parameter name="x" string="false">185</｜｜DSML｜｜ parameter>\n'
                   '<｜｜DSML｜｜ parameter name="y" string="false">220</｜｜DSML｜｜ parameter>\n'
                   '</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>\n')
        llm = MockStreamLLM(script=['没有动作的文本', payload, 'done "完成"\n'], chunk_delay=0)
        rt = self._runtime(llm=llm, reflect=False)
        try:
            tid = rt.submit("点击")
            self.assertTrue(rt.wait_for(tid, timeout=10))
            self.assertEqual(rt.status()["last_result"]["status"], "completed")
            self.assertEqual(llm.calls, 3)
            self.assertEqual([r["name"] for r in rt.executor.records], ["click"])
        finally:
            rt.close()

    def test_reflection_continue_then_complete(self):
        llm = _SeqReflectLLM(
            script=['click 10 10\ndone "我以为完成了"\n', 'click 20 20\n', 'done "真的完成了"\n'],
            reflections=[
                {"task_completed": False, "should_continue": True, "summary": "屏幕没变化", "next_instruction": "再点一次(20,20)"},
                {"task_completed": True, "should_continue": False, "summary": "这次完成了", "next_instruction": ""},
            ],
        )
        rt = self._runtime(llm=llm)
        events = []
        rt.subscribe(lambda ev: events.append(ev))
        tid = rt.submit("点两次")
        self.assertTrue(rt.wait_for(tid, timeout=10))
        res = rt.status()["last_result"]
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["summary"], "这次完成了")
        self.assertEqual(llm.reflect_calls, 2)
        self.assertEqual([r["name"] for r in rt.executor.records], ["click", "click"])
        reflects = [e for e in events if e["type"] == "reflect"]
        self.assertEqual(len(reflects), 2)
        self.assertFalse(reflects[0]["data"]["decision"]["task_completed"])
        rt.close()

    def test_reflect_incomplete_stops(self):
        llm = _SeqReflectLLM(
            script=['done "搞定了"\n'],
            reflections=[{"task_completed": False, "should_continue": False, "summary": "实际上没有完成", "next_instruction": ""}],
        )
        rt = self._runtime(llm=llm)
        tid = rt.submit("做不到的任务")
        self.assertTrue(rt.wait_for(tid, timeout=10))
        res = rt.status()["last_result"]
        self.assertEqual(res["status"], "incomplete")
        self.assertIn("没有完成", res["summary"])
        rt.close()

    def test_cycle_detection(self):
        llm = _SeqReflectLLM(
            script=['click 10 10\n'] * 6,
            reflections=[{"task_completed": False, "should_continue": False, "summary": "陷入循环", "next_instruction": ""}],
        )
        rt = self._runtime(llm=llm, fast_burst_steps=6)
        events = []
        rt.subscribe(lambda ev: events.append(ev))
        tid = rt.submit("循环任务")
        self.assertTrue(rt.wait_for(tid, timeout=10))
        self.assertIn("cycle.detected", [e["type"] for e in events])
        self.assertEqual(rt.status()["last_result"]["status"], "incomplete")
        rt.close()

    def test_no_reflect_completes_on_done(self):
        rt = self._runtime(reflect=False)
        tid = rt.submit("无反思")
        self.assertTrue(rt.wait_for(tid, timeout=10))
        res = rt.status()["last_result"]
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["summary"], "演示任务完成")
        self.assertEqual(rt.llm.reflect_calls, 0)
        rt.close()

    def test_cancel_during_task(self):
        class SlowLLM(MockStreamLLM):
            def stream(self, messages, on_token=None, interrupt_event=None, max_tokens=None):
                from rivulet.core import LLMResponse
                for i in range(100):
                    if interrupt_event is not None and interrupt_event.is_set():
                        return LLMResponse(content="", stop_reason="interrupted")
                    if on_token:
                        on_token(f"click {i} {i}\n")
                    time.sleep(0.03)
                return LLMResponse(content="", stop_reason="stop")

        rt = self._runtime(llm=SlowLLM(), reflect=False)
        tid = rt.submit("长任务")
        time.sleep(0.15)
        rt.cancel("test")
        self.assertTrue(rt.wait_for(tid, timeout=5))
        res = rt.status()["last_result"]
        self.assertEqual(res["status"], "stopped")
        self.assertLess(len(rt.executor.records), 100)
        rt.close()

    def test_parse_error_event_and_invalid_not_executed(self):
        llm = MockStreamLLM(script=['click 10\nmove 5 5\ndone "ok"\n'])
        rt = self._runtime(llm=llm)
        events = []
        rt.subscribe(lambda ev: events.append(ev))
        tid = rt.submit("坏行")
        self.assertTrue(rt.wait_for(tid, timeout=10))
        self.assertIn("parse.error", [e["type"] for e in events])
        self.assertEqual([r["name"] for r in rt.executor.records], ["move"])
        rt.close()

    def test_watch_emits_change(self):
        screen = ScriptedScreen(change=True)
        rt = StreamRuntime(stream_config=StreamConfig(save_frames=False, mock=True, watch_interval_s=0.2,
                                                      watch_diff_threshold=0.01, auto_watch=True),
                           llm=MockStreamLLM(), screen_source=screen, egress_guard=make_offline_egress_guard())
        events = []
        rt.subscribe(lambda ev: events.append(ev))
        rt.start()
        time.sleep(0.8)
        rt.close()
        types = [e["type"] for e in events]
        self.assertIn("watch.frame", types)
        self.assertIn("watch.change", types)

    def test_update_config(self):
        rt = self._runtime()
        out = rt.update_config({"proactive_watch": True, "watch_goal": "监控下载", "watch_diff_threshold": 0.5})
        self.assertTrue(out["proactive_watch"])
        self.assertEqual(out["watch_goal"], "监控下载")
        self.assertEqual(rt.cfg.watch_diff_threshold, 0.5)
        rt.close()


class TestServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rt = StreamRuntime(
            stream_config=StreamConfig(max_steps=4, fast_burst_steps=4, settle_s=0.01, save_frames=False, mock=True),
            llm=MockStreamLLM(), screen_source=ScriptedScreen(), auto_watch=False, egress_guard=make_offline_egress_guard())
        cls.srv = StreamServer(cls.rt, port=18871).start_background()
        cls.rt.start()
        cls.base = cls.srv.base_url

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.rt.close()

    def _headers(self, extra=None):
        h = {"X-Rivulet-Token": self.srv.auth_token}
        if extra:
            h.update(extra)
        return h

    def _json(self, path, data=None, headers=None):
        h = self._headers({"Content-Type": "application/json"})
        if headers is not None:
            h = headers
        req = urllib.request.Request(self.base + path,
                                     data=json.dumps(data).encode() if data is not None else None,
                                     headers=h)
        return json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))

    def test_status_and_dashboard(self):
        st = self._json("/v1/status")
        self.assertIn("state", st)
        self.assertEqual(st["model"], "mock/stream")
        html = urllib.request.urlopen(self.base + "/", timeout=5).read().decode("utf-8")
        self.assertIn("Rivulet Stream CUA", html)
        self.assertIn(self.srv.auth_token, html)  # 同源页面注入令牌
        self.assertEqual(self._json("/v1/health"), {"ok": True})

    def test_task_lifecycle_and_sse(self):
        resp = self._json("/v1/task", {"task": "接口测试任务"})
        self.assertTrue(resp["ok"])
        tid = resp["task_id"]
        self.assertTrue(self.rt.wait_for(tid, timeout=10))
        self.assertEqual(self.rt.status()["last_result"]["status"], "completed")
        # SSE 回放（带令牌）
        req = urllib.request.Request(self.base + "/v1/events?replay=1", headers=self._headers())
        sse = urllib.request.urlopen(req, timeout=5)
        got = []
        ids = []
        try:
            for _ in range(400):
                line = sse.readline().decode("utf-8")
                if line.startswith("id: "):
                    ids.append(int(line[4:].strip()))
                elif line.startswith("data: "):
                    got.append(json.loads(line[6:])["type"])
                    if got[-1] == "task.done":
                        break
        finally:
            sse.close()
        self.assertIn("task.done", got)
        self.assertEqual(ids, sorted(ids))  # 单调事件序号
        self.assertEqual(len(ids), len(set(ids)))  # 无重复
        # 最新帧（带令牌、禁止缓存）
        req = urllib.request.Request(self.base + "/v1/frames/latest", headers=self._headers())
        frame = urllib.request.urlopen(req, timeout=5)
        self.assertEqual(frame.headers.get("Content-Type"), "image/jpeg")
        self.assertEqual(frame.headers.get("Cache-Control"), "no-store")
        self.assertGreater(len(frame.read()), 100)

    def test_config_and_stop_endpoints(self):
        r = self._json("/v1/config", {"proactive_watch": True, "watch_diff_threshold": 0.1})
        self.assertTrue(r["ok"])
        self.assertTrue(r["config"]["proactive_watch"])
        self._json("/v1/config", {"proactive_watch": False, "watch_diff_threshold": 0.03})
        self.assertTrue(self._json("/v1/stop", {})["ok"])
        bad = urllib.request.Request(self.base + "/v1/task", data=b"{}",
                                     headers=self._headers({"Content-Type": "application/json"}))
        try:
            urllib.request.urlopen(bad, timeout=5)
            self.fail("应返回 400")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 400)


class TestServerFollowSystem(unittest.TestCase):
    def _rt(self):
        rt = StreamRuntime(
            stream_config=StreamConfig(max_steps=2, fast_burst_steps=2, settle_s=0.01,
                                       save_frames=False, mock=True),
            llm=MockStreamLLM(), screen_source=ScriptedScreen(), auto_watch=False, egress_guard=make_offline_egress_guard())
        rt.start()
        return rt

    def test_auto_host_and_port(self):
        from rivulet.stream.server import StreamServer, _resolve_host, _resolve_port
        self.assertEqual(_resolve_host("auto"), "127.0.0.1")
        self.assertEqual(_resolve_host("localhost"), "127.0.0.1")
        self.assertEqual(_resolve_port("auto"), 0)
        self.assertEqual(_resolve_port(0), 0)
        rt = self._rt()
        try:
            srv = StreamServer(rt, host="auto", port="auto").start_background()
            try:
                self.assertEqual(srv.host, "127.0.0.1")
                self.assertGreater(srv.port, 0)
                self.assertEqual(srv.base_url, f"http://127.0.0.1:{srv.port}")
            finally:
                srv.shutdown()
        finally:
            rt.close()

    def test_occupied_port_fallback_and_strict(self):
        import socket
        from rivulet.stream.server import StreamServer
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy = sock.getsockname()[1]
        rt = self._rt()
        try:
            srv = StreamServer(rt, port=busy, auto_port=True).start_background()
            try:
                self.assertNotEqual(srv.port, busy)
                self.assertGreater(srv.port, 0)
            finally:
                srv.shutdown()
            with self.assertRaises(OSError):
                StreamServer(rt, port=busy, auto_port=False).start_background()
        finally:
            sock.close()
            rt.close()


if __name__ == "__main__":
    unittest.main()
