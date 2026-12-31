"""Manage the context used by standalone desktop conversations."""
from pathlib import Path
import re

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QMessageBox, QPlainTextEdit, QPushButton, QTabWidget, QVBoxLayout, QWidget,
)

from rivulet.desktop.context import desktop_skill_roots
from rivulet.knowledge import KnowledgeStore, MAX_CONTENT
from rivulet.paths import resolve_workspace_dir
from rivulet.project_context import project_instructions
from rivulet.skill_loader import discover_skills
from rivulet.desktop.theme import palette


def _capabilities_style(theme):
    c = palette(theme)
    return f"""
    QDialog#CapabilitiesDialog {{ color: {c['text']}; }}
    QWidget#CapabilityPage {{ background: transparent; }}
    QLabel#CapabilityHeading {{ color: {c['text']}; font-size: 17px; font-weight: 600; }}
    QLabel#CapabilityHint {{ color: {c['muted']}; font-size: 13px; }}
    QLabel#CapabilityLabel {{ color: {c['text']}; font-size: 13px; font-weight: 600; }}
    QTabWidget::pane {{
        border: 1px solid {c['decorative_border']}; border-radius: 14px;
        background: {c['surface']}; top: -1px;
    }}
    QTabBar::tab {{
        background: transparent; color: {c['muted']}; border: 1px solid transparent;
        border-radius: 10px; padding: 8px 17px; margin: 0px 4px 8px 0px;
    }}
    QTabBar::tab:hover {{ background: {c['surface_hover']}; color: {c['text']}; }}
    QTabBar::tab:selected {{
        background: {c['accent_soft']}; color: {c['text']};
        border: 1px solid {c['decorative_border']}; font-weight: 600;
    }}
    QLineEdit, QPlainTextEdit, QListWidget {{
        background: {c['elevated']}; color: {c['text']};
        border: 1px solid {c['decorative_border']}; border-radius: 10px;
        padding: 8px;
        selection-background-color: {c['accent_soft']}; selection-color: {c['text']};
    }}
    QLineEdit {{ min-height: 22px; }}
    QLineEdit:focus, QPlainTextEdit:focus, QListWidget:focus {{
        border: 1px solid {c['focus_ring']};
    }}
    QListWidget::item {{ border-radius: 7px; padding: 8px 6px; }}
    QListWidget::item:hover {{ background: {c['surface_hover']}; }}
    QListWidget::item:selected {{ background: {c['accent_soft']}; color: {c['text']}; }}
    QPushButton {{
        background: {c['surface']}; color: {c['text']};
        border: 1px solid {c['decorative_border']}; border-radius: 9px;
        padding: 7px 14px; min-height: 19px;
    }}
    QPushButton:hover {{ background: {c['surface_hover']}; }}
    QPushButton:focus {{ border: 1px solid {c['focus_ring']}; }}
    QPushButton#CapabilityPrimary {{
        background: {c['accent_fill']}; color: {c['on_accent']};
        border-color: {c['accent_fill']}; font-weight: 600;
    }}
    QPushButton#CapabilityPrimary:hover {{ background: {c['accent_fill_hover']}; }}
    QPushButton#CapabilityDelete {{ color: {c['danger']}; }}
    QCheckBox {{ color: {c['text']}; spacing: 9px; }}
    QCheckBox::indicator {{
        width: 17px; height: 17px; border: 1px solid {c['control_border']};
        border-radius: 5px; background: {c['elevated']};
    }}
    QCheckBox::indicator:checked {{ background: {c['accent_fill']}; border-color: {c['accent']}; }}
    QCheckBox::indicator:focus {{ border-color: {c['focus_ring']}; }}
    """


def _label(text, style):
    label = QLabel(text)
    label.setObjectName(style)
    label.setWordWrap(True)
    return label


def _page_layout(page):
    page.setObjectName("CapabilityPage")
    layout = QVBoxLayout(page)
    layout.setContentsMargins(20, 18, 20, 20)
    layout.setSpacing(12)
    return layout


