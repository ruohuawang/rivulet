"""G1.1-R A 包：Windows 10 可用的自绘圆角窗口外壳与标题栏。

设计契约（docs/G1.1_R_CONTRACTS.md §1）：

- 顶层窗口使用 ``FramelessWindowHint`` + ``WA_TranslucentBackground``；
- 圆角由 ``QPainter`` 抗锯齿路径绘制，外边缘由 ``setMask`` 真实裁切，
  内容区以同样半径裁切底部两角；正常窗口 14 DIP，弹窗 16 DIP，最大化 0；
- 标题栏 40 DIP，与客户区同材质，左侧品牌标识 + 窗口标题，右侧适用按钮；
- 阴影只在有限外边距内分层绘制，**绝不对整窗设置低 opacity**（避免文字模糊）；
- 高对比度 / 减少透明度 / 远程会话：实心回退、无半透明、无阴影；
- 交互：优先 ``QWindow.startSystemMove`` / ``startSystemResize``，失败时
  提供手动拖动/缩放兜底；双击标题栏最大化/还原；Alt+Space 键盘系统菜单。

本模块只负责绘制与交互；安装、主题注册表与 Win32 原生事件过滤由
``window_chrome.py`` 负责。
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable, Iterable

from rivulet import __version__

from PySide6.QtCore import (
    QEvent, QObject, QPoint, QPointF, QRect, QRectF, Qt, QTimer,
)
from PySide6.QtGui import (
    QColor, QMouseEvent, QPainter, QPainterPath, QPen, QPolygon, QRegion,
)
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QComboBox, QHBoxLayout, QLabel, QLayout, QLineEdit,
    QMenu, QToolButton, QVBoxLayout, QWidget,
)

#: 标题栏高度（DIP）
TITLEBAR_HEIGHT = 40
#: 正常窗口 / 弹窗圆角（DIP）
NORMAL_RADIUS = 14
POPUP_RADIUS = 16
#: 外部阴影边距（DIP）：G1.1-R2 P1-5 移除自绘黑色外阴影，内容填满窗口可见区域
SHADOW_MARGIN = 0
#: 按钮命中区与图标尺寸（DIP）
BUTTON_HIT = 40
BUTTON_ICON = 16
#: 边缘/角缩放命中带（DIP）
EDGE_ZONE = 8

#: 各类角色的窗口按钮集合
POPUP_ROLES = frozenset({"approval", "dialog", "settings"})
_POPUP_BUTTON_ROLES: dict[str, tuple[str, ...]] = {
    "approval": ("close",),
    "dialog": ("close",),
    "settings": ("minimize", "close"),
}
NORMAL_BUTTON_ROLES = ("minimize", "maximize", "close")

_BUTTON_LABELS = {
    "minimize": ("最小化", "最小化窗口"),
    "maximize": ("最大化", "最大化窗口"),
    "restore": ("还原", "还原窗口"),
    "close": ("关闭", "关闭窗口"),
    "move": ("移动", "使用键盘或鼠标移动窗口"),
    "size": ("大小", "使用键盘或鼠标调整窗口大小"),
}

_FALLBACK_COLORS = {
    "light": {
        "canvas": "#EDF5F0",
        "surface": "#F7FBF8",
        "text": "#203D30",
        "muted": "#4D685A",
        "border": "#C7DFD1",
        "border_strong": "#6E8F80",
        "hover": "#DDEDE4",
        "pressed": "#C9E2D5",
        "danger": "#B4373B",
    },
    "dark": {
        "canvas": "#151B19",
        "surface": "#1D2622",
        "text": "#EEF3F1",
        "muted": "#AFC4B9",
        "border": "#426356",
        "border_strong": "#7FA593",
        "hover": "#2B3A33",
        "pressed": "#364A40",
        "danger": "#F08386",
    },
}


def _blend_hex(first: str, second: str, first_ratio: float) -> str:
    """把两个 #RRGGBB 颜色按比例混合，生成柔和装饰线。"""
    def rgb(value: str) -> tuple[int, int, int]:
        text = str(value).strip().lstrip("#")
        if len(text) == 3:
            text = "".join(ch * 2 for ch in text)
        return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))

    a, b = rgb(first), rgb(second)
    ratio = max(0.0, min(1.0, float(first_ratio)))
    return "#{:02X}{:02X}{:02X}".format(*(
        int(round(x * ratio + y * (1.0 - ratio))) for x, y in zip(a, b)
    ))


