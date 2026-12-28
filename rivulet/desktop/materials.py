"""Jade Glass 材质层查询与 Qt 材质辅助（B 包稳定入口）。

唯一数据源：`generated_design_tokens.py` 的 `materials` 组；
本模块建立在 `rivulet.desktop.theme` 之上，避免各处重复解析层级参数。

层级约定：
- L0 背景：柔和绿色渐变（窗口/画布底座）
- L1 普通内容面板：近白 / 深青玉半透明
- L2 侧栏与工具栏：更透、应用内合成
- L3 弹层：最实、应用内合成

Win10 平台说明：仅使用应用内背景与合成材质（渐变、轻透明、细白边光、
柔和阴影），不调用/不宣称桌面级模糊（Mica/Acrylic 桌面采样）。

G1.1-R 边框语义：所有材质边框均为 decorativeBorder；控件边界用
controlBorder，焦点用 focusRing。
"""
from __future__ import annotations

import re

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPalette, QPen, QTextLayout
from PySide6.QtWidgets import (
    QApplication, QAbstractItemView, QComboBox, QFrame, QGraphicsDropShadowEffect, QListWidget,
    QSizePolicy, QStyle, QStyleOptionComboBox, QStylePainter, QVBoxLayout, QWidget,
)

from rivulet.desktop.theme import (
    DEFAULT_THEME,
    MATERIAL_LEVELS,
    MATERIAL_TOKENS,
    MOTION,
    _theme_name,
    edge_highlight,
    material,
    material_fill_css,
    material_qss_background,
    material_qss_border,
    materials,
    panel_gradient,
    parse_shadow,
    rgba,
    resolve_theme,
    selector_min_width,
    qt_gradient,
)

__all__ = [
    "DEFAULT_THEME",
    "MATERIAL_LEVELS",
    "MATERIAL_TOKENS",
    "MOTION",
    "SELECTOR_ARROW_W",
    "SELECTOR_PAD_X",
    "SELECTOR_SAMPLE_TEXT",
    "NonElidingModelSelector",
    "SafeSelectorComboBox",
    "ShadowBackdrop",
    "apply_card_shadow",
    "edge_highlight",
    "elide_selector_text",
    "material",
    "material_fill_css",
    "material_qss_background",
    "material_qss_border",
    "materials",
    "panel_gradient",
    "parse_shadow",
    "rgba",
    "resolve_theme",
    "selector_min_width",
    "sync_selector_tooltip",
    "qt_gradient",
]

#: 契约冻结的防裁切基准文案与几何预算（DIP）。
SELECTOR_SAMPLE_TEXT = "默认项目"
SELECTOR_ARROW_W = 24
SELECTOR_PAD_X = 12
#: 左侧 12 + 右侧 30（箭头 24 + 边距 6）。
SELECTOR_TEXT_MARGIN = 72


def elide_selector_text(text: str, font_metrics: QFontMetrics, width: int) -> str:
    """仅当文本超出可见宽度时省略；用 QFontMetrics.elidedText 保证真实字体度量。"""
    return str(font_metrics.elidedText(
        str(text or ""), Qt.TextElideMode.ElideRight, max(0, int(width))))


def sync_selector_tooltip(combo: QComboBox, full_text: str | None = None) -> str:
    """长名称省略时提供完整 tooltip；默认四字也始终保留可读 tooltip。"""
    text = full_text if full_text is not None else combo.currentText()
    combo.setToolTip(str(text or ""))
    return str(text or "")


