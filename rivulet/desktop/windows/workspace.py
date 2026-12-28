"""任务工作台（G1.1「Jade Glass」D 包重构版）。

对照《Rivulet 桌面产品重构指南 V2》第 5 页与 G1.1 设计参考：

- **左侧导航**（220–250 DIP，可收起）：品牌插槽 + 「＋ 新任务」+ 主导航项 +
  任务列表；收起后隐藏，只在主区保留展开按钮；
- **主区**：大标题（22 DIP / 600）+ 状态摘要 + **紧凑图标工具栏**
  （复制 / 导出 / 打开产物 / 暂停 / 停止，窄窗口自动进入 overflow 菜单）；
- **内容区**：活动卡片列表（`ActivityProjection` 投影）替代原始时间线，
  原始日志默认折叠，可展开、复制、完整导出；
- **授权状态条**：范围摘要 + 剩余时间 + 查看范围 + 撤销，数据来自 C 的 grant 服务；
- **底部固定 composer**：圆角输入框 + 圆形发送按钮，附件行仅有附件或拖入时展开。

向后兼容：`submitted` / `stopRequested` / `rejectionNotified` /
`v3WorkbenchRequested` 四个信号与 `set_tasks()` / `on_event()` / `set_theme()` /
`set_submit_status()` 的公开签名保持不变。
"""
from __future__ import annotations
from rivulet.desktop.widgets.popup_menu import SurfaceMenu

import dataclasses
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QPoint, QSize, Qt, QUrl, Signal
from PySide6.QtGui import (
    QAction, QColor, QDesktopServices, QIcon, QPainter, QPainterPath, QPen, QPixmap,
)
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMenu, QPushButton, QToolButton, QVBoxLayout,
    QWidget,
)

from rivulet.desktop.activity_projection import (
    KIND_APPROVAL, STATUS_RUNNING,
)
from rivulet.desktop.materials import apply_card_shadow, panel_gradient
from rivulet.desktop.models import TaskDraft, TaskSummary, ViewEvent
from rivulet.desktop.theme import METRICS, palette, qt_gradient, rgba
from rivulet.desktop.widgets.attachment_composer import AttachmentComposer
from rivulet.desktop.widgets.timeline import TimelineView

#: 左侧导航宽度（DIP，契约要求 220–250）。
WORKBENCH_NAV_W = 236
#: 工具栏单个动作占位宽度（图标按钮 32 + 间距 4）。
TOOLBAR_ITEM_W = 36
#: 导航项定义（key, 显示文字, tooltip）。
NAV_ITEMS: Tuple[Tuple[str, str, str], ...] = (
    ("chat", "对话", "打开对话窗口（接线点：Workbench.navRequested）"),
    ("workbench", "任务工作台", "当前页面"),
    ("automation", "自动化", "打开自动化页（接线点：Workbench.navRequested）"),
    ("history", "历史记录", "打开历史记录（接线点：Workbench.navRequested）"),
    ("settings", "设置", "打开设置（接线点：Workbench.navRequested）"),
)


# ── 图标（矢量绘制，不依赖图标字体、不使用 Emoji）────────────────────
def _paint_icon(name: str, color: str, size: int = 16) -> QIcon:
    """绘制一枚线性图标，返回 QIcon。"""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(color))
    pen.setWidthF(1.6)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    if name == "copy":
        painter.drawRoundedRect(2, 2, 8, 10, 2, 2)
        painter.drawRoundedRect(6, 6, 8, 10, 2, 2)
    elif name == "export":
        painter.drawLine(8, 2, 8, 10)
        painter.drawPolyline([QPoint(4, 6), QPoint(8, 10), QPoint(12, 6)])
        painter.drawLine(3, 13, 13, 13)
    elif name == "artifacts":
        path = QPainterPath()
        path.moveTo(2, 13)
        path.lineTo(2, 4)
        path.lineTo(6, 4)
        path.lineTo(7.5, 6)
        path.lineTo(14, 6)
        path.lineTo(14, 13)
        path.closeSubpath()
        painter.drawPath(path)
    elif name == "pause":
        pen.setWidthF(2.0)
        painter.setPen(pen)
        painter.drawLine(6, 3, 6, 13)
        painter.drawLine(10, 3, 10, 13)
    elif name == "stop":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(color))
        painter.drawRoundedRect(4, 4, 8, 8, 2, 2)
    elif name == "menu":
        painter.drawLine(3, 4, 13, 4)
        painter.drawLine(3, 8, 13, 8)
        painter.drawLine(3, 12, 13, 12)
    elif name == "send":
        painter.drawLine(8, 13, 8, 3)
        painter.drawPolyline([QPoint(4, 7), QPoint(8, 3), QPoint(12, 7)])
    elif name == "attach":
        path = QPainterPath()
        path.moveTo(10.4, 4.2)
        path.lineTo(5.6, 9.0)
        path.cubicTo(4.2, 10.4, 6.6, 12.8, 8.0, 11.4)
        path.lineTo(12.4, 7.0)
        path.cubicTo(13.8, 5.6, 11.8, 3.4, 10.4, 4.2)
        path.lineTo(6.6, 8.0)
        painter.drawPath(path)
    painter.end()
    return QIcon(pm)


# ── 授权 fixture（真实服务由 C 包提供）────────────────────────────────
@dataclasses.dataclass(frozen=True)
class FixtureGrantScope:
    """fixture: 字段与 C 包 `GrantScope` 对齐（真实类型在 `rivulet.kernel.task_grants`）。"""

    app_identity: str = ""
    window_identity: str = ""
    actions: frozenset = frozenset()
    resources: Tuple[str, ...] = ()
    goal_category: str = ""


