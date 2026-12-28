"""Organic Flow 桌面常驻入口（合同 6.3）：默认独立流体角色，悬停展开胶囊。

- 默认 Collapsed：48×48 独立流体角色，主屏右下角距可用边缘 24 DIP，窗口背景透明；
- 悬停状态机：Collapsed → HoverPending(160ms) → Expanding(200ms, ease-out cubic) →
  Expanded(124×48) → CollapsePending(400ms) → Collapsing(180ms) → Collapsed；
- Drag 与 QuickOpen 为独立交互标志；拖动超过 startDragDistance 才判定拖动，
  release 未拖动才 toggle_quick_command；持久化只保存稳定锚点 _anchor；
- 多屏约束按目标屏 availableGeometry（支持负坐标屏幕），QuickCommand 跟随所在屏；
- 键盘可达：Tab 焦点、Enter/Space 切换命令框、Esc 关闭命令框；悬停不抢焦点。
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QEasingCurve, QPoint, QPointF, QRect, QRectF, QPropertyAnimation, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import QApplication, QLabel, QMenu, QWidget

from rivulet.desktop.orb import FluidOrbWidget, ease_out_cubic, state_label, state_short_label
from rivulet.desktop.theme import METRICS, palette
from rivulet.desktop.widgets.command_bar import QuickCommand
from rivulet.desktop.widgets.popup_menu import SurfaceMenu

COLLAPSED = "Collapsed"
HOVER_PENDING = "HoverPending"
EXPANDING = "Expanding"
EXPANDED = "Expanded"
COLLAPSE_PENDING = "CollapsePending"
COLLAPSING = "Collapsing"

HOVER_DELAY_S = 0.160
LEAVE_DELAY_S = 0.400
EXPAND_S = 0.200
COLLAPSE_S = 0.180
QUICK_FADE_MS = 180


class AmbientWindow(QWidget):
    """常驻独立流体角色 + 悬停展开胶囊；点击弹出 QuickCommand，右键打开菜单。"""

    openWorkbenchRequested = Signal()
    openSettingsRequested = Signal()
    observeToggleRequested = Signal()
    quitRequested = Signal()

    def __init__(self, *, theme: str = "dark", state_file: Optional[Path] = None,
                 always_on_top: bool = True, parent=None, clock=None,
                 auto_tick: bool = True):
        super().__init__(parent)
        self._theme = theme
        self._c = palette(theme)
        self._state_file = state_file
        self._always_on_top = always_on_top
        self._observe_flag = False
        self._state = "idle"
        self._status_text = "Rivulet"

        # 独立交互标志与 UI 状态机
        self._ui_state = COLLAPSED
        self._drag_active = False            # Drag 标志
        self._quick_open = False             # QuickOpen 标志（与 quick 可见性同步）
        self._quick_hovered = False
        self._hover_inside = False
        self._focus_within = False
        self._keyboard_focus_within = False  # 仅键盘焦点（Tab/快捷键）抑制自动收拢
        self._pinned_compact = False
        self._press_candidate = False
        self._press_global: Optional[QPoint] = None
        self._press_anchor: Optional[QPoint] = None
        self._last_drag_anchor: Optional[QPoint] = None

        self._clock = clock or time.monotonic
        self._auto_tick = bool(auto_tick)
        self._last_tick = float(self._clock())
        self._pending_elapsed = 0.0
        self._anim_elapsed = 0.0
        self._anim_duration = EXPAND_S
        self._anim_from_win = QRect()
        self._anim_from_orb = QRect()
        self._anim_target_win = QRect()
        self._anim_target_orb = QRect()
        self._progress = 0.0
        self._expand_leftward = True

        m = METRICS
        self._cw = int(m.ambient_orb_only)       # 48
        self._ch = int(m.ambient_orb_only)       # 48
        self._ew = int(m.ambient_capsule_w)      # 124
        self._eh = int(m.ambient_capsule_h)      # 48

        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
        if always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAcceptDrops(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setObjectName("AmbientRoot")
        self.setAutoFillBackground(False)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.setStyleSheet("QWidget#AmbientRoot { background: transparent; border: none; }")
        self.setMinimumSize(1, 1)

        # 角色控件不通过 QLayout 定死尺寸，由状态机逐帧 setGeometry 连续插值
        self._orb = FluidOrbWidget("idle", theme=theme, show_label=False, parent=self,
                                   clock=clock, motion_speed=2.2)
        self._orb.setStyleSheet("background: transparent; border: none;")
        self._orb.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._label = QLabel(self._status_text, self)
        self._label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._label.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        self._label.setStyleSheet(self._label_qss(0.0))

        # 唯一状态机定时器（按需启停，绝不每次悬停新建 timer）
        self._state_timer = QTimer(self)
        self._state_timer.setObjectName("AmbientStateMachineTimer")
        self._state_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._state_timer.setInterval(16)
        self._state_timer.timeout.connect(self._on_timer_tick)

        self._quick = QuickCommand(theme=theme)
        self._quick.hide()
        self._quick.installEventFilter(self)
        self._quick.hiddenRequested.connect(self._after_quick_closed)
        self._quick.openDesktopRequested.connect(self.openWorkbenchRequested)

        self._win_anim: Optional[QPropertyAnimation] = None
        self._opacity_anim: Optional[QPropertyAnimation] = None
        self._press_anim: Optional[QPropertyAnimation] = None

        self._anchor = QPoint(0, 0)
        self._load_position()
        self.setAccessibleName("Rivulet 待命")
        self.setAccessibleDescription("桌面助手：悬停展开，单击或 Enter 打开桌面助手，拖动可移动")

        qapp = QApplication.instance()
        if qapp is not None:
            try:
                qapp.screenAdded.connect(lambda *_: self.rebind_screen())
                qapp.screenRemoved.connect(lambda *_: self.rebind_screen())
                qapp.aboutToQuit.connect(self._cleanup_windows)
            except Exception:
                pass

    # ── 状态查询（供测试与控制器读取）─────────────────────────────────
    def ui_state(self) -> str:
        return self._ui_state

    @property
    def state_machine_state(self) -> str:
        return self._ui_state

    def progress(self) -> float:
        return self._progress

    def anchor(self) -> QPoint:
        return QPoint(self._anchor)

    def is_dragging(self) -> bool:
        return self._drag_active

    def is_quick_open(self) -> bool:
        return self._quick_open

    def quick_open(self) -> bool:
        return self._quick_open

    # ── 多屏几何与锚点约束 ───────────────────────────────────────────
    def _screen_for_point(self, p: QPoint):
        s = QApplication.screenAt(p)
        return s if s is not None else QApplication.primaryScreen()

    def _available_rect_for(self, p: QPoint) -> QRect:
        s = self._screen_for_point(p)
        return QRect(s.availableGeometry())

    def _default_pos(self) -> QPoint:
        m = METRICS.ambient_margin
        av = QApplication.primaryScreen().availableGeometry()
        x = av.x() + av.width() - self._cw - m
        y = av.y() + av.height() - self._ch - m
        return self._constrain_anchor(QPoint(x, y))

    def _constrain_anchor(self, pos: QPoint) -> QPoint:
        """按目标屏（含负坐标屏）availableGeometry 约束 48×48 稳定锚点。"""
        center = QPoint(pos.x() + self._cw // 2, pos.y() + self._ch // 2)
        av = self._available_rect_for(center)
        left = av.x()
        right = av.x() + av.width()
        top = av.y()
        bottom = av.y() + av.height()
        x = max(left, min(int(pos.x()), right - self._cw))
        y = max(top, min(int(pos.y()), bottom - self._ch))
        return QPoint(x, y)

    def _constrain_window_rect(self, rect: QRect, ref: QPoint) -> QRect:
        av = self._available_rect_for(ref)
        left = max(av.x(), min(int(rect.x()), av.x() + av.width() - rect.width()))
        top = max(av.y(), min(int(rect.y()), av.y() + av.height() - rect.height()))
        return QRect(left, top, rect.width(), rect.height())

    def _collapsed_target_rect(self) -> QRect:
        return QRect(self._anchor.x(), self._anchor.y(), self._cw, self._ch)

    def _expanded_target_rect(self) -> QRect:
        """右缘锚定向左展开；左侧空间不足时向右展开并保证不越界。"""
        center = QPoint(self._anchor.x() + self._cw // 2, self._anchor.y() + self._ch // 2)
        av = self._available_rect_for(center)
        if self._expand_leftward:
            left = self._anchor.x() + self._cw - self._ew
            if left < av.x():
                # 左侧屏幕边缘空间不足：改为向右展开
                left = self._anchor.x()
        else:
            left = self._anchor.x()
        left = max(av.x(), min(left, av.x() + av.width() - self._ew))
        top = max(av.y(), min(self._anchor.y(), av.y() + av.height() - self._eh))
        return QRect(left, top, self._ew, self._eh)

    @staticmethod
    def _collapsed_orb_local(cw: int, ch: int) -> QRect:
        return QRect(0, 0, cw, ch)

    def _expanded_orb_local(self) -> QRect:
        # 32×32 子控件使胶囊内流体视觉直径约 26–28 DIP
        return QRect(8, (self._eh - 32) // 2, 32, 32)

    def _target_pair(self, expanded: bool):
        if expanded:
            return self._expanded_target_rect(), self._expanded_orb_local()
        return self._collapsed_target_rect(), self._collapsed_orb_local(self._cw, self._ch)

    def _decide_expand_direction(self) -> None:
        center = QPoint(self._anchor.x() + self._cw // 2, self._anchor.y() + self._ch // 2)
        av = self._available_rect_for(center)
        leftward_left = self._anchor.x() + self._cw - self._ew
        self._expand_leftward = not (leftward_left < av.x())

    # ── 几何插值与应用 ──────────────────────────────────────────────
    def _start_anim_to(self, expanded: bool, duration_s: float, next_state: str) -> None:
        if expanded:
            self._decide_expand_direction()
        self._anim_from_win = QRect(self.geometry())
        self._anim_from_orb = QRect(self._orb.geometry())
        self._anim_target_win, self._anim_target_orb = self._target_pair(expanded)
        self._anim_duration = max(0.001, float(duration_s))
        self._anim_elapsed = 0.0
        self._apply_interp(0.0)
        self._set_ui_state(next_state)

    def _apply_interp(self, u: float) -> None:
        u = max(0.0, min(1.0, u))
        e = ease_out_cubic(u)

        def lerp(a: float, b: float) -> int:
            return int(round(a + (b - a) * e))

        wr = QRect(
            lerp(self._anim_from_win.x(), self._anim_target_win.x()),
            lerp(self._anim_from_win.y(), self._anim_target_win.y()),
            lerp(self._anim_from_win.width(), self._anim_target_win.width()),
            lerp(self._anim_from_win.height(), self._anim_target_win.height()),
        )
        or_ = QRect(
            lerp(self._anim_from_orb.x(), self._anim_target_orb.x()),
            lerp(self._anim_from_orb.y(), self._anim_target_orb.y()),
            lerp(self._anim_from_orb.width(), self._anim_target_orb.width()),
            lerp(self._anim_from_orb.height(), self._anim_target_orb.height()),
        )
        self._apply_rects(wr, or_)
        self._progress = max(0.0, min(1.0, (wr.width() - self._cw) / float(max(1, self._ew - self._cw))))
        self._refresh_label_style()
        self.update()

    def _apply_rects(self, win_rect: QRect, orb_local: QRect) -> None:
        self.setGeometry(win_rect)
        self._orb.setGeometry(orb_local)
        label_x = orb_local.x() + orb_local.width() + 6
        label_w = max(0, win_rect.width() - label_x - 12)
        self._label.setGeometry(label_x, 0, label_w, win_rect.height())

    def _snap_to(self, expanded: bool) -> None:
        wr, or_ = self._target_pair(expanded)
        self._apply_rects(wr, or_)
        self._progress = 1.0 if expanded else 0.0
        self._refresh_label_style()
        self.update()

    def _refresh_label_style(self) -> None:
        alpha = max(0.0, min(1.0, (self._progress - 0.4) / 0.6))
        self._label.setStyleSheet(self._label_qss(alpha))
        full = self._status_text
        font = self._label.font()
        from PySide6.QtGui import QFontMetrics
        fm = QFontMetrics(font)
        if self._label.width() > 0 and fm.horizontalAdvance(full) > max(1, self._label.width() - 4):
            self._label.setToolTip(full)
            self.setToolTip(full)
        else:
            self._label.setToolTip("")
            self.setToolTip("")

    def _label_qss(self, alpha: float) -> str:
        c = QColor(self._c["text"])
        return f"color: rgba({c.red()}, {c.green()}, {c.blue()}, {alpha:.3f}); font-size: 13px; background: transparent;"

    def paintEvent(self, event) -> None:  # noqa: N802
        # QWidget's styled background can fill the translucent tool window
        # when it receives focus. Paint only the capsule and the orb.
        if self._progress <= 0.001:
            return  # 独立角色时窗口完全透明，只显示流体轮廓
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if self._theme == "light":
                surf = QColor("#F3FAF8" if self._hover_inside else "#FFFFFF")
                surface_alpha = 0.94 if self._hover_inside else 0.88
            else:
                surf = QColor("#425357" if self._hover_inside else "#364247")
                surface_alpha = 0.88 if self._hover_inside else 0.78
            surf.setAlphaF(surface_alpha * min(1.0, self._progress))
            border = QColor(self._c["border_strong"] if self._hover_inside else self._c["border"])
            border.setAlphaF(0.70 * min(1.0, self._progress))
            p.setBrush(surf)
            pen = QPen(border, 1.5)
            p.setPen(pen)
            radius = self.height() / 2.0
            inset = pen.widthF() / 2
            bounds = QRectF(self.rect()).adjusted(inset, inset, -inset, -inset)
            p.drawRoundedRect(bounds, radius - inset, radius - inset)
        finally:
            p.end()

    # ── 状态机推进（可注入时钟 / 直接 advance(dt)）─────────────────────
    def _set_ui_state(self, s: str) -> None:
        self._ui_state = s
        self._last_tick = float(self._clock())
        self._sync_state_timer()

    def _sync_state_timer(self) -> None:
        active_needed = self._auto_tick and self.isVisible() and self._ui_state in (
            HOVER_PENDING, EXPANDING, COLLAPSE_PENDING, COLLAPSING
        )
        if active_needed:
            if not self._state_timer.isActive():
                self._last_tick = float(self._clock())
                self._state_timer.start(16)
        else:
            if self._state_timer.isActive():
                self._state_timer.stop()

    def _on_timer_tick(self) -> None:
        now = float(self._clock())
        dt = max(0.0, now - self._last_tick)
        self._last_tick = now
        self.advance(dt)

    def _can_auto_collapse(self) -> bool:
        return (not self._hover_inside and not self._quick_open and not self._quick_hovered
                and not self._drag_active and not self._keyboard_focus_within
                and not self._quick.hasFocus() and not self._pinned_compact)

    def _hover_enter(self) -> None:
        self._hover_inside = True
        if self._drag_active or self._pinned_compact:
            return
        s = self._ui_state
        if s == HOVER_PENDING:
            return  # 已进入悬停等待，不重置 160ms 计时
        if s == COLLAPSE_PENDING:
            if self._progress >= 1.0 - 1e-6:
                self._set_ui_state(EXPANDED)
            else:
                self._start_anim_to(True, EXPAND_S, EXPANDING)
        elif s in (EXPANDED,):
            self._set_ui_state(EXPANDED)
        elif s in (EXPANDING,):
            # 展开中离开又进入：从当前几何继续展开，不跳帧
            self._start_anim_to(True, EXPAND_S, EXPANDING)
        elif s == COLLAPSING:
            # 收拢中进入：立即从当前几何连续反转展开，不冻结也不跳帧
            self._start_anim_to(True, EXPAND_S, EXPANDING)
        elif s == COLLAPSED:
            self._pending_elapsed = 0.0
            self._set_ui_state(HOVER_PENDING)

    def _hover_leave(self) -> None:
        self._hover_inside = False
        self._reassess_hover_leave()

    def _reassess_hover_leave(self) -> None:
        s = self._ui_state
        can_leave = self._can_auto_collapse()
        if s == HOVER_PENDING:
            if can_leave:
                if self._progress <= 0.0:
                    self._set_ui_state(COLLAPSED)
                    self._snap_to(False)
                else:
                    self._start_anim_to(False, COLLAPSE_S, COLLAPSING)
        elif s in (EXPANDED, EXPANDING):
            if can_leave:
                self._pending_elapsed = 0.0
                self._set_ui_state(COLLAPSE_PENDING)
        elif s == COLLAPSE_PENDING:
            if not can_leave:
                if self._progress >= 1.0 - 1e-6:
                    self._set_ui_state(EXPANDED)
                else:
                    self._start_anim_to(True, EXPAND_S, EXPANDING)

    def advance(self, dt: float) -> None:
        """推进状态机；跨状态边界的剩余 dt 继续结转，不丢弃时间也不跳变起点。"""
        dt = max(0.0, float(dt))
        for _ in range(16):
            s = self._ui_state
            if s == HOVER_PENDING:
                if not self._hover_inside or self._drag_active:
                    prev = self._ui_state
                    self._reassess_hover_leave()
                    if self._ui_state == prev:
                        break
                    continue
                need = max(0.0, HOVER_DELAY_S - self._pending_elapsed)
                if dt + 1e-12 < need:
                    self._pending_elapsed += dt
                    break
                self._pending_elapsed = HOVER_DELAY_S
                dt = max(0.0, dt - need)
                self._start_anim_to(True, EXPAND_S, EXPANDING)
            elif s == EXPANDING:
                need = max(0.0, self._anim_duration - self._anim_elapsed)
                if dt + 1e-12 < need:
                    self._anim_elapsed += dt
                    self._apply_interp(min(1.0, self._anim_elapsed / self._anim_duration))
                    break
                dt = max(0.0, dt - need)
                self._anim_elapsed = self._anim_duration
                self._apply_interp(1.0)
                self._snap_to(True)
                self._set_ui_state(EXPANDED)
            elif s == COLLAPSE_PENDING:
                if not self._can_auto_collapse():
                    prev = self._ui_state
                    self._reassess_hover_leave()
                    if self._ui_state == prev:
                        break
                    continue
                need = max(0.0, LEAVE_DELAY_S - self._pending_elapsed)
                if dt + 1e-12 < need:
                    self._pending_elapsed += dt
                    break
                self._pending_elapsed = LEAVE_DELAY_S
                dt = max(0.0, dt - need)
                self._start_anim_to(False, COLLAPSE_S, COLLAPSING)
            elif s == COLLAPSING:
                need = max(0.0, self._anim_duration - self._anim_elapsed)
                if dt + 1e-12 < need:
                    self._anim_elapsed += dt
                    self._apply_interp(min(1.0, self._anim_elapsed / self._anim_duration))
                    break
                dt = max(0.0, dt - need)
                self._anim_elapsed = self._anim_duration
                self._apply_interp(1.0)
                self._snap_to(False)
                self._set_ui_state(COLLAPSED)
            elif s == EXPANDED:
                if not self._can_auto_collapse():
                    break
                self._pending_elapsed = 0.0
                self._set_ui_state(COLLAPSE_PENDING)
            else:
                break
        self._sync_state_timer()

    # ── Qt 事件入口 ─────────────────────────────────────────────────
    def enterEvent(self, event):  # noqa: N802
        self._hover_enter()
        super().enterEvent(event)

    def leaveEvent(self, event):  # noqa: N802
        self._hover_leave()
        super().leaveEvent(event)

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._sync_state_timer()

    def hideEvent(self, event):  # noqa: N802
        self._state_timer.stop()
        super().hideEvent(event)

    def focusInEvent(self, event):  # noqa: N802
        self._focus_within = True
        if event.reason() in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
                              Qt.FocusReason.ShortcutFocusReason):
            self._keyboard_focus_within = True
        super().focusInEvent(event)

    def focusOutEvent(self, event):  # noqa: N802
        self._focus_within = False
        self._keyboard_focus_within = False
        self._reassess_hover_leave()
        super().focusOutEvent(event)

    def eventFilter(self, watched, event):
        if watched is self._quick:
            from PySide6.QtCore import QEvent
            et = event.type()
            if et == QEvent.Type.Enter:
                self._quick_hovered = True
            elif et == QEvent.Type.Leave:
                self._quick_hovered = False
                self._reassess_hover_leave()
            elif et == QEvent.Type.Hide:
                self._quick_open = False
                self._reassess_hover_leave()
            elif et == QEvent.Type.Show:
                self._quick_open = True
        return super().eventFilter(watched, event)

    # ── 鼠标：点击 vs 拖动（阈值判定）─────────────────────────────────
    def mousePressEvent(self, e: QMouseEvent):  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self._keyboard_focus_within = False
            self._start_press_scale(0.96)
            self._press_candidate = True
            self._drag_active = False
            self._press_global = e.globalPosition().toPoint()
            self._press_anchor = QPoint(self._anchor)
            self._last_drag_anchor = QPoint(self._anchor)
            e.accept()
        elif e.button() == Qt.MouseButton.RightButton:
            self._show_menu(e.globalPosition().toPoint())
            e.accept()
        else:
            super().mousePressEvent(e)

    def mouseMoveEvent(self, e: QMouseEvent):  # noqa: N802
        if self._press_candidate and (e.buttons() & Qt.MouseButton.LeftButton) and self._press_global is not None:
            gpos = e.globalPosition().toPoint()
            delta = gpos - self._press_global
            if not self._drag_active and delta.manhattanLength() > QApplication.startDragDistance():
                self._drag_active = True  # Drag 标志独立于 QuickOpen
                if self._ui_state == HOVER_PENDING:
                    self._set_ui_state(COLLAPSED)
            if self._drag_active:
                raw_anchor = self._press_anchor + delta
                constrained = self._constrain_anchor(raw_anchor)
                step = constrained - self._last_drag_anchor
                self._last_drag_anchor = QPoint(constrained)
                self._anchor = QPoint(constrained)
                # 窗口整体随拖动移动（动画中间态也不丢失当前视觉形态）
                self.move(self.x() + step.x(), self.y() + step.y())
                if self._quick_open and self._quick.isVisible():
                    self._position_quick(self._quick.pos())
            e.accept()
        else:
            super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e: QMouseEvent):  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            was_drag = self._drag_active
            self._start_press_scale(1.0)
            self._press_candidate = False
            self._drag_active = False
            self._press_global = None
            if was_drag:
                # 拖动结束后稳定在当前形态的目标矩形，并只持久化稳定锚点
                if self._ui_state in (COLLAPSED,):
                    self._anchor = self._constrain_anchor(self._anchor)
                    self._snap_to(False)
                elif self._ui_state in (EXPANDED, EXPANDING, COLLAPSE_PENDING):
                    self._decide_expand_direction()
                    self._snap_to(True)
                    self._set_ui_state(EXPANDED)
                self._save_position()
            else:
                self.toggle_quick_command()
            self._reassess_hover_leave()
            e.accept()
        else:
            super().mouseReleaseEvent(e)

    def keyPressEvent(self, e):  # noqa: N802
        self._keyboard_focus_within = True
        key = e.key()
        if key == Qt.Key.Key_Escape:
            if self._quick.isVisible():
                self._quick.hide()
                self._after_quick_closed()
            else:
                self._hover_inside = False
                self._start_anim_to(False, COLLAPSE_S, COLLAPSING)
            e.accept()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.toggle_quick_command()
            e.accept()
            return
        super().keyPressEvent(e)

    def _start_press_scale(self, target: float) -> None:
        """按压缩放 0.96 / 恢复 1.0（120ms），仅视觉变换，不移动窗口命中区。"""
        if self._press_anim is not None:
            self._press_anim.stop()
        self._press_anim = QPropertyAnimation(self._orb, b"pressScale", self)
        self._press_anim.setDuration(120)
        self._press_anim.setStartValue(self._orb.pressScale)
        self._press_anim.setEndValue(float(target))
        self._press_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._press_anim.start()

    # ── QuickCommand 开关与定位 ──────────────────────────────────────
    def toggle_quick_command(self) -> None:
        if self._quick.isVisible():
            self._quick.hide()
            self._after_quick_closed()
            return
        qw = self._quick.width() or METRICS.quickcommand_w
        self._quick.adjustSize()
        qh = max(self._quick.sizeHint().height(), self._quick.height(), 120)
        # 目标锚定在当前窗口所在屏（支持负坐标屏），展开面板高度随屏幕约束
        av = self._available_rect_for(QPoint(self.x() + self.width() // 2, self.y() + self.height() // 2))
        x = max(av.x() + 8, min(self.x() + self.width() - qw, av.x() + av.width() - qw - 8))
        y = self.y() - qh - 10
        if y < av.y() + 8:
            y = min(self.y() + self.height() + 10, av.y() + av.height() - qh - 8)
        y = max(av.y() + 8, min(y, av.y() + av.height() - qh - 8))
        target_pos = QPoint(int(x), int(y))
        start_pos = QPoint(int(x), int(y + 8))

        self._quick.move(start_pos)
        from rivulet.desktop.windows.window_surface import uses_opaque_windows
        opaque = uses_opaque_windows()
        if not opaque:
            self._quick.setWindowOpacity(0.0)
        self._quick.show()
        self._quick.raise_()
        self._quick.setFocus()
        self._quick_open = True

        # 关闭可能正在反向播放的动画，180ms（160–220ms 合同区间）淡入 + 轻微位移
        for anim in (self._win_anim, self._opacity_anim):
            if anim is not None:
                anim.stop()
        self._win_anim = QPropertyAnimation(self._quick, b"pos", self)
        self._win_anim.setDuration(QUICK_FADE_MS)
        self._win_anim.setStartValue(start_pos)
        self._win_anim.setEndValue(target_pos)
        self._win_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._win_anim.start()

        if not opaque:
            self._opacity_anim = QPropertyAnimation(self._quick, b"windowOpacity", self)
            self._opacity_anim.setDuration(QUICK_FADE_MS)
            self._opacity_anim.setStartValue(0.0)
            self._opacity_anim.setEndValue(1.0)
            self._opacity_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            self._opacity_anim.start()

    def _position_quick(self, current: QPoint) -> None:
        av = self._available_rect_for(QPoint(self.x() + self.width() // 2, self.y() + self.height() // 2))
        qw, qh = self._quick.width(), self._quick.height()
        x = max(av.x() + 8, min(current.x(), av.x() + av.width() - qw - 8))
        y = max(av.y() + 8, min(current.y(), av.y() + av.height() - qh - 8))
        self._quick.move(int(x), int(y))

    def _after_quick_closed(self) -> None:
        self._quick_open = False
        self._reassess_hover_leave()

    def _cleanup_windows(self) -> None:
        self._state_timer.stop()
        try:
            self._orb._timer.stop()
        except Exception:
            pass
        if self._quick is not None:
            self._quick.close()

    def closeEvent(self, event):  # noqa: N802
        self._state_timer.stop()
        for anim in (self._win_anim, self._opacity_anim, self._press_anim):
            if anim is not None:
                anim.stop()
        if self._quick is not None:
            self._quick.close()
        self._orb.setVisible(False)
        super().closeEvent(event)

    # ── 位置持久化：只写稳定锚点，合并已有配置键 ──────────────────────
    def _load_position(self) -> None:
        pos = None
        if self._state_file and self._state_file.exists():
            try:
                data = json.loads(self._state_file.read_text(encoding="utf-8"))
                xy = data.get("ambient_pos")
                if isinstance(xy, list) and len(xy) == 2:
                    pos = QPoint(int(xy[0]), int(xy[1]))
            except Exception:
                pass
        self._anchor = self._constrain_anchor(pos if pos is not None else self._default_pos())
        self._decide_expand_direction()
        self._snap_to(False)
        self._set_ui_state(COLLAPSED)

    def _save_position(self) -> None:
        if not self._state_file:
            return
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            data = {}
            if self._state_file.exists():
                try:
                    loaded = json.loads(self._state_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        data = loaded
                except Exception:
                    data = {}
            data["ambient_pos"] = [int(self._anchor.x()), int(self._anchor.y())]
            self._state_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def rebind_screen(self) -> None:
        """多屏/分辨率变化时重新约束稳定锚点与当前几何。"""
        self._anchor = self._constrain_anchor(self._anchor)
        if self._ui_state in (EXPANDED,):
            self._snap_to(True)
        elif self._ui_state in (COLLAPSED,):
            self._snap_to(False)
        self.update()

    # ── 状态、主题、观察与菜单 ──────────────────────────────────────
    def set_state(self, state: str, status: str = "") -> None:
        self._state = state
        self._status_text = state_short_label(state, status)
        self._orb.setState(state)
        self._label.setText(self._status_text)
        self._quick.set_status(status or state_label(state))
        self.setAccessibleName(f"Rivulet {state_label(state)}")
        self._refresh_label_style()
        self.update()

    def state(self) -> str:
        return self._state

    def set_theme(self, theme: str) -> None:
        """主题变更后同步胶囊、流体角色与快捷面板。"""
        self._theme = theme
        self._c = palette(theme)
        self._orb.setTheme(theme)
        self._quick.set_theme(theme)
        self._refresh_label_style()
        self.update()

    def setReduceMotion(self, enabled: bool) -> None:
        self._orb.setReduceMotion(enabled)

    def toggle_compact(self) -> None:
        """菜单切换「固定独立角色 / 展开胶囊」；与自动悬停状态机共用稳定锚点。"""
        self._pinned_compact = not self._pinned_compact
        if self._pinned_compact:
            self._hover_inside = False
            self._start_anim_to(False, COLLAPSE_S, COLLAPSING)
        else:
            self._start_anim_to(True, EXPAND_S, EXPANDING)

    def _show_menu(self, gpos: QPoint) -> None:
        m = SurfaceMenu(self, theme=self._theme)
        m.addAction("打开工作台", self._on_open_workbench)
        m.addAction("切换胶囊/角色形态", self.toggle_compact)
        obs = m.addAction("主动观察：关" if not self._observing else "主动观察：开", self._on_toggle_observe)
        obs.setCheckable(True)
        obs.setChecked(self._observing)
        m.addAction("设置", self._on_open_settings)
        m.addSeparator()
        m.addAction("退出", self._on_quit)
        m.exec(gpos)

    def set_observing(self, enabled: bool) -> None:
        self._observe_flag = bool(enabled)

    @property
    def _observing(self) -> bool:
        return self._observe_flag

    # ── 菜单回调（发 Signal；保留空 hook 以兼容旧测试/子类）────────
    def _on_open_workbench(self):
        self.openWorkbenchRequested.emit()

    def _on_toggle_observe(self):
        self.observeToggleRequested.emit()

    def _on_open_settings(self):
        self.openSettingsRequested.emit()

    def _on_quit(self):
        self.quitRequested.emit()

    @property
    def quick(self) -> QuickCommand:
        return self._quick
