"""AttachmentComposer：文件拖拽与附件条（指南第 11 页，快捷面板与工作台共用）。

- 拖入文件只创建本地草稿附件，不自动发送或上传；
- 拖入态 2px #85CBBB 虚线边框 + 8% 强调色填充，离开立即恢复；
- 附件条位于输入框上方，单项高 40px、圆角 8px、间距 8px，
  显示类型图标（线性文本，非 Emoji）、文件名、大小、移除按钮；
- 长文件名中间省略，悬停显示全名；多文件自动换行，超过三行滚动；
- 附件按钮打开多选文件对话框，与拖拽走同一入口；
- Esc 关闭面板但保留草稿。
"""
from __future__ import annotations

from typing import List, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QDragEnterEvent, QDragMoveEvent, QDropEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QFileDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea,
    QVBoxLayout, QWidget,
)

from rivulet.desktop.attachments import elide_middle, format_size, validate_paths
from rivulet.desktop.models import AttachmentRecord
from rivulet.desktop.theme import METRICS, palette
from rivulet.desktop.windows.chrome_shell import CloseButton


class _DropOverlay(QFrame):
    """拖入态覆盖层：2px 虚线强调色边框 + 8% 强调色填充。"""

    def __init__(self, theme: str, parent=None):
        super().__init__(parent)
        self._accent = palette(theme)["accent"]
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._label = QLabel("将文件拖到这里\n松开鼠标添加附件", self)
        self._label.setObjectName("Muted")
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hide()

    def resizeEvent(self, event):  # noqa: N802
        self._label.setGeometry(self.rect())
        super().resizeEvent(event)

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        fill = QColor(self._accent)
        fill.setAlphaF(0.08)
        p.fillRect(self.rect(), fill)
        pen = QPen(QColor(self._accent), 2.0, Qt.PenStyle.DashLine)
        p.setPen(pen)
        p.drawRoundedRect(self.rect().adjusted(2, 2, -2, -2), METRICS.radius_panel, METRICS.radius_panel)
        p.end()


class _AttachmentChip(QFrame):
    """单项附件条：高 40px、圆角 8px、类型图标 + 省略名 + 大小 + 移除。"""

    removed = Signal(str)

    def __init__(self, rec: AttachmentRecord, theme: str, parent=None):
        super().__init__(parent)
        self.rec = rec
        self.setObjectName("AttachmentChip")
        c = palette(theme)
        self.setFixedHeight(METRICS.attachment_h)
        self.setStyleSheet(
            f"QFrame#AttachmentChip {{ background: {c['surface']}; border: 1px solid {c['border']}; "
            f"border-radius: {METRICS.radius_chip}px; }}"
            "QLabel { background: transparent; border: none; }"
        )
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 0, 8, 0)
        row.setSpacing(8)
        icon = QLabel("▤")  # 线性文档符号，非 Emoji
        icon.setStyleSheet(f"color: {c['accent']}; font-size: 14px;")
        name = QLabel(elide_middle(rec.display_name()))
        name.setToolTip(rec.path)
        name.setStyleSheet(f"color: {c['text']};")
        size = QLabel(format_size(rec.size))
        size.setObjectName("Muted")
        remove = CloseButton(self, theme=theme, label="移除附件")
        remove.setObjectName("RemoveAttachment")
        remove.setFixedSize(24, 24)
        remove.setToolTip("移除附件")
        remove.clicked.connect(lambda: self.removed.emit(rec.attachment_id))
        row.addWidget(icon)
        row.addWidget(name, 1)
        row.addWidget(size)
        row.addWidget(remove)