@dataclasses.dataclass(frozen=True)
class FixtureGrant:
    """fixture: 字段与 C 包 `TaskGrant` 对齐。"""

    grant_id: str = ""
    task_id: str = ""
    run_id: str = ""
    scope: FixtureGrantScope = dataclasses.field(default_factory=FixtureGrantScope)
    created_at: float = 0.0
    expires_at: float = 0.0
    revoked_at: Optional[float] = None
    policy_version: str = "fixture-v1"
    status: str = "active"
    user_approval_id: str = ""


class FixtureGrantService:
    """fixture: 真实接线由主 Agent 完成。

    与 C 包 `TaskGrantService` 接口一致：
    `list_grants() -> list[TaskGrant]`、`revoke(grant_id, reason="") -> bool`。
    真实实现：`rivulet.kernel.task_grants.TaskGrantService`（C 包）。
    """

    def __init__(self, grants: Optional[Sequence[object]] = None):
        self._grants: List[object] = list(grants or [])

    def list_grants(self) -> List[object]:
        return list(self._grants)

    def revoke(self, grant_id: str, reason: str = "") -> bool:
        for index, grant in enumerate(self._grants):
            if getattr(grant, "grant_id", "") != grant_id:
                continue
            try:
                self._grants[index] = dataclasses.replace(
                    grant, revoked_at=time.time(), status="revoked")
            except TypeError:
                try:
                    grant.status = "revoked"  # type: ignore[misc]
                    grant.revoked_at = time.time()  # type: ignore[misc]
                except Exception:
                    return False
            return True
        return False


