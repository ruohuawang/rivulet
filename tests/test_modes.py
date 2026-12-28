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


class TestRobotPetGUI(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        from rivulet.paths import resolve_workspace_dir
        base = resolve_workspace_dir() / "desktop"
        for name in ("state.json", "history.jsonl"):
            try:
                (base / name).unlink()
            except OSError:
                pass

    @classmethod
    def setUpClass(cls):
        try:
            from rivulet.desktop.pet import _enable_dpi_awareness
            _enable_dpi_awareness()
            import tkinter as tk
            r = tk.Tk()
            r.destroy()
        except Exception as e:  # 无显示环境跳过 GUI 测试
            raise unittest.SkipTest(f"无可用 Tk 显示: {e}")

    def test_route_and_interaction(self):
        from rivulet.desktop.pet import RobotPet
        pet = RobotPet(mode="auto")
        pet.root.update()
        try:
            self.assertEqual(pet._route("点击记事本并输入 hello"), "stream")
            self.assertEqual(pet._route("把销售数据整理成周报"), "cli")
            pet.set_mode("stream")
            self.assertEqual(pet._route("随便什么任务"), "stream")
            pet.set_mode("cli")
            self.assertEqual(pet._route("点击按钮"), "cli")
            pet.set_mode("auto")

            # 模拟点击 → 打开输入气泡（rootx 为物理像素，需乘 DPI 倍率）
            cx, cy = pet.W // 2, pet.H // 2
            rx, ry = pet.x + cx, pet.y + cy
            pet.canvas.event_generate("<ButtonPress-1>", x=cx, y=cy, rootx=rx, rooty=ry)
            pet.canvas.event_generate("<ButtonRelease-1>", x=cx, y=cy, rootx=rx, rooty=ry)
            pet.root.update()
            self.assertIsNotNone(pet._bubble)
            self.assertEqual(pet._bubble.mode, "input")

            # 模拟拖动 → 机器人位置改变且气泡跟随
            x0, y0 = pet.x, pet.y
            pet.canvas.event_generate("<ButtonPress-1>", x=cx, y=cy, rootx=rx, rooty=ry)
            pet.canvas.event_generate("<B1-Motion>", x=cx - 14, y=cy - 10,
                                      rootx=rx - 14 * pet.scale, rooty=ry - 10 * pet.scale)
            pet.canvas.event_generate("<ButtonRelease-1>", x=cx - 14, y=cy - 10,
                                      rootx=rx - 14 * pet.scale, rooty=ry - 10 * pet.scale)
            pet.root.update()
            self.assertNotEqual((pet.x, pet.y), (x0, y0))

            # 再点一次 → 关闭输入气泡
            rx2, ry2 = pet.x + cx, pet.y + cy
            pet.canvas.event_generate("<ButtonPress-1>", x=cx, y=cy, rootx=rx2, rooty=ry2)
            pet.canvas.event_generate("<ButtonRelease-1>", x=cx, y=cy, rootx=rx2, rooty=ry2)
            pet.root.update()
            self.assertIsNone(pet._bubble)
        finally:
            pet.quit()

    def test_geometry_self_heal(self):
        from rivulet.desktop.pet import RobotPet
        pet = RobotPet(mode="cli")
        pet.root.update()
        try:
            # 设计尺寸 148x164 按 系统DPI × 用户倍率 放大；100% 缩放下即 148x164
            self.assertEqual((pet.W, pet.H), (int(round(148 * pet.scale)), int(round(164 * pet.scale))))
            self.assertGreaterEqual(pet.scale, 1.0)
            pet.root.geometry(f"{pet.W // 2}x{pet.H // 2}+500+400")
            pet.root.update()
            pet._assert_geometry()
            pet.root.update()
            self.assertEqual((pet.root.winfo_width(), pet.root.winfo_height()), (pet.W, pet.H))
        finally:
            pet.quit()

    def test_size_stable_after_pyautogui_import(self):
        """回归：pyautogui/pyscreeze 在 import 时调用 SetProcessDPIAware()。

        过去桌宠进程以 DPI 不感知启动（窗口被系统位图拉伸），首次派发任务
        import pyautogui 后整个进程切成 DPI 感知，窗口按 1:1 物理像素重绘，
        在高缩放屏幕上瞬间缩小（「输入内容后机器人变小」）。修复后进程启动
        即 DPI 感知，import 前后窗口物理尺寸不变。
        """
        import os
        import sys
        # headless 条件明确限定为非 Windows 且无 DISPLAY；已声明的 vision 测试依赖缺失不得静默 skip
        if sys.platform != "win32" and not os.environ.get("DISPLAY"):
            self.skipTest("无图形显示服务器（非 Windows headless），tkinter 桌宠尺寸回归不适用")
        import pyautogui  # noqa: F401  # 触发 SetProcessDPIAware()；声明依赖缺失应直接报错
        from rivulet.desktop.pet import RobotPet
        pet = RobotPet(mode="cli")
        pet.root.update()
        try:
            w0, h0 = pet.root.winfo_width(), pet.root.winfo_height()
            self.assertEqual((w0, h0), (pet.W, pet.H))
            pet.root.update()
            pet._assert_geometry()
            pet.root.update()
            self.assertEqual((pet.root.winfo_width(), pet.root.winfo_height()), (w0, h0))
            self.assertEqual((pet.W, pet.H), (w0, h0))
            # 气泡也应与桌宠同倍率，不会相对桌宠“变大/变小”
            pet.open_input()
            pet.root.update()
            self.assertEqual(pet._bubble.W, int(round(340 * pet.scale)))
            self.assertEqual((pet.root.winfo_width(), pet.root.winfo_height()), (w0, h0))
        finally:
            pet.quit()

    def test_dispatch_with_fake_backend_updates_bubble(self):
        from rivulet.desktop.pet import RobotPet
        pet = RobotPet(mode="cli")
        pet.root.update()
        try:
            def fake_cli(task):
                pet.q.put(("live", "思考中…"))
                pet.q.put(("detail", "🔧 read(a.txt)"))
                pet.q.put(("done", {"ok": True, "title": "搞定啦！", "summary": "测试完成", "meta": "CLI 模式"}))
            pet._run_cli = fake_cli
            pet.dispatch("测试任务")
            self.assertTrue(pet._running)
            self.assertEqual(pet._bubble.mode, "running")
            for _ in range(50):
                pet.root.update()
                if not pet._running:
                    break
                import time
                time.sleep(0.02)
            self.assertFalse(pet._running)
            self.assertEqual(pet._bubble.mode, "done")
            self.assertEqual(pet._bubble.summary_var.get(), "测试完成")
            self.assertEqual(pet._mood, "happy")
            from rivulet.paths import resolve_workspace_dir
            hist = resolve_workspace_dir() / "desktop" / "history.jsonl"
            self.assertTrue(hist.exists())
            last = json.loads(hist.read_text(encoding="utf-8").strip().splitlines()[-1])
            self.assertEqual(last["task"], "测试任务")
            self.assertTrue(last["ok"])
        finally:
            pet.quit()

    def test_cancel_token_and_terminal_once(self):
        """P1：独立取消令牌、初始化期间停止有效、终态只发布一次。"""
        from rivulet.desktop.pet import RobotPet
        import time
        pet = RobotPet(mode="cli")
        pet.root.update()
        try:
            def slow_cli(task):
                # 模拟初始化期间：不立刻给 done，等待主线程 stop_task
                time.sleep(0.15)
                if pet._cancel_token.is_set():
                    pet.q.put(("done", {"ok": False, "title": "已停止", "summary": "初始化期间已停止", "meta": "CLI 模式"}))
                else:
                    pet.q.put(("done", {"ok": True, "title": "搞定啦！", "summary": "完成", "meta": "CLI 模式"}))
                    pet.q.put(("done", {"ok": True, "title": "搞定啦！", "summary": "重复终态", "meta": "CLI 模式"}))

            pet._run_cli = slow_cli
            pet.dispatch("可取消任务")
            self.assertFalse(pet._cancel_token.is_set())
            pet.stop_task()
            self.assertTrue(pet._cancel_token.is_set())
            for _ in range(60):
                pet.root.update()
                if not pet._running:
                    break
                time.sleep(0.02)
            self.assertFalse(pet._running)
            self.assertEqual(pet._bubble.summary_var.get(), "初始化期间已停止")
            self.assertTrue(pet._terminal_published)
        finally:
            pet.quit()


if __name__ == "__main__":
    unittest.main()
