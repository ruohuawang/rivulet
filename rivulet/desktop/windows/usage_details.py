"""Token usage details for a single chat turn."""
import json

from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtWidgets import QApplication, QFrame, QGridLayout, QLabel, QVBoxLayout

from rivulet.desktop.theme import palette
from rivulet.usage import normalize_usage


def request_usage(request):
    try:
        data = json.loads(request.get("usage_json") or "{}")
    except (TypeError, ValueError):
        data = {}
    return normalize_usage(data or {
        "prompt_tokens": request.get("prompt_tokens"),
        "completion_tokens": request.get("completion_tokens"),
    })


def usage_button_text(request):
    total = request_usage(request).get("total_tokens")
    return f"用量 {total:,} tok" if total is not None else "用量未知"


class UsagePopover(QFrame):
    """An in-window detail surface anchored to the usage button."""
    def __init__(self, anchor, request, theme="light"):
        super().__init__(anchor.window())
        self.anchor = anchor
        self.setObjectName("UsagePopover")
        c = palette(theme)
        self.setStyleSheet(f"""
            QFrame#UsagePopover {{ background: {c['surface_secondary']};
                border: 1px solid {c['decorative_border']}; border-radius: 14px; }}
            QFrame#UsagePopover QLabel {{ background: transparent; border: none; color: {c['text']}; }}
            QLabel#UsageTitle {{ font-size: 16px; font-weight: 600; }}
            QLabel#UsageNote {{ color: {c['muted']}; font-size: 11px; }}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)
        title = QLabel("本轮用量", self)
        title.setObjectName("UsageTitle")
        layout.addWidget(title)
        layout.addLayout(usage_grid(self, request))
        note = QLabel("来自接口 usage。缺失项显示未知。中断时可能收不到最终用量。独立电脑操作服务的调用不计入此处。", self)
        note.setObjectName("UsageNote")
        note.setWordWrap(True)
        layout.addWidget(note)

    def present(self):
        owner = self.parentWidget()
        width = min(390, max(200, owner.width() - 24))
        self.setFixedWidth(width)
        self.adjustSize()
        point = self.anchor.mapTo(owner, QPoint(0, 0))
        x = max(8, min(point.x(), owner.width() - width - 8))
        y = point.y() - self.height() - 6
        if y < 8:
            y = min(point.y() + self.anchor.height() + 6, max(8, owner.height() - self.height() - 8))
        self.move(x, max(8, y))
        self.show()
        self.raise_()
        QApplication.instance().installEventFilter(self)

    def dismiss(self):
        app = QApplication.instance()
        if app:
            app.removeEventFilter(self)
        self.hide()
        self.deleteLater()

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.dismiss()
            return True
        if event.type() == QEvent.Type.MouseButtonPress:
            pos = event.globalPosition().toPoint()
            if (not self.rect().contains(self.mapFromGlobal(pos))
                    and not self.anchor.rect().contains(self.anchor.mapFromGlobal(pos))):
                self.dismiss()
        if watched is self.parentWidget() and event.type() in (QEvent.Type.Resize, QEvent.Type.Hide,
                                                                 QEvent.Type.WindowDeactivate):
            self.dismiss()
        return super().eventFilter(watched, event)


def usage_grid(parent, request):
    u = request_usage(request)
    grid = QGridLayout()
    grid.setHorizontalSpacing(24)
    grid.setVerticalSpacing(10)
    def count(key):
        return f"{u[key]:,} tok" if key in u else "未知"
    inp, hit = u.get("prompt_tokens"), u.get("cache_hit_tokens")
    rate = f"{hit / inp:.1%}" if inp and hit is not None else "未知"
    model = request.get("resolved_model") or "未知"
    provider = request.get("provider_label") or request.get("model_id") or "未知"
    rows = [
        ("总用量", count("total_tokens")),
        ("提供方 / 模型", f"{provider} / {model}"),
        ("输入", count("prompt_tokens")),
        ("缓存命中率", rate),
        ("未缓存输入", count("cache_miss_tokens")),
        ("缓存读取", count("cache_hit_tokens")),
        ("缓存写入", count("cache_write_tokens")),
        ("输出", count("completion_tokens")),
        ("其中推理", count("reasoning_tokens")),
    ]
    for row, (name, value) in enumerate(rows):
        grid.addWidget(QLabel(name, parent), row, 0)
        label = QLabel(value, parent)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(label, row, 1)
    grid.setColumnStretch(1, 1)
    return grid


def show_usage_details(anchor, request, theme="light"):
    popup = getattr(anchor, "_usage_popup", None)
    if popup is not None:
        try:
            if popup.isVisible():
                popup.dismiss()
                return
        except RuntimeError:
            pass
    popup = UsagePopover(anchor, request, theme)
    anchor._usage_popup = popup
    popup.present()