class GrantStatusBar(QFrame):
    """授权状态条：范围摘要 + 剩余时间 + 查看范围 + 撤销。

    数据来源：**C 包的 grant 服务**。
    - 有效性**完全取自 C 的 `grant.status`**，D 不自行判定；
    - 剩余时间取自 C 的 `grant.expires_at`（若 C 提供 `remaining_s` 等字段则优先用）；
    - C 未合并前使用 `FixtureGrantService`（代码中明确标注 fixture）。
    """

    revokeRequested = Signal(str)

    def __init__(self, *, theme: str = "dark", parent=None):
        super().__init__(parent)
        self._theme = theme
        self._c = palette(theme)
        self.setObjectName("GrantBar")
        self._service = FixtureGrantService()
        self._grants: List[object] = []
        self._task_id = ""
        self._grant = None
        self._pending_reason = ""

        row = QHBoxLayout(self)
        row.setContentsMargins(14, 8, 10, 8)
        row.setSpacing(8)
        self._state = QLabel("未授权")
        self._state.setStyleSheet(f"color: {self._c['text_secondary']}; font-weight: 600;")
        self._scope = QLabel("")
        self._scope.setObjectName("Muted")
        self._remaining = QLabel("")
        self._remaining.setObjectName("Muted")
        self._view = QPushButton("查看范围")
        self._view.setObjectName("Link")
        self._view.setFlat(True)
        self._view.setToolTip("查看本次授权的完整范围")
        self._view.clicked.connect(self._show_scope)
        self._revoke = QPushButton("撤销")
        self._revoke.setObjectName("Danger")
        self._revoke.setToolTip("撤销本次授权（需等待服务确认）")
        self._revoke.clicked.connect(self._on_revoke)

        row.addWidget(self._state)
        row.addWidget(self._scope)
        row.addWidget(self._remaining)
        row.addWidget(self._view)
        row.addStretch(1)
        row.addWidget(self._revoke)
        self._apply_style()
        # 初始无有效授权，撤销按钮默认禁用（不得在未授权时可用）。
        self._render("")

    # ── 样式 ────────────────────────────────────────────────────────
    def _apply_style(self) -> None:
        c = self._c
        name = "light" if self._theme == "light" else "dark"
        self.setStyleSheet(
            f"QFrame#GrantBar {{ background: {panel_gradient(name, 1)};"
            f" border: 1px solid {c['decorative_border']};"
            f" border-radius: {METRICS.radius_panel}px; }}"
            f"QLabel {{ color: {c['text_secondary']}; font-size: 12px; background: transparent; }}"
            f"QPushButton#Link {{ color: {c['accent']}; background: transparent;"
            f" border: none; padding: 2px 4px; font-size: 12px; }}"
            f"QPushButton#Link:hover {{ color: {c['accent_hover']}; }}"
            f"QPushButton#Link:disabled {{ color: {c['text_muted']}; }}"
            f"QPushButton#Danger {{ color: {c['danger']}; background: transparent;"
            f" border: none; padding: 2px 8px; font-size: 12px; }}"
            f"QPushButton#Danger:hover {{ color: {c['danger']}; }}"
            f"QPushButton#Danger:disabled {{ color: {c['text_muted']}; }}"
            f"QPushButton#Link:focus, QPushButton#Danger:focus {{"
            f" border: {METRICS.focus_width}px solid {c['focus_ring']}; }}"
        )
        self._state.setStyleSheet(
            f"color: {c['text_secondary']}; font-weight: 600; font-size: 13px;")

    # ── 公开 API ─────────────────────────────────────────────────────
    def set_grant_service(self, service) -> None:
        """注入真实 grant 服务（C 包 `TaskGrantService`）。"""
        self._service = service
        self.refresh()

    def grant_service(self):
        return self._service

    def set_grants(self, grants: Sequence[object], *, task_id: str = "") -> None:
        """直接给定授权列表（主 Agent 从 C 的服务取数后回填）。"""
        self._grants = list(grants or [])
        if isinstance(self._service, FixtureGrantService):
            # fixture：让默认服务与显示数据保持一致，便于离线验证撤销链路。
            self._service = FixtureGrantService(self._grants)
        self._render(task_id or self._task_id)

    def refresh(self) -> None:
        """从服务重新读取授权（不使用任何本地缓存的授权判定）。"""
        try:
            grants = self._service.list_grants()
        except Exception:
            grants = []
        self._grants = list(grants or [])
        self._render(self._task_id)

    def set_task(self, task_id: str) -> None:
        self._task_id = task_id or ""
        self._render(self._task_id)

    def set_pending_approval(self, reason: str) -> None:
        """审批等待提示（来自真实审批事件，不是前端推断）。"""
        self._pending_reason = reason or ""
        self._render(self._task_id)

    def current_grant(self):
        return self._grant

    def summary_label(self) -> str:
        """一句话授权状态（供标题副标题使用）。"""
        if self._pending_reason:
            return "等待审批"
        if self._grant is None:
            return "未授权"
        status = str(getattr(self._grant, "status", "") or "")
        if status == "active":
            return "当前任务已授权"
        return {"expired": "授权已过期", "revoked": "授权已撤销"}.get(status, "未授权")

    def status_text(self) -> str:
        """授权状态条左侧文字（测试断言用）。"""
        return self._state.text()

    def scope_text(self) -> str:
        return self._scope.text()

    def remaining_text(self) -> str:
        return self._remaining.text()

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._c = palette(theme)
        self._apply_style()
        self._render(self._task_id)

    # ── 内部 ────────────────────────────────────────────────────────
    def _pick_grant(self, task_id: str):
        if task_id:
            candidates = [g for g in self._grants
                          if getattr(g, "task_id", "") == task_id]
        else:
            candidates = list(self._grants)
        if not candidates:
            return None
        for grant in candidates:
            if str(getattr(grant, "status", "") or "") == "active":
                return grant
        return candidates[0]

    def _render(self, task_id: str) -> None:
        self._task_id = task_id or ""
        self._grant = self._pick_grant(self._task_id)
        if self._pending_reason:
            self._state.setText("等待审批")
            self._scope.setText(self._pending_reason)
            self._remaining.setText("")
            self._view.setEnabled(bool(self._grant))
            self._revoke.setEnabled(False)
            self._revoke.setToolTip("审批未完成，暂无可撤销的授权")
            return
        if self._grant is None:
            self._state.setText("未授权")
            self._scope.setText("敏感操作将按需请求授权")
            self._remaining.setText("")
            self._view.setEnabled(False)
            self._revoke.setEnabled(False)
            self._revoke.setToolTip("当前任务没有可撤销的授权")
            return
        status = str(getattr(self._grant, "status", "") or "")
        self._scope.setText(self._scope_summary(self._grant))
        self._remaining.setText(self._remaining_label(self._grant))
        self._view.setEnabled(True)
        self._revoke.setEnabled(status == "active")
        if status == "active":
            self._state.setText("授权有效")
            self._revoke.setToolTip("撤销本次授权（需等待服务确认）")
        elif status == "expired":
            self._state.setText("授权已过期")
            self._revoke.setToolTip("授权已过期，无需撤销")
        elif status == "revoked":
            self._state.setText("授权已撤销")
            self._revoke.setToolTip("授权已撤销")
        else:
            self._state.setText(f"授权{status or '不可用'}")
            self._revoke.setToolTip(f"授权状态为 {status or '不可用'}，不可撤销")

    @staticmethod
    def _scope_summary(grant) -> str:
        scope = getattr(grant, "scope", None)
        if scope is None:
            return ""
        bits: List[str] = []
        app = str(getattr(scope, "app_identity", "") or "")
        window = str(getattr(scope, "window_identity", "") or "")
        resources = tuple(getattr(scope, "resources", ()) or ())
        actions = getattr(scope, "actions", frozenset()) or frozenset()
        goal = str(getattr(scope, "goal_category", "") or "")
        if app:
            bits.append(app)
        if window and window != app:
            bits.append(window)
        if resources:
            head = "、".join(str(r) for r in resources[:2])
            bits.append(head + ("…" if len(resources) > 2 else ""))
        if actions:
            bits.append(f"{len(actions)} 项操作")
        return " · ".join(bits)

    @staticmethod
    def _remaining_label(grant) -> str:
        """剩余时间：来自 C 的真实字段（优先 `remaining_s`，否则 `expires_at`）。"""
        for name in ("remaining_s", "remaining_seconds", "expires_in_s"):
            value = getattr(grant, name, None)
            if isinstance(value, (int, float)):
                return f"剩余 {max(0, int(value))} 秒"
        expires_at = getattr(grant, "expires_at", None)
        if isinstance(expires_at, (int, float)) and expires_at > 0:
            delta = int(expires_at - time.time())
            if delta <= 0:
                return "已到期"
            if delta < 60:
                return f"剩余 {delta} 秒"
            if delta < 3600:
                return f"剩余 {delta // 60} 分钟"
            return f"剩余 {delta // 3600} 小时 {(delta % 3600) // 60} 分钟"
        return ""

    def _show_scope(self) -> None:
        grant = self._grant
        if grant is None:
            return
        scope = getattr(grant, "scope", None)
        menu = SurfaceMenu(self, theme=self._theme)
        def add(label: str, value: str) -> None:
            action = QAction(f"{label}：{value}" if value else f"{label}：—", menu)
            action.setEnabled(False)
            menu.addAction(action)
        add("应用身份", str(getattr(scope, "app_identity", "") or ""))
        add("窗口身份", str(getattr(scope, "window_identity", "") or ""))
        add("目标类别", str(getattr(scope, "goal_category", "") or ""))
        actions = sorted(str(a) for a in (getattr(scope, "actions", frozenset()) or ()))
        add("允许操作", "、".join(actions))
        resources = tuple(getattr(scope, "resources", ()) or ())
        add("资源范围", "、".join(str(r) for r in resources))
        add("授权编号", str(getattr(grant, "grant_id", "") or ""))
        add("策略版本", str(getattr(grant, "policy_version", "") or ""))
        add("状态", str(getattr(grant, "status", "") or ""))
        menu.popup(self.cursor().pos())

    def _on_revoke(self) -> None:
        # 无有效授权（含未授权/已过期/已撤销/等待审批）时绝不派发撤销。
        if not self._revoke.isEnabled() or self._pending_reason:
            return
        grant = self._grant
        if grant is None or str(getattr(grant, "status", "")) != "active":
            return
        grant_id = str(getattr(grant, "grant_id", "") or "")
        if not grant_id:
            return
        ok = False
        try:
            ok = bool(self._service.revoke(grant_id, reason="用户在任务工作台撤销"))
        except Exception:
            ok = False
        # 通知主 Agent（审计 / 持久化）；撤销本身已由服务执行，不要重复调用。
        self.revokeRequested.emit(grant_id)
        if ok:
            # 以服务返回的真实数据为准（不自行判定授权状态）。
            self.refresh()
        else:
            self._state.setText("撤销未生效")