class AttachmentComposer(QWidget):
    """附件条 + 拖放区 + 附件按钮（共享入口）。"""

    changed = Signal(list)       # List[AttachmentRecord]
    rejected = Signal(list)      # List[(name, reason)]

    def __init__(self, *, theme: str = "dark", parent=None):
        super().__init__(parent)
        self._theme = theme
        self._records: List[AttachmentRecord] = []
        self._dragging = False
        self._dialog = None
        self.setAcceptDrops(True)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)
        self._outer = outer

        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setMaximumHeight(METRICS.attachment_h * 3 + 16)  # 超过三行滚动
        self._list = QWidget(self._scroll)
        self._list_layout = QVBoxLayout(self._list)
        self._list_layout.setContentsMargins(0, 0, 0, 0)
        self._list_layout.setSpacing(8)
        self._scroll.setWidget(self._list)
        self._scroll.hide()
        outer.addWidget(self._scroll)

        self._overlay = _DropOverlay(theme, self)

        self._bar = QWidget(self)
        bar = QHBoxLayout(self._bar)
        bar.setContentsMargins(0, 0, 0, 0)
        self._btn = QPushButton("添加附件")
        c = palette(theme)
        self._btn.setStyleSheet(
            f"min-height: 28px; padding: 0 10px; color: {c['muted']}; "
            f"border: 1px solid {c['border']}; border-radius: {METRICS.radius_button}px;"
        )
        self._btn.clicked.connect(self.open_dialog)
        self._hint = QLabel("可拖入本地文件")
        self._hint.setObjectName("Muted")
        bar.addWidget(self._btn)
        bar.addWidget(self._hint, 1)
        outer.addWidget(self._bar)

    # ── 宿主集成（G1.1 D 包工作台）──────────────────────────────────
    def open_dialog(self) -> None:
        """异步打开文件选择器，保持快捷面板和草稿存活。"""
        if self._dialog is not None:
            self._dialog.raise_()
            self._dialog.activateWindow()
            return
        dialog = QFileDialog(self.window(), "添加本地附件")
        dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        dialog.setFileMode(QFileDialog.FileMode.ExistingFiles)
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptOpen)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setNameFilter("所有文件 (*)")
        for label, text in ((QFileDialog.DialogLabel.LookIn, "位置"),
                            (QFileDialog.DialogLabel.FileName, "文件名"),
                            (QFileDialog.DialogLabel.FileType, "文件类型"),
                            (QFileDialog.DialogLabel.Accept, "打开"),
                            (QFileDialog.DialogLabel.Reject, "取消")):
            dialog.setLabelText(label, text)
        # A topmost quick panel must not cover its own file picker.
        if self.window().windowFlags() & Qt.WindowType.WindowStaysOnTopHint:
            dialog.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        c = palette(self._theme)
        dialog.setStyleSheet(
            f"QAbstractItemView {{ background: {c['surface']}; color: {c['text']}; "
            f"selection-background-color: {c['accent_fill']}; selection-color: {c['accent_on']}; }}"
        )
        from rivulet.desktop.windows.window_chrome import install_chrome
        install_chrome(dialog, "dialog", self._theme)
        self._dialog = dialog

        def finish(result):
            if result == QFileDialog.DialogCode.Accepted:
                self.add_paths(dialog.selectedFiles())
            self._dialog = None
            dialog.deleteLater()

        dialog.finished.connect(finish)
        dialog.open()
        dialog.raise_()
        dialog.activateWindow()

    def attach_input_widget(self, widget: QWidget) -> None:
        """把输入控件嵌入 composer（位于附件行下方）。

        输入控件因此处在拖放覆盖层之下：拖到输入框上也能落下附件。
        """
        index = self._outer.indexOf(self._bar)
        if index < 0:
            self._outer.addWidget(widget)
        else:
            self._outer.insertWidget(index, widget)

    def set_compact(self, compact: bool) -> None:
        """紧凑模式：隐藏「添加附件」条，由宿主自带附件按钮；拖放能力不变。"""
        self._bar.setVisible(not compact)

    def _sync_row_visibility(self) -> None:
        """附件行仅在有附件或拖入时展开。"""
        self._scroll.setVisible(bool(self._records) or self._dragging)

    def attachment_row_visible(self) -> bool:
        """附件行是否处于展开状态（宿主未显示时也能断言）。"""
        return bool(self._records) or self._dragging

    # ── 拖放事件 ─────────────────────────────────────────────────
    def _local_urls(self, mime) -> List[str]:
        if not mime or not mime.hasUrls():
            return []
        out = []
        for u in mime.urls():
            if u.isLocalFile():
                out.append(u.toLocalFile())
            elif u.toString().lower().startswith("file://"):
                out.append(u.toString())
            else:
                self.rejected.emit([(u.toString(), "拒绝远程 URL（只允许本地文件）")])
        return out

    def dragEnterEvent(self, e: QDragEnterEvent):  # noqa: N802
        if e.mimeData() and (e.mimeData().hasUrls() or e.mimeData().hasText()):
            e.acceptProposedAction()
            self._dragging = True
            self._sync_row_visibility()
            self._overlay.setGeometry(self.rect())
            self._overlay.show()
        else:
            e.ignore()

    def dragMoveEvent(self, e: QDragMoveEvent):  # noqa: N802
        if e.mimeData() and (e.mimeData().hasUrls() or e.mimeData().hasText()):
            e.acceptProposedAction()
            self._dragging = True
            self._sync_row_visibility()
            self._overlay.setGeometry(self.rect())
        else:
            e.ignore()

    def dragLeaveEvent(self, e):  # noqa: N802
        self._dragging = False
        self._sync_row_visibility()
        self._overlay.hide()
        super().dragLeaveEvent(e)

    def dropEvent(self, e: QDropEvent):  # noqa: N802
        self._dragging = False
        self._sync_row_visibility()
        self._overlay.hide()
        mime = e.mimeData()
        paths = self._local_urls(mime)
        if not paths and mime and mime.hasText():
            paths = [line.strip() for line in mime.text().splitlines() if line.strip()]
        if paths:
            e.acceptProposedAction()
            self.add_paths(paths)
        else:
            e.ignore()

    def resizeEvent(self, e):  # noqa: N802
        super().resizeEvent(e)
        if self._overlay.isVisible():
            self._overlay.setGeometry(self.rect())

    def _open_dialog(self) -> None:
        """兼容旧调用方（等价于 `open_dialog()`）。"""
        self.open_dialog()

    # ── 附件管理 ─────────────────────────────────────────────────
    def add_paths(self, paths: List[str]) -> List[AttachmentRecord]:
        ok, bad = validate_paths(paths, existing=self._records)
        if bad:
            self.rejected.emit(bad)
        self._records = ok
        self._render()
        self.changed.emit(list(self._records))
        return list(self._records)

    def remove(self, attachment_id: str) -> None:
        self._records = [r for r in self._records if r.attachment_id != attachment_id]
        self._render()
        self.changed.emit(list(self._records))

    def clear(self) -> None:
        self._records = []
        self._render()
        self.changed.emit([])

    def records(self) -> List[AttachmentRecord]:
        return list(self._records)

    def _render(self) -> None:
        while self._list_layout.count():
            item = self._list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        for rec in self._records:
            chip = _AttachmentChip(rec, self._theme, self._list)
            chip.removed.connect(self.remove)
            self._list_layout.addWidget(chip)
        self._list_layout.addStretch(1)
        self._sync_row_visibility()
        self._hint.setText(f"{len(self._records)} 个附件" if self._records else "可拖入本地文件")

    def set_theme(self, theme: str) -> None:
        """主题变更后同步附件按钮与覆盖层内联色，并重绘附件条。"""
        self._theme = theme
        c = palette(theme)
        self._btn.setStyleSheet(
            f"min-height: 28px; padding: 0 10px; color: {c['muted']}; "
            f"border: 1px solid {c['border']}; border-radius: {METRICS.radius_button}px;"
        )
        self._overlay._accent = c["accent"]
        self._overlay.update()
        self._render()
