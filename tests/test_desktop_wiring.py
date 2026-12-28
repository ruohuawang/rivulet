"""阶段 4 收尾：审批闭环、热键改绑、主题切换、菜单信号与完整 App 离屏装配（零 API）。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

from rivulet.desktop.controller import DesktopController
from rivulet.effects.contracts import COMMITTED, EffectSpec
from rivulet.kernel.permissions import PermissionPolicy
from rivulet.stream.llm import MockStreamLLM
from rivulet.stream.runtime import StreamConfig, StreamRuntime
from tests.test_stream import ScriptedScreen
from tests.offline_guard import make_offline_egress_guard


class TestApprovalClosedLoop(unittest.TestCase):
    """审批弹窗 → 一次性授权 → EffectRuntime 真实执行/拒绝闭环。"""

    def setUp(self):
        self.rt = StreamRuntime(
            stream_config=StreamConfig(max_steps=1, save_frames=False, mock=True),
            llm=MockStreamLLM(), screen_source=ScriptedScreen(), auto_watch=False, egress_guard=make_offline_egress_guard())
        self.rt.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)
        self.policy = PermissionPolicy(self.ws)

    def tearDown(self):
        self.rt.close()
        self.tmp.cleanup()

    def test_deny_does_not_execute_and_allow_once_commits(self):
        approvals = []
        ctrl = DesktopController(self.rt, policy=self.policy,
                                 on_permission=lambda req: approvals.append(req) or "deny")
        spec = EffectSpec(action="write", target=str(self.ws / "out.txt"),
                          approval_required=True, verification_required=True)
        executed = []
        state = ctrl.execute_effect("t1", spec, lambda: executed.append(1) or True)
        self.assertEqual(state, "DENIED")
        self.assertEqual(executed, [])
        self.assertEqual(len(approvals), 1)

        ctrl.on_permission = lambda req: "allow_once"
        state = ctrl.execute_effect("t2", spec, lambda: executed.append(1) or True,
                                    verify=lambda: True)
        self.assertEqual(state, COMMITTED)
        self.assertEqual(len(executed), 1)
        # 一次性授权用尽后，同一操作再次需要审批
        ctrl.on_permission = lambda req: "deny"
        state = ctrl.execute_effect("t3", spec, lambda: executed.append(1) or True)
        self.assertEqual(state, "DENIED")
        self.assertEqual(len(executed), 1)
        ctrl.close()


class TestQtWiring(unittest.TestCase):
    """热键改绑/主题/菜单信号/完整 App 装配（离屏 Qt）。"""

    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 未安装")
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication(sys.argv)
        from PySide6.QtGui import QFontDatabase
        QFontDatabase.addApplicationFont(r"C:\Windows\Fonts\msyh.ttc")

    def test_settings_hotkey_and_signals(self):
        from rivulet.desktop.windows.settings import SettingsWindow
        w = SettingsWindow(hotkey="ctrl+space")
        changed = []
        w.hotkeyChanged.connect(changed.append)
        w._hotkey_edit.setText("alt+shift+k")
        w._apply_hotkey()
        self.assertEqual(changed, ["alt+shift+k"])
        w._hotkey_edit.setText("ctrl+unknown")
        w._apply_hotkey()
        self.assertEqual(changed, ["alt+shift+k"])  # 非法组合不发射
        self.assertIn("快捷键无效", w._status.text())
        w.set_theme("light")
        w.close()

    def test_ambient_menu_signals_and_theme(self):
        from rivulet.desktop.windows.ambient import AmbientWindow
        aw = AmbientWindow()
        fired = []
        aw.openWorkbenchRequested.connect(lambda: fired.append("workbench"))
        aw.openSettingsRequested.connect(lambda: fired.append("settings"))
        aw.observeToggleRequested.connect(lambda: fired.append("observe"))
        aw.quitRequested.connect(lambda: fired.append("quit"))
        aw._on_open_workbench()
        aw._on_open_settings()
        aw._on_toggle_observe()
        aw._on_quit()
        self.assertEqual(fired, ["workbench", "settings", "observe", "quit"])
        aw.set_theme("light")
        aw.set_observing(True)
        self.assertTrue(aw._observing)
        aw.close()

    def test_desktop_app_full_setup_and_teardown(self):
        from rivulet.desktop.app import DesktopApp
        with tempfile.TemporaryDirectory() as td:
            rt = StreamRuntime(
                stream_config=StreamConfig(max_steps=1, save_frames=False, mock=True),
                llm=MockStreamLLM(), screen_source=ScriptedScreen(), auto_watch=False)
            rt.start()
            state_file = Path(td) / "qt_state.json"
            app = DesktopApp(runtime=rt, state_file=state_file, hotkey="ctrl+space")
            # 只跑 _setup / _teardown，不起 Qt 事件循环
            app._setup()
            try:
                self.assertIsNotNone(app._controller)
                self.assertIsNotNone(app._composition)
                self.assertIsNotNone(app._ambient)
                self.assertIsNotNone(app._settings)
                # 审批回调已接入控制器
                self.assertEqual(app._controller.on_permission, app._prompt_approval)
                # 主题切换联动
                app._set_theme("light")
                self.assertEqual(app.theme, "light")
                self.assertTrue(state_file.exists())
                # 观察开关联动运行时热配置
                app._on_observe_toggled(True)
                self.assertTrue(app._ambient._observing)
                # 撤销授权 / 清除历史
                app._revoke_grants()
                app._clear_history()
            finally:
                app._teardown()
                rt.close()


if __name__ == "__main__":
    unittest.main()