class _Action:
    """工具栏动作（按钮 + 菜单项镜像，便于窄窗口 overflow）。"""

    def __init__(self, key: str, button: QToolButton, action: QAction,
                 hide_priority: int = 0):
        self.key = key
        self.button = button
        self.action = action
        #: 数字越小越先被收进 overflow 菜单（停止等危险操作排在最后）。
        self.hide_priority = hide_priority


class Workbench(QWidget):
    """任务工作台窗口。"""

    submitted = Signal(object)
    stopRequested = Signal()
    rejectionNotified = Signal(list)
    v3WorkbenchRequested = Signal()
    # 新增接线点（主 Agent 可选连接；不连接也不影响既有行为）
    navRequested = Signal(str)
    grantRevokeRequested = Signal(str)

    def __init__(self, *, theme: str = "dark", parent=None):
        super().__init__(parent)
        self._theme = theme
        self._c = palette(theme)
        self.setWindowTitle("Rivulet 工作台")
        self.resize(METRICS.workbench_w, METRICS.workbench_h)
        self.setMinimumSize(METRICS.workbench_min_w, METRICS.workbench_min_h)
        self._tasks: Dict[str, TaskSummary] = {}
        self._task_id = ""
        self._nav_collapsed = False
        self._stop_requested = False
        self._actions: List[_Action] = []
        self._chrome_installed = False

        root = QHBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(12)

        # ── 左侧导航 ───────────────────────────────────────────────
        nav = QFrame(self)
        self._nav = nav
        nav.setObjectName("Sidebar")
        nav.setFixedWidth(WORKBENCH_NAV_W)
        nav_l = QVBoxLayout(nav)
        nav_l.setContentsMargins(16, 20, 14, 16)
        nav_l.setSpacing(6)
        self._apply_nav_style()

        brand_row = QHBoxLayout()
        brand_row.setSpacing(8)
        # E 包品牌组件：与桌宠同形态的 Organic Flow 流动标识（24–28 DIP）
        from rivulet.desktop.orb import BrandOrbWidget
        self._brand_mark = BrandOrbWidget(state="idle", size=26, theme=self._theme, parent=nav)
        self._brand_mark.setToolTip("Rivulet")
        self._brand = QLabel("Rivulet", nav)
        self._brand.setObjectName("Title")
        brand_row.addWidget(self._brand_mark)
        brand_row.addWidget(self._brand)
        brand_row.addStretch(1)
        nav_l.addLayout(brand_row)
        nav_l.addSpacing(6)

        self._btn_new = QPushButton("＋ 新任务", nav)
        self._btn_new.setObjectName("Accent")
        self._btn_new.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_new.setToolTip("开始一个新任务（聚焦下方输入框）")
        self._btn_new.clicked.connect(self._on_new_task)
        nav_l.addWidget(self._btn_new)
        nav_l.addSpacing(10)

        self._nav_buttons: Dict[str, QPushButton] = {}
        for key, text, tip in NAV_ITEMS:
            btn = QPushButton(text, nav)
            btn.setObjectName("NavItem")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(tip)
            btn.clicked.connect(lambda _checked=False, k=key: self._on_nav(k))
            self._nav_buttons[key] = btn
            nav_l.addWidget(btn)
        self._nav_buttons["workbench"].setChecked(True)

        nav_l.addSpacing(10)
        section = QLabel("任务", nav)
        section.setObjectName("Muted")
        nav_l.addWidget(section)
        self._btn_v3 = QPushButton("长期任务 (V3)", nav)
        self._btn_v3.setObjectName("NavItem")
        self._btn_v3.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_v3.setToolTip("打开长期任务工作台")
        self._btn_v3.clicked.connect(self.v3WorkbenchRequested.emit)
        nav_l.addWidget(self._btn_v3)

        self._task_list = QListWidget(nav)
        self._apply_list_style()
        self._task_list.currentItemChanged.connect(self._on_select_task)
        nav_l.addWidget(self._task_list, 1)
        root.addWidget(nav)

        # ── 右侧主区 ───────────────────────────────────────────────
        holder = QWidget(self)
        content = QVBoxLayout(holder)
        content.setContentsMargins(METRICS.page_margin, METRICS.page_margin,
                                   METRICS.page_margin, METRICS.page_margin)
        content.setSpacing(METRICS.group_spacing)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self._nav_toggle = QToolButton()
        self._nav_toggle.setObjectName("NavToggle")
        self._nav_toggle.setIcon(_paint_icon("menu", self._c["text_secondary"]))
        self._nav_toggle.setIconSize(QSize(16, 16))
        self._nav_toggle.setFixedSize(34, 34)
        self._nav_toggle.setToolTip("收起导航")
        self._nav_toggle.clicked.connect(self.toggle_nav)
        title_row.addWidget(self._nav_toggle)
        self._title = QLabel("选择或发起一个任务", holder)
        self._title.setWordWrap(True)
        self._title.setStyleSheet(
            f"color: {self._c['text_primary']}; font-size: 24px; font-weight: 600;"
            f" background: transparent;")
        title_row.addWidget(self._title, 1)
        # 紧凑图标工具栏：按钮直接排在标题行右侧（标题 stretch 让按钮靠右）
        self._toolbar = title_row
        self._build_toolbar()
        content.addLayout(title_row)

        self._subtitle = QLabel("", holder)
        self._subtitle.setObjectName("Muted")
        self._subtitle.setStyleSheet(
            f"color: {self._c['text_muted']}; font-size: 12px; background: transparent;")
        content.addWidget(self._subtitle)

        self._timeline = TimelineView(theme=theme, parent=holder)
        content.addWidget(self._timeline, 1)

        self._grant_bar = GrantStatusBar(theme=theme, parent=holder)
        self._grant_bar.revokeRequested.connect(self.grantRevokeRequested.emit)
        content.addWidget(self._grant_bar)

        # 底部固定输入与控制区
        bottom = QFrame(holder)
        self._bottom = bottom
        bl = QVBoxLayout(bottom)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(6)
        self._composer = AttachmentComposer(theme=theme, parent=bottom)
        self._composer.rejected.connect(lambda bad: self._append_rejections(bad))
        self._composer.set_compact(True)
        self._input_frame = QFrame(bottom)
        self._input_frame.setObjectName("Composer")
        row = QHBoxLayout(self._input_frame)
        row.setContentsMargins(6, 4, 6, 4)
        row.setSpacing(4)
        self._attach_btn = QToolButton(self._input_frame)
        self._attach_btn.setIcon(_paint_icon("attach", self._c["text_muted"]))
        self._attach_btn.setIconSize(QSize(16, 16))
        self._attach_btn.setFixedSize(34, 34)
        self._attach_btn.setToolTip("添加附件（也可直接把文件拖进来）")
        self._attach_btn.clicked.connect(self._composer.open_dialog)
        self._input = QLineEdit(self._input_frame)
        self._input.setPlaceholderText("补充任务要求…")
        self._input.setFrame(False)
        self._input.returnPressed.connect(self._submit)
        self._send = QToolButton(self._input_frame)
        self._send.setText("↑")
        self._send.setObjectName("SendButton")
        self._send.setFixedSize(34, 34)
        self._send.setToolTip("发送补充要求（Enter）")
        self._send.setAccessibleName("发送任务")
        self._send.clicked.connect(self._submit)
        self._input.textChanged.connect(self._sync_submit_enabled)
        self._composer.changed.connect(self._sync_submit_enabled)
        self._sync_submit_enabled()
        row.addWidget(self._attach_btn)
        row.addWidget(self._input, 1)
        row.addWidget(self._send)
        self._composer.attach_input_widget(self._input_frame)
        bl.addWidget(self._composer)
        self._submit_status = QLabel("", bottom)
        self._submit_status.setWordWrap(True)
        self._submit_status.setTextFormat(Qt.TextFormat.PlainText)
        self._submit_status.setObjectName("Muted")
        self._submit_status.setStyleSheet("background: transparent;")
        bl.addWidget(self._submit_status)
        content.addWidget(bottom)
        root.addWidget(holder, 1)

        self._apply_composer_style()
        self._sync_stop_state()
        self._update_toolbar_overflow()
        # 纯背景柔和阴影层：不承载文字，避免 QGraphicsDropShadowEffect 模糊输入文本。
        self._composer_shadow = apply_card_shadow(self._input_frame, theme, level=1)
        self._grant_shadow = apply_card_shadow(self._grant_bar, theme, level=1)
        self._install_chrome()

    def _install_chrome(self) -> None:
        """A 包 chrome 可用时接管自绘外框；旧树保持静默兼容。"""
        try:
            from importlib import import_module
            module = import_module("rivulet.desktop.windows.window_chrome")
            install_chrome = getattr(module, "install_chrome", None)
        except (ImportError, AttributeError):
            return
        if not callable(install_chrome):
            return
        try:
            install_chrome(self, "workbench", self._theme)
            self._chrome_installed = True
        except (ImportError, AttributeError):
            pass

    def _refresh_chrome_theme(self) -> None:
        try:
            from importlib import import_module
            module = import_module("rivulet.desktop.windows.window_chrome")
        except ImportError:
            return
        refresh = getattr(module, "set_theme", None)
        if not callable(refresh):
            return
        try:
            refresh(self._theme)
        except TypeError:
            refresh()

    # ── 工具栏 ──────────────────────────────────────────────────────
    def _make_action(self, key: str, text: str, icon_name: str, tooltip: str,
                     *, danger: bool = False, enabled: bool = True,
                     hide_priority: int = 0, slot=None) -> QAction:
        color = self._c["danger"] if danger else self._c["text_secondary"]
        icon = _paint_icon(icon_name, color)
        button = QToolButton(self)
        button.setIcon(icon)
        button.setIconSize(QSize(16, 16))
        button.setFixedSize(32, 32)
        button.setToolTip(tooltip)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setEnabled(enabled)
        if slot is not None:
            button.clicked.connect(slot)
        action = QAction(icon, text, self)
        action.setToolTip(tooltip)
        action.setEnabled(enabled)
        action.triggered.connect(lambda: button.click())
        self._actions.append(_Action(key, button, action, hide_priority))
        self._toolbar.addWidget(button)
        return action

    def _build_toolbar(self) -> None:
        self._make_action("copy", "复制", "copy", "复制活动内容",
                          hide_priority=4, slot=self._copy)
        self._make_action("export", "导出", "export", "导出完整活动与原始日志",
                          hide_priority=3, slot=self._export)
        self._make_action("artifacts", "打开产物", "artifacts",
                          "打开产物目录", hide_priority=2, slot=self._open_artifacts)
        self._make_action("pause", "暂停", "pause",
                          "后端暂无暂停能力，已禁用", hide_priority=1, enabled=False)
        self._make_action("stop", "停止", "stop",
                          "请求停止任务（收到终态后才显示已停止）",
                          danger=True, hide_priority=5, slot=self._on_stop_clicked)
        self._overflow = QToolButton(self)
        self._overflow.setText("⋯")
        self._overflow.setObjectName("Overflow")
        self._overflow.setFixedSize(32, 32)
        self._overflow.setToolTip("更多操作")
        self._overflow.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._overflow_menu = SurfaceMenu(self._overflow, theme=self._theme)
        self._overflow.setMenu(self._overflow_menu)
        self._overflow.hide()
        self._toolbar.addWidget(self._overflow)

    def _update_toolbar_overflow(self) -> None:
        """窄窗口时把次要动作收进 overflow 菜单（主要操作仍可达）。

        可用宽度由窗口宽度直接推导（不依赖布局回填），避免与布局互相打架：
        导航宽度 + 页面边距 + 折叠按钮 + 标题最小宽度 → 剩余给工具栏。
        """
        nav_w = 0 if self._nav_collapsed else WORKBENCH_NAV_W
        header_w = max(0, self.width() - nav_w - 2 * METRICS.page_margin)
        toggle_w = self._nav_toggle.width() + 8
        title_min = 180
        available = max(0, header_w - toggle_w - title_min)
        per = TOOLBAR_ITEM_W
        budget = max(0, available - per)  # 预留 overflow 按钮
        used = sum(per for _ in self._actions)
        hidden = False
        if used > budget:
            # 按「可隐藏优先级」从低到高收进菜单，停止等关键操作尽量留在外面
            for item in sorted(self._actions, key=lambda i: i.hide_priority):
                if used <= budget:
                    break
                item.button.hide()
                self._add_to_menu(item)
                used -= per
                hidden = True
        if not hidden:
            for item in self._actions:
                item.button.show()
                self._remove_from_menu(item)
        self._overflow.setVisible(hidden)

    def _add_to_menu(self, item: _Action) -> None:
        if item.action not in self._overflow_menu.actions():
            self._overflow_menu.addAction(item.action)

    def _remove_from_menu(self, item: _Action) -> None:
        self._overflow_menu.removeAction(item.action)

    def _sync_action_state(self, key: str, *, enabled: bool, tooltip: str = "") -> None:
        for item in self._actions:
            if item.key != key:
                continue
            item.button.setEnabled(enabled)
            item.action.setEnabled(enabled)
            if tooltip:
                item.button.setToolTip(tooltip)
                item.action.setToolTip(tooltip)

    # ── 导航 ────────────────────────────────────────────────────────
    def _on_nav(self, key: str) -> None:
        # 当前页高亮始终跟随「任务工作台」，其它项只是接线点。
        for name, btn in self._nav_buttons.items():
            btn.setChecked(name == "workbench")
        if key == "workbench":
            return
        self.navRequested.emit(key)

    def _on_new_task(self) -> None:
        self.navRequested.emit("new_task")
        self._input.clear()
        self._input.setFocus()

    def focus_composer(self):
        self._input.setFocus()

    def show_task_history(self):
        self._task_list.setFocus()
        if self._task_list.count() and self._task_list.currentRow() < 0:
            self._task_list.setCurrentRow(0)
        if not self._task_list.count():
            self._title.setText("暂无任务历史")
            self._subtitle.setText("完成任务后可在这里查看活动记录")

    def toggle_nav(self) -> None:
        """收起 / 展开左侧导航。"""
        self._nav_collapsed = not self._nav_collapsed
        self._nav.setVisible(not self._nav_collapsed)
        self._nav_toggle.setToolTip("展开导航" if self._nav_collapsed else "收起导航")
        self._update_toolbar_overflow()

    # ── 数据入口（向后兼容签名不变）────────────────────────────────
    def set_tasks(self, tasks: List[TaskSummary]) -> None:
        self._tasks = {t.task_id: t for t in tasks}
        cur = self._task_list.currentItem()
        selected = cur.data(Qt.ItemDataRole.UserRole) if cur else None
        self._task_list.blockSignals(True)
        self._task_list.clear()
        for t in tasks:
            label = f"{t.title[:24]} · {t.status}"
            item = QListWidgetItem(label)
            item.setSizeHint(QSize(0, METRICS.workbench_row_h))
            item.setToolTip(f"{t.title} · {t.status}")
            item.setData(Qt.ItemDataRole.UserRole, t.task_id)
            self._task_list.addItem(item)
            if t.task_id == selected:
                self._task_list.setCurrentItem(item)
        self._task_list.blockSignals(False)
        if self._task_list.currentItem() is None and self._task_list.count():
            self._task_list.setCurrentRow(0)
        elif self._task_list.currentItem() is not None:
            self._on_select_task(self._task_list.currentItem(), None)

    def on_event(self, ev: ViewEvent) -> None:
        self._timeline.append_event(ev)
        tid = ev.task_id
        if tid in self._tasks:
            self._apply_task_summary(tid)
        self._sync_approval_state()
        self._sync_stop_state()
        self._sync_brand_state()

    def set_theme(self, theme: str) -> None:
        """主题切换无需重启：同步色板与内联样式。"""
        self._theme = theme
        self._c = palette(theme)
        self._overflow_menu.set_theme(theme)
        self._apply_nav_style()
        self._apply_list_style()
        self._apply_composer_style()
        self._nav_toggle.setIcon(_paint_icon("menu", self._c["text_secondary"]))
        self._attach_btn.setIcon(_paint_icon("attach", self._c["text_muted"]))
        for item in self._actions:
            color = self._c["danger"] if item.key == "stop" else self._c["text_secondary"]
            icon_name = {"copy": "copy", "export": "export", "artifacts": "artifacts",
                         "pause": "pause", "stop": "stop"}.get(item.key, "copy")
            icon = _paint_icon(icon_name, color)
            item.button.setIcon(icon)
            item.action.setIcon(icon)
        self._timeline.set_theme(theme)
        self._composer.set_theme(theme)
        self._grant_bar.set_theme(theme)
        self._brand_mark.set_theme(theme)
        self._sync_brand_state()
        self._title.setStyleSheet(
            f"color: {self._c['text_primary']}; font-size: 22px; font-weight: 600;"
            f" background: transparent;")
        self._subtitle.setStyleSheet(
            f"color: {self._c['text_muted']}; font-size: 12px; background: transparent;")
        self._apply_task_summary(self._task_id)
        if hasattr(self, "_composer_shadow"):
            self._composer_shadow.set_theme(theme, level=1)
            self._grant_shadow.set_theme(theme, level=1)
        self._refresh_chrome_theme()
        self.update()

    def set_submit_status(self, text: str, *, accepted: bool = False) -> None:
        self._submit_status.setText(text)
        if accepted:
            self._input.clear()
            self._composer.clear()

    def set_submitting(self, value: bool):
        self._submitting = bool(value)
        self._input.setEnabled(not self._submitting)
        self._composer.setEnabled(not self._submitting)
        self._sync_submit_enabled()

    # ── 授权 ────────────────────────────────────────────────────────
    def set_grant_service(self, service) -> None:
        """注入真实 grant 服务（C 包 `TaskGrantService`）。"""
        self._grant_bar.set_grant_service(service)

    def set_grants(self, grants: Sequence[object]) -> None:
        """直接给定授权列表（主 Agent 从 C 的服务取数后回填）。"""
        self._grant_bar.set_grants(grants, task_id=self._task_id)
        self._apply_task_summary(self._task_id)

    def refresh_grants(self) -> None:
        self._grant_bar.refresh()
        self._apply_task_summary(self._task_id)

    def grant_status_text(self) -> str:
        return self._grant_bar.status_text()

    # ── 内部：任务与状态 ────────────────────────────────────────────
    def _on_select_task(self, cur, prev) -> None:
        if cur is None:
            self._task_id = ""
            self._timeline.set_task("")
            self._grant_bar.set_task("")
            return
        tid = cur.data(Qt.ItemDataRole.UserRole)
        self._task_id = tid
        self._timeline.set_task(tid)
        self._grant_bar.set_task(tid)
        self._stop_requested = False
        self._apply_task_summary(tid)
        self._sync_stop_state()

    def _apply_task_summary(self, task_id: str) -> None:
        t = self._tasks.get(task_id)
        if t is None:
            self._title.setText("选择或发起一个任务")
            self._subtitle.setText(self._grant_bar.summary_label())
            return
        self._title.setText(t.title)
        self._subtitle.setText(
            f"{self._task_status_label(t.status)} · {self._grant_bar.summary_label()}")

    @staticmethod
    def _task_status_label(status: str) -> str:
        return {
            "running": "正在执行", "acting": "正在执行", "thinking": "正在执行",
            "done": "已完成", "ok": "已完成", "error": "执行失败",
            "stopped": "已停止", "unverified": "未经验证", "queued": "排队中",
            "pending": "排队中", "idle": "待命",
        }.get(str(status), str(status))

    def _sync_approval_state(self) -> None:
        pending = [c for c in self._timeline.cards()
                   if c.kind == KIND_APPROVAL and c.status == STATUS_RUNNING]
        if pending:
            card = pending[-1]
            self._grant_bar.set_pending_approval(card.detail or card.summary)
        else:
            self._grant_bar.set_pending_approval("")

    def _terminal_ids(self) -> set:
        return {tid for tid, t in self._tasks.items()
                if t.status in ("done", "stopped", "unverified", "error")}

    def _sync_stop_state(self) -> None:
        tid = self._task_id
        t = self._tasks.get(tid)
        running = bool(t) and tid not in self._terminal_ids()
        if self._stop_requested and running:
            self._sync_action_state(
                "stop", enabled=False,
                tooltip="已请求停止，等待任务终态（收到终态后才显示已停止）")
        elif running:
            self._sync_action_state(
                "stop", enabled=True,
                tooltip="请求停止任务（收到终态后才显示已停止）")
        else:
            self._sync_action_state(
                "stop", enabled=False,
                tooltip="没有正在运行的任务可停止" if not t else "任务已结束，无法停止")
        self._sync_action_state(
            "pause", enabled=False, tooltip="后端暂无暂停能力，已禁用")
        artifacts = self._artifacts_dir()
        self._sync_action_state(
            "artifacts", enabled=artifacts.is_dir(),
            tooltip="打开产物目录" if artifacts.is_dir() else "尚无产物目录")

    def _artifacts_dir(self) -> Path:
        try:
            from rivulet.paths import resolve_workspace_dir
            return Path(resolve_workspace_dir()) / "desktop" / "artifacts"
        except Exception:
            return Path(".")

    def _on_stop_clicked(self) -> None:
        """停止是**请求**：收到终态后才显示已停止（原确认机制保持不变）。"""
        self._stop_requested = True
        self.stopRequested.emit()
        self._sync_stop_state()

    # ── 提交 ────────────────────────────────────────────────────────
    def _sync_submit_enabled(self, *_args) -> None:
        self._send.setEnabled(not getattr(self, "_submitting", False) and
                              bool(self._input.text().strip() or self._composer.records()))

    def _submit(self) -> None:
        if getattr(self, "_submitting", False):
            return
        text = self._input.text().strip()
        records = self._composer.records()
        if not text and not records:
            return
        self.submitted.emit(TaskDraft(text=text, attachments=tuple(records), mode="stream"))

    def _append_rejections(self, bad) -> None:
        for name, reason in bad:
            self.rejectionNotified.emit([(name, reason)])

    # ── 复制 / 导出 / 产物 ──────────────────────────────────────────
    def _copy(self) -> None:
        QApplication.clipboard().setText(self._timeline.export_text())

    def _export(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "导出活动", "rivulet-activity.txt",
                                              "Text (*.txt)")
        if not path:
            return
        activity = self._timeline.export_text()
        raw = self._timeline.export_raw_text()
        body = activity if not raw else f"{activity}\n\n── 原始日志 ──\n{raw}"
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(body)
        except OSError:
            pass

    def _open_artifacts(self) -> None:
        directory = self._artifacts_dir()
        if not directory.is_dir():
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    # ── 样式 ────────────────────────────────────────────────────────
    def _apply_nav_style(self) -> None:
        c = self._c
        name = "light" if self._theme == "light" else "dark"
        rail_bg = qt_gradient(165, c["surface_secondary"], rgba(c["surface"], 0.82))
        self._nav.setStyleSheet(
            f"QFrame#Sidebar {{ background: {rail_bg};"
            f" border: 1px solid {c['decorative_border']}; border-radius: 18px; }}"
            f"QPushButton#NavItem {{ background: transparent; border: none;"
            f" border-radius: {METRICS.radius_chip}px; padding: 8px 10px;"
            f" min-height: {METRICS.workbench_row_h}px;"
            f" color: {c['text_primary']}; font-size: 14px; text-align: left; }}"
            f"QPushButton#NavItem:hover {{ background: {c['surface_hover']}; }}"
            f"QPushButton#NavItem:checked {{ background: {c['surface']}; color: {c['accent']}; }}"
            f"QPushButton#NavItem:focus {{ border: {METRICS.focus_width}px solid {c['focus_ring']}; }}"
            f"QPushButton#Accent {{ background: {c['accent_fill']}; border: none;"
            f" border-radius: {METRICS.radius_button}px; padding: 9px 10px;"
            f" color: {c['accent_on']}; font-size: 14px; font-weight: 600; }}"
            f"QPushButton#Accent:hover {{ background: {c['accent_fill_hover']}; }}"
            f"QPushButton#Accent:focus {{ border: {METRICS.focus_width}px solid {c['focus_ring']}; }}"
            f"QLabel#Title {{ color: {c['text_primary']}; font-size: 20px; font-weight: 600; background: transparent; }}"
            f"QLabel#Muted {{ color: {c['text_muted']}; font-size: 12px; background: transparent; }}"
        )

    def _sync_brand_state(self) -> None:
        """品牌标识绑定真实活动状态；无活动显示 idle，不伪造多任务状态。"""
        from rivulet.desktop.orb import brand_state_from_projection
        state = "idle"
        try:
            cards = self._timeline.cards(self._task_id)
            running = [c for c in cards if not c.terminal]
            if running:
                state = brand_state_from_projection(running[-1])
            elif cards:
                state = brand_state_from_projection(cards[-1])
        except Exception:
            state = "idle"
        self._brand_mark.set_state(state)

    def _apply_list_style(self) -> None:
        c = self._c
        self._task_list.setStyleSheet(
            f"QListWidget {{ background: transparent; border: none; outline: none; }}"
            f"QListWidget::item {{ min-height: {METRICS.workbench_row_h}px; padding: 0 8px; "
            f"border-radius: {METRICS.radius_chip}px; color: {c['text']}; }}"
            f"QListWidget::item:hover {{ background: {c['surface']}; }}"
            f"QListWidget::item:selected {{ background: {c['surface']}; color: {c['accent']}; }}"
        )

    def _apply_composer_style(self) -> None:
        c = self._c
        name = "light" if self._theme == "light" else "dark"
        self._input_frame.setStyleSheet(
            f"QFrame#Composer {{ background: {panel_gradient(name, 1)};"
            f" border: 1px solid {c['decorative_border']};"
            f" border-radius: {METRICS.radius_input}px; }}"
            f"QLineEdit {{ background: transparent; border: none; color: {c['text']};"
            f" font-size: 14px; padding: 4px 2px; }}"
            f"QLineEdit:focus {{ border: {METRICS.focus_width}px solid {c['focus_ring']};"
            f" border-radius: {METRICS.radius_chip}px; }}"
            f"QToolButton {{ background: transparent; border: none; }}"
            f"QToolButton:focus {{ border: {METRICS.focus_width}px solid {c['focus_ring']}; }}"
            f"QToolButton#SendButton {{ background: {c['accent_fill']}; border: none;"
            f" border-radius: 17px; color: {c['accent_on']}; font-size: 15px; }}"
            f"QToolButton#SendButton:hover {{ background: {c['accent_fill_hover']}; }}"
            f"QToolButton#SendButton:disabled {{ background: {c['accent_soft']};"
            f" color: {c['text_muted']}; }}"
        )

    # ── 事件 ────────────────────────────────────────────────────────
    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._update_toolbar_overflow()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._update_toolbar_overflow()
