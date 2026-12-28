"""阶段 3：V2 桌面界面/主题/流体角色/附件交互/控制器回归（零 API）。"""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

from rivulet.desktop import theme as th
from rivulet.desktop.attachments import (
    cleanup_staging,
    elide_middle,
    format_size,
    revalidate_before_submit,
    stage_attachment,
    validate_paths,
)
from rivulet.desktop.controller import DesktopController
from rivulet.desktop.event_bridge import EventBridgeCore
from rivulet.desktop.models import PermissionRequest, TaskDraft, ViewEvent
from rivulet.desktop.orb import ORB_STATES, orb_points, orb_radius, orb_state_spec, state_label
from rivulet.desktop.platform.hotkey import parse_hotkey
from rivulet.kernel.permissions import ALLOW, APPROVAL_REQUIRED, PermissionPolicy
from rivulet.stream.llm import MockStreamLLM
from rivulet.stream.runtime import StreamConfig, StreamRuntime
from tests.test_stream import ScriptedScreen
from tests.offline_guard import make_offline_egress_guard


class TestTheme(unittest.TestCase):
    def test_tokens_and_qss(self):
        from rivulet.desktop.generated_design_tokens import DESIGN_TOKENS
        c = th.palette("dark")
        self.assertEqual(c["background"], DESIGN_TOKENS["dark"]["canvas"])
        self.assertEqual(c["accent"], DESIGN_TOKENS["dark"]["accent"])
        self.assertEqual(c["error"], "#E49B96")
        qss = th.build_qss("dark")
        self.assertIn(DESIGN_TOKENS["dark"]["accent"], qss)
        # Jade Glass：L0 柔和渐变背景为设计要求
        self.assertIn("qlineargradient(", qss)
        self.assertIn("border: 2px solid", qss)
        light = th.build_qss("light")
        self.assertIn(DESIGN_TOKENS["light"]["canvas"], light)
        self.assertEqual(th.METRICS.ambient_capsule_w, 124)
        self.assertEqual(th.METRICS.ambient_capsule_h, 48)
        self.assertEqual(th.METRICS.quickcommand_w, 560)
        self.assertEqual(th.METRICS.workbench_w, 980)
        self.assertEqual(th.METRICS.attachment_max, 10)


class TestOrbMath(unittest.TestCase):
    def test_radius_and_layers(self):
        r0 = orb_radius(0.4, 0.7, 2.0, 1.4)
        self.assertIsInstance(r0, float)
        pts0 = orb_points(0.5, 2.0, 1.4, layer=0)
        pts1 = orb_points(0.5, 2.0, 1.4, layer=1)
        self.assertEqual(len(pts0), 96)
        # 三层半径递增 2px，点与中心距离整体更大
        d0 = sum((x * x + y * y) ** 0.5 for x, y in pts0) / len(pts0)
        d1 = sum((x * x + y * y) ** 0.5 for x, y in pts1) / len(pts1)
        self.assertGreater(d1, d0)
        self.assertAlmostEqual(d1 - d0, 2.0, delta=0.2)

    def test_state_specs_and_labels(self):
        self.assertEqual(set(ORB_STATES), {"idle", "observing", "thinking", "acting",
                                           "approval", "completed", "error"})
        self.assertEqual(orb_state_spec("unknown"), orb_state_spec("idle"))
        self.assertEqual(state_label("approval"), "待审批")
        self.assertEqual(orb_state_spec("error")[3], 0)  # 错误静止，过渡后停止 timer


