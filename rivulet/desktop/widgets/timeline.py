"""任务工作台活动视图（Jade Glass G1.1 · D 包）。

设计要点：
- **卡片模式**：把既有 `ViewEvent` 流投影成活动卡片列表（`ActivityProjection`），
  替代旧版「原始时间线」；原始日志**默认折叠**，可随时展开；
- **增量更新**：高频事件用 40–80ms 的 `QTimer` 节流合并，避免逐事件重排布局；
- **自动滚动**：仅当用户接近底部时跟随；用户向上阅读时保持当前位置；
- **任务隔离**：切换任务只显示该任务的卡片与日志，旧任务状态不会串流；
- **主题一致**：卡片走 A 包 Token（surface / 语义状态色），深浅主题都不留旧色。

向后兼容：保留 `TimelineView` 类名与 `append_event(ev)` / `append_raw(raw)` /
`export_text()` 三个公开方法，签名不变。
"""
from __future__ import annotations

from html import escape
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QScrollArea,
    QStackedWidget, QVBoxLayout, QWidget,
)

from rivulet.desktop.activity_projection import (
    KIND_APPROVAL, STATUS_DONE, STATUS_FAILED, STATUS_REJECTED, STATUS_RUNNING,
    ActivityProjection, ActivityProjector,
)
from rivulet.desktop.materials import apply_card_shadow
from rivulet.desktop.models import ViewEvent
from rivulet.desktop.theme import METRICS, palette, qt_gradient

#: 高频事件节流合并间隔（毫秒，契约要求 40–80ms）。
FLUSH_MS = 60
#: 原始日志最多保留的条目数（超出由 journal 持久化，界面只留可读窗口）。
MAX_VISIBLE_ROWS = 600
#: 活动卡片之间的间距（DIP）。
CARD_GAP = 12


class _StatusDot(QWidget):
    """卡片左侧状态圆点（成功=绿 / 进行中=琥珀 / 失败与拒绝=红）。"""

    def __init__(self, theme: str = "dark", parent=None):
        super().__init__(parent)
        self._theme = theme
        self._color = palette(theme)["muted"]
        self.setFixedSize(10, 10)

    def set_color(self, color: str) -> None:
        self._color = color
        self.update()

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(self._color))
        painter.drawEllipse(self.rect())
        painter.end()


class ActivityCard(QFrame):
    """单张活动卡片：左侧状态圆点 + 文字标题（+ 失败原因）+ 右侧状态文字。"""

    def __init__(self, projection: ActivityProjection, *, theme: str = "dark", parent=None):
        super().__init__(parent)
        self._theme = theme
        self._c = palette(theme)
        self._projection_kind = ""
        self._projection_status = ""
        self.setObjectName("ActivityCard")
        self._dot = _StatusDot(theme, self)
        self._title = QLabel(self)
        self._title.setWordWrap(True)
        self._title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._detail = QLabel(self)
        self._detail.setWordWrap(True)
        self._detail.setObjectName("Muted")
        self._detail.hide()
        self._status = QLabel(self)
        self._status.setObjectName("Muted")
        self._status.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        column = QVBoxLayout()
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(2)
        column.addWidget(self._title)
        column.addWidget(self._detail)

        row = QHBoxLayout(self)
        row.setContentsMargins(14, 10, 14, 10)
        row.setSpacing(12)
        row.addWidget(self._dot, 0, Qt.AlignmentFlag.AlignTop)
        row.addLayout(column, 1)
        row.addWidget(self._status, 0, Qt.AlignmentFlag.AlignTop)
        self.update_projection(projection)
        self._apply_style()
        # 纯背景柔和阴影：卡片本身只用浅色差 + 装饰线 + 细白边光，默认无粗边框。
        self._shadow = apply_card_shadow(self, theme, level=1) if self.parent() else None

    # ── 样式 ────────────────────────────────────────────────────────
    def _apply_style(self) -> None:
        c = self._c
        name = "light" if self._theme == "light" else "dark"
        gradient = qt_gradient(165, c["surface"], c["surface_secondary"])
        self.setStyleSheet(
            f"QFrame#ActivityCard {{ background: {gradient}; "
            f"color: {c['text']};"
            f" border: 1px solid {c['decorative_border']};"
            f" border-radius: {METRICS.radius_panel}px; }}"
            f"QLabel {{ color: {c['text']}; font-size: 14px; background: transparent; }}"
            f"QLabel#Muted {{ color: {c['muted']}; font-size: 12px; background: transparent; }}"
        )

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._c = palette(theme)
        self._dot.set_color(self._status_color())
        self._apply_style()
        if getattr(self, "_shadow", None) is not None:
            self._shadow.set_theme(theme, level=1)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        if getattr(self, "_shadow", None) is not None:
            self._shadow.sync_geometry()

    def _status_color(self) -> str:
        c = self._c
        if self._projection_kind == KIND_APPROVAL and self._projection_status == STATUS_RUNNING:
            return c["warning"]
        if self._projection_status == STATUS_DONE:
            return c["success"]
        if self._projection_status == STATUS_RUNNING:
            return c["warning"]
        if self._projection_status in (STATUS_FAILED, STATUS_REJECTED):
            return c["danger"]
        return c["muted"]

    # ── 数据 ────────────────────────────────────────────────────────
    def update_projection(self, projection: ActivityProjection) -> None:
        self._projection_kind = projection.kind
        self._projection_status = projection.status
        self._title.setText(projection.display_summary)
        self._status.setText(projection.label)
        detail = projection.detail if projection.status in (
            STATUS_FAILED, STATUS_REJECTED) else ""
        if detail:
            self._detail.setText(detail)
            self._detail.show()
        else:
            self._detail.clear()
            self._detail.hide()
        self._dot.set_color(self._status_color())
        self._status.setStyleSheet(f"color: {self._status_color()};")