class RawHistoryDialog(QDialog):
    """Read-only local JSONL browser for debugging saved requests."""

    def __init__(self, directory, parent=None, *, theme="light"):
        super().__init__(parent)
        self.directory = directory
        self.setObjectName("CapabilitiesDialog")
        self.setWindowTitle("本地对话原始记录")
        self.resize(900, 610)
        self.setMinimumSize(640, 420)
        self.setStyleSheet(_capabilities_style(theme))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        layout.addWidget(_label("本地对话原始记录", "CapabilityHeading"))
        layout.addWidget(_label("记录可能包含提示词、模型回复、工具输入和其他敏感信息。请谨慎分享。", "CapabilityHint"))
        columns = QHBoxLayout()
        columns.setSpacing(12)
        self.files = QListWidget()
        self.files.setMaximumWidth(240)
        self.files.setMinimumWidth(150)
        columns.addWidget(self.files, 1)
        self.content = QPlainTextEdit()
        self.content.setReadOnly(True)
        self.content.setPlaceholderText("选择一条记录查看完整内容")
        columns.addWidget(self.content, 3)
        layout.addLayout(columns, 1)
        actions = QHBoxLayout()
        folder = QPushButton("打开记录目录")
        folder.clicked.connect(self.open_folder)
        actions.addWidget(folder)
        actions.addStretch()
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        actions.addWidget(close)
        layout.addLayout(actions)
        self._paths = sorted(directory.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        for path in self._paths:
            self.files.addItem(path.name)
        self.files.currentRowChanged.connect(self.show_record)
        if self._paths:
            self.files.setCurrentRow(0)
        else:
            self.content.setPlainText("还没有本地原始记录。")
        from rivulet.desktop.windows.window_chrome import install_chrome
        install_chrome(self, "dialog", theme)

    def show_record(self, row):
        if 0 <= row < len(self._paths):
            try:
                self.content.setPlainText(self._paths[row].read_text(encoding="utf-8"))
            except (OSError, UnicodeError) as exc:
                self.content.setPlainText(f"无法读取记录：{exc}")

    def open_folder(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.directory)))


class RecordPage(QWidget):
    def __init__(self, kind, parent=None):
        super().__init__(parent)
        self.kind = kind
        self.store = KnowledgeStore()
        self.original_key = None
        layout = _page_layout(self)
        layout.addWidget(_label("记忆" if kind == "memory" else "知识库", "CapabilityHeading"))
        hint = _label("记录保存在本机工作区。启用后，匹配的内容可用于相关对话。", "CapabilityHint")
        layout.addWidget(hint)
        columns = QHBoxLayout()
        columns.setSpacing(14)
        list_column = QVBoxLayout()
        list_column.addWidget(_label("记录", "CapabilityLabel"))
        self.list = QListWidget()
        self.list.setMinimumWidth(155)
        self.list.setMaximumWidth(220)
        list_column.addWidget(self.list, 1)
        columns.addLayout(list_column, 1)
        editor = QVBoxLayout()
        editor.setSpacing(9)
        editor.addWidget(_label("名称", "CapabilityLabel"))
        self.key = QLineEdit()
        self.key.setPlaceholderText("记录名称")
        editor.addWidget(self.key)
        editor.addWidget(_label("内容", "CapabilityLabel"))
        self.content = QPlainTextEdit()
        self.content.setPlaceholderText("记录内容")
        editor.addWidget(self.content, 1)
        self.context = QCheckBox("允许在相关对话中使用")
        editor.addWidget(self.context)
        row = QHBoxLayout()
        for label, callback in (("新建", self.new), ("保存", self.save), ("删除", self.delete)):
            button = QPushButton(label)
            if label == "保存":
                button.setObjectName("CapabilityPrimary")
            elif label == "删除":
                button.setObjectName("CapabilityDelete")
            button.clicked.connect(callback)
            row.addWidget(button)
        row.addStretch()
        editor.addLayout(row)
        columns.addLayout(editor, 3)
        layout.addLayout(columns, 1)
        self.list.currentTextChanged.connect(self.select)
        self.refresh()

    def refresh(self):
        self.list.blockSignals(True)
        self.list.clear()
        for record in self.store.records(self.kind):
            self.list.addItem(record["key"])
        self.list.blockSignals(False)

    def select(self, key):
        if not key:
            return
        records = self.store.records(self.kind)
        record = next((r for r in records if r["key"] == key), None)
        if record:
            self.original_key = key
            self.key.setText(key)
            self.key.setReadOnly(True)
            self.content.setPlainText(record["content"])
            self.context.setChecked(bool(record["context_enabled"]))

    def new(self):
        self.list.clearSelection()
        self.original_key = None
        self.key.setReadOnly(False)
        self.key.clear()
        self.content.clear()
        self.context.setChecked(False)
        self.key.setFocus()

    def save(self):
        try:
            key = self.key.text().strip()
            if self.original_key is None and any(r["key"] == key for r in self.store.records(self.kind)):
                if QMessageBox.question(self, "覆盖记录", "该名称已存在，是否覆盖？") != QMessageBox.StandardButton.Yes:
                    return
            self.store.put(key, self.content.toPlainText(), kind=self.kind,
                           use_in_context=self.context.isChecked())
            self.refresh()
            self.original_key = key
            self.key.setReadOnly(True)
            matches = self.list.findItems(key, Qt.MatchFlag.MatchExactly)
            if matches:
                self.list.setCurrentItem(matches[0])
        except Exception as exc:
            QMessageBox.warning(self, "保存失败", str(exc))

    def delete(self):
        if not self.original_key:
            return
        if QMessageBox.question(self, "删除记录", "删除这条记录？") != QMessageBox.StandardButton.Yes:
            return
        try:
            self.store.delete(self.original_key, kind=self.kind)
            self.refresh()
            self.new()
        except Exception as exc:
            QMessageBox.warning(self, "删除失败", str(exc))