class TestAttachments(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.md = self.root / "note.md"
        self.md.write_text("# hello", encoding="utf-8")
        self.png = self.root / "shot.png"
        self.png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)

    def tearDown(self):
        self.tmp.cleanup()

    def test_accept_reject_and_dedup(self):
        ok, bad = validate_paths([str(self.md), str(self.png), str(self.md),
                                  str(self.root), "https://evil.example/a.pdf",
                                  str(self.root / "missing.txt")])
        self.assertEqual(len(ok), 2)
        self.assertEqual(len(bad), 4)
        reasons = " ".join(r for _, r in bad)
        self.assertIn("重复", reasons)
        self.assertIn("目录", reasons)
        self.assertIn("远程 URL", reasons)
        self.assertIn("不存在", reasons)
        self.assertEqual(ok[0].sha256, hashlib.sha256(self.md.read_bytes()).hexdigest())
        self.assertEqual(ok[0].status, "draft")

    def test_symlink_and_oversize_rejected(self):
        link = self.root / "link.md"
        os.symlink(self.md, link)
        ok, bad = validate_paths([str(link)])
        self.assertEqual(ok, [])
        self.assertIn("符号链接", bad[0][1])
        ok, bad = validate_paths([str(self.md)], max_single=2)
        self.assertEqual(ok, [])
        self.assertIn("上限", bad[0][1])

    def test_revalidate_and_stage_cleanup(self):
        ok, _ = validate_paths([str(self.md)])
        rec = ok[0]
        good, bad = revalidate_before_submit([rec])
        self.assertEqual(len(good), 1)
        self.assertEqual(bad, [])
        self.md.write_text("# changed!!!", encoding="utf-8")
        good, bad = revalidate_before_submit([rec])
        self.assertEqual(good, [])
        self.assertIn("变化", bad[0][1])
        # 暂存快照
        self.md.write_text("# hello", encoding="utf-8")
        ok, _ = validate_paths([str(self.md)])
        staged = stage_attachment(ok[0], self.root / "staging")
        self.assertEqual(staged.status, "staged")
        self.assertTrue(Path(staged.staged_path).exists())
        cleanup_staging([staged])
        self.assertFalse(Path(staged.staged_path).exists())

    def test_format_and_elide(self):
        self.assertEqual(format_size(512), "512 B")
        self.assertEqual(format_size(2048), "2 KB")
        self.assertIn("MB", format_size(3 * 1024 * 1024))
        short = elide_middle("a" * 50, max_len=20)
        self.assertIn("...", short)
        self.assertLessEqual(len(short), 20)


class TestEventBridgeCore(unittest.TestCase):
    def test_dedup_and_order(self):
        core = EventBridgeCore()
        e1 = ViewEvent("e1", "t1", 1, 1.0, "state", {"state": "thinking"})
        e2 = ViewEvent("e2", "t1", 2, 2.0, "task.done", {"status": "done"})
        self.assertTrue(core.post(e1))
        self.assertFalse(core.post(e1))  # 重复 event_id 去重
        self.assertTrue(core.post(e2))
        self.assertEqual([e.event_id for e in core.drain()], ["e1", "e2"])
        self.assertEqual(core.drain(), [])


class TestController(unittest.TestCase):
    def setUp(self):
        self.rt = StreamRuntime(
            stream_config=StreamConfig(max_steps=2, fast_burst_steps=2, settle_s=0.01,
                                       save_frames=False, mock=True),
            llm=MockStreamLLM(), screen_source=ScriptedScreen(), auto_watch=False, egress_guard=make_offline_egress_guard())
        self.rt.start()
        self.bridge = EventBridgeCore()
        self.ctrl = DesktopController(self.rt)
        self.ctrl.attach()

    def tearDown(self):
        self.ctrl.close()
        self.rt.close()

    def test_submit_terminal_once_and_stop(self):
        self.assertIsNone(self.ctrl.submit(TaskDraft("", (), "auto")))
        tid = self.ctrl.submit(TaskDraft("打开记事本", (), "stream"))
        self.assertTrue(tid)
        self.assertTrue(self.rt.wait_for(tid, timeout=10))
        tasks = self.ctrl.tasks()
        self.assertEqual(len(tasks), 1)
        self.assertIn(tasks[0].status, ("done", "unverified"))
        self.assertFalse(self.ctrl.is_running)

    def test_permission_policy(self):
        from rivulet.paths import resolve_workspace_dir
        self.assertEqual(self.ctrl.check_permission("read", str(resolve_workspace_dir())).effect, ALLOW)
        self.assertEqual(self.ctrl.check_permission("delete", "/tmp/outside").effect,
                         APPROVAL_REQUIRED)
        self.assertFalse(self.ctrl.request_approval("send", "https://example.com"))
        approved = []
        def allow(req):
            approved.append(req)
            return "allow_once"
        self.ctrl.on_permission = allow
        self.assertTrue(self.ctrl.request_approval("send", "https://example.com"))
        self.assertEqual(len(approved), 1)


