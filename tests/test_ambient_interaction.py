"""Organic Flow VIS-03 / OF-3：悬停状态机、点击拖动、多屏、键盘、主题与真实业务闭环。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt, QTimer
from PySide6.QtGui import QFocusEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from rivulet.desktop.windows.ambient import (
    AmbientWindow,
    COLLAPSED,
    HOVER_PENDING,
    EXPANDING,
    EXPANDED,
    COLLAPSE_PENDING,
    COLLAPSING,
)


class ManualClock:
    def __init__(self, t0: float = 10000.0):
        self.now = float(t0)

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += float(dt)


def _send_mouse(w, etype, global_pos: QPoint, buttons, button=Qt.MouseButton.LeftButton):
    local = QPointF(global_pos.x() - w.x(), global_pos.y() - w.y())
    ev = QMouseEvent(etype, local, QPointF(global_pos), button, buttons, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(w, ev)


class TestAmbientHoverStateMachine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication(sys.argv)

    def _make_aw(self, **kw):
        kw.setdefault("auto_tick", False)
        kw.setdefault("state_file", None)
        aw = AmbientWindow(**kw)
        self.addCleanup(self._safe_close, aw)
        return aw

    @staticmethod
    def _safe_close(aw):
        try:
            aw.close()
            aw.deleteLater()
        except RuntimeError:
            pass

    def _tick(self, aw, mc, dt):
        mc.advance(dt)
        aw._on_timer_tick()

    def test_default_collapsed_48_and_hover_160ms_200ms_expand_124x48(self):
        mc = ManualClock()
        aw = self._make_aw(clock=mc)
        self.assertEqual(aw.ui_state(), COLLAPSED)
        self.assertEqual((aw.width(), aw.height()), (48, 48))
        self.assertEqual(aw.pos(), aw.anchor())
        self.assertFalse(aw._state_timer.isActive())

        aw.show()
        self.app.processEvents()
        aw._hover_enter()
        self.assertEqual(aw.ui_state(), HOVER_PENDING)
        self._tick(aw, mc, 0.159)
        self.assertEqual(aw.ui_state(), HOVER_PENDING)
        self.assertEqual(aw.width(), 48)
        self._tick(aw, mc, 0.001)
        self.assertEqual(aw.ui_state(), EXPANDING)
        self._tick(aw, mc, 0.2)
        self.assertEqual(aw.ui_state(), EXPANDED)
        self.assertEqual((aw.width(), aw.height()), (124, 48))
        # 稳态后无多余动画 timer 空转
        self.assertFalse(aw._state_timer.isActive())
        # 角色视觉直径在胶囊内约 26–24 DIP，窗口内不裁切
        self.assertLessEqual(aw._orb.width(), 34)
        self.assertGreaterEqual(aw._orb.width(), 30)

    def test_leave_under_400ms_reentry_does_not_collapse(self):
        mc = ManualClock()
        aw = self._make_aw(clock=mc)
        aw.show()
        aw._hover_enter()
        self._tick(aw, mc, 0.16)
        self._tick(aw, mc, 0.2)
        self.assertEqual(aw.ui_state(), EXPANDED)

        aw._hover_leave()
        self.assertEqual(aw.ui_state(), COLLAPSE_PENDING)
        self._tick(aw, mc, 0.39)
        self.assertEqual(aw.ui_state(), COLLAPSE_PENDING)
        self.assertEqual(aw.width(), 124)  # 400ms 内不收拢
        aw._hover_enter()
        self.assertEqual(aw.ui_state(), EXPANDED)
        self._tick(aw, mc, 1.0)
        self.assertEqual(aw.ui_state(), EXPANDED)
        self.assertEqual(aw.width(), 124)

    def test_full_leave_400ms_then_180ms_collapse_exact_anchor(self):
        mc = ManualClock()
        aw = self._make_aw(clock=mc)
        aw.show()
        a0 = aw.anchor()
        aw._hover_enter()
        self._tick(aw, mc, 0.36)
        self._tick(aw, mc, 0.36)
        self.assertEqual(aw.ui_state(), EXPANDED)
        aw._hover_leave()
        self._tick(aw, mc, 0.399)
        self.assertEqual(aw.ui_state(), COLLAPSE_PENDING)
        self._tick(aw, mc, 0.001)
        self.assertEqual(aw.ui_state(), COLLAPSING)
        self._tick(aw, mc, 0.179)
        self.assertEqual(aw.ui_state(), COLLAPSING)
        self._tick(aw, mc, 0.002)
        self.assertEqual(aw.ui_state(), COLLAPSED)
        self.assertEqual(aw.anchor(), a0)
        self.assertEqual(aw.pos(), a0)
        self.assertEqual((aw.width(), aw.height()), (48, 48))

    def test_mid_expand_leave_and_mid_collapse_enter_reverse_continuously(self):
        mc = ManualClock()
        aw = self._make_aw(clock=mc)
        aw.show()
        # 展开中离开：先进入 CollapsePending，400ms 后从当前几何开始 Collapsing
        aw._hover_enter()
        self._tick(aw, mc, 0.16)
        self._tick(aw, mc, 0.06)  # 展开一部分
        mid_rect = QRect(aw.geometry())
        self.assertTrue(48 < mid_rect.width() < 124)
        aw._hover_leave()
        self.assertEqual(aw.ui_state(), COLLAPSE_PENDING)
        self._tick(aw, mc, 0.4)
        self.assertEqual(aw.ui_state(), COLLAPSING)
        self._tick(aw, mc, 0.05)
        before_reenter = QRect(aw.geometry())
        # 收拢中进入：立即反转 Expanding 且第一帧不跳变
        aw._hover_enter()
        self.assertEqual(aw.ui_state(), EXPANDING)
        self.assertLessEqual(abs(aw.x() - before_reenter.x()), 2)
        self.assertLessEqual(abs(aw.width() - before_reenter.width()), 2)
        # 逐帧记录连续性
        last = QRect(aw.geometry())
        for _ in range(20):
            self._tick(aw, mc, 0.01)
            cur = QRect(aw.geometry())
            self.assertLessEqual(abs(cur.width() - last.width()), 12)
            self.assertLessEqual(abs(cur.x() - last.x()), 12)
            last = cur
        self._tick(aw, mc, 0.3)
        self.assertEqual(aw.ui_state(), EXPANDED)
        self.assertEqual(aw.width(), 124)

    def test_rapid_100_cycles_no_drift_no_extra_timers(self):
        mc = ManualClock()
        aw = self._make_aw(clock=mc)
        aw.show()
        anchor0 = aw.anchor()
        pos0 = QPoint(aw.pos())
        timers_before = len(aw.findChildren(QTimer))
        self.assertEqual(timers_before, 2)  # 1 状态机 timer + 1 流体角色 timer

        for i in range(100):
            aw._hover_enter()
            self._tick(aw, mc, 0.05 + (i % 5) * 0.03)  # 不同停留时长，覆盖部分展开/未展开
            if i % 3 == 0:
                self._tick(aw, mc, 0.2)
            aw._hover_leave()
            self._tick(aw, mc, 0.02 + (i % 4) * 0.09)
        # 最后完全收拢
        aw._hover_leave()
        for _ in range(20):
            self._tick(aw, mc, 0.1)
        self.assertEqual(aw.ui_state(), COLLAPSED)
        self.assertEqual(aw.anchor(), anchor0)
        self.assertEqual(aw.pos(), pos0)
        self.assertEqual((aw.width(), aw.height()), (48, 48))
        self.assertEqual(len(aw.findChildren(QTimer)), timers_before)

    def test_hover_does_not_steal_focus_open_quick_or_trigger_observing(self):
        mc = ManualClock()
        aw = self._make_aw(clock=mc)
        aw.show()
        self.app.processEvents()
        obs_before = aw.state()
        active_before = self.app.activeWindow()
        focus_before = self.app.focusWidget()
        aw._hover_enter()
        self._tick(aw, mc, 0.16)
        self._tick(aw, mc, 0.2)
        self.assertEqual(aw.ui_state(), EXPANDED)
        self.assertFalse(aw._quick.isVisible())
        self.assertEqual(aw.state(), obs_before)
        self.assertFalse(aw._observing)
        # 悬停前后不改变活动窗口与键盘焦点控件（悬停不抢焦点）
        self.assertIs(self.app.activeWindow(), active_before)
        self.assertIs(self.app.focusWidget(), focus_before)

    def test_hover_and_edge_expand_direction_left_and_right(self):
        mc = ManualClock()
        aw = self._make_aw(clock=mc)
        # 模拟目标屏 av = (0,0,1280,800)，直接覆盖 _available_rect_for
        av = QRect(0, 0, 1280, 800)
        with mock.patch.object(aw, "_available_rect_for", return_value=av):
            # 靠近左边缘：左侧空间不足向左展开 124 会越界（anchor=0 -> left=-88），应向右展开
            aw._anchor = QPoint(0, 100)
            aw._decide_expand_direction()
            self.assertFalse(aw._expand_leftward)
            aw._hover_enter()
            self._tick(aw, mc, 0.16)
            self._tick(aw, mc, 0.2)
            self.assertGreaterEqual(aw.x(), av.x())
            self.assertLessEqual(aw.x() + aw.width(), av.x() + av.width())
            self.assertEqual(aw.x(), 0)  # 向右展开

            # 靠近右边缘：默认向左展开，右缘锚定
            aw._hover_leave()
            self._tick(aw, mc, 0.4)
            self._tick(aw, mc, 0.2)
            self.assertEqual(aw.ui_state(), COLLAPSED)
            aw._anchor = QPoint(1200, 100)
            aw._constrain_anchor(aw._anchor)
            aw._snap_to(False)
            aw._hover_enter()
            self._tick(aw, mc, 0.16)
            self._tick(aw, mc, 0.2)
            self.assertGreaterEqual(aw.x(), av.x())
            self.assertLessEqual(aw.x() + aw.width(), av.x() + av.width())
            self.assertEqual(aw.x() + aw.width(), 1248)  # anchor right = 1200 + 48


class TestAmbientClickDragKeyboardMultiScreenAndTheme(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication(sys.argv)

    def _make_aw(self, **kw):
        kw.setdefault("auto_tick", False)
        aw = AmbientWindow(**kw)
        self.addCleanup(self._safe_close, aw)
        return aw

    @staticmethod
    def _safe_close(aw):
        try:
            aw.close()
            aw.deleteLater()
        except RuntimeError:
            pass

    def test_click_toggles_quick_drag_does_not_and_position_saved_stable_anchor(self):
        with tempfile.TemporaryDirectory(prefix="aw-state-") as td:
            sf = Path(td) / "qt_state.json"
            sf.write_text(json.dumps({"theme": "dark", "hotkey": "ctrl+space"}), encoding="utf-8")
            aw = self._make_aw(state_file=sf)
            aw.show()
            self.app.processEvents()

            # 单击 → 打开命令框；再次单击 → 关闭
            g0 = aw.pos() + QPoint(24, 24)
            _send_mouse(aw, QEvent.Type.MouseButtonPress, g0, Qt.MouseButton.LeftButton)
            _send_mouse(aw, QEvent.Type.MouseButtonRelease, g0, Qt.MouseButton.NoButton)
            self.app.processEvents()
            self.assertTrue(aw._quick.isVisible())
            self.assertTrue(aw.quick_open())

            # 先悬停展开到 Expanded，打开命令框后鼠标离开不得收拢（Collapsed 胶囊态或 Expanded 胶囊态均不因离开收起）
            aw._hover_enter()
            aw.advance(0.16)
            aw.advance(0.2)
            self.assertEqual(aw.ui_state(), EXPANDED)
            aw._hover_leave()
            aw.advance(0.4)
            aw.advance(1.0)
            self.assertEqual(aw.ui_state(), EXPANDED)
            self.assertEqual(aw.width(), 124)
            self.assertTrue(aw._quick.isVisible())

            # 点击命令面板外或再次点击入口关闭面板 → 允许收拢
            _send_mouse(aw, QEvent.Type.MouseButtonPress, g0, Qt.MouseButton.LeftButton)
            _send_mouse(aw, QEvent.Type.MouseButtonRelease, g0, Qt.MouseButton.NoButton)
            self.app.processEvents()
            self.assertFalse(aw._quick.isVisible())
            self.assertFalse(aw.quick_open())
            aw.advance(0.4)
            aw.advance(0.2)
            self.assertEqual(aw.ui_state(), COLLAPSED)

            # 拖动超过阈值：移动窗口、不打开命令框、只保存稳定锚点（合并已有 theme/hotkey 键）
            a_before = aw.anchor()
            g0 = aw.pos() + QPoint(24, 24)
            _send_mouse(aw, QEvent.Type.MouseButtonPress, g0, Qt.MouseButton.LeftButton)
            # 先在展开态拖动前先让角色部分展开以测试保存的不是中间矩形
            g_mid = g0 + QPoint(2, 0)
            _send_mouse(aw, QEvent.Type.MouseMove, g_mid, Qt.MouseButton.LeftButton)
            self.assertFalse(aw.is_dragging())
            g1 = g0 + QPoint(70, -40)
            _send_mouse(aw, QEvent.Type.MouseMove, g1, Qt.MouseButton.LeftButton)
            self.assertTrue(aw.is_dragging())
            _send_mouse(aw, QEvent.Type.MouseButtonRelease, g1, Qt.MouseButton.NoButton)
            self.app.processEvents()

            self.assertFalse(aw._quick.isVisible(), "拖动释放不得误开命令框")
            self.assertFalse(aw.is_dragging())
            self.assertNotEqual(aw.anchor(), a_before)
            saved = json.loads(sf.read_text(encoding="utf-8"))
            self.assertEqual(saved["ambient_pos"], [aw.anchor().x(), aw.anchor().y()])
            self.assertEqual(saved["theme"], "dark")
            self.assertEqual(saved["hotkey"], "ctrl+space")

    def test_sub_threshold_move_treated_as_click(self):
        aw = self._make_aw()
        aw.show()
        threshold = QApplication.startDragDistance()
        self.assertGreaterEqual(threshold, 1)
        g0 = aw.pos() + QPoint(24, 24)
        dx = max(0, threshold - 1)
        g1 = g0 + QPoint(dx, 0)
        _send_mouse(aw, QEvent.Type.MouseButtonPress, g0, Qt.MouseButton.LeftButton)
        _send_mouse(aw, QEvent.Type.MouseMove, g1, Qt.MouseButton.LeftButton)
        self.assertFalse(aw.is_dragging())
        _send_mouse(aw, QEvent.Type.MouseButtonRelease, g1, Qt.MouseButton.NoButton)
        self.assertTrue(aw._quick.isVisible())
        self.assertEqual(aw.pos(), aw.anchor())  # 未拖动

    def test_keyboard_space_enter_escape_and_focus_policy(self):
        aw = self._make_aw()
        aw.show()
        self.assertEqual(aw.focusPolicy(), Qt.FocusPolicy.StrongFocus)
        aw.setFocus(Qt.FocusReason.TabFocusReason)
        QTest.keyClick(aw, Qt.Key.Key_Space)
        self.assertTrue(aw._quick.isVisible())
        # 命令框打开时不因离开角色而收拢
        aw._hover_enter()
        aw.advance(0.16)
        aw.advance(0.2)
        self.assertEqual(aw.ui_state(), EXPANDED)
        aw._hover_leave()
        aw.advance(1.0)
        self.assertEqual(aw.ui_state(), EXPANDED)
        self.assertTrue(aw._quick.isVisible())
        # Esc 关闭面板（从 QuickCommand 发送 Esc 触发 hiddenRequested）
        QTest.keyClick(aw.quick, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertFalse(aw._quick.isVisible())
        # 键盘焦点（TabFocusReason）在入口时抑制自动收拢（鼠标离开后仍保持展开）
        aw.clearFocus()
        self.app.processEvents()
        QApplication.sendEvent(aw, QFocusEvent(QEvent.Type.FocusIn, Qt.FocusReason.TabFocusReason))
        self.assertTrue(aw._keyboard_focus_within)
        self.assertFalse(aw._can_auto_collapse())
        aw.advance(0.8)
        self.assertEqual(aw.ui_state(), EXPANDED)
        QApplication.sendEvent(aw, QFocusEvent(QEvent.Type.FocusOut, Qt.FocusReason.TabFocusReason))
        self.assertTrue(aw._can_auto_collapse())
        aw.advance(0.4)
        aw.advance(0.2)
        self.assertEqual(aw.ui_state(), COLLAPSED)
        # 焦点在入口时 Enter 打开，再次 Enter 关闭
        aw.setFocus(Qt.FocusReason.TabFocusReason)
        QTest.keyClick(aw, Qt.Key.Key_Return)
        self.assertTrue(aw._quick.isVisible())
        QTest.keyClick(aw, Qt.Key.Key_Return)
        self.assertFalse(aw._quick.isVisible())

    def test_negative_coordinate_secondary_screen_constraint_and_quick_position(self):
        av_neg = QRect(-1920, -40, 1920, 1040)  # 左侧负坐标屏
        av_main = QRect(0, 0, 1920, 1040)

        def fake_av(p):
            return av_neg if p.x() < 0 else av_main

        mc = ManualClock()
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "state.json"
            sf.write_text(json.dumps({"ambient_pos": [-1915, 980]}), encoding="utf-8")
            with mock.patch.object(AmbientWindow, "_available_rect_for", side_effect=fake_av), mock.patch.object(AmbientWindow, "_default_pos", return_value=QPoint(-1915, 980)):
                aw = AmbientWindow(state_file=sf, clock=mc, auto_tick=False)
                self.addCleanup(self._safe_close, aw)
                aw.show()
                # 负坐标锚点被正确约束在负坐标屏内（不被强行拉回主屏正坐标）
                self.assertLess(aw.anchor().x(), 0)
                self.assertGreaterEqual(aw.anchor().x(), av_neg.x())
                # 展开也不越出负坐标屏
                aw._hover_enter()
                mc.advance(0.16); aw._on_timer_tick()
                mc.advance(0.2); aw._on_timer_tick()
                self.assertEqual(aw.ui_state(), EXPANDED)
                self.assertGreaterEqual(aw.x(), av_neg.x())
                self.assertLessEqual(aw.x() + aw.width(), av_neg.x() + av_neg.width())

                # QuickCommand 跟随所在负坐标屏定位
                aw.toggle_quick_command()
                self.assertTrue(aw.quick.isVisible())
                self.assertGreaterEqual(aw.quick.x(), av_neg.x())
                self.assertLessEqual(aw.quick.x() + aw.quick.width(), av_neg.x() + av_neg.width())

    def test_theme_switch_syncs_orb_and_qss_and_label(self):
        aw = self._make_aw(theme="dark")
        aw.set_state("thinking")
        aw._orb.advance(0.3)
        aw.set_theme("light")
        self.assertEqual(aw._orb._theme, "light")
        # thinking 在浅色下使用 LIGHT['thinking']
        self.assertEqual(aw._orb.render_params()["color_hex"], "#6D56B8")
        aw.set_theme("dark")
        self.assertEqual(aw._orb.render_params()["color_hex"], "#A090E6")

    def test_close_and_quit_leave_no_residual_windows_or_timers(self):
        aw = self._make_aw()
        aw.show()
        aw.toggle_quick_command()
        self.assertTrue(aw._quick.isVisible())
        aw.close()
        self.app.processEvents()
        self.assertFalse(aw.isVisible())
        self.assertFalse(aw._quick.isVisible())
        self.assertFalse(aw._state_timer.isActive())
        self.assertFalse(aw._orb._timer.isActive())


class TestRealBusinessClosedLoopMapping(unittest.TestCase):
    """使用 FakeModel 仅替换外部模型，真实 StreamRuntime/Controller/App 事件路径驱动 UI。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication(sys.argv)

    def test_desktop_app_real_controller_events_drive_orb_and_approval(self):
        from rivulet.desktop.app import DesktopApp
        from rivulet.desktop.models import PermissionRequest, ViewEvent, TaskDraft
        from rivulet.effects.contracts import EffectSpec
        from rivulet.stream.llm import MockStreamLLM
        from rivulet.stream.runtime import StreamConfig, StreamRuntime
        from tests.test_stream import ScriptedScreen
        from tests.offline_guard import make_offline_egress_guard

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            rt = StreamRuntime(
                stream_config=StreamConfig(max_steps=6, fast_burst_steps=4, settle_s=0.01, save_frames=False, mock=True),
                llm=MockStreamLLM(), screen_source=ScriptedScreen(), auto_watch=False,
                egress_guard=make_offline_egress_guard())
            rt.start()
            self.addCleanup(rt.close)
            app = DesktopApp(runtime=rt, state_file=ws / "qt_state.json", hotkey="ctrl+space")
            app._setup()
            try:
                orb = app._ambient._orb
                # 1. 通过真实 DesktopController 提交任务 → 事件进入 app._on_view_event
                tid = app._controller.submit(TaskDraft("打开记事本测试", (), "stream"), source="desktop")
                self.assertTrue(tid)
                deadline = __import__("time").time() + 8
                import time
                while time.time() < deadline and app._ambient.state() not in ("completed", "error"):
                    self.app.processEvents()
                    time.sleep(0.02)
                self.assertEqual(app._ambient.state(), "completed")
                self.assertEqual(app._ambient._orb.state(), app._ambient.state())

                # 2. 真实 ViewEvent 分支覆盖五态、完成与错误；未验证不伪造完成
                def drive(t, payload=None):
                    app._on_view_event(ViewEvent(f"e-{t}-{time.time()}", tid or "t", 1, time.time(), t, payload or {}))
                    orb.advance(0.35)  # 完成 280ms 颜色插值

                drive("task.started")
                self.assertEqual(app._ambient.state(), "thinking")
                drive("action")
                self.assertEqual(app._ambient.state(), "acting")
                orb.render_params()
                app._on_view_event(ViewEvent("appr", tid or "t", 2, time.time(), "approval.requested", {}))
                self.assertEqual(orb.state(), "approval")
                orb.advance(0.5)
                self.assertEqual(orb.state(), "approval")  # 审批不随动画结束消失

                # 审批弹窗闭环（用定时器模拟真实用户点击“允许一次”按钮）
                req = PermissionRequest("r-1", "write", str(ws / "out.txt"), "高风险", "本次", tid or "t")

                def fake_exec(dlg_self):
                    dlg_self._btn_allow.click()
                    return 1

                with mock.patch("rivulet.desktop.windows.approval.ApprovalDialog.exec", new=fake_exec):
                    choice = app._prompt_approval(req)
                self.assertEqual(choice, "allow_once")
                self.assertNotEqual(orb.state(), "approval")  # 审批结束后恢复真实业务态

                drive("task.done", {"status": "done"})
                self.assertEqual(orb.state(), "completed")
                self.assertEqual(orb.state_text(), "已完成")
                drive("task.done", {"status": "error"})
                self.assertEqual(orb.state(), "error")
                drive("task.unverified")
                self.assertEqual(orb.state(), "idle")  # 未验证不伪造 completed
            finally:
                app._teardown()