class CapabilitiesDialog(QDialog):
    def __init__(self, store, project_id, parent=None, *, theme="light"):
        super().__init__(parent)
        self.store, self.project_id = store, project_id
        self.theme = theme
        self.setObjectName("CapabilitiesDialog")
        self.setWindowTitle("能力")
        self.resize(760, 560)
        self.setMinimumSize(620, 440)
        self.setStyleSheet(_capabilities_style(theme))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(14)
        self.tabs = tabs = QTabWidget(self)
        tabs.addTab(RecordPage("memory"), "记忆")
        tabs.addTab(RecordPage("knowledge"), "知识库")
        self.skills = QListWidget()
        skill_page = QWidget()
        skill_layout = _page_layout(skill_page)
        skill_layout.addWidget(_label("技能", "CapabilityHeading"))
        skill_layout.addWidget(_label("从项目 .rivulet/skills 和工作区 skills 目录按需加载。", "CapabilityHint"))
        skill_layout.addWidget(self.skills)
        skill_actions = QHBoxLayout()
        open_skill = QPushButton("打开所选技能文件")
        open_skill.clicked.connect(self.open_skill)
        skill_actions.addWidget(open_skill)
        open_folder = QPushButton("打开工作区技能目录")
        open_folder.clicked.connect(self.open_skill_folder)
        skill_actions.addWidget(open_folder)
        teach_button = QPushButton("示范学习")
        teach_button.clicked.connect(self.open_teach)
        skill_actions.addWidget(teach_button)
        skill_actions.addStretch()
        skill_layout.addLayout(skill_actions)
        tabs.addTab(skill_page, "技能")
        tabs.addTab(self._build_cua_page(), "电脑控制")
        project = QWidget()
        project_layout = _page_layout(project)
        project_layout.addWidget(_label("项目约定", "CapabilityHeading"))
        project_layout.addWidget(_label("为当前对话项目选择本地目录，以读取其中的 AGENTS.md 和项目技能。", "CapabilityHint"))
        project_layout.addWidget(_label("项目目录", "CapabilityLabel"))
        self.directory = QLineEdit()
        self.directory.setReadOnly(True)
        project_layout.addWidget(self.directory)
        choose = QPushButton("选择项目目录")
        choose.clicked.connect(self.choose_directory)
        project_actions = QHBoxLayout()
        project_actions.addWidget(choose)
        clear = QPushButton("解除目录关联")
        clear.clicked.connect(self.clear_directory)
        project_actions.addWidget(clear)
        project_actions.addStretch()
        project_layout.addLayout(project_actions)
        project_layout.addWidget(_label("当前约定", "CapabilityLabel"))
        self.instructions = QPlainTextEdit()
        self.instructions.setReadOnly(True)
        project_layout.addWidget(self.instructions)
        tabs.addTab(project, "项目约定")
        layout.addWidget(tabs)
        footer = QHBoxLayout()
        raw_history = QPushButton("打开本地对话原始记录")
        raw_history.setToolTip("浏览本机保存的 JSONL 调试记录，内容可能包含敏感信息")
        raw_history.clicked.connect(self.open_raw_history)
        footer.addWidget(raw_history)
        footer.addStretch()
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        footer.addWidget(close)
        layout.addLayout(footer)
        self.refresh()
        from rivulet.desktop.windows.window_chrome import install_chrome
        install_chrome(self, "dialog", theme)

    @property
    def cua_adapter(self):
        adapter = getattr(self, "_cua_adapter", None)
        if adapter is None:
            from rivulet.desktop.native_adapter import NativeAdapter
            adapter = NativeAdapter()
            self._cua_adapter = adapter
        return adapter

    def _build_cua_page(self):
        """Window selection, authorization, mode, pause/stop/resume and route info."""
        page = QWidget()
        page.setObjectName("CapabilityPage")
        layout = _page_layout(page)
        layout.addWidget(_label("电脑控制（共享 CUA Core）", "CapabilityHeading"))
        layout.addWidget(_label("选择并授权窗口后可查看当前能力、路由与 reason code；暂停、停止和恢复均通过共享服务执行。", "CapabilityHint"))
        row = QHBoxLayout()
        self.cua_windows = QListWidget()
        self.cua_windows.setMaximumHeight(150)
        row.addWidget(self.cua_windows)
        refresh = QPushButton("刷新窗口")
        refresh.clicked.connect(self._refresh_cua_windows)
        row.addWidget(refresh)
        layout.addLayout(row)
        mode_row = QHBoxLayout()
        mode_row.addWidget(_label("执行模式", "CapabilityLabel"))
        self.cua_mode = QComboBox()
        self.cua_mode.addItem("后台", "background")
        self.cua_mode.addItem("前台（需显式授权）", "foreground")
        mode_row.addWidget(self.cua_mode)
        mode_row.addStretch()
        layout.addLayout(mode_row)
        actions = QHBoxLayout()
        select = QPushButton("选择并授权窗口")
        select.clicked.connect(self._cua_select)
        pause = QPushButton("暂停")
        pause.clicked.connect(lambda: self._cua_action("cua_pause"))
        resume = QPushButton("恢复")
        resume.clicked.connect(lambda: self._cua_action("cua_resume"))
        stop = QPushButton("停止")
        stop.clicked.connect(lambda: self._cua_action("cua_cancel"))
        for button in (select, pause, resume, stop):
            actions.addWidget(button)
        actions.addStretch()
        layout.addLayout(actions)
        self.cua_route = QPlainTextEdit()
        self.cua_route.setReadOnly(True)
        self.cua_route.setMaximumHeight(120)
        layout.addWidget(_label("能力与路由", "CapabilityLabel"))
        layout.addWidget(self.cua_route)
        self._refresh_cua_windows()
        self._cua_action("cua_route")
        return page

    def _refresh_cua_windows(self):
        self.cua_windows.clear()
        try:
            provider = self.cua_adapter.service.provider
            for window in provider.list_windows() or []:
                self.cua_windows.addItem(f"{window.get('title') or '窗口'} · PID {window.get('pid')}")
                self.cua_windows.item(self.cua_windows.count() - 1).setData(
                    Qt.ItemDataRole.UserRole, window.get("hwnd"))
        except Exception:
            self.cua_windows.addItem("当前环境无法列出窗口")

    def _cua_select(self):
        item = self.cua_windows.currentItem()
        if item is None:
            return
        hwnd = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(hwnd, int):
            return
        result = self.cua_adapter.execute("cua_window_select", {"hwnd": hwnd})
        self._cua_show(result)

    def _cua_action(self, tool):
        self._cua_show(self.cua_adapter.execute(tool, {}))

    def _cua_show(self, result):
        import json
        summary = {k: result.get(k) for k in (
            "status", "code", "route", "reason_code", "mode", "capability",
            "lifecycle", "error", "core_version", "capabilities", "reason")
            if result.get(k) is not None}
        details = result.get("details")
        if isinstance(details, dict) and details:
            summary["details"] = details
        self.cua_route.setPlainText(json.dumps(summary, ensure_ascii=False, indent=2, default=str))

    def open_raw_history(self):
        from rivulet.raw_history import raw_history_dir
        directory = raw_history_dir()
        directory.mkdir(parents=True, exist_ok=True)
        RawHistoryDialog(directory, self, theme=self.theme).exec()

    def open_teach(self):
        from rivulet.desktop.windows.teach_dialog import TeachDialog
        composition = getattr(self.cua_adapter, "_composition", None)
        TeachDialog(self, theme=self.theme, composition=composition).exec()

    def refresh(self):
        directory = self.store.project_directory(self.project_id)
        self.directory.setText(directory or "尚未关联本地目录")
        self.instructions.setPlainText((project_instructions(directory) if directory else "")
                                       or "当前目录没有可读取的 AGENTS.md。")
        self.skills.clear()
        self._skills = discover_skills(desktop_skill_roots(directory))
        for name, skill in sorted(self._skills.items()):
            self.skills.addItem(name + " · " + skill.description)

    def choose_directory(self):
        directory = QFileDialog.getExistingDirectory(self, "选择项目目录", self.store.project_directory(self.project_id) or "")
        if directory:
            self.store.set_project_directory(self.project_id, directory)
            self.refresh()

    def clear_directory(self):
        self.store.set_project_directory(self.project_id, None)
        self.refresh()

    def open_skill(self):
        index = self.skills.currentRow()
        if index >= 0:
            skill = sorted(self._skills.items())[index][1]
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(skill.directory / "SKILL.md")))

    def open_skill_folder(self):
        directory = resolve_workspace_dir() / "skills"
        directory.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))