class SafeSelectorComboBox(QComboBox):
    """项目/模型选择器：按真实字体度量保证 4 字默认文案永不裁切。

    - `minimumWidth()` / `minimumSizeHint()` / `sizeHint()` 均不小于
      ``QFontMetrics.horizontalAdvance("默认项目") + 箭头 24 + 左右各 12``；
    - 100% / 150% DPI 字体变化（FontChange / Resize）自动重算最小宽度；
    - 仅长名称按 `QFontMetrics.elidedText` 省略，调用方同步设置完整 tooltip。
    """

    def __init__(self, parent=None, *, sample: str = SELECTOR_SAMPLE_TEXT):
        super().__init__(parent)
        self._sample = sample
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumWidth(self.required_width())

    def required_width(self) -> int:
        sample = getattr(self, "_sample", SELECTOR_SAMPLE_TEXT)
        # 再补 2*12 DIP 补偿 Qt QStyleSheetStyle 对 QComboBox 内边距/箭头区的
        # 重复扣减；实机 Win10 250% DPI 下 112 DIP 仅显示 3 字，128 DIP 四字完整。
        return (selector_min_width(self.fontMetrics(), sample,
                                   arrow=SELECTOR_ARROW_W, padding=SELECTOR_PAD_X)
                + 2 * SELECTOR_PAD_X)

    def text_width(self) -> int:
        return max(0, self.width() - SELECTOR_TEXT_MARGIN)

    def elided_current_text(self) -> str:
        return elide_selector_text(self.currentText(), self.fontMetrics(),
                                   self.text_width())

    def setMinimumWidth(self, minw: int) -> None:  # noqa: N802
        super().setMinimumWidth(max(int(minw), self.required_width()))

    def refresh_metrics(self) -> None:
        needed = self.required_width()
        if self.minimumWidth() < needed:
            super().setMinimumWidth(needed)
        self.updateGeometry()

    def sizeHint(self) -> QSize:  # noqa: N802
        hint = super().sizeHint()
        return QSize(max(hint.width(), self.required_width()), hint.height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        hint = super().minimumSizeHint()
        return QSize(max(hint.width(), self.required_width()), hint.height())

    def paintEvent(self, event) -> None:  # noqa: N802
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        # 用真实字体度量省略超长名称；默认四字因 minimumWidth 保证不触发省略。
        option.currentText = elide_selector_text(
            option.currentText, self.fontMetrics(), self.text_width())
        painter = QStylePainter(self)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option)
        painter.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, option)
        # QSS ::drop-down 透明时显式绘制 24 DIP 箭头区的下拉折线。
        pen = QPen(self.palette().color(QPalette.ColorRole.WindowText), 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        cx = self.width() - 6 - SELECTOR_ARROW_W / 2.0
        cy = self.height() / 2.0
        painter.drawLine(QPointF(cx - 4, cy - 2), QPointF(cx, cy + 2))
        painter.drawLine(QPointF(cx, cy + 2), QPointF(cx + 4, cy - 2))

    def event(self, event) -> bool:
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.Resize):
            self.refresh_metrics()
        return super().event(event)


class _SelectorPopup(QFrame):
    def paintEvent(self, event):  # noqa: N802
        c = self.parent_selector._model_colors
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(c['decorative_border']), 1))
        p.setBrush(QColor(c['surface_secondary']))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 10, 10)

    def keyPressEvent(self, event):  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self.parent_selector.hidePopup()
            event.accept()
            return
        super().keyPressEvent(event)