def resolve_shell_colors(theme: str, *, solid_fallback: bool = False) -> dict[str, str]:
    """从共享调色板读取外壳配色；失败时退回内置可读色。"""
    name = "light" if str(theme or "").strip().lower() == "light" else "dark"
    colors = dict(_FALLBACK_COLORS[name])
    try:
        from rivulet.desktop.theme import palette

        c = palette(name)
        canvas = str(c.get("canvas") or c.get("background") or colors["canvas"])
        control_border = str(c.get("border") or colors["border"])
        colors.update({
            "canvas": canvas,
            "surface": str(c.get("surface") or colors["surface"]),
            "text": str(c.get("text_primary") or c.get("text") or colors["text"]),
            "muted": str(c.get("text_secondary") or c.get("muted") or colors["muted"]),
            # B 包拆分装饰线与控制线后优先使用 decorative_border；旧 token 下与画布混合
            "border": str(
                c.get("decorative_border")
                or _blend_hex(control_border, canvas, 0.35)
            ),
            "border_strong": str(c.get("border_strong") or c.get("focus") or colors["border_strong"]),
            "hover": str(c.get("surface_hover") or c.get("surface_secondary") or colors["hover"]),
            "pressed": str(c.get("surface_pressed") or colors["pressed"]),
            "danger": str(c.get("danger") or colors["danger"]),
        })
    except Exception:  # pragma: no cover - 调色板不可用不阻断外壳
        pass
    if solid_fallback:
        # 高对比度 / 减少透明度 / 远程会话：边框必须清晰可读
        colors["border"] = colors["border_strong"]
    return colors


