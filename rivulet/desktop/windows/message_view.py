"""Safe assistant Markdown view; streaming remains plain text."""
from __future__ import annotations

import math

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QDesktopServices, QTextOption
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFrame, QHBoxLayout, QPushButton, QSizePolicy,
    QTextBrowser, QVBoxLayout, QWidget,
)

from rivulet.desktop.chat_rendering import render_markdown
from rivulet.desktop.materials import QuietModelSelector
from rivulet.desktop.theme import palette
from rivulet.desktop.windows.window_chrome import default_chrome_controller


# QTextDocument supports a subset of CSS. Keep the typography in the document
# so headings and paragraphs follow the same rules in every message.
_MARKDOWN_STYLE = """
    p { margin-top: 0; margin-bottom: 12px; }
    h1 { font-size: 150%; font-weight: bold; margin-top: 18px; margin-bottom: 8px; }
    h2 { font-size: 130%; font-weight: bold; margin-top: 16px; margin-bottom: 8px; }
    h3 { font-size: 115%; font-weight: bold; margin-top: 14px; margin-bottom: 6px; }
    h4, h5, h6 { font-weight: bold; margin-top: 12px; margin-bottom: 6px; }
    ul, ol { margin-top: 4px; margin-bottom: 12px; }
    li { margin-top: 2px; margin-bottom: 2px; }
    blockquote { margin-top: 8px; margin-bottom: 12px; margin-left: 16px; }
    pre { margin-top: 8px; margin-bottom: 12px; }
    code, pre { font-family: Consolas, 'Courier New', monospace; }
"""


class MessageView(QWidget):
    """本地安全消息视图：由外层 QScrollArea 统一纵向滚动，避免嵌套滚动条吞事件。"""

    def __init__(self, text: str = "", *, streaming: bool = False, parent=None):
        super().__init__(parent)
        self.source = ""
        self._resize_pending = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)
        self.browser = QTextBrowser(self)
        self.browser.setFrameShape(QFrame.Shape.NoFrame)
        self.browser.setOpenLinks(False)
        self.browser.setOpenExternalLinks(False)
        # 禁用内部纵向/横向滚动条，统一交给 ChatWindow 外层 QScrollArea 滚动
        self.browser.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.browser.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.browser.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.browser.setStyleSheet("background: transparent; border: none; padding: 0;")
        self.browser.document().setDocumentMargin(0)
        self.browser.document().setDefaultStyleSheet(_MARKDOWN_STYLE)
        option = self.browser.document().defaultTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.browser.document().setDefaultTextOption(option)
        self.browser.anchorClicked.connect(self._open_link)
        self.browser.viewport().installEventFilter(self)
        self.browser.document().documentLayout().documentSizeChanged.connect(
            lambda _: self._schedule_resize())
        layout.addWidget(self.browser)
        self._code_toolbar = QWidget(self)
        self._code_actions = QHBoxLayout(self._code_toolbar)
        self._code_actions.setContentsMargins(0, 0, 0, 0)
        self._code_actions.setSpacing(6)
        layout.addWidget(self._code_toolbar)
        self.set_content(text, streaming=streaming)

    def _open_link(self, url):
        if url.scheme().lower() in ("https", "http") and url.host():
            QDesktopServices.openUrl(url)

    def set_content(self, text: str, *, streaming: bool = False):
        self.source = text
        while self._code_actions.count():
            item = self._code_actions.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        has_codes = False
        if streaming:
            self.browser.setPlainText(text)
        else:
            # setHtml 前先按气泡实际可用宽度设定 textWidth，减少“初始宽度排一次、
            # 布局落定宽度再全量重排一次”的重复长文档排版（长代码块尤为明显）
            pre_width = max(160.0, (self.browser.viewport().width() or self.browser.width() or 652) - 4)
            doc = self.browser.document()
            if abs(doc.textWidth() - pre_width) > 0.5:
                doc.setTextWidth(pre_width)
            safe_html, codes = render_markdown(text)
            self.browser.setHtml(safe_html)
            if codes:
                has_codes = True
                selection = QuietModelSelector(self)
                selection.set_theme_colors(palette(default_chrome_controller().current_theme()))
                for number in range(len(codes)):
                    selection.addItem(f"代码块 {number + 1}", number)
                self._code_actions.addWidget(selection)
                button = QPushButton("复制代码")
                button.clicked.connect(lambda checked=False: QApplication.clipboard().setText(
                    codes[selection.currentData()]))
                self._code_actions.addWidget(button)
        self._code_actions.addStretch(1)
        self._code_toolbar.setVisible(has_codes)
        if self.isVisible():
            self._resize_document()
        else:
            self._schedule_resize()

    def _resize_document(self):
        width = max(1.0, float(self.browser.viewport().width()))
        doc = self.browser.document()
        # 仅在文本宽度实际变化时触发 QTextDocument 重排；避免 setFixedHeight
        # 引发的 resizeEvent -> setTextWidth 全量重排循环（长代码块性能关键）
        if abs(doc.textWidth() - width) > 0.5:
            doc.setTextWidth(width)
        height = max(24, math.ceil(doc.size().height()) + 2 * self.browser.frameWidth() + 2)
        if self.browser.height() != height:
            self.browser.setFixedHeight(height)
        self.browser.updateGeometry()

    def _schedule_resize(self):
        if not self._resize_pending:
            self._resize_pending = True
            QTimer.singleShot(0, self._flush_scheduled_resize)

    def _flush_scheduled_resize(self):
        self._resize_pending = False
        try:
            self._resize_document()
        except RuntimeError:
            # 视图在等待延迟调整期间已被会话清理销毁
            pass

    def resizeEvent(self, event):
        super().resizeEvent(event)
        old = event.oldSize()
        if old.width() < 0 or abs(event.size().width() - old.width()) >= 1:
            self._schedule_resize()

    def eventFilter(self, watched, event):
        from PySide6.QtCore import QEvent
        if watched is self.browser.viewport() and event.type() == QEvent.Type.Resize:
            self._schedule_resize()
        return super().eventFilter(watched, event)