class QuietModelSelector(SafeSelectorComboBox):
    """A compact themed selector without the native combo's opaque fill."""

    def set_theme_colors(self, colors):
        from PySide6.QtGui import QColor
        self._model_colors = dict(colors)
        self.view().setStyleSheet(f"""
            QAbstractItemView {{ background: {colors['surface_secondary']};
                color: {colors['text']}; border: 1px solid {colors['decorative_border']};
                border-radius: 9px; padding: 4px; outline: 0;
                selection-background-color: {colors['surface_hover']};
                selection-color: {colors['text']}; }}
            QAbstractItemView::item {{ min-height: 26px; padding: 3px 8px; border-radius: 7px; }}
            QAbstractItemView::item:selected, QAbstractItemView::item:hover {{
                background: {colors['surface_hover']}; color: {colors['text']}; }}
        """)
        palette = self.view().palette()
        palette.setColor(QPalette.ColorRole.Base, QColor(colors['surface_secondary']))
        palette.setColor(QPalette.ColorRole.Window, QColor(colors['surface_secondary']))
        palette.setColor(QPalette.ColorRole.Highlight, QColor(colors['surface_hover']))
        palette.setColor(QPalette.ColorRole.HighlightedText, QColor(colors['text']))
        self.view().setPalette(palette)
        self.view().viewport().setPalette(palette)
        self.update()

    def showPopup(self):  # noqa: N802
        """Use an in-app surface so Windows' native popup cannot override the theme."""
        c = getattr(self, '_model_colors', None)
        if not c:
            return super().showPopup()
        popup = getattr(self, '_surface_popup', None)
        if popup is None:
            # Keep the menu inside the owning window. Native popup windows add
            # platform shadows and can composite transparent corners in black.
            popup = _SelectorPopup(self.window())
            popup.parent_selector = self
            popup.setObjectName('SelectorPopup')
            popup.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
            popup.setAutoFillBackground(False)
            layout = QVBoxLayout(popup)
            layout.setContentsMargins(1, 1, 1, 1)
            layout.setSpacing(0)
            self._popup_list = QListWidget(popup)
            self._popup_list.setFrameShape(QFrame.Shape.NoFrame)
            self._popup_list.setContentsMargins(0, 0, 0, 0)
            self._popup_list.setAutoFillBackground(False)
            self._popup_list.viewport().setAutoFillBackground(False)
            self._popup_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._popup_list.setWordWrap(False)
            self._popup_list.setTextElideMode(Qt.TextElideMode.ElideRight)
            self._popup_list.setUniformItemSizes(True)
            layout.addWidget(self._popup_list)
            self._popup_list.itemClicked.connect(self._select_popup_item)
            self._popup_list.itemActivated.connect(self._select_popup_item)
            self._surface_popup = popup
            self.destroyed.connect(popup.deleteLater)
        # QListWidgetItem otherwise inherits the application font, which can
        # differ from the combo's stylesheet font on Windows and at high DPI.
        selector_font = self.font()
        font_size = (f"{selector_font.pixelSize()}px" if selector_font.pixelSize() > 0
                     else f"{selector_font.pointSizeF():g}pt")
        selected_fill = "transparent" if self.count() == 1 else c['surface_hover']
        popup.setStyleSheet(f'''
            QListWidget {{ background: transparent; border: none; outline: 0;
                color: {c['muted']}; padding: 0; font-size: {font_size};
                font-weight: {selector_font.weight().value}; }}
            QListWidget::viewport {{ background: transparent; }}
            QListWidget::item {{ padding: 0px 9px; border: none; border-radius: 8px;
                font-size: {font_size}; font-weight: {selector_font.weight().value}; }}
            QListWidget::item:selected {{
                background: {selected_fill}; color: {c['muted']}; }}
            QListWidget::item:hover {{
                background: {c['surface_hover']}; color: {c['text']}; }}
        ''')
        items = self._popup_list
        items.setFont(selector_font)
        items.clear()
        width = self.width()
        row_height = max(1, self.height() - 2)
        wrap = self.objectName() == "ChatModel"
        items.setWordWrap(wrap)
        items.setTextElideMode(Qt.TextElideMode.ElideNone if wrap else Qt.TextElideMode.ElideRight)
        items.setUniformItemSizes(not wrap)
        total_height = 0
        for index in range(self.count()):
            full_text = self.itemText(index)
            label = full_text if wrap else self.fontMetrics().elidedText(
                full_text, Qt.TextElideMode.ElideRight, max(0, width - 36))
            items.addItem(label)
            item = items.item(index)
            item.setFont(selector_font)
            item.setData(Qt.ItemDataRole.UserRole, index)
            item.setToolTip(full_text)
            height = row_height
            if wrap:
                layout = QTextLayout(full_text, selector_font)
                layout.beginLayout()
                lines = 0
                while True:
                    line = layout.createLine()
                    if not line.isValid():
                        break
                    line.setLineWidth(max(1, width - 24))
                    lines += 1
                layout.endLayout()
                height = max(row_height, lines * self.fontMetrics().lineSpacing() + 8)
            item.setSizeHint(QSize(max(1, width - 2), height))
            total_height += height
        items.setCurrentRow(self.currentIndex())
        height = min(260, max(row_height, total_height) + 2)
        owner = self.window()
        anchor = self.mapTo(owner, self.rect().bottomLeft())
        width = min(width, owner.width())
        x = max(0, min(anchor.x(), owner.width() - width))
        y = anchor.y() + 1
        if y + height > owner.height():
            y = max(0, self.mapTo(owner, self.rect().topLeft()).y() - height)
        popup.setGeometry(x, y, width, height)
        popup.show()
        popup.raise_()
        QApplication.instance().installEventFilter(self)
        items.setFocus(Qt.FocusReason.PopupFocusReason)

    def eventFilter(self, watched, event):  # noqa: N802
        popup = getattr(self, '_surface_popup', None)
        if popup is not None and popup.isVisible():
            if watched is self.window() and event.type() in (
                    QEvent.Type.WindowDeactivate, QEvent.Type.Resize, QEvent.Type.Hide):
                self.hidePopup()
                return super().eventFilter(watched, event)
            if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
                self.hidePopup()
                return True
            if event.type() == QEvent.Type.MouseButtonPress:
                pos = event.globalPosition().toPoint()
                if not popup.rect().contains(popup.mapFromGlobal(pos)):
                    self.hidePopup()
        return super().eventFilter(watched, event)

    def _select_popup_item(self, item):
        index = item.data(Qt.ItemDataRole.UserRole)
        if index is not None:
            self.setCurrentIndex(int(index))
            self.activated.emit(int(index))
            self.textActivated.emit(self.itemText(int(index)))
        self.hidePopup()

    def hidePopup(self):  # noqa: N802
        popup = getattr(self, '_surface_popup', None)
        if popup is not None:
            app = QApplication.instance()
            if app is not None:
                app.removeEventFilter(self)
            popup.hide()
            self.setFocus(Qt.FocusReason.PopupFocusReason)
        else:
            super().hidePopup()

    def paintEvent(self, event):  # noqa: N802
        from PySide6.QtGui import QColor, QPainter
        c = getattr(self, '_model_colors', None)
        if not c:
            return super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        border = c['focus_ring'] if self.hasFocus() else c['decorative_border']
        painter.setPen(QPen(QColor(border), 1))
        painter.setBrush(QColor(c['surface_hover']) if self.underMouse() else Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 10, 10)
        painter.setPen(QColor(c['muted']))
        label = self.fontMetrics().elidedText(self.currentText(), Qt.TextElideMode.ElideRight,
                                              max(0, self.width() - 36))
        painter.drawText(self.rect().adjusted(10, 0, -26, 0),
                         Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, label)
        painter.setPen(QPen(QColor(c['muted']), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        x, y = self.width() - 15, self.height() / 2
        painter.drawLine(QPointF(x - 4, y - 2), QPointF(x, y + 2))
        painter.drawLine(QPointF(x, y + 2), QPointF(x + 4, y - 2))


class NonElidingModelSelector(QComboBox):
    """G1.1-R3 模型选择器：真实字体度量换行完整绘制，禁止任何 elide/裁切。

    - 项目选择器 `SafeSelectorComboBox` 的防裁切/省略行为保持原样；
    - 模型名不省略、不裁切：按钮内按可用宽度自动换行并撑高自身，
      至少保留两行显示能力；弹出列表关闭省略并支持内部滚动；
    - 兼容 `currentText` / `currentIndexChanged` / `setCurrentIndex` /
      `addItem` / `itemData` / `findData` / `required_width` /
      `refresh_metrics` / `elided_current_text`（返回全文）等既有调用。
    """

    def __init__(self, parent=None, *, sample: str = SELECTOR_SAMPLE_TEXT):
        super().__init__(parent)
        self._sample = sample
        self._last_wrapped_height = 38
        self._style_min_h = 38
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumWidth(self.required_width())
        view = self.view()
        view.setTextElideMode(Qt.TextElideMode.ElideNone)
        view.setWordWrap(True)
        view.setUniformItemSizes(False)
        view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setMaxVisibleItems(6)
        self.currentIndexChanged.connect(self._on_current_index_changed)

    def _on_current_index_changed(self, *_):
        self.refresh_metrics()

    def required_width(self) -> int:
        sample = getattr(self, "_sample", SELECTOR_SAMPLE_TEXT)
        return (selector_min_width(self.fontMetrics(), sample,
                                   arrow=SELECTOR_ARROW_W, padding=SELECTOR_PAD_X)
                + 2 * SELECTOR_PAD_X)

    def text_width(self) -> int:
        return max(0, self.width() - SELECTOR_TEXT_MARGIN)

    def elided_current_text(self) -> str:
        """兼容旧调用名；R3 契约下模型名永不省略，返回完整文案。"""
        return str(self.currentText() or "")

    def setMinimumWidth(self, minw: int) -> None:  # noqa: N802
        super().setMinimumWidth(max(int(minw), self.required_width()))

    def setMinimumHeight(self, minh: int) -> None:  # noqa: N802
        # QSS polish 会按 min-height + padding 写入基础最小高度；换行所需高度只增不覆盖它。
        self._style_min_h = max(int(minh), 38)
        super().setMinimumHeight(max(self._style_min_h, self._wrapped_height()))

    def _line_count(self, text: str, width: int) -> int:
        """用 QTextLayout（与 QPainter.drawText 同一排版引擎）计算真实换行行数。"""
        text = str(text or "")
        if not text:
            return 1
        layout = QTextLayout(text, self.font())
        layout.beginLayout()
        lines = 0
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(max(1, int(width)))
            lines += 1
        layout.endLayout()
        return max(1, lines)

    def _wrapped_height(self) -> int:
        fm = self.fontMetrics()
        width = max(self.required_width() - SELECTOR_TEXT_MARGIN,
                    self.width() - SELECTOR_TEXT_MARGIN)
        lines = self._line_count(self.currentText(), width)
        return max(38, 12 + lines * fm.lineSpacing())

    def refresh_metrics(self) -> None:
        needed = self.required_width()
        if self.minimumWidth() < needed:
            super().setMinimumWidth(needed)
        height = self._wrapped_height()
        needed_h = max(self._style_min_h, height)
        if self.minimumHeight() != needed_h:
            super().setMinimumHeight(needed_h)
        changed = height != self._last_wrapped_height
        self._last_wrapped_height = height
        if changed:
            self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:  # noqa: N802
        hint = super().sizeHint()
        return QSize(max(hint.width(), self.required_width()),
                     max(hint.height(), self._wrapped_height()))

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        hint = super().minimumSizeHint()
        return QSize(max(hint.width(), self.required_width()),
                     max(hint.height(), self._wrapped_height()))

    def paintEvent(self, event) -> None:  # noqa: N802
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        # 清空 style 文本，避免 Qt 默认 CE_ComboBoxLabel 做单行省略绘制。
        option.currentText = ""
        painter = QStylePainter(self)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option)
        text_rect = option.rect.adjusted(
            SELECTOR_PAD_X, 6, -(SELECTOR_TEXT_MARGIN - SELECTOR_PAD_X), -6)
        painter.setPen(option.palette.color(QPalette.ColorRole.WindowText))
        painter.drawText(
            text_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            | int(Qt.TextFlag.TextWordWrap),
            str(self.currentText() or ""))
        # QSS ::drop-down 透明时显式绘制 24 DIP 箭头区的下拉折线。
        pen = QPen(self.palette().color(QPalette.ColorRole.WindowText), 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        cx = self.width() - 6 - SELECTOR_ARROW_W / 2.0
        cy = self.height() / 2.0
        painter.drawLine(QPointF(cx - 4, cy - 2), QPointF(cx, cy + 2))
        painter.drawLine(QPointF(cx, cy + 2), QPointF(cx + 4, cy - 2))

    def showPopup(self) -> None:  # noqa: N802
        view = self.view()
        view.setMinimumWidth(max(self.width(), self.required_width() + 120))
        view.setMaximumHeight(260)
        super().showPopup()

    def event(self, event) -> bool:
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.Resize):
            self.refresh_metrics()
        return super().event(event)


def _shadow_color(value: str) -> QColor:
    match = re.match(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)"
                     r"(?:\s*,\s*([\d.]+))?\s*\)", str(value or ""))
    if match:
        color = QColor(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        color.setAlphaF(float(match.group(4)) if match.group(4) else 1.0)
        return color
    return QColor(value or "#203D30")


class ShadowBackdrop(QFrame):
    """纯背景层：承载柔和阴影，自身没有文字子节点，避免 QGraphicsDropShadowEffect 模糊文本。

    作为目标卡片/面板的兄弟控件 ``stackUnder(target)``，跟随其几何与可见性。
    """

    def __init__(self, target: QWidget, *, theme: str = "dark", level: int = 1):
        super().__init__(target.parentWidget())
        self._target = target
        self.setObjectName("ShadowBackdrop")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.stackUnder(target)
        self.set_theme(theme, level)
        self.sync_geometry()
        target.installEventFilter(self)

    def set_theme(self, theme: str, level: int = 1) -> None:
        name = _theme_name(theme)
        spec = material(max(0, min(3, int(level))), name)
        fill = spec["fill"]
        color = str(fill.get("from")) if isinstance(fill, dict) else str(fill)
        alpha = max(0.35, float(spec["alpha"]))
        self.setStyleSheet(
            f"QFrame#ShadowBackdrop {{ background: {rgba(color, alpha)};"
            f" border: none; border-radius: {spec['radius']}px; }}")
        shadow = parse_shadow(spec["shadow"])
        effect = QGraphicsDropShadowEffect(self)
        effect.setOffset(shadow["dx"], shadow["dy"])
        effect.setBlurRadius(shadow["blur"])
        effect.setColor(_shadow_color(shadow["color"]))
        self.setGraphicsEffect(effect)

    def sync_geometry(self) -> None:
        try:
            self.setGeometry(self._target.geometry())
            self.setVisible(self._target.isVisible())
        except RuntimeError:  # pragma: no cover - 目标已销毁
            self.deleteLater()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        try:
            if obj is self._target:
                kind = event.type()
                if kind in (QEvent.Type.Resize, QEvent.Type.Move,
                            QEvent.Type.Show, QEvent.Type.Hide):
                    self.sync_geometry()
                elif kind == QEvent.Type.Destroy:
                    self.deleteLater()
        except RuntimeError:  # pragma: no cover - teardown race
            return False
        return super().eventFilter(obj, event)


def apply_card_shadow(target: QWidget, theme: str = "dark",
                      level: int = 1) -> ShadowBackdrop:
    """给纯容器/卡片挂一层柔和阴影背景（不模糊内部文字）。"""
    return ShadowBackdrop(target, theme=theme, level=level)