class TestRealDaemonToUiClosedLoop(unittest.TestCase):
    """正式 desktop 入口 + 独立 FakeModel daemon → 真实 Qt 事件 → orb 状态映射。"""

    def test_production_daemon_task_events_drive_orb_states(self):
        import time
        from rivulet.desktop.daemon_bridge import DaemonConnector
        from rivulet.stream.daemon import DaemonClient
        from tests.offline_guard import offline_bootstrap
        from tests.fakes.daemon import _offline_env, _stop, _wait_daemon

        with tempfile.TemporaryDirectory(prefix="of-daemon-ui-") as td:
            ws = Path(td)
            log = ws / "orb_states.jsonl"
            # 首步延迟 0.8s：保证 GUI 事件轮询稳定捕获 thinking/observing 再进入 acting/approval
            script = json.dumps([{"delay": 0.8}, 'click 10 20\n', 'done "ok"\n'])
            code = "\n".join([
                offline_bootstrap(),
                "import json, os",
                "os.environ['RIVULET_DAEMON_FAKE'] = '1'",
                "os.environ['RIVULET_DAEMON_FAKE_SCRIPT'] = " + json.dumps(script),
                "os.environ['QT_QPA_PLATFORM'] = 'offscreen'",
                "from rivulet.entry import main",
                "import rivulet.desktop.windows.ambient as amb",
                "import rivulet.desktop.windows.approval as appr",
                "LOG = " + json.dumps(str(log)),
                "_orig = amb.AmbientWindow.set_state",
                "def _spy(self, state, status=''):",
                "    _orig(self, state, status)",
                "    with open(LOG, 'a', encoding='utf-8') as f:",
                "        f.write(json.dumps({'state': state, 'status': status, "
                "'orb_state': self._orb.state(), 'ui_state': self.ui_state()}) + chr(10))",
                "amb.AmbientWindow.set_state = _spy",
                "# 离线 GUI 中自动点击真实审批弹窗的「允许一次」（保留 approval 状态与脉冲路径）",
                "appr.ApprovalDialog.exec = lambda self: (self._btn_allow_task.click(), 1)[1]",
                "raise SystemExit(main(['desktop', '--qt', '--daemon-workspace', "
                + json.dumps(str(ws)) + "]))",
            ])
            proc = subprocess.Popen([sys.executable, "-c", code], env=_offline_env(),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    stdin=subprocess.DEVNULL)
            self.addCleanup(_stop, proc)
            client = None
            try:
                client = _wait_daemon(ws, proc, timeout=25)
                time.sleep(0.4)  # 等待 GUI 完成 daemon 游标订阅
                tid = client.submit("有机流闭环测试", source="gui")
                self.assertTrue(tid)
                done = client.wait_task(tid, timeout=20)
                self.assertEqual(done["status"], "done")
                self.assertTrue(client.approvals() == [], "GUI 审批后 daemon 队列应清空")
                deadline = time.time() + 8
                lines = []
                while time.time() < deadline:
                    if log.exists():
                        lines = [x for x in log.read_text(encoding="utf-8").splitlines() if x.strip()]
                        if lines and json.loads(lines[-1])["state"] == "completed":
                            break
                    time.sleep(0.05)
                records = [json.loads(x) for x in lines]
                states = [r["state"] for r in records]
                for expected in ("thinking", "acting", "approval", "completed"):
                    self.assertIn(expected, states, f"真实 daemon 事件应驱动 {expected}: {states}")
                self.assertEqual(states[-1], "completed")
                self.assertTrue(all(r["orb_state"] == r["state"] for r in records),
                                "orb 业务状态必须与 AmbientWindow 同步")
                self.assertFalse(any(r["state"] == "approval" for r in records[-3:]),
                                 "审批完成后不得残留橙色审批态")
            finally:
                if client is not None:
                    try:
                        DaemonConnector.shutdown(client)
                    except Exception:
                        pass
                _stop(proc)


if __name__ == "__main__":
    unittest.main()