def rounded_path(rect: QRect, radius: int, *, top: bool = True,
                 bottom: bool = True) -> QPainterPath:
    """生成抗锯齿圆角路径；可单独关闭上/下两角（内容区仅底部圆角）。"""
    path = QPainterPath()
    r = max(0, int(radius))
    if r <= 0:
        path.addRect(QRectF(rect))
        return path
    r = min(r, max(1, rect.width() // 2), max(1, rect.height() // 2))
    x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
    path.moveTo(x + (r if top else 0), y)
    path.lineTo(x + w - (r if top else 0), y)
    if top:
        path.arcTo(QRectF(x + w - 2 * r, y, 2 * r, 2 * r), 90, -90)
    else:
        path.lineTo(x + w, y)
    path.lineTo(x + w, y + h - (r if bottom else 0))
    if bottom:
        path.arcTo(QRectF(x + w - 2 * r, y + h - 2 * r, 2 * r, 2 * r), 0, -90)
    else:
        path.lineTo(x + w, y + h)
    path.lineTo(x + (r if bottom else 0), y + h)
    if bottom:
        path.arcTo(QRectF(x, y + h - 2 * r, 2 * r, 2 * r), -90, -90)
    else:
        path.lineTo(x, y + h)
    path.lineTo(x, y + (r if top else 0))
    if top:
        path.arcTo(QRectF(x, y, 2 * r, 2 * r), 180, -90)
    else:
        path.lineTo(x, y)
    path.closeSubpath()
    return path


def _region_from_path(path: QPainterPath) -> QRegion:
    """用足够密的曲线采样生成真实裁切区域，避免矩形窗口露出直角像素。"""
    polygon: QPolygon = path.toFillPolygon().toPolygon()
    if polygon.isEmpty():
        return QRegion()
    return QRegion(polygon)


class _BrandMark(QWidget):
    """orb 模块不可用时的静态品牌标记（不抢焦点、不拦截鼠标）。"""

    def __init__(self, parent: QWidget | None = None, *, theme: str = "light"):
        super().__init__(parent)
        self.setFixedSize(26, 26)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAccessibleName("Rivulet 品牌标识")
        self._colors = resolve_shell_colors(theme)

    def set_theme(self, theme: str) -> None:
        self._colors = resolve_shell_colors(theme)
        self.update()

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        accent = QColor(self._colors["border_strong"])
        fill = QColor(self._colors["hover"])
        rect = self.rect().adjusted(3, 3, -3, -3)
        painter.setBrush(fill)
        painter.setPen(QPen(accent, 1.2))
        painter.drawEllipse(rect)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawArc(rect.adjusted(3, 3, -3, -3), 30 * 16, 250 * 16)
        painter.drawArc(rect.adjusted(5, 5, -5, -5), 210 * 16, 220 * 16)


class _TitleButton(QToolButton):
    """自绘矢量图标标题栏按钮（命中区 40 DIP、图标 16 DIP、支持键盘焦点）。"""

    def __init__(self, role: str, parent: QWidget | None = None):
        super().__init__(parent)
        self._role = role
        name, tip = _BUTTON_LABELS.get(role, (role, role))
        self.setObjectName(f"Chrome{role.capitalize()}Button")
        self.setProperty("chromeButtonRole", role)
        self.setProperty("chromeIconSize", BUTTON_ICON)
        self.setAccessibleName(name)
        self.setToolTip(tip)
        self.setFixedSize(BUTTON_HIT, BUTTON_HIT)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoRaise(True)
        self._hover = False
        self._pressed = False
        self._colors = resolve_shell_colors("light")

    @property
    def chrome_role(self) -> str:
        return self._role

    def apply_colors(self, colors: dict[str, str]) -> None:
        self._colors = dict(colors)
        self.update()

    def enterEvent(self, event: Any) -> None:
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:
        self._hover = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self._pressed = True
        self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), Qt.GlobalColor.transparent)
        rect = self.rect().adjusted(2, 2, -2, -2)
        bg: QColor | None = None
        if self._pressed:
            bg = QColor(self._colors["pressed"])
        elif self._hover:
            bg = QColor(self._colors["hover"])
        if bg is not None:
            painter.setBrush(bg)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(QRectF(rect), 8, 8)

        glyph = QColor(self._colors["danger"]) if (
            self._role == "close" and (self._hover or self._pressed)
        ) else QColor(self._colors["text"])
        pen = QPen(glyph, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        half = BUTTON_ICON / 2.0
        if self._role == "minimize":
            painter.drawLine(QPointF(cx - half + 2, cy), QPointF(cx + half - 2, cy))
        elif self._role == "maximize":
            painter.drawRect(QRectF(cx - half + 2, cy - half + 2,
                                    BUTTON_ICON - 4, BUTTON_ICON - 4))
        elif self._role == "restore":
            painter.drawRect(QRectF(cx - half + 1, cy - half + 4,
                                    BUTTON_ICON - 5, BUTTON_ICON - 5))
            front = QRectF(cx - half + 5, cy - half + 1,
                           BUTTON_ICON - 5, BUTTON_ICON - 5)
            if bg is not None:
                painter.setBrush(bg)
            else:
                painter.setBrush(QColor(self._colors["canvas"]))
            painter.drawRect(front)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(front)
        elif self._role == "close":
            d = half - 2
            painter.drawLine(QPointF(cx - d, cy - d), QPointF(cx + d, cy + d))
            painter.drawLine(QPointF(cx + d, cy - d), QPointF(cx - d, cy + d))


class CloseButton(_TitleButton):
    """Compact close control using the same vector glyph as window chrome."""

    def __init__(self, parent=None, *, theme="light", label="关闭"):
        super().__init__("close", parent)
        self.setFixedSize(28, 28)
        self.setAccessibleName(label)
        self.setToolTip(label)
        self.set_theme(theme)

    def set_theme(self, theme):
        self.apply_colors(resolve_shell_colors(theme))


class ChromeTitleBar(QWidget):
    """自绘标题栏：品牌标识 + 标题 + 适用窗口按钮；拖动交由外壳处理。"""

    def __init__(self, shell: "ChromeShell", *, height: int = TITLEBAR_HEIGHT):
        super().__init__(shell)
        self._shell = shell
        self.setFixedHeight(height)
        self.setObjectName("RivuletChromeTitleBar")
        self.setAccessibleName("窗口标题栏")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.setAutoFillBackground(False)
        self._buttons: dict[str, _TitleButton] = {}
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(12, 0, 4, 0)
        self._layout.setSpacing(4)
        self._brand: QWidget | None = None
        self._title_label = QLabel("", self)
        self._title_label.setObjectName("ChromeTitleLabel")
        self._title_label.setAccessibleName("窗口标题")
        self._title_label.setSizePolicy(
            self._title_label.sizePolicy().horizontalPolicy(),
            self._title_label.sizePolicy().verticalPolicy(),
        )
        self._layout.addWidget(self._title_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self._version_label = QLabel(f"v{__version__}", self)
        self._version_label.setObjectName("ChromeVersionLabel")
        self._version_label.setAccessibleName(f"版本 {__version__}")
        self._layout.addWidget(self._version_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self._layout.addStretch(1)
        self._last_press_ms = 0
        self._last_press_pos = QPoint()
        self._manual_drag = False
        self._drag_global = QPoint()
        self._drag_window_pos = QPoint()
        self._system_move_started = False

    # ── 内容 ─────────────────────────────────────────────────────────────
    def build(self, *, theme: str, title: str, buttons: Iterable[str]) -> None:
        if self._brand is not None:
            self._layout.removeWidget(self._brand)
            self._brand.setParent(None)
            self._brand.deleteLater()
            self._brand = None
        try:
            from rivulet.desktop.orb import BrandOrbWidget

            brand: QWidget = BrandOrbWidget("idle", size=26, theme=theme, parent=self)
        except Exception:  # pragma: no cover - orb 不可用时退回静态品牌标记
            brand = _BrandMark(self, theme=theme)
        brand.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._brand = brand
        self._layout.insertWidget(0, self._brand, 0, Qt.AlignmentFlag.AlignVCenter)
        self.set_theme(theme)
        self.set_window_title(title)
        self.set_buttons(buttons)

    def set_window_title(self, title: str) -> None:
        self._title_label.setText(str(title or ""))
        self._title_label.setAccessibleName(str(title or "窗口标题"))

    def set_theme(self, theme: str) -> None:
        colors = resolve_shell_colors(theme, solid_fallback=self._shell.solid_fallback)
        self._colors = colors
        if self._brand is not None:
            setter = getattr(self._brand, "set_theme", None) or getattr(self._brand, "setTheme", None)
            if callable(setter):
                try:
                    setter(theme)
                except Exception:  # pragma: no cover
                    pass
        self._title_label.setStyleSheet(
            f"QLabel#ChromeTitleLabel {{ color: {colors['text']}; background: transparent; "
            f"font-weight: 600; }}"
        )
        self._version_label.setStyleSheet(
            f"QLabel#ChromeVersionLabel {{ color: {colors['muted']}; background: transparent; "
            f"font-size: 11px; font-weight: 400; padding: 0 4px; }}")
        for button in self._buttons.values():
            button.apply_colors(colors)
        self.update()

    def set_buttons(self, roles: Iterable[str]) -> None:
        wanted = tuple(roles)
        if tuple(self._buttons.keys()) == wanted:
            return
        for button in self._buttons.values():
            self._layout.removeWidget(button)
            button.setParent(None)
            button.deleteLater()
        self._buttons.clear()
        for role in wanted:
            button = _TitleButton(role, self)
            button.clicked.connect(getattr(self._shell, f"_on_{role}_clicked"))
            self._buttons[role] = button
            self._layout.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter)

    def buttons(self) -> list[_TitleButton]:
        return list(self._buttons.values())

    def button(self, role: str) -> _TitleButton | None:
        return self._buttons.get(role)

    def sync_maximize_state(self, maximized: bool) -> None:
        if maximized and "maximize" in self._buttons:
            old = self._buttons.pop("maximize")
            index = self._layout.indexOf(old)
            self._layout.removeWidget(old)
            old.setParent(None)
            old.deleteLater()
            button = _TitleButton("restore", self)
            button.clicked.connect(self._shell._on_restore_clicked)
            self._buttons["restore"] = button
            self._layout.insertWidget(index, button, 0, Qt.AlignmentFlag.AlignVCenter)
            button.apply_colors(getattr(self, "_colors", resolve_shell_colors("light")))
        elif not maximized and "restore" in self._buttons:
            old = self._buttons.pop("restore")
            index = self._layout.indexOf(old)
            self._layout.removeWidget(old)
            old.setParent(None)
            old.deleteLater()
            button = _TitleButton("maximize", self)
            button.clicked.connect(self._shell._on_maximize_clicked)
            self._buttons["maximize"] = button
            self._layout.insertWidget(index, button, 0, Qt.AlignmentFlag.AlignVCenter)
            button.apply_colors(getattr(self, "_colors", resolve_shell_colors("light")))

    # ── 拖动与双击 ────────────────────────────────────────────────────────
    @staticmethod
    def _is_interactive(widget: QWidget | None, stop_at: QWidget) -> bool:
        cur = widget
        while cur is not None and cur is not stop_at:
            if (isinstance(cur, (QAbstractButton, QLineEdit, QComboBox))
                    or cur.property("chromeNoDrag") is True):
                return True
            cur = cur.parentWidget()
        return False

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        child = self.childAt(event.position().toPoint())
        if self._is_interactive(child, self):
            self._manual_drag = False
            self._system_move_started = False
            super().mousePressEvent(event)
            return

        window = self._shell.target
        now = int(time.monotonic() * 1000)
        pos = event.globalPosition().toPoint()
        double_click = (now - self._last_press_ms <= QApplication.doubleClickInterval()
                        and (pos - self._last_press_pos).manhattanLength() <= 8)
        self._last_press_ms, self._last_press_pos = now, pos
        if double_click:
            self._last_press_ms = 0
            self._shell.toggle_maximize()
            event.accept()
            return

        self._system_move_started = self._shell.start_system_move()
        if not self._system_move_started:
            self._manual_drag = True
            self._drag_global = pos
            self._drag_window_pos = window.pos()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._manual_drag and (event.buttons() & Qt.MouseButton.LeftButton):
            delta = event.globalPosition().toPoint() - self._drag_global
            self._shell.target.move(self._drag_window_pos + delta)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._manual_drag = False
        self._system_move_started = False
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event: Any) -> None:
        if not (event.buttons() if hasattr(event, "buttons") else 0):
            self._manual_drag = False
        super().leaveEvent(event)

    def event(self, event: Any) -> bool:
        if event.type() in (QEvent.Type.FocusOut, QEvent.Type.WindowDeactivate,
                            QEvent.Type.Hide, QEvent.Type.UngrabMouse):
            self._manual_drag = False
            self._system_move_started = False
        return super().event(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._last_press_ms = 0
            self._shell.toggle_maximize()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class ChromeContentHost(QWidget):
    """承载原有内容/布局的内部容器，底角与客户区圆角一致裁切。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("RivuletContentHost")
        self.setAccessibleName("窗口内容")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.setAutoFillBackground(False)
        self._radius = 0

    def set_radius(self, radius: int) -> None:
        r = max(0, int(radius))
        if r == self._radius and (r == 0 or not self.mask().isEmpty()):
            return
        self._radius = r
        self._update_mask()

    def _update_mask(self) -> None:
        if self._radius <= 0:
            self.clearMask()
            return
        # Keep the binary child clip inside the antialiased shell outline.
        # A top-level window mask cannot represent fractional edge pixels.
        path = rounded_path(self.rect().adjusted(2, 0, -2, -2),
                            max(0, self._radius - 2), top=False, bottom=True)
        region = _region_from_path(path)
        if not region.isEmpty():
            self.setMask(region)

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        if self._radius > 0:
            self._update_mask()

    def paintEvent(self, _event: Any) -> None:
        QPainter(self).fillRect(self.rect(), Qt.GlobalColor.transparent)


class ChromeShell(QWidget):
    """顶层窗口内的圆角外壳：绘制阴影、圆角客户区、标题栏，管理交互。"""

    def __init__(self, window: QWidget, *, role: str, theme: str,
                 radius: int, titlebar_height: int = TITLEBAR_HEIGHT,
                 solid_fallback: bool = False,
                 capabilities: dict | None = None):
        super().__init__(window)
        self._target = window
        self._role = role
        self._theme = "light" if str(theme).lower() != "dark" else "dark"
        self._base_radius = int(radius)
        self._titlebar_height = int(titlebar_height)
        self._solid_fallback = bool(solid_fallback)
        self._capabilities = dict(capabilities or {})
        self._effective_radius = self._base_radius
        self._effective_margin = 0
        self._maximized = False
        self._syncing = False
        self._content_adopted = False
        self._colors = resolve_shell_colors(self._theme, solid_fallback=self._solid_fallback)
        self.setObjectName("RivuletChromeShell")
        # P0-4 根因修复：ChromeShell 承载标题栏与全部内容子控件，若设鼠标透明
        # 会让整个子树（含按钮/输入框/combobox）对鼠标穿透，点击落到空白顶层窗口。
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        self.setAutoFillBackground(False)

        self._titlebar = ChromeTitleBar(self, height=self._titlebar_height)
        self._host = ChromeContentHost(self)
        self._titlebar.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        self._host.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)

        self._titlebar.build(
            theme=self._theme,
            title=window.windowTitle(),
            buttons=self.button_roles(role),
        )
        # 壳、标题栏与内容区均可接收鼠标；仅纯装饰子控件鼠标透明
        self._extra_host_widgets: list[QWidget] = []
        window.installEventFilter(self)
        self._sync_geometry()
        self._sync_caption()

    # ── 公开属性 ─────────────────────────────────────────────────────────
    @property
    def target(self) -> QWidget:
        return self._target

    @property
    def host(self) -> ChromeContentHost:
        return self._host

    @property
    def titlebar(self) -> ChromeTitleBar:
        return self._titlebar

    @property
    def theme(self) -> str:
        return self._theme

    @property
    def role(self) -> str:
        return self._role

    @property
    def radius(self) -> int:
        return self._effective_radius

    @property
    def margin(self) -> int:
        return self._effective_margin

    @property
    def solid_fallback(self) -> bool:
        return self._solid_fallback

    @property
    def maximized(self) -> bool:
        return self._maximized

    @property
    def titlebar_height(self) -> int:
        return self._titlebar_height

    @staticmethod
    def base_radius(role: str) -> int:
        return POPUP_RADIUS if role in POPUP_ROLES else NORMAL_RADIUS

    @staticmethod
    def button_roles(role: str) -> tuple[str, ...]:
        if role in POPUP_ROLES:
            return _POPUP_BUTTON_ROLES.get(role, ("close",))
        return NORMAL_BUTTON_ROLES

    def capabilities(self) -> dict:
        return dict(self._capabilities)

    # ── 内容迁移 ─────────────────────────────────────────────────────────
    def adopt_content(self) -> None:
        """保留原内容：QMainWindow centralWidget 或顶层 QLayout 迁入内容容器。"""
        if self._content_adopted:
            return
        self._content_adopted = True
        window = self._target
        from PySide6.QtWidgets import QMainWindow

        if isinstance(window, QMainWindow):
            host_layout = QVBoxLayout(self._host)
            host_layout.setContentsMargins(0, 0, 0, 0)
            host_layout.setSpacing(0)
            central = window.takeCentralWidget()
            min_hint = central.minimumSizeHint() if central is not None else None
            if central is not None:
                central.setParent(self._host)
                host_layout.addWidget(central)
            menu_bar = window.menuBar()
            if menu_bar is not None and menu_bar.parent() is window:
                menu_bar.setParent(self._host)
                self._extra_host_widgets.append(menu_bar)
                host_layout.insertWidget(0, menu_bar)
            status_bar = window.statusBar()
            if status_bar is not None and status_bar.parent() is window:
                status_bar.setParent(self._host)
                self._extra_host_widgets.append(status_bar)
                host_layout.addWidget(status_bar)
            if min_hint is not None and min_hint.isValid():
                self._preserve_minimum_size(window, min_hint)
            return

        # QWidget.setLayout 会把原布局连同所有布局项/JOB 一起迁到 host，
        # 并自动把 item 中的控件 reparent 到 host（先手动 setParent 会清空布局！）
        old_layout = window.layout()
        if old_layout is not None:
            min_hint = old_layout.minimumSize()
            self._host.setLayout(old_layout)
            if min_hint.isValid():
                self._preserve_minimum_size(window, min_hint)

    def _preserve_minimum_size(self, window: QWidget, content_min) -> None:
        """迁移布局后保留内容最小尺寸下界，防止有父窗口的 QDialog.exec() 压扁窗口。

        顶层窗口迁入 shell 后自身不再持有布局，sizeHint/minimumSizeHint 退化为
        极小值；带 parent 的模态 QDialog 在 exec() 时会按该退化值重设几何，
        仅剩标题栏高度，导致审批按钮落到窗口外无法被真实鼠标点击。
        """
        try:
            min_w = max(1, int(content_min.width()))
            min_h = max(1, int(content_min.height()) + self._titlebar_height)
            cur = window.minimumSize()
            window.setMinimumSize(max(cur.width(), min_w), max(cur.height(), min_h))
        except RuntimeError:  # pragma: no cover
            pass

    # ── 主题与几何 ────────────────────────────────────────────────────────
    def set_theme(self, theme: str, *,
                  solid_fallback: bool | None = None,
                  capabilities: dict | None = None) -> None:
        self._theme = "light" if str(theme or "").lower() != "dark" else "dark"
        if solid_fallback is not None:
            self._solid_fallback = bool(solid_fallback)
        if capabilities is not None:
            self._capabilities = dict(capabilities)
        self._colors = resolve_shell_colors(self._theme, solid_fallback=self._solid_fallback)
        from rivulet.desktop.windows.window_surface import set_surface_color
        set_surface_color(self._target, self._colors["canvas"])
        self._titlebar.set_theme(self._theme)
        self._sync_geometry()
        self.update()

    def _sync_caption(self) -> None:
        try:
            self._target.setWindowTitle(self._target.windowTitle())
        except RuntimeError:  # pragma: no cover
            pass

    def _sync_geometry(self, *, snap_maximized: bool = False) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            window = self._target
            w, h = max(1, window.width()), max(1, window.height())
            if self.geometry() != QRect(0, 0, w, h):
                self.setGeometry(0, 0, w, h)
            maximized = bool(window.windowState() & Qt.WindowState.WindowMaximized)
            self._maximized = maximized
            margin = 0 if (maximized or self._solid_fallback) else SHADOW_MARGIN
            radius = 0 if maximized else self._base_radius
            self._effective_margin = margin
            self._effective_radius = radius

            if snap_maximized and maximized and os.name == "nt":
                screen = window.screen() or QApplication.primaryScreen()
                if screen is not None:
                    available = screen.availableGeometry()
                    if window.geometry() != available:
                        window.setGeometry(available)
                        w, h = max(1, window.width()), max(1, window.height())
                        if self.geometry() != QRect(0, 0, w, h):
                            self.setGeometry(0, 0, w, h)

            surface = QRect(margin, margin, max(1, w - 2 * margin),
                            max(1, h - 2 * margin))
            tb_rect = QRect(surface.x(), surface.y(), surface.width(),
                            min(self._titlebar_height, surface.height()))
            host_rect = QRect(surface.x(), surface.y() + tb_rect.height(),
                              surface.width(), max(0, surface.height() - tb_rect.height()))
            if self._titlebar.geometry() != tb_rect:
                self._titlebar.setGeometry(tb_rect)
            if self._host.geometry() != host_rect:
                self._host.setGeometry(host_rect)
            self._host.set_radius(radius)
            self._titlebar.sync_maximize_state(maximized)

            from rivulet.desktop.windows.window_surface import clip_surface
            clip_surface(window, surface, radius)
            self.update()
        finally:
            self._syncing = False

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        from rivulet.desktop.windows.window_surface import uses_opaque_windows
        if uses_opaque_windows():
            # The native region clips the corners. Blend outline pixels
            # against the surface color instead of an uninitialized buffer.
            painter.fillRect(self.rect(), QColor(self._colors["canvas"]))
        # Windows uses an opaque backing store and a native region. Other
        # platforms retain the translucent surface and antialiased path.
        margin = self._effective_margin
        radius = self._effective_radius
        surface = QRect(margin, margin,
                        max(1, self.width() - 2 * margin),
                        max(1, self.height() - 2 * margin))

        # Draw the outline inside the surface without an outer shadow.
        path = rounded_path(surface, radius)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(self._colors["canvas"]))
        painter.drawPath(path)

        # 与客户区同材质的标题栏（无独立深色系统条）
        painter.save()
        painter.setClipPath(path)
        tb_height = min(self._titlebar_height, surface.height())
        title_rect = QRect(surface.x(), surface.y(), surface.width(), tb_height)
        painter.fillRect(title_rect, QColor(self._colors["canvas"]))
        if not self._solid_fallback:
            line = QColor(self._colors["border"])
            line.setAlpha(140)
            painter.setPen(QPen(line, 1.0))
            painter.drawLine(surface.x(), surface.y() + tb_height - 1,
                             surface.x() + surface.width(), surface.y() + tb_height - 1)
        painter.restore()

        border = QColor(self._colors["border_strong"] if self._solid_fallback
                        else self._colors["border"])
        painter.setPen(QPen(border, 1.0 if not self._solid_fallback else 1.5))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        outline = QPainterPath()
        outline.addRoundedRect(QRectF(surface).adjusted(.5, .5, -.5, -.5), radius, radius)
        painter.drawPath(outline)

    # ── 交互 ─────────────────────────────────────────────────────────────
    def toggle_maximize(self) -> None:
        if self._maximized:
            self._target.showNormal()
        else:
            self._target.showMaximized()

    def _on_minimize_clicked(self) -> None:
        self._target.showMinimized()

    def _on_maximize_clicked(self) -> None:
        self._target.showMaximized()

    def _on_restore_clicked(self) -> None:
        self._target.showNormal()

    def _on_close_clicked(self) -> None:
        self._target.close()

    def start_system_move(self) -> bool:
        handle = self._target.windowHandle()
        if handle is not None:
            try:
                if bool(handle.startSystemMove()):
                    return True
            except (RuntimeError, AttributeError):  # pragma: no cover
                pass
        return False

    def start_system_resize(self, edges: Qt.Edges) -> bool:
        handle = self._target.windowHandle()
        if handle is not None:
            try:
                if bool(handle.startSystemResize(edges)):
                    return True
            except (RuntimeError, AttributeError):  # pragma: no cover
                pass
        return False

    def build_system_menu(self) -> QMenu:
        """构造 Alt+Space 键盘可达系统菜单（还原/移动/大小/最小化/最大化/关闭）。"""
        from rivulet.desktop.widgets.popup_menu import SurfaceMenu
        menu = SurfaceMenu(self._target, theme=self._theme)
        menu.setObjectName("ChromeSystemMenu")
        menu.setAccessibleName("窗口系统菜单")
        maximized = self._maximized

        def add(label: str, slot: Callable[[], None], enabled: bool = True) -> None:
            action = menu.addAction(label)
            action.triggered.connect(slot)
            action.setEnabled(enabled)

        add("还原", self._on_restore_clicked, maximized)
        add("移动", self.start_system_move)
        add("大小", lambda: self.start_system_resize(Qt.Edges.Right | Qt.Edges.Bottom),
            not maximized)
        add("最小化", self._on_minimize_clicked)
        add("最大化" if not maximized else "还原",
            self._on_maximize_clicked if not maximized else self._on_restore_clicked)
        menu.addSeparator()
        add("关闭", self._on_close_clicked)
        return menu

    def show_system_menu(self) -> QMenu:
        menu = self.build_system_menu()
        pos = self._target.mapToGlobal(QPoint(self._titlebar_height, self._titlebar_height))
        menu.exec(pos)
        return menu

    # ── 事件过滤 ─────────────────────────────────────────────────────────
    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if obj is not self._target:
            return False
        kind = event.type()
        if kind in (QEvent.Type.Resize, QEvent.Type.Move,
                    QEvent.Type.DevicePixelRatioChange,
                    QEvent.Type.ScreenChangeInternal,
                    QEvent.Type.PaletteChange, QEvent.Type.ThemeChange,
                    QEvent.Type.WinIdChange, QEvent.Type.Show):
            self._sync_geometry()
        elif kind == QEvent.Type.WindowStateChange:
            self._sync_geometry(snap_maximized=True)
        return False

    def closeEvent(self, event: Any) -> None:  # pragma: no cover - 窗口销毁清理
        try:
            self._target.removeEventFilter(self)
        except RuntimeError:
            pass
        super().closeEvent(event)
