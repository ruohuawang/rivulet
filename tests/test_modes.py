"""双模式入口 / 配置 / 工厂 / 电子桌宠 / 图标 / 纯文本 CLI 测试。"""
from __future__ import annotations

import contextlib
import io
import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from rivulet import conf
from rivulet.entry import build_parser


class TestEntryAndConfig(unittest.TestCase):
    def test_parser_subcommands(self):
        p = build_parser()
        a = p.parse_args(["cli", "--plain", "你好", "世界"])
        self.assertEqual((a.command, a.plain, a.query), ("cli", True, ["你好", "世界"]))
        a = p.parse_args(["stream", "--mock", "--no-watch", "--max-steps", "3", "打开", "记事本"])
        self.assertEqual((a.command, a.mock, a.no_watch, a.max_steps, a.task), ("stream", True, True, 3, ["打开", "记事本"]))
        a = p.parse_args(["desktop", "--backend", "stream", "--task", "点击按钮", "--dry-run"])
        self.assertEqual((a.command, a.backend, a.task, a.dry_run), ("desktop", "stream", "点击按钮", True))
        a = p.parse_args(["desktop", "--mode", "cli"])
        self.assertEqual((a.command, a.backend), ("desktop", "cli"))

    def test_config_sections(self):
        cfg = conf.load_cfg(conf.EXAMPLE_CONFIG)
        self.assertIn("stream", cfg)
        # 跟随系统：示例模板默认 auto（host→127.0.0.1，port→系统分配），允许固定端口
        self.assertIn(cfg["stream"]["server"]["host"], ("auto", "127.0.0.1"))
        self.assertIn(cfg["stream"]["server"]["port"], ("auto", 0, 8790))
        self.assertTrue(cfg["stream"]["server"]["auto_port"])
        info = conf.active_model_info(cfg)
        self.assertIn(info["mode"], ("inner", "default"))
        self.assertTrue(info["label"])

    def test_stream_config_coercion(self):
        from rivulet.stream.runtime import StreamConfig
        sc = StreamConfig.from_config({"stream": {"max_steps": "5", "reflect": "false", "coord_space": "weird", "jpeg_quality": 999}})
        self.assertEqual(sc.max_steps, 5)
        self.assertFalse(sc.reflect)
        self.assertEqual(sc.coord_space, "pixel")
        self.assertEqual(sc.jpeg_quality, 95)  # 钳制上限


class TestFactory(unittest.TestCase):
    def test_build_agent_quiet_with_vision(self):
        from unittest.mock import patch
        from rivulet.factory import build_agent
        # 零 API 防护禁止构造真实 LLMClient；此处仅验证工具装配与 quiet 输出，
        # 注入惰性 stub 代替真实 provider，不发起任何网络请求。
        class StubLLMClient:
            def __init__(self, cfg):
                self.cfg = cfg
        buf = io.StringIO()
        with patch("rivulet.core.LLMClient", StubLLMClient), contextlib.redirect_stdout(buf):
            agent = build_agent(conf.load_cfg(), quiet=True, max_turns=2, with_vision=True)
        self.assertEqual(buf.getvalue(), "")  # quiet 模式无初始化输出
        names = agent.tools.names
        self.assertIn("read", names)
        self.assertIn("click", names)
        self.assertIn("view", names)
        self.assertTrue(agent.current_model_label)
        agent.shutdown()


class TestPlainCLI(unittest.TestCase):
    def test_plain_one_shot_streams_tokens(self):
        import rivulet.plain as plain
        from rivulet.core import LoopResult

        class FakeAgent:
            def __init__(self):
                self.loop = SimpleNamespace(on_token=None)
                self.tools = SimpleNamespace(on_tool_call=None)
                self.on_token = None
                self.current_model_label = "fake/model"
                self.shutdown_called = False

            def run(self, text, stream=True):
                self.on_token("你好")
                self.tools.on_tool_call("read", {"path": "a.txt"}, "ok")
                self.on_token("，世界")
                return LoopResult(content="你好，世界")

            def reset(self):
                pass

            def shutdown(self):
                self.shutdown_called = True

        fake = FakeAgent()
        orig = plain.build_agent
        plain.build_agent = lambda *a, **k: fake
        try:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = plain.run_plain("打个招呼")
            self.assertEqual(code, 0)
            self.assertEqual(out.getvalue().strip(), "你好，世界")
            self.assertIn("[tool] read", err.getvalue())
            self.assertTrue(fake.shutdown_called)
        finally:
            plain.build_agent = orig


class TestConsolePrinter(unittest.TestCase):
    def test_event_printer(self):
        from rivulet.stream.console import EventPrinter
        pr = EventPrinter(color=False, verbose=False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            pr({"type": "task.started", "data": {"task_id": "t1", "task": "任务"}})
            pr({"type": "token", "data": {"delta": "click 1 2\n"}})
            pr({"type": "action", "data": {"raw": "click 1 2"}})
            pr({"type": "action.result", "data": {"ok": True, "action": "click(1,2)", "detail": "物理(3,6)"}})
            pr({"type": "reflect", "data": {"decision": {"task_completed": True, "should_continue": False, "summary": "好"}}})
            pr({"type": "task.done", "data": {"status": "completed", "summary": "完成", "steps": 2, "elapsed": 1.5}})
            pr({"type": "stop.requested", "data": {"reason": "shutdown"}})
        text = out.getvalue()
        self.assertNotIn("click 1 2\n\n", text)  # 默认不回显原始 token
        self.assertIn("▶ click 1 2", text)
        self.assertIn("✓ click(1,2)", text)
        self.assertIn("慢思考", text)
        self.assertIn("[completed] 完成", text)
        self.assertNotIn("已请求停止", text)


class TestDesktopAssets(unittest.TestCase):
    def test_icon_assets_generated(self):
        from rivulet.desktop.icon import ICO_PATH, PNG_PATH, generate_assets, render_robot
        ico, png = generate_assets(force=True)
        self.assertTrue(Path(ico).exists() and Path(ico).stat().st_size > 1000)
        self.assertTrue(Path(png).exists())
        from PIL import Image
        with Image.open(png) as im:
            self.assertEqual(im.size, (256, 256))
            self.assertEqual(im.mode, "RGBA")
        self.assertEqual(render_robot(64).size, (64, 64))
        self.assertEqual((ico, png), (ICO_PATH, PNG_PATH))

    def test_shortcut_desktop_dir(self):
        from rivulet.desktop.shortcut import desktop_dir
        d = desktop_dir()
        self.assertTrue(d.is_absolute())
        self.assertTrue(d.is_dir())


if __name__ == "__main__":
    unittest.main()
