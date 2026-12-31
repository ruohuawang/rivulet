"""Structured editing of the existing Teach draft document."""
import json

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget, QPlainTextEdit,
    QPushButton, QVBoxLayout, QWidget,
)


class SkillStepEditor(QWidget):
    def __init__(self, document: QPlainTextEdit, parent=None):
        super().__init__(parent)
        self.document = document
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(QLabel("技能步骤"))
        self.steps = QListWidget(self)
        self.steps.setMaximumHeight(110)
        layout.addWidget(self.steps)
        self.steps.currentRowChanged.connect(self._select)
        self.form = QWidget(self)
        form = QFormLayout(self.form)
        self.action = QComboBox(self.form)
        self.action.setEditable(True)
        self.action.addItems(["click", "double_click", "right_click", "type", "scroll",
                              "move", "drag", "key", "verify"])
        self.name = QLineEdit(self.form)
        self.automation = QLineEdit(self.form)
        self.role = QLineEdit(self.form)
        form.addRow("动作", self.action)
        form.addRow("目标名称", self.name)
        form.addRow("控件 ID", self.automation)
        form.addRow("控件类型", self.role)
        self.parameters = QWidget(self.form)
        self.parameter_form = QFormLayout(self.parameters)
        form.addRow("参数", self.parameters)
        self.add_parameter = QPushButton("添加参数", self.form)
        self.add_parameter.clicked.connect(self._add_parameter)
        form.addRow("", self.add_parameter)
        self.expectation = QLineEdit(self.form)
        self.expectation.setPlaceholderText('{"window_title": "…"}')
        form.addRow("验证条件 JSON", self.expectation)
        self.apply = QPushButton("应用步骤修改", self.form)
        self.apply.clicked.connect(self._apply)
        form.addRow(self.apply)
        layout.addWidget(self.form)
        self.hint = QLabel("", self)
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        self.advanced = QPushButton("显示高级 JSON", self)
        self.advanced.setCheckable(True)
        self.advanced.toggled.connect(self._show_json)
        layout.addWidget(self.advanced)
        layout.addWidget(document)
        document.hide()
        document.textChanged.connect(self.refresh)
        self.refresh()

    def _show_json(self, visible):
        self.document.setVisible(visible)
        self.advanced.setText("收起高级 JSON" if visible else "显示高级 JSON")

    def _draft(self):
        try:
            value = json.loads(self.document.toPlainText())
            return value if isinstance(value, dict) else {}
        except (ValueError, TypeError):
            return {}

    def refresh(self):
        index = self.steps.currentRow()
        steps = self._steps()
        self.steps.blockSignals(True)
        self.steps.clear()
        for i, step in enumerate(steps):
            target = step.get("target") if isinstance(step.get("target"), dict) else {}
            name = target.get("name") or target.get("automation_id") or target.get("kind") or "待填写目标"
            self.steps.addItem(f"{i + 1:02d}  {step.get('action', '动作')}  ·  {name}")
        self.steps.setCurrentRow(min(max(index, 0), len(steps) - 1) if steps else -1)
        self.steps.blockSignals(False)
        self._select(self.steps.currentRow())

    def _select(self, index):
        steps = self._steps()
        self.form.setEnabled(0 <= index < len(steps))
        if not 0 <= index < len(steps):
            self.hint.setText("生成草稿后可选择步骤并编辑参数。")
            return
        step = steps[index]
        target = step.get("target") if isinstance(step.get("target"), dict) else {}
        self.action.setCurrentText(str(step.get("action") or ""))
        self.name.setText(str(target.get("name") or ""))
        self.automation.setText(str(target.get("automation_id") or ""))
        self.role.setText(str(target.get("control_type") or target.get("role") or ""))
        while self.parameter_form.rowCount():
            self.parameter_form.removeRow(0)
        self._parameter_fields = {}
        self._parameter_rows = {}
        parameters = step.get("parameters") if isinstance(step.get("parameters"), dict) else {}
        for key, value in parameters.items():
            self._add_parameter_row(key, value)
        self.expectation.setText(json.dumps(step.get("expectation"), ensure_ascii=False)
                                 if step.get("expectation") is not None else "")
        self.hint.setText("修改后应用到草稿，保存前请复核验证条件。")

    def _add_parameter_row(self, key, value):
        row = QWidget(self.parameters)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        field = QLineEdit(str(value) if isinstance(value, str) else json.dumps(value), row)
        remove = QPushButton("移除", row)
        remove.clicked.connect(lambda: self._remove_parameter(key))
        layout.addWidget(field, 1)
        layout.addWidget(remove)
        self.parameter_form.addRow(key, row)
        self._parameter_fields[key] = (field, value)
        self._parameter_rows[key] = row

    def _add_parameter(self):
        from rivulet.desktop.windows.surface_dialogs import get_text
        key, accepted = get_text(self, "添加参数", "输入参数名称")
        key = key.strip()
        if accepted and key and key not in self._parameter_fields:
            self._add_parameter_row(key, "")

    def _remove_parameter(self, key):
        row = self._parameter_rows.pop(key)
        self._parameter_fields.pop(key, None)
        self.parameter_form.removeRow(row)

    def _apply(self):
        draft = self._draft()
        index = self.steps.currentRow()
        steps = draft.get("steps") or []
        if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
            return
        if not 0 <= index < len(steps):
            return
        try:
            expectation = json.loads(self.expectation.text()) if self.expectation.text().strip() else None
            if expectation is not None and not isinstance(expectation, dict):
                raise ValueError("验证条件必须为 JSON 对象。")
            step = steps[index]
            target = dict(step.get("target")) if isinstance(step.get("target"), dict) else {}
            role_key = "role" if "role" in target and "control_type" not in target else "control_type"
            for key, value in (("name", self.name.text()), ("automation_id", self.automation.text()),
                               (role_key, self.role.text())):
                if value.strip():
                    target[key] = value.strip()
                else:
                    target.pop(key, None)
            params = {}
            for key, (field, previous) in self._parameter_fields.items():
                params[key] = field.text() if isinstance(previous, str) else json.loads(field.text())
            step.update(action=self.action.currentText(), target=target,
                        parameters=params, expectation=expectation)
            self.document.setPlainText(json.dumps(draft, ensure_ascii=False, indent=2))
            self.hint.setText("步骤修改已应用。")
        except (ValueError, TypeError) as exc:
            self.hint.setText(str(exc))

    def _steps(self):
        steps = self._draft().get("steps")
        return steps if isinstance(steps, list) and all(isinstance(s, dict) for s in steps) else []