class TimelineView(QWidget):
    """活动卡片视图 + 可折叠原始日志（向后兼容 `TimelineView` 名称与 API）。"""

    def __init__(self, *, theme: str = "dark", parent=None):
        super().__init__(parent)
        self._theme = theme
        self._c = palette(theme)
        self.setObjectName("Panel")

        self._projector = ActivityProjector()
        self._card_widgets: Dict[str, ActivityCard] = {}
        self._pending: Dict[str, ActivityProjection] = {}
        self._task_id = ""
        self._auto_scroll = True
        self._raw_visible = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        head = QHBoxLayout()
        head.setContentsMargins(2, 0, 2, 0)
        self._head_label = QLabel("活动")
        self._head_label.setObjectName("Muted")
        self._head_label.setStyleSheet("background: transparent;")
        head.addWidget(self._head_label)
        head.addStretch(1)
        self._raw_toggle = QPushButton("原始日志")
        self._raw_toggle.setCheckable(True)
        self._raw_toggle.setChecked(False)
        self._raw_toggle.setToolTip("展开原始事件日志（默认折叠）")
        self._raw_toggle.setFixedHeight(32)
        self._raw_toggle.toggled.connect(self.set_raw_visible)
        head.addWidget(self._raw_toggle)
        root.addLayout(head)

        self._cards_scroll = QScrollArea(self)
        self._cards_scroll.setObjectName("TimelineScroll")
        self._cards_scroll.viewport().setObjectName("TimelineViewport")
        self._cards_scroll.setWidgetResizable(True)
        self._cards_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._cards_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._cards_host = QWidget(self._cards_scroll)
        self._cards_host.setObjectName("TimelineHost")
        self.setStyleSheet("""
            QWidget#Panel, QScrollArea#TimelineScroll,
            QWidget#TimelineViewport, QWidget#TimelineHost {
                background: transparent;
                border: none;
            }
        """)
        self._cards_layout = QVBoxLayout(self._cards_host)
        self._cards_layout.setContentsMargins(0, 0, 6, 0)
        self._cards_layout.setSpacing(CARD_GAP)
        self._empty = QLabel("任务开始后，执行活动与工具调用将在这里显示", self._cards_host)
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty.setStyleSheet(f"background: transparent; color: {self._c['muted']}; padding: 32px 8px;")
        self._cards_layout.addWidget(self._empty)
        self._cards_layout.addStretch(1)
        self._cards_scroll.setWidget(self._cards_host)
        root.addWidget(self._cards_scroll, 1)

        # 原始日志（默认折叠）
        self._raw_stack = QStackedWidget(self)
        self._raw_stack.setMaximumHeight(240)
        self._raw_stack.hide()
        self._raw_editors: Dict[str, QPlainTextEdit] = {}
        self._raw_blank = QPlainTextEdit(self._raw_stack)
        self._raw_blank.setReadOnly(True)
        self._raw_blank.setMaximumBlockCount(MAX_VISIBLE_ROWS)
        self._raw_stack.addWidget(self._raw_blank)
        root.addWidget(self._raw_stack)

        # 高频事件节流合并
        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.setInterval(FLUSH_MS)
        self._flush_timer.timeout.connect(self._flush)

        # 兼容旧版：token 缓冲 + 45ms 合并
        self._token_buf: List[str] = []
        self._token_label: Optional[QLabel] = None
        self._token_timer = QTimer(self)
        self._token_timer.setSingleShot(True)
        self._token_timer.setInterval(45)
        self._token_timer.timeout.connect(self._flush_tokens)

        sb = self._cards_scroll.verticalScrollBar()
        sb.valueChanged.connect(self._on_scroll)

    # ── 公开 API（向后兼容）──────────────────────────────────────────
    def append_event(self, ev: ViewEvent) -> None:
        """并入一个视图事件：更新活动卡片（节流）+ 追加原始日志。"""
        if not isinstance(ev, ViewEvent):
            return
        if str(ev.type) == "token":
            self._token_buf.append(str(ev.payload.get("delta", "")))
            if not self._token_timer.isActive():
                self._token_timer.start()
            return
        self._append_raw(ev)
        changed = self._projector.ingest(ev)
        if not changed:
            return
        for card in changed:
            self._pending[card.event_id] = card
        if not self._flush_timer.isActive():
            self._flush_timer.start()

    def append_raw(self, raw: dict) -> None:
        """并入原始运行时事件字典（兼容旧调用方）。"""
        self.append_event(ViewEvent.from_runtime(raw))

    def export_text(self) -> str:
        """导出活动卡片文本（与界面展示一致）。"""
        return self._projector.export_text(self._task_id)

    def export_raw_text(self) -> str:
        """导出原始事件日志文本。"""
        editor = self._raw_editors.get(self._task_id)
        if editor is not None:
            return editor.toPlainText()
        return self._raw_blank.toPlainText()

    def cards(self, task_id: str = "") -> List[ActivityProjection]:
        """当前投影的卡片列表（测试与导出使用）。"""
        return self._projector.cards(task_id or self._task_id)

    def set_task(self, task_id: str) -> None:
        """切换当前任务：只显示该任务的卡片与日志，旧任务状态不串流。"""
        task_id = task_id or ""
        if task_id == self._task_id:
            return
        self._task_id = task_id
        self._auto_scroll = True
        self._rebuild_cards()
        self._rebuild_raw()

    def set_raw_visible(self, visible: bool) -> None:
        """展开/折叠原始日志。"""
        self._raw_visible = bool(visible)
        self._raw_stack.setVisible(self._raw_visible)
        self._raw_toggle.setChecked(self._raw_visible)
        if self._raw_visible:
            self._rebuild_raw()

    def raw_visible(self) -> bool:
        return self._raw_visible

    def flush(self) -> None:
        """立即把待刷新卡片渲染出来（导出/测试用，不等节流窗口）。"""
        self._flush_timer.stop()
        self._flush()

    def set_theme(self, theme: str) -> None:
        """主题切换：同步卡片配色，不留旧色。"""
        self._theme = theme
        self._c = palette(theme)
        self._empty.setStyleSheet(f"background: transparent; color: {self._c['muted']}; padding: 32px 8px;")
        for widget in self._card_widgets.values():
            widget.set_theme(theme)
        for editor in self._raw_editors.values():
            editor.setStyleSheet(self._raw_style())

    # ── 内部：节流刷新 ───────────────────────────────────────────────
    def _flush(self) -> None:
        if not self._pending:
            return
        pending, self._pending = self._pending, {}
        for card in pending.values():
            self._render_card(card)
        if self._auto_scroll:
            QTimer.singleShot(0, self._scroll_bottom)

    def _render_card(self, card: ActivityProjection) -> None:
        if self._task_id and card.task_id != self._task_id:
            return
        self._empty.hide()
        widget = self._card_widgets.get(card.event_id)
        if widget is None:
            widget = ActivityCard(card, theme=self._theme, parent=self._cards_host)
            self._card_widgets[card.event_id] = widget
            self._cards_layout.insertWidget(self._cards_layout.count() - 1, widget)
        else:
            widget.update_projection(card)

    def _rebuild_cards(self) -> None:
        for widget in self._card_widgets.values():
            shadow = getattr(widget, "_shadow", None)
            if shadow is not None:
                shadow.deleteLater()
            widget.setParent(None)
            widget.deleteLater()
        self._card_widgets.clear()
        self._empty.show()
        for card in self._projector.cards(self._task_id):
            self._render_card(card)
        if self._auto_scroll:
            QTimer.singleShot(0, self._scroll_bottom)

    def _rebuild_raw(self) -> None:
        editor = self._raw_editor()
        self._raw_stack.setCurrentWidget(editor)

    # ── 内部：滚动 ───────────────────────────────────────────────────
    def _on_scroll(self, value: int) -> None:
        sb = self._cards_scroll.verticalScrollBar()
        self._auto_scroll = sb.maximum() - value <= 24

    def _scroll_bottom(self) -> None:
        sb = self._cards_scroll.verticalScrollBar()
        sb.setValue(sb.maximum())

    # ── 内部：原始日志 ───────────────────────────────────────────────
    def _raw_style(self) -> str:
        c = self._c
        return (
            f"QPlainTextEdit {{ background: {c['surface']}; color: {c['text']};"
            f" border: 1px solid {c['decorative_border']};"
            f" border-radius: {METRICS.radius_panel}px;"
            f" padding: 6px; font-size: 12px; }}"
        )

    def _raw_editor(self) -> QPlainTextEdit:
        if self._task_id not in self._raw_editors:
            editor = QPlainTextEdit(self._raw_stack)
            editor.setReadOnly(True)
            editor.setMaximumBlockCount(MAX_VISIBLE_ROWS)
            editor.setStyleSheet(self._raw_style())
            self._raw_editors[self._task_id] = editor
            self._raw_stack.addWidget(editor)
        return self._raw_editors[self._task_id]

    def _append_raw(self, ev: ViewEvent) -> None:
        p = ev.payload
        t = ev.type
        entry: Optional[Tuple[str, str]] = None
        if t in ("state", "task.submitted"):
            entry = (f"[{state_label(p.get('state', t))}]", "muted")
        elif t == "action":
            entry = (f"> {p.get('raw', '')}", "warning")
        elif t == "action.result":
            ok = p.get("ok")
            mark = "OK" if ok else "FAIL"
            entry = (f"    -> {mark} {p.get('action', '')} {p.get('detail', '')}",
                     "accent" if ok else "error")
        elif t == "action.rejected":
            entry = (f"    -> 拒绝执行 {p.get('reason', '')} (frame#{p.get('frame_id', 0)})",
                     "error")
        elif t == "say":
            entry = (f"[输出] {p.get('text', '')}", "text")
        elif t == "reflect":
            entry = (f"[反思] {p.get('decision', '')}", "thinking")
        elif t == "task.done":
            entry = (f"[结束] [{p.get('status', 'done')}] {p.get('summary', '')} "
                     f"(steps={p.get('steps', 0)}, {p.get('elapsed', 0)}s)", "accent")
        elif t in ("task.unverified", "task.error", "task.stopped"):
            entry = (f"[异常] {t}: {p.get('summary', '')}", "error")
        elif t == "parse.error":
            entry = (f"[异常] {p.get('error', '')} :: {p.get('line', '')}", "error")
        elif t == "attachment.rejected":
            entry = (f"[异常] 附件拒绝 {p.get('name', '')}: {p.get('reason', '')}", "error")
        elif t.startswith("frame"):
            entry = (f"[帧] frame#{p.get('seq', 0)} {p.get('width', 0)}x{p.get('height', 0)}",
                     "muted")
        if entry is None:
            return
        self._append_raw_entry(entry[0], entry[1])

    def _append_raw_entry(self, text: str, color_key: str) -> None:
        editor = self._raw_editor()
        color = self._c.get(color_key, self._c["text"])
        editor.appendHtml(f'<span style="color:{color};">{escape(text)}</span>')

    def _flush_tokens(self) -> None:
        if not self._token_buf:
            return
        text = "".join(self._token_buf)
        self._token_buf.clear()
        self._append_raw_entry(f"[输出] {text}", "text")


def state_label(s: str) -> str:
    """运行时状态 → 中文标签（与旧版一致，避免调用方破坏）。"""
    return {
        "idle": "待命", "observing": "观察中", "thinking": "思考中",
        "acting": "执行中", "approval": "待审批", "stopping": "正在停止",
        "done": "完成", "error": "出错", "unverified": "未经验证",
    }.get(str(s), str(s))
