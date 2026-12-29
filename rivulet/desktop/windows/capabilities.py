"""Manage the context used by standalone desktop conversations."""
from pathlib import Path
import re

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QMessageBox, QPlainTextEdit, QPushButton, QTabWidget, QVBoxLayout, QWidget,
)

from rivulet.desktop.context import desktop_skill_roots
from rivulet.knowledge import KnowledgeStore, MAX_CONTENT
from rivulet.paths import resolve_workspace_dir
from rivulet.project_context import project_instructions
from rivulet.skill_loader import discover_skills


class RecordPage(QWidget):
    def __init__(self, kind, parent=None):
        super().__init__(parent)
        self.kind = kind
        self.store = KnowledgeStore()
        self.original_key = None
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("保存到本机工作区。勾选后，匹配的记录可能发送给模型。"))
        self.list = QListWidget()
        layout.addWidget(self.list, 1)
        self.key = QLineEdit()
        self.key.setPlaceholderText("记录名称")
        layout.addWidget(self.key)
        self.content = QPlainTextEdit()
        self.content.setPlaceholderText("记录内容")
        layout.addWidget(self.content, 1)
        self.context = QCheckBox("允许在相关对话中使用")
        layout.addWidget(self.context)
        row = QHBoxLayout()
        for label, callback in (("新建", self.new), ("保存", self.save), ("删除", self.delete)):
            button = QPushButton(label)
            button.clicked.connect(callback)
            row.addWidget(button)
        row.addStretch()
        layout.addLayout(row)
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
        self.setWindowTitle("能力与上下文")
        self.resize(680, 570)
        layout = QVBoxLayout(self)
        tabs = QTabWidget(self)
        tabs.addTab(RecordPage("memory"), "记忆")
        tabs.addTab(RecordPage("knowledge"), "知识库")
        self.skills = QListWidget()
        skill_page = QWidget()
        skill_layout = QVBoxLayout(skill_page)
        skill_layout.addWidget(QLabel("技能从项目 .rivulet/skills 和工作区 skills 目录按需加载。"))
        skill_layout.addWidget(self.skills)
        open_skill = QPushButton("打开所选技能文件")
        open_skill.clicked.connect(self.open_skill)
        skill_layout.addWidget(open_skill)
        open_folder = QPushButton("打开工作区技能目录")
        open_folder.clicked.connect(self.open_skill_folder)
        skill_layout.addWidget(open_folder)
        tabs.addTab(skill_page, "技能")
        project = QWidget()
        project_layout = QVBoxLayout(project)
        project_layout.addWidget(QLabel("为当前对话项目选择本地目录，以读取其中的 AGENTS.md 和项目技能。"))
        self.directory = QLineEdit()
        self.directory.setReadOnly(True)
        project_layout.addWidget(self.directory)
        choose = QPushButton("选择项目目录")
        choose.clicked.connect(self.choose_directory)
        project_layout.addWidget(choose)
        clear = QPushButton("解除目录关联")
        clear.clicked.connect(self.clear_directory)
        project_layout.addWidget(clear)
        self.instructions = QPlainTextEdit()
        self.instructions.setReadOnly(True)
        project_layout.addWidget(self.instructions)
        tabs.addTab(project, "项目约定")
        dsh = QWidget()
        dsh_layout = QVBoxLayout(dsh)
        label = QLabel("DSH 集成使用 rivulet-cua 插件。启用后由 DSH 管理模型和对话，"
                       "Rivulet 提供桌面工具和悬浮球。请在 DSH 中输入 /cua 加上任务。")
        label.setWordWrap(True)
        dsh_layout.addWidget(label)
        link = QPushButton("查看 DSH 插件安装说明")
        link.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(
            "https://github.com/ruohuawang/rivulet#在-dsh-安装-rivulet-cua")))
        dsh_layout.addWidget(link)
        dsh_layout.addStretch()
        tabs.addTab(dsh, "DSH 集成")
        layout.addWidget(tabs)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        layout.addWidget(close)
        self.refresh()
        from rivulet.desktop.windows.window_chrome import install_chrome
        install_chrome(self, "dialog", theme)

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