class TestHotkey(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_hotkey("ctrl+space"), (0x0002, 0x20))
        self.assertEqual(parse_hotkey("alt+shift+k"), (0x0011, 0x4B))
        with self.assertRaises(ValueError):
            parse_hotkey("ctrl+unknown")
        with self.assertRaises(ValueError):
            parse_hotkey("nonsense+space")


class TestQtWidgets(unittest.TestCase):
    """PySide6 可用时验证真实 QWidget 的构建与交互（无真实 API）。"""

    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 未安装")
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication(sys.argv)

    def test_quickcommand_and_workbench(self):
        from rivulet.desktop.widgets.command_bar import QuickCommand
        from rivulet.desktop.widgets.timeline import TimelineView
        from rivulet.desktop.windows.workspace import Workbench
        from rivulet.desktop.windows.approval import ApprovalDialog
        from rivulet.desktop.windows.settings import SettingsWindow

        q = QuickCommand()
        self.assertFalse(q._send.isEnabled())
        q._input.setPlainText("整理报告")
        self.assertTrue(q._send.isEnabled())
        drafts = []
        q.submitted.connect(drafts.append)
        q._submit()
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0].text, "整理报告")

        wb = Workbench()
        self.assertEqual(wb.width(), th.METRICS.workbench_w)
        wb.on_event(ViewEvent("e1", "t1", 1, 1.0, "action", {"raw": "click(10,20)"}))
        wb.on_event(ViewEvent("e2", "t1", 2, 2.0, "task.done", {"status": "done", "summary": "ok"}))
        self.assertIn("click(10,20)", wb._timeline.export_text())

        tl = TimelineView()
        tl.append_event(ViewEvent("e3", "t1", 3, 3.0, "token", {"delta": "hello"}))
        self.assertTrue(tl._token_buf)

        dlg = ApprovalDialog(PermissionRequest("r1", "delete", "/tmp/x", "高", "本次"), theme="dark")
        self.assertEqual(dlg._req.action, "delete")
        settings = SettingsWindow()
        self.assertFalse(settings.observing)
        for w in (q, wb, tl, dlg, settings):
            w.close()

    def test_ambient_window(self):
        from rivulet.desktop.windows.ambient import AmbientWindow
        aw = AmbientWindow(auto_tick=False)
        # Organic Flow：默认 Collapsed 48×48 独立角色
        self.assertEqual(aw.width(), th.METRICS.ambient_orb_only)
        self.assertEqual(aw.ui_state(), "Collapsed")
        aw.set_state("thinking")
        self.assertEqual(aw.state(), "thinking")
        # 悬停展开为 124×48 胶囊
        aw._hover_enter()
        aw.advance(0.16)
        aw.advance(0.2)
        self.assertEqual(aw.width(), th.METRICS.ambient_capsule_w)
        self.assertEqual(aw.ui_state(), "Expanded")
        # 菜单切换固定独立形态（带动画）
        aw.toggle_compact()
        aw.advance(0.2)
        self.assertEqual(aw.width(), th.METRICS.ambient_orb_only)
        aw.close()


if __name__ == "__main__":
    unittest.main()
