"""V3 长期任务工作台（第11章）：收件箱/长期任务/运行记录/工作流/记忆/设置。

- 仅依赖 IPC DTO（不创建执行 runtime / Journal）；所有命令经 ``commandRequested``
  信号交由 daemon 侧 /v3/* 处理；
- 任务卡显示状态、下一触发、最近 Run、预算、授权范围；支持暂停/恢复/取消/证据/打开画布；
- 审批明确动作、目标、数据、目的地、有效期；默认拒绝，不使用诱导按钮；
- 未安装画布时「打开画布」显示安装提示，Qt 其余功能不受影响。
"""
from __future__ import annotations

from typing import Dict, List, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton,
    QStackedWidget, QTextEdit, QVBoxLayout, QWidget,
)

from rivulet.desktop.theme import METRICS, palette

PAGES = ("收件箱", "长期任务", "审批", "运行记录", "工作流", "记忆", "设置")

TERMINAL = ("COMPLETED", "FAILED", "CANCELLED", "UNVERIFIED")


class V3Workbench(QWidget):
    """V3 长期任务与审批工作台（IPC DTO 驱动）。"""

    commandRequested = Signal(dict)          # envelope dict
    openCanvasRequested = Signal(str)        # graph/task id
    browserLaunchRequested = Signal()
    canvasInstallRequested = Signal()
    canvasUrlInstallRequested = Signal()

    def __init__(self, *, theme: str = "dark", canvas_available: bool = False, parent=None):
        super().__init__(parent)
        self._theme = theme
        self._c = palette(theme)
        self._canvas_available = bool(canvas_available)
        self._tasks: Dict[str, dict] = {}
        self._approvals: Dict[str, dict] = {}
        self.setWindowTitle("Rivulet 长期任务")
        self.resize(METRICS.workbench_w, METRICS.workbench_h)
        self.setMinimumSize(METRICS.workbench_min_w, METRICS.workbench_min_h)
        self._build()

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._c = palette(theme)
        self._brand.setStyleSheet(f"color: {self._c['accent']};")
        self._list_qss = (
            "QListWidget { background: transparent; border: none; }"
            "QListWidget::item { padding: 8px; border-radius: 8px; }"
            f"QListWidget::item:selected {{ background: {self._c['surface_hover']}; color: {self._c['text']}; }}"
        )
        for lst_name in ("_nav", "_task_list", "_approval_list"):
            lst = getattr(self, lst_name, None)
            if lst is not None:
                lst.setStyleSheet(self._list_qss)
        self.update()

    def _build(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        nav = QFrame(self)
        nav.setObjectName("Panel")
        nav.setFixedWidth(METRICS.workbench_nav_w)
        nl = QVBoxLayout(nav)
        nl.setContentsMargins(12, 16, 12, 16)
        self._brand = brand = QLabel("Rivulet V3")
        brand.setObjectName("Title")
        brand.setStyleSheet(f"color: {self._c['accent']};")
        nl.addWidget(brand)
        nl.addSpacing(8)
        self._list_qss = (
            "QListWidget { background: transparent; border: none; }"
            "QListWidget::item { padding: 8px; border-radius: 8px; }"
            f"QListWidget::item:selected {{ background: {self._c['surface_hover']}; color: {self._c['text']}; }}"
        )
        self._nav = QListWidget(nav)
        self._nav.setStyleSheet(self._list_qss)
        for p in PAGES:
            self._nav.addItem(QListWidgetItem(p))
        self._nav.setCurrentRow(1)  # 默认「长期任务」
        nl.addWidget(self._nav, 1)
        root.addWidget(nav)

        self._stack = QStackedWidget(self)
        self._page_tasks = self._make_tasks_page()
        self._page_approval = self._make_approval_page()
        self._page_inbox = self._make_simple_page("收件箱", "来自 Source / Timer / 用户命令的待处理事件")
        self._page_runs = self._make_simple_page("运行记录", "每次 Run 的预算、Provider 与结果")
        self._page_workflows = self._make_simple_page("工作流", "发布后的 Workflow 定义与运行实例")
        self._page_memory = self._make_simple_page("记忆", "用户规则与任务证据；记忆不授予权限")
        self._page_settings = self._make_settings_page()
        self._stack.addWidget(self._page_inbox)      # 0
        self._stack.addWidget(self._page_tasks)      # 1
        self._stack.addWidget(self._page_approval)   # 2
        self._stack.addWidget(self._page_runs)       # 3
        self._stack.addWidget(self._page_workflows)  # 4
        self._stack.addWidget(self._page_memory)     # 5
        self._stack.addWidget(self._page_settings)   # 6
        self._stack.setCurrentIndex(1)
        self._nav.currentRowChanged.connect(self._stack.setCurrentIndex)
        root.addWidget(self._stack, 1)

    def _make_tasks_page(self) -> QWidget:
        w = QWidget(self)
        l = QVBoxLayout(w)
        l.setContentsMargins(16, 16, 16, 16)
        l.setSpacing(10)
        top = QHBoxLayout()
        title = QLabel("长期任务")
        title.setObjectName("Title")
        self._btn_canvas = QPushButton("打开画布")
        self._btn_browser = QPushButton("浏览器画布")
        self._btn_install_canvas = QPushButton("安装 / 更新画布")
        self._btn_canvas_url = QPushButton("从链接安装")
        self._btn_canvas.clicked.connect(self._on_open_canvas)
        self._btn_browser.clicked.connect(self.browserLaunchRequested.emit)
        self._btn_install_canvas.clicked.connect(self.canvasInstallRequested.emit)
        self._btn_canvas_url.clicked.connect(self.canvasUrlInstallRequested.emit)
        top.addWidget(title, 1)
        top.addWidget(self._btn_canvas)
        top.addWidget(self._btn_browser)
        top.addWidget(self._btn_install_canvas)
        top.addWidget(self._btn_canvas_url)
        l.addLayout(top)
        self._status = QLabel("等待任务…")
        self._status.setObjectName("Muted")
        l.addWidget(self._status)
        self._task_list = QListWidget(w)
        self._task_list.setStyleSheet(self._list_qss)
        self._task_list.currentItemChanged.connect(self._on_select_task)
        l.addWidget(self._task_list, 1)
        detail = QFrame(w)
        detail.setObjectName("Card")
        dl = QVBoxLayout(detail)
        dl.setContentsMargins(12, 12, 12, 12)
        self._detail_text = QTextEdit(detail)
        self._detail_text.setReadOnly(True)
        dl.addWidget(self._detail_text, 1)
        row = QHBoxLayout()
        self._btn_pause = QPushButton("暂停")
        self._btn_resume = QPushButton("恢复")
        self._btn_cancel = QPushButton("取消")
        self._btn_cancel.setObjectName("Danger")
        self._btn_evidence = QPushButton("查看证据")
        self._btn_canvas_row = QPushButton("打开画布")
        for b in (self._btn_pause, self._btn_resume, self._btn_cancel,
                  self._btn_evidence, self._btn_canvas_row):
            b.setFixedHeight(32)
        self._btn_pause.clicked.connect(lambda: self._emit_task_command("task.pause"))
        self._btn_resume.clicked.connect(lambda: self._emit_task_command("task.resume"))
        self._btn_cancel.clicked.connect(lambda: self._emit_task_command("task.cancel"))
        self._btn_evidence.clicked.connect(self._on_evidence)
        self._btn_canvas_row.clicked.connect(self._on_open_canvas)
        for b in (self._btn_pause, self._btn_resume, self._btn_cancel,
                  self._btn_evidence, self._btn_canvas_row):
            row.addWidget(b)
        dl.addLayout(row)
        l.addWidget(detail)
        return w

    def _make_approval_page(self) -> QWidget:
        w = QWidget(self)
        l = QVBoxLayout(w)
        l.setContentsMargins(16, 16, 16, 16)
        h = QLabel("待审批（默认拒绝，需显式确认）")
        h.setObjectName("Title")
        l.addWidget(h)
        self._approval_list = QListWidget(w)
        self._approval_list.setStyleSheet(self._list_qss)
        self._approval_list.currentItemChanged.connect(self._on_select_approval)
        l.addWidget(self._approval_list, 1)
        card = QFrame(w)
        card.setObjectName("Card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(12, 12, 12, 12)
        self._approval_text = QTextEdit(card)
        self._approval_text.setReadOnly(True)
        cl.addWidget(self._approval_text, 1)
        row = QHBoxLayout()
        self._btn_allow = QPushButton("允许一次")
        self._btn_deny = QPushButton("拒绝")
        self._btn_deny.setObjectName("Primary")  # 默认强调「拒绝」，不诱导授权
        self._btn_allow.clicked.connect(lambda: self._emit_approval("allow_once"))
        self._btn_deny.clicked.connect(lambda: self._emit_approval("deny"))
        row.addStretch(1)
        row.addWidget(self._btn_allow)
        row.addWidget(self._btn_deny)
        cl.addLayout(row)
        l.addWidget(card)
        return w

    def _make_simple_page(self, title: str, desc: str) -> QWidget:
        w = QWidget(self)
        l = QVBoxLayout(w)
        l.setContentsMargins(16, 16, 16, 16)
        h = QLabel(title)
        h.setObjectName("Title")
        sub = QLabel(desc)
        sub.setObjectName("Muted")
        l.addWidget(h)
        l.addWidget(sub)
        l.addStretch(1)
        return w

    def _make_settings_page(self) -> QWidget:
        w = self._make_simple_page("设置", "画布未安装时 Qt 与 CLI 保持完整可用；审批默认拒绝。")
        return w

    # ── DTO 投影 ────────────────────────────────────────────────
    def set_state(self, *, tasks: Optional[list] = None, approvals: Optional[list] = None,
                  inbox: Optional[list] = None, runs: Optional[list] = None,
                  workflows: Optional[list] = None, memory: Optional[list] = None,
                  canvas_available: Optional[bool] = None) -> None:
        if canvas_available is not None:
            self.set_canvas_available(canvas_available)
        if tasks is not None:
            self._tasks = {str(t.get("id") or t.get("task_id") or ""): t for t in tasks}
            self._render_tasks()
        if approvals is not None:
            self._approvals = {str(a.get("request_id") or ""): a for a in approvals}
            self._render_approvals()
        if inbox is not None:
            self._update_simple(self._page_inbox, "收件箱", len(inbox))
        if runs is not None:
            self._update_simple(self._page_runs, "运行记录", len(runs))
        if workflows is not None:
            self._update_simple(self._page_workflows, "工作流", len(workflows))
        if memory is not None:
            self._update_simple(self._page_memory, "记忆（不赋权）", len(memory))

    def _update_simple(self, page: QWidget, title: str, count: int) -> None:
        if not hasattr(self, "_simple_labels"):
            self._simple_labels: Dict[int, QLabel] = {}
        key = id(page)
        lbl = self._simple_labels.get(key)
        if lbl is None:
            lbl = QLabel(page)
            lbl.setObjectName("Muted")
            page.layout().insertWidget(2, lbl)
            self._simple_labels[key] = lbl
        lbl.setText(f"{title}：{count} 条")

    def set_canvas_available(self, available: bool) -> None:
        self._canvas_available = bool(available)
        tip = "打开画布" if self._canvas_available else "打开画布（未安装）"
        self._btn_canvas.setText(tip)
        self._btn_canvas_row.setText(tip)

    def _selected_task_id(self) -> str:
        it = self._task_list.currentItem()
        return str(it.data(Qt.ItemDataRole.UserRole)) if it else ""

    def _render_tasks(self) -> None:
        cur = self._selected_task_id()
        self._task_list.clear()
        for tid, t in self._tasks.items():
            state = str(t.get("state") or t.get("status") or "")
            goal = str(t.get("goal") or t.get("title") or tid)[:24]
            item = QListWidgetItem(f"{goal} · {state}")
            item.setData(Qt.ItemDataRole.UserRole, tid)
            self._task_list.addItem(item)
            if tid == cur:
                self._task_list.setCurrentItem(item)
        if self._task_list.currentItem() is None and self._task_list.count() > 0:
            self._task_list.setCurrentRow(0)
        self._status.setText(f"长期任务：{len(self._tasks)} 条")
        self._on_select_task(self._task_list.currentItem(), None)

    def _on_select_task(self, cur, _prev) -> None:
        if cur is None:
            self._detail_text.clear()
            return
        tid = str(cur.data(Qt.ItemDataRole.UserRole))
        t = self._tasks.get(tid, {})
        state = str(t.get("state") or t.get("status") or "")
        lines = [
            f"任务：{t.get('goal') or tid}",
            f"状态：{state}",
            f"下一触发：{t.get('next_due_at') or t.get('next_trigger') or '—'}",
            f"最近 Run：{t.get('last_run_id') or '—'}",
            f"预算：{t.get('budget') or '—'}",
            f"授权范围：{t.get('authorization_scope') or t.get('mandate') or '—'}",
        ]
        self._detail_text.setPlainText("\n".join(lines))
        terminal = state in TERMINAL
        self._btn_pause.setEnabled(not terminal)
        self._btn_cancel.setEnabled(not terminal)
        self._btn_resume.setEnabled(state in ("PAUSED", "WAITING_APPROVAL", "WAITING_EVENT"))

    def _emit_task_command(self, ctype: str) -> None:
        tid = self._selected_task_id()
        if not tid:
            return
        t = self._tasks.get(tid, {})
        import uuid
        self.commandRequested.emit({
            "client_id": "qt-workbench", "command_id": uuid.uuid4().hex,
            "type": ctype, "target_id": tid,
            "expected_version": t.get("version"), "payload": {},
        })

    def _on_evidence(self) -> None:
        tid = self._selected_task_id()
        if tid:
            self._detail_text.append("证据引用：以 ArtifactRef 为准（任务 " + tid + "）")

    def _on_open_canvas(self) -> None:
        tid = self._selected_task_id()
        if not self._canvas_available:
            self._status.setText("画布尚未安装，请选择本地 rivulet-canvas wheel")
            self.canvasInstallRequested.emit()
            return
        self.openCanvasRequested.emit(tid)

    def _render_approvals(self) -> None:
        cur = self._approval_list.currentItem()
        selected = cur.data(Qt.ItemDataRole.UserRole) if cur else None
        self._approval_list.clear()
        for rid, a in self._approvals.items():
            item = QListWidgetItem(f"{a.get('action', '')} · {a.get('target', '')}")
            item.setData(Qt.ItemDataRole.UserRole, rid)
            self._approval_list.addItem(item)
            if rid == selected:
                self._approval_list.setCurrentItem(item)
        if self._approval_list.currentItem() is None and self._approval_list.count() > 0:
            self._approval_list.setCurrentRow(0)
        self._on_select_approval(self._approval_list.currentItem(), None)

    def _on_select_approval(self, cur, _prev) -> None:
        if cur is None:
            self._approval_text.clear()
            return
        rid = str(cur.data(Qt.ItemDataRole.UserRole))
        a = self._approvals.get(rid, {})
        lines = [
            f"动作：{a.get('action', '')}",
            f"目标：{a.get('target', '')}",
            f"风险：{a.get('risk', '')}",
            f"数据范围：{a.get('data_scope', '')}",
            f"目的地：{a.get('destination', '本地')}",
            f"有效期：{a.get('expires_at', '10min')}",
            "默认拒绝；仅「允许一次」构成明确授权。",
        ]
        self._approval_text.setPlainText("\n".join(lines))

    def _emit_approval(self, decision: str) -> None:
        it = self._approval_list.currentItem()
        if it is None:
            return
        rid = str(it.data(Qt.ItemDataRole.UserRole))
        import uuid
        self.commandRequested.emit({
            "client_id": "qt-workbench", "command_id": uuid.uuid4().hex,
            "type": "approval.resolve", "target_id": rid,
            "expected_version": None, "payload": {"decision": decision},
        })
