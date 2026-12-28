"""Settings for opt-in tools in ordinary chat."""
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel,
    QPlainTextEdit, QVBoxLayout,
)

from rivulet.desktop.chat_browser import load_settings, save_settings
from rivulet.desktop.windows.surface_dialogs import warning
from rivulet.desktop.materials import QuietModelSelector
from rivulet.desktop.theme import palette
from rivulet.desktop.windows.window_chrome import default_chrome_controller


class ChatToolsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("对话工具")
        self.setMinimumSize(500, 400)
        self.resize(560, 440)
        settings = load_settings()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 22, 22, 22)
        layout.setSpacing(12)
        self.enabled = QCheckBox("在普通对话中启用浏览器工具")
        self.enabled.setChecked(settings["enabled"])
        layout.addWidget(self.enabled)
        form = QFormLayout()
        self.engine = QuietModelSelector(self)
        self.engine.set_theme_colors(palette(default_chrome_controller().current_theme()))
        for engine in ("firefox", "chromium"):
            self.engine.addItem(engine.capitalize(), engine)
        self.engine.setCurrentIndex(self.engine.findData(settings["engine"]))
        form.addRow("浏览器", self.engine)
        self.origins = QPlainTextEdit()
        self.origins.setPlaceholderText("https://huggingface.co\nhttps://www.bing.com")
        self.origins.setPlainText("\n".join(settings["origins"]))
        self.origins.setMaximumHeight(110)
        self.origins.setMinimumHeight(90)
        form.addRow("允许的网站", self.origins)
        layout.addLayout(form)
        note = QLabel("每行填写一个网站。启用后，模型可在这些网站内导航、读取和操作普通控件。"
                      "网页内容可能发送给所选模型。跨站、敏感提交和下载不会自动批准。"
                      "需要安装对应的 Playwright 浏览器运行时。")
        note.setWordWrap(True)
        layout.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save |
                                   QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _save(self):
        try:
            save_settings({"enabled": self.enabled.isChecked(),
                           "engine": self.engine.currentData(),
                           "origins": self.origins.toPlainText().splitlines()})
        except (ValueError, OSError) as exc:
            warning(self, "无法保存", str(exc))
            return
        self.accept()
