"""G1.1-R A 包：应用自有顶层窗口的自绘统一圆角框架（Windows 10 可用）。

契约（docs/G1.1_R_CONTRACTS.md §1）：

- ``install_chrome(window, role, theme=None)`` 用 ``FramelessWindowHint`` +
  ``WA_TranslucentBackground`` + ``QPainter`` 抗锯齿圆角路径 + ``setMask``
  真实裁切替换 Win10 上失败的原生标题栏方案；正常窗口 14 DIP、弹窗 16 DIP，
  最大化 0；标题栏 40 DIP，与客户区同材质；
- 必须保留原有内容：QMainWindow 的 centralWidget、QWidget 的顶层 QLayout
  迁入 ``content_host(window)``；重复调用幂等；
- 交互优先 ``QWindow.startSystemMove`` / ``startSystemResize``，并以 Win10
  ``WM_NCHITTEST`` 补充边缘/角缩放与 Snap；双击最大化/还原、Alt+Space 系统菜单、
  键盘关闭、DPI/屏幕切换重算半径与边距；
- 阴影只在有限外边距绘制；禁止整窗低 opacity；高对比度/减少透明度/远程会话
  使用可读实色回退；桌宠 ``role="pet"`` 保持无边框悬浮；
- 返回字典中的 ``capabilities["gaps"]`` 如实列出未达成/未验证能力。

同时保留 ``WindowChromeController`` 旧接口（apply/apply_all/refresh/
capabilities/current_theme/infer_role/detach）、``default_chrome_controller``、
``WINDOW_ROLES``、``ROLE_BY_CLASS`` 与 ``create_message_box`` 工厂，
保证在未完全接线的窗口上也能平滑过渡。
"""
from __future__ import annotations

import ctypes
import os
import sys
import time
import weakref
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from PySide6.QtCore import (
    QAbstractNativeEventFilter, QByteArray, QEvent, QObject, QPoint, QRect, QSize,
    Qt, QTimer,
)
from PySide6.QtGui import QKeyEvent, QKeySequence, QMouseEvent
from PySide6.QtWidgets import (
    QApplication, QDialog, QMainWindow, QMessageBox, QWidget,
)
from shiboken6 import isValid as _shiboken_valid

from rivulet.desktop.windows.chrome_shell import (
    EDGE_ZONE, NORMAL_RADIUS, POPUP_RADIUS, POPUP_ROLES, SHADOW_MARGIN,
    TITLEBAR_HEIGHT, ChromeShell, resolve_shell_colors,
)
from rivulet.desktop.windows.native_titlebar import (
    apply_windows_system_backdrop,
    apply_windows_titlebar_theme,
    detect_visual_capabilities,
    resolve_titlebar_colors,
)

#: 契约 §1 冻结的角色
WINDOW_ROLES = ("workbench", "ide", "approval", "settings", "dialog", "pet", "host")

#: 无边框悬浮角色
FRAMELESS_ROLES = frozenset({"pet"})

#: 场景类窗口 → 角色映射（供 infer_role / apply_all 使用）
ROLE_BY_CLASS = {
    "AmbientWindow": "pet",
    "QuickCommand": "dialog",
    "Workbench": "workbench",
    "V3Workbench": "workbench",
    "ChatWindow": "ide",
    "SettingsWindow": "settings",
    "ModelSettingsDialog": "dialog",
    "ApprovalDialog": "approval",
    "WorkspaceHost": "host",
}

#: 窗口角色集合内所有需要标题栏的角色
CHROME_ROLES = frozenset(WINDOW_ROLES) - FRAMELESS_ROLES

# ── Win32 常量与结构（仅 Windows 原生事件过滤使用） ──────────────────────
_WM_NCHITTEST = 0x0084
_WM_NCLBUTTONDBLCLK = 0x00A3
_WM_SYSKEYDOWN = 0x0104
_WM_DPICHANGED = 0x02E0
_WM_DISPLAYCHANGE = 0x007E
_VK_SPACE = 0x20
_HTCLIENT = 1
_HTCAPTION = 2
_HTLEFT = 10
_HTRIGHT = 11
_HTTOP = 12
_HTTOPLEFT = 13
_HTTOPRIGHT = 14
_HTBOTTOM = 15
_HTBOTTOMLEFT = 16
_HTBOTTOMRIGHT = 17

_EDGE_HT = {
    (Qt.Edge.LeftEdge, Qt.Edge.TopEdge): _HTTOPLEFT,
    (Qt.Edge.RightEdge, Qt.Edge.TopEdge): _HTTOPRIGHT,
    (Qt.Edge.LeftEdge, Qt.Edge.BottomEdge): _HTBOTTOMLEFT,
    (Qt.Edge.RightEdge, Qt.Edge.BottomEdge): _HTBOTTOMRIGHT,
    (Qt.Edge.LeftEdge,): _HTLEFT,
    (Qt.Edge.RightEdge,): _HTRIGHT,
    (Qt.Edge.TopEdge,): _HTTOP,
    (Qt.Edge.BottomEdge,): _HTBOTTOM,
}

if os.name == "nt":
    from ctypes import wintypes

    class _MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", wintypes.POINT),
            ("lPrivate", wintypes.DWORD),
        ]

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]
else:  # pragma: no cover - 单测在 Windows 上运行，其他平台仅占位
    _MSG = None  # type: ignore[assignment,misc]
    _RECT = None  # type: ignore[assignment,misc]


@dataclass
class _Installation:
    window_ref: Any
    shell: ChromeShell
    role: str
    theme: str
    result: dict = field(default_factory=dict)

    @property
    def window(self) -> QWidget | None:
        try:
            w = self.window_ref()
        except ReferenceError:  # pragma: no cover
            return None
        if w is None:
            return None
        try:
            return w if _shiboken_valid(w) else None
        except RuntimeError:
            return None


# 模块级注册表：与窗口同生命周期，销毁/卸载时清理
_INSTALLATIONS: dict[int, _Installation] = {}
_HWND_TO_ID: dict[int, int] = {}
_NATIVE_FILTER: Any = None
_APP_FILTER: Any = None
_CURRENT_THEME: str | None = None
_ACTIVE_CONTROLLERS: list["WindowChromeController"] = []


def _valid_window(window: QWidget | None) -> bool:
    if window is None:
        return False
    try:
        return bool(_shiboken_valid(window))
    except RuntimeError:  # pragma: no cover - 已被 Qt 销毁
        return False


def _prune() -> None:
    for key in list(_INSTALLATIONS):
        inst = _INSTALLATIONS[key]
        window = inst.window
        if window is None or not _valid_window(window):
            _INSTALLATIONS.pop(key, None)
            for hwnd, mapped in list(_HWND_TO_ID.items()):
                if mapped == key:
                    _HWND_TO_ID.pop(hwnd, None)
    if not _INSTALLATIONS:
        app = QApplication.instance()
        global _NATIVE_FILTER, _APP_FILTER
        if _NATIVE_FILTER is not None and app is not None:
            try:
                app.removeNativeEventFilter(_NATIVE_FILTER)
            except (RuntimeError, AttributeError):  # pragma: no cover
                pass
            _NATIVE_FILTER = None
        if _APP_FILTER is not None and app is not None:
            try:
                app.removeEventFilter(_APP_FILTER)
            except (RuntimeError, AttributeError):  # pragma: no cover
                pass
            _APP_FILTER = None


_REFRESHING_HWND_MAP = False


def _refresh_hwnd_map() -> None:
    """窗口 show / WinIdChange 后重建原生句柄映射（Win10 可能重建 HWND）。

    原生事件过滤器内禁止调用 ``QWidget.winId()`` 强制创建/重建 HWND：
    该调用会再次派发原生事件并导致无限递归（Win10 实机已复现）。
    """
    global _REFRESHING_HWND_MAP
    if _REFRESHING_HWND_MAP:
        return
    _REFRESHING_HWND_MAP = True
    try:
        valid_keys = set()
        for key, inst in list(_INSTALLATIONS.items()):
            window = inst.window
            if window is None or not _valid_window(window):
                _INSTALLATIONS.pop(key, None)
                continue
            valid_keys.add(key)
            try:
                handle = window.windowHandle()
                if handle is None:
                    continue
                hwnd = _resolve_hwnd(window)
                if hwnd:
                    _HWND_TO_ID[hwnd] = key
            except RuntimeError:
                continue
        # 同步清理指向已移除/失效安装的 HWND 映射
        for hwnd, mapped in list(_HWND_TO_ID.items()):
            if mapped not in valid_keys:
                _HWND_TO_ID.pop(hwnd, None)
    finally:
        _REFRESHING_HWND_MAP = False


def _resolve_hwnd(window: QWidget) -> int:
    handle = window.windowHandle()
    if handle is not None:
        try:
            hwnd = int(handle.winId())
        except (RuntimeError, TypeError, ValueError, AttributeError):
            hwnd = 0
        if hwnd:
            return hwnd
    try:
        return int(window.winId())
    except (RuntimeError, TypeError, ValueError):
        return 0


def _windows_build() -> int:
    try:
        return int(getattr(sys.getwindowsversion(), "build", 0))
    except (AttributeError, TypeError, ValueError):  # pragma: no cover
        return 0


def _detect_capabilities(window: QWidget | None = None) -> dict:
    """合并系统能力、平台信息与 Win11 原生圆角探测（不冒称 Win10 支持）。"""
    try:
        caps = dict(detect_visual_capabilities())
    except Exception:  # pragma: no cover
        caps = {"high_contrast": True, "reduce_transparency": True,
                "remote_session": False, "platform": os.name}
    app = QApplication.instance()
    platform = str(app.platformName()) if app is not None else "none"
    build = _windows_build() if os.name == "nt" else 0
    supports_native_round = bool(os.name == "nt" and build >= 22000)
    caps.update({
        "self_drawn_chrome": True,
        "platform_qpa": platform,
        "windows_build": build,
        "native_rounded_corners_supported": supports_native_round,
        # Win10 无 DWMWA_WINDOW_CORNER_PREFERENCE；由自绘路径 + setMask 保证 14/16 DIP
        "native_rounded_corners": False,
        "solid_fallback": bool(caps.get("high_contrast")
                               or caps.get("reduce_transparency")
                               or caps.get("remote_session")),
        "device_pixel_ratio": float(window.devicePixelRatio()) if window is not None else 1.0,
    })
    return caps


def _gaps(caps: dict, *, role: str, system_move_ok: bool | None = None) -> list[str]:
    """如实列出未达成或当前平台无法验证的能力。"""
    gaps: list[str] = []
    platform_qpa = str(caps.get("platform_qpa") or "")
    if platform_qpa != "windows":
        gaps.append(
            f"QPA '{platform_qpa}' cannot verify Win32 system move/resize, "
            "WM_NCHITTEST, Snap or real desktop compositing; offscreen is unit-test only"
        )
    if not caps.get("native_rounded_corners_supported"):
        gaps.append(
            "Windows 10 has no DWMWA_WINDOW_CORNER_PREFERENCE (33/34/35/36/38 "
            "return E_INVALIDARG); rounded corners are self-drawn via QPainter alpha"
        )
    if caps.get("solid_fallback"):
        reasons = []
        if caps.get("high_contrast"):
            reasons.append("high contrast")
        if caps.get("reduce_transparency"):
            reasons.append("reduced transparency")
        if caps.get("remote_session"):
            reasons.append("remote session")
        gaps.append("solid opaque fallback (no shadow/translucency): " + ", ".join(reasons))
    if system_move_ok is False:
        gaps.append(
            "QWindow.startSystemMove unavailable on this QPA; manual drag fallback active "
            "(real Windows QPA uses system move + Snap)"
        )
    if role in FRAMELESS_ROLES:
        gaps.append("pet role intentionally has no chrome/titlebar")
    return gaps


def _button_rects(window: QWidget, shell: ChromeShell) -> list[QRect]:
    rects: list[QRect] = []
    for button in shell.titlebar.buttons():
        top_left = button.mapTo(window, QPoint(0, 0))
        rects.append(QRect(top_left, button.size()))
    return rects


def _over_rects(pos: QPoint, rects: Iterable[QRect], pad: int = 2) -> bool:
    for rect in rects:
        if rect.adjusted(-pad, -pad, pad, pad).contains(pos):
            return True
    return False


def edge_hit(pos: QPoint, size: QSize, *, titlebar_height: int = TITLEBAR_HEIGHT,
             margin: int = SHADOW_MARGIN, maximized: bool = False,
             button_rects: Iterable[QRect] = (),
             edge_zone: int = EDGE_ZONE) -> Qt.Edges:
    """纯函数：判断窗口坐标（DIP）是否落在边缘/角缩放带。"""
    edges = Qt.Edges(0)
    w, h = max(1, size.width()), max(1, size.height())
    x, y = int(pos.x()), int(pos.y())
    if x < 0 or y < 0 or x >= w or y >= h:
        return edges
    if _over_rects(pos, button_rects):
        return Qt.Edges(0)
    near_l = x <= edge_zone
    near_r = x >= w - edge_zone
    near_t = y <= edge_zone
    near_b = y >= h - edge_zone
    if maximized:
        return Qt.Edges.TopEdge if near_t else Qt.Edges(0)
    if near_l:
        edges |= Qt.Edge.LeftEdge
    if near_r:
        edges |= Qt.Edge.RightEdge
    if near_b:
        edges |= Qt.Edge.BottomEdge
    # 顶部极窄边缘属于缩放带；标题栏中部留给拖动（startSystemMove / HTCAPTION）
    if near_t and (y <= max(margin, 4) or near_l or near_r):
        edges |= Qt.Edge.TopEdge
    return edges


def nchittest_code(pos: QPoint, size: QSize, *, shell: ChromeShell,
                   system_move_ok: bool | None = None,
                   edge_zone: int = EDGE_ZONE) -> int:
    """根据窗口局部坐标（DIP）返回 Win32 WM_NCHITTEST 命中码。"""
    margins = shell.margin
    maximized = shell.maximized
    buttons = _button_rects(shell.target, shell)
    edges = edge_hit(pos, size, titlebar_height=shell.titlebar_height,
                     margin=margins, maximized=maximized,
                     button_rects=buttons, edge_zone=edge_zone)
    if edges:
        bits = tuple(
            side for side in (Qt.Edge.LeftEdge, Qt.Edge.RightEdge,
                              Qt.Edge.TopEdge, Qt.Edge.BottomEdge)
            if edges & side
        )
        return _EDGE_HT.get(bits, _HTCLIENT)
    if system_move_ok is False:
        surface = QRect(margins, margins, max(1, size.width() - 2 * margins),
                        max(1, size.height() - 2 * margins))
        in_titlebar = (surface.contains(pos)
                       and pos.y() < surface.y() + shell.titlebar_height)
        if in_titlebar and not _over_rects(pos, buttons):
            return _HTCAPTION
    return _HTCLIENT


class _NativeHitTestFilter(QAbstractNativeEventFilter):
    """Win10 WM_NCHITTEST 补充：边缘/角系统缩放、Snap、双击最大化、Alt+Space。"""

    def nativeEventFilter(self, eventType: QByteArray | bytes, message: int) -> tuple[bool, int]:
        if os.name != "nt" or _MSG is None or message is None:
            return False, 0
        try:
            if b"windows" not in bytes(eventType):
                return False, 0
            msg = ctypes.cast(int(message), ctypes.POINTER(_MSG)).contents
            hwnd = int(msg.hwnd)
            key = _HWND_TO_ID.get(hwnd)
            if key is None:
                # 严禁在原生消息回调内遍历/创建其它窗口的 HWND：会破坏 Qt 的
                # 窗口创建状态并导致 Win10 访问冲突。映射由 Qt Show/WinIdChange
                # 延迟任务维护；此处只服务已知 HWND。
                return False, 0
            inst = _INSTALLATIONS.get(key)
            if inst is None:
                return False, 0
            shell = inst.shell
            window = inst.window
            if window is None:
                return False, 0

            if msg.message == _WM_NCHITTEST:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                rect = _RECT()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return False, 0
                x = ctypes.c_short(int(msg.lParam) & 0xFFFF).value
                y = ctypes.c_short((int(msg.lParam) >> 16) & 0xFFFF).value
                dpr = max(0.01, float(window.devicePixelRatio()))
                local = QPoint(int(round((x - rect.left) / dpr)),
                               int(round((y - rect.top) / dpr)))
                size = QSize(int(round((rect.right - rect.left) / dpr)),
                             int(round((rect.bottom - rect.top) / dpr)))
                code = nchittest_code(
                    local, size, shell=shell,
                    system_move_ok=shell.capabilities().get("system_move"),
                )
                return (True, code) if code != _HTCLIENT else (False, 0)

            if msg.message == _WM_NCLBUTTONDBLCLK:
                QTimer.singleShot(0, shell.toggle_maximize)
                return True, 0

            if msg.message == _WM_SYSKEYDOWN and int(msg.wParam) == _VK_SPACE:
                QTimer.singleShot(0, shell.show_system_menu)
                return True, 0

            if msg.message in (_WM_DPICHANGED, _WM_DISPLAYCHANGE):
                QTimer.singleShot(0, shell._sync_geometry)
        except Exception:  # pragma: no cover - 原生探测绝不打断 UI
            return False, 0
        return False, 0


class _ChromeAppFilter(QObject):
    """应用级事件过滤：标题栏拖动兜底、边缘缩放兜底、Alt+Space/键盘关闭。"""

    def __init__(self) -> None:
        super().__init__()
        self._manual_resize: dict[int, dict] = {}

    def _installation_of(self, obj: QObject) -> _Installation | None:
        try:
            if not _shiboken_valid(obj):
                return None
            window = obj.window() if hasattr(obj, "window") else obj
        except (RuntimeError, TypeError):  # pragma: no cover
            return None
        if window is None:
            return None
        if not isinstance(window, QWidget):
            return None
        # 弹出菜单 / 下拉 popup 是独立顶层窗口，绝不归属主窗口 chrome
        try:
            if window.windowFlags() & (Qt.WindowType.Popup | Qt.WindowType.ToolTip):
                return None
        except RuntimeError:  # pragma: no cover
            return None
        inst = _INSTALLATIONS.get(id(window))
        if inst is not None and not _valid_window(inst.window):
            return None
        return inst

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        kind = event.type()
        if kind == QEvent.Type.KeyPress:
            return self._key_filter(obj, event)  # type: ignore[arg-type]
        if kind == QEvent.Type.MouseButtonPress:
            return self._press_filter(obj, event)  # type: ignore[arg-type]
        if kind == QEvent.Type.MouseMove:
            return self._move_filter(obj, event)  # type: ignore[arg-type]
        if kind == QEvent.Type.MouseButtonRelease:
            return self._release_filter(obj, event)  # type: ignore[arg-type]
        if kind in (QEvent.Type.WindowDeactivate, QEvent.Type.Hide):
            inst = self._installation_of(obj)
            if inst is not None and inst.window is not None:
                self._manual_resize.pop(id(inst.window), None)
        if kind in (QEvent.Type.Show, QEvent.Type.WinIdChange):
            target = obj.window() if hasattr(obj, "window") else None
            if target is not None and id(target) in _INSTALLATIONS:
                QTimer.singleShot(0, _refresh_hwnd_map)
        if kind == QEvent.Type.Destroy:
            key = id(obj)
            if key in _INSTALLATIONS:
                inst = _INSTALLATIONS.pop(key, None)
                if inst is not None:
                    for hwnd, mapped in list(_HWND_TO_ID.items()):
                        if mapped == key:
                            _HWND_TO_ID.pop(hwnd, None)
        return False

    def _key_filter(self, obj: QObject, event: QKeyEvent) -> bool:
        app = QApplication.instance()
        window = obj.window() if hasattr(obj, "window") else None
        if window is None and app is not None:
            window = app.activeWindow()
        if window is None:
            return False
        inst = _INSTALLATIONS.get(id(window))
        if inst is None:
            return False
        modifiers = event.modifiers()
        key = event.key()
        if (modifiers & Qt.KeyboardModifier.AltModifier
                and key == Qt.Key.Key_Space):
            QTimer.singleShot(0, lambda s=inst.shell: s.show_system_menu())
            return True
        if (modifiers & Qt.KeyboardModifier.AltModifier
                and key == Qt.Key.Key_F4):
            window.close()
            return True
        if (modifiers & Qt.KeyboardModifier.ControlModifier
                and key == Qt.Key.Key_W):
            window.close()
            return True
        if key == Qt.Key.Key_Escape and inst.role in POPUP_ROLES:
            if app is not None and app.activePopupWidget() is not None:
                return False
            window.close()
            return True
        return False

    def _press_filter(self, obj: QObject, event: QMouseEvent) -> bool:
        if event.button() != Qt.MouseButton.LeftButton:
            return False
        inst = self._installation_of(obj)
        if inst is None:
            return False
        window = inst.window
        shell = inst.shell
        if window is None:
            return False
        global_pos = event.globalPosition().toPoint()
        local = window.mapFromGlobal(global_pos)
        edges = edge_hit(
            local, window.size(), titlebar_height=shell.titlebar_height,
            margin=shell.margin, maximized=shell.maximized,
            button_rects=_button_rects(window, shell),
        )
        if not edges:
            return False
        if shell.start_system_resize(edges):
            return True
        key = id(window)
        self._manual_resize[key] = {
            "edges": edges,
            "global": global_pos,
            "geometry": window.geometry(),
            "min": window.minimumSize(),
        }
        return True

    def _move_filter(self, obj: QObject, event: QMouseEvent) -> bool:
        inst = self._installation_of(obj)
        if inst is None or inst.window is None:
            return False
        key = id(inst.window)
        state = self._manual_resize.get(key)
        if state is None:
            return False
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            self._manual_resize.pop(key, None)
            return False
        delta = event.globalPosition().toPoint() - state["global"]
        geom = QRect(state["geometry"])
        edges = state["edges"]
        min_w, min_h = state["min"].width(), state["min"].height()
        if Qt.Edge.LeftEdge in edges:
            new_left = min(geom.right() - min_w, geom.left() + delta.x())
            geom.setLeft(new_left)
        if Qt.Edge.RightEdge in edges:
            geom.setRight(max(geom.left() + min_w, geom.right() + delta.x()))
        if Qt.Edge.TopEdge in edges:
            new_top = min(geom.bottom() - min_h, geom.top() + delta.y())
            geom.setTop(new_top)
        if Qt.Edge.BottomEdge in edges:
            geom.setBottom(max(geom.top() + min_h, geom.bottom() + delta.y()))
        inst.window.setGeometry(geom)
        return True

    def _release_filter(self, obj: QObject, _event: QMouseEvent) -> bool:
        inst = self._installation_of(obj)
        if inst is not None:
            self._manual_resize.pop(id(inst.window), None) if inst.window else None
        return False


def _ensure_filters() -> None:
    app = QApplication.instance()
    if app is None:
        return
    global _APP_FILTER, _NATIVE_FILTER
    if _APP_FILTER is None:
        _APP_FILTER = _ChromeAppFilter()
        app.installEventFilter(_APP_FILTER)
    if _NATIVE_FILTER is None and os.name == "nt":
        _NATIVE_FILTER = _NativeHitTestFilter()
        try:
            app.installNativeEventFilter(_NATIVE_FILTER)
        except (RuntimeError, AttributeError):  # pragma: no cover
            _NATIVE_FILTER = None


def _build_result(inst: _Installation) -> dict:
    window = inst.window
    shell = inst.shell
    caps = _detect_capabilities(window)
    hwnd = _resolve_hwnd(window) if window is not None else 0
    platform_qpa = str(caps.get("platform_qpa") or "")
    caps.update({
        "frameless": bool(window.windowFlags() & Qt.WindowType.FramelessWindowHint)
        if window is not None else False,
        "translucent_background": bool(
            window.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        ) if window is not None else False,
        "rounded_path": True,
        "region_mask": not window.mask().isEmpty() if window is not None else False,
        "alpha_surface": bool(window is not None
                              and window.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)),
        "content_clip": not shell.host.mask().isEmpty() if shell.radius > 0 else True,
        "system_move": bool(shell.capabilities().get("system_move", False)),
        "system_resize": bool(shell.capabilities().get("system_resize", False)),
        "wm_nchittest": platform_qpa == "windows" and _NATIVE_FILTER is not None,
        "snap": bool(shell.capabilities().get("system_move", False)
                     or (platform_qpa == "windows" and _NATIVE_FILTER is not None)),
        "maximized": shell.maximized,
        "shadow": "none" if (shell.solid_fallback or shell.maximized) else "soft_margin",
        "margin": shell.margin,
        "titlebar_buttons": [b.chrome_role for b in shell.titlebar.buttons()],
        "colors": resolve_shell_colors(inst.theme,
                                       solid_fallback=bool(caps.get("solid_fallback"))),
    })
    if hwnd:
        _HWND_TO_ID[hwnd] = id(window)
    caps["gaps"] = _gaps(caps, role=inst.role,
                         system_move_ok=caps["system_move"] if os.name == "nt" else None)
    return {
        "applied": True,
        "reason": "",
        "role": inst.role,
        "theme": inst.theme,
        "radius": int(shell.radius),
        "titlebar_height": int(shell.titlebar_height),
        "hwnd": int(hwnd),
        "capabilities": caps,
    }


def install_chrome(window: QWidget, role: str, theme: str | None = None) -> dict:
    """为应用自有顶层窗口安装/刷新自绘统一圆角 chrome。

    - 幂等：重复调用只刷新主题与几何，不重复迁移内容、不堆叠外壳；
    - 保留原有内容：QMainWindow centralWidget / 顶层 QLayout 迁入 content_host；
    - ``role="pet"`` 不套标题栏，保持无边框悬浮。
    """
    _prune()
    role = str(role or "")
    if role not in WINDOW_ROLES:
        return {"applied": False, "reason": f"unknown window role: {role!r}",
                "role": role, "theme": theme or "", "radius": 0,
                "titlebar_height": 0, "hwnd": 0,
                "capabilities": {"gaps": [f"unknown window role: {role!r}"]}}
    resolved_theme = ("light" if str(theme or _CURRENT_THEME or "light").lower() != "dark"
                      else "dark")
    app = QApplication.instance()
    hwnd = _resolve_hwnd(window) if window is not None else 0
    caps = _detect_capabilities(window)

    if role in FRAMELESS_ROLES:
        old = _INSTALLATIONS.pop(id(window), None)
        if old is not None:
            try:
                old.shell.setParent(None)
                old.shell.deleteLater()
            except RuntimeError:  # pragma: no cover
                pass
        caps["gaps"] = _gaps(caps, role=role)
        return {"applied": False,
                "reason": "frameless pet role keeps floating window without chrome",
                "role": role, "theme": resolved_theme, "radius": 0,
                "titlebar_height": 0, "hwnd": int(hwnd), "capabilities": caps}

    if app is None:
        caps["gaps"] = _gaps(caps, role=role) + ["QApplication does not exist"]
        return {"applied": False, "reason": "QApplication is required",
                "role": role, "theme": resolved_theme, "radius": 0,
                "titlebar_height": 0, "hwnd": int(hwnd), "capabilities": caps}
    if window is None or not _valid_window(window):
        return {"applied": False, "reason": "window is not available",
                "role": role, "theme": resolved_theme, "radius": 0,
                "titlebar_height": 0, "hwnd": 0,
                "capabilities": {"gaps": ["window is not available"]}}
    if not window.isWindow():
        return {"applied": False, "reason": "window is not a top-level window",
                "role": role, "theme": resolved_theme, "radius": 0,
                "titlebar_height": 0, "hwnd": int(hwnd),
                "capabilities": {"gaps": ["window is not a top-level window"]}}

    _ensure_filters()
    solid_fallback = bool(caps.get("solid_fallback"))
    base_radius = ChromeShell.base_radius(role)
    existing = _INSTALLATIONS.get(id(window))
    if existing is not None and _valid_window(existing.window):
        shell = existing.shell
        existing.role = role
        existing.theme = resolved_theme
        shell._role = role
        shell._base_radius = base_radius
        shell.titlebar.set_buttons(ChromeShell.button_roles(role))
        shell.set_theme(resolved_theme, solid_fallback=solid_fallback,
                        capabilities=caps)
        shell._sync_geometry()
        existing.result = _build_result(existing)
        return existing.result

    # 防止其它途径已建立外壳（例如控制器重建）造成堆叠
    for child in window.findChildren(ChromeShell, options=Qt.FindChildOption.FindDirectChildrenOnly):
        child.setParent(None)
        child.deleteLater()

    was_visible = bool(window.isVisible())
    window.setProperty("rivuletChrome", True)
    flags = window.windowFlags() | Qt.WindowType.FramelessWindowHint
    if window.windowFlags() != flags:
        window.setWindowFlags(flags)
    from rivulet.desktop.windows.window_surface import configure_surface
    from rivulet.desktop.windows.chrome_shell import resolve_shell_colors
    configure_surface(window, resolve_shell_colors(resolved_theme)["canvas"])
    window.setWindowOpacity(1.0)  # 禁止整窗低 opacity 导致文字模糊
    if was_visible and window.isHidden():
        window.show()
        QApplication.processEvents()

    shell = ChromeShell(
        window, role=role, theme=resolved_theme, radius=base_radius,
        titlebar_height=TITLEBAR_HEIGHT, solid_fallback=solid_fallback,
        capabilities=caps,
    )
    shell.adopt_content()
    shell.lower()
    shell.show()  # 在已 show() 的窗口上安装时，子外壳必须显式显示，否则内容全隐藏
    # WS_THICKFRAME can introduce a dark non-client fringe on translucent
    # windows. The native hit-test and Qt/manual resize handlers remain active.
    inst = _Installation(weakref.ref(window), shell, role, resolved_theme)
    _INSTALLATIONS[id(window)] = inst
    _ensure_filters()
    system_move_ok = _probe_system_move(shell)
    shell._capabilities.update({
        "system_move": system_move_ok,
        "system_resize": system_move_ok,
    })
    inst.result = _build_result(inst)
    return inst.result


def _enable_native_resize_frame(window: QWidget) -> None:
    """Win10 无边框窗口启用 WS_THICKFRAME 以支持原生边缘缩放与 Aero Snap。

    不设置 WS_CAPTION，因此不会出现白色系统标题栏；外框圆角仍由 ChromeShell
    的 rounded_path + setMask 裁切，不绘制外部暗色阴影带。
    """
    try:
        import ctypes
        from ctypes import wintypes

        hwnd = int(window.winId())
        user32 = ctypes.windll.user32
        style = user32.GetWindowLongW(wintypes.HWND(hwnd), -16) & 0xFFFFFFFF
        if style & 0x00040000:  # WS_THICKFRAME
            return
        user32.SetWindowLongW(wintypes.HWND(hwnd), -16, style | 0x00040000)
        # SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER
        user32.SetWindowPos(wintypes.HWND(hwnd), wintypes.HWND(0),
                            0, 0, 0, 0, 0x0020 | 0x0001 | 0x0002 | 0x0004)
    except Exception:  # pragma: no cover - 能力缺失不阻断自绘 chrome
        pass


def _probe_system_move(shell: ChromeShell) -> bool:
    """探测系统拖动能力；只读，不发起实际拖动（通过 QWindow 方法与 QPA 判断）。"""
    app = QApplication.instance()
    platform = str(app.platformName()) if app is not None else ""
    if platform != "windows" or os.name != "nt":
        return False
    handle = shell.target.windowHandle()
    return handle is not None and callable(getattr(handle, "startSystemMove", None))


def content_host(window: QWidget) -> QWidget:
    """返回内容容器；未安装 chrome 时返回窗口自身。"""
    inst = _INSTALLATIONS.get(id(window))
    if inst is not None and _valid_window(inst.window):
        return inst.shell.host
    return window


def set_theme(theme: str | None = None) -> list[dict]:
    """重刷所有已安装窗口的主题；无参时按各窗口当前主题刷新。"""
    _prune()
    if theme is not None:
        global _CURRENT_THEME
        _CURRENT_THEME = "light" if str(theme).lower() != "dark" else "dark"
        for controller in _ACTIVE_CONTROLLERS:
            for key in list(controller._themes):
                controller._themes[key] = _CURRENT_THEME
    results: list[dict] = []
    for inst in list(_INSTALLATIONS.values()):
        window = inst.window
        if window is None:
            continue
        target_theme = _CURRENT_THEME or inst.theme
        results.append(install_chrome(window, inst.role, target_theme))
    return results


def uninstall_chrome(window: QWidget) -> dict:
    """卸载自绘 chrome，把内容迁回窗口（供窗口销毁/回退使用）。"""
    key = id(window)
    inst = _INSTALLATIONS.pop(key, None)
    if inst is None:
        return {"removed": False, "reason": "chrome is not installed"}
    shell = inst.shell
    host = shell.host
    layout = host.layout()
    if isinstance(window, QMainWindow):
        central = None
        if layout is not None and layout.count():
            item = layout.itemAt(0)
            central = item.widget()
        if central is not None:
            layout.removeWidget(central)
            central.setParent(window)
            window.setCentralWidget(central)
    elif layout is not None:
        window.setLayout(layout)
    shell.setParent(None)
    shell.deleteLater()
    for hwnd, mapped in list(_HWND_TO_ID.items()):
        if mapped == key:
            _HWND_TO_ID.pop(hwnd, None)
    _prune()
    return {"removed": True, "reason": ""}


# ── WindowChromeController：保留旧接口（并复用自绘 chrome 工厂） ──────────
_REAPPLY_EVENTS = (
    QEvent.Type.WinIdChange,
    QEvent.Type.Show,
    QEvent.Type.ShowToParent,
)


class WindowChromeController(QObject):
    """主窗口/弹窗控制器：安装自绘 chrome，并尽量保留原生 DWM 属性诊断。

    旧调用方（``default_chrome_controller().apply(window, theme, role)``）仍然有效；
    新增的 ``install_chrome`` / ``set_theme`` 是主 Agent 接线的首选入口。
    """

    def __init__(self, *, theme_provider: Callable[[], str] | None = None,
                 dwm_api: Any = None, enable_system_backdrop: bool = True,
                 parent: QObject | None = None):
        super().__init__(parent)
        self._theme_provider = theme_provider
        self._dwm_api = dwm_api
        self._enable_system_backdrop = bool(enable_system_backdrop)
        self._watched: dict[int, QWidget] = {}
        self._roles: dict[int, str] = {}
        self._themes: dict[int, str] = {}
        self._applying: set[int] = set()
        self._pending: set[int] = set()
        self._capabilities: dict | None = None
        _ACTIVE_CONTROLLERS.append(self)

    def apply(self, window: QWidget, theme: str, role: str = "") -> dict:
        role = role or self.infer_role(window)
        result: dict[str, Any] = {
            "applied": False, "reason": "", "attributes": {},
            "role": role, "theme": theme,
            "radius": 0, "titlebar_height": 0, "hwnd": 0, "capabilities": {},
        }
        if window is None:
            result["reason"] = "window is not available"
            return result
        if role not in WINDOW_ROLES:
            result["reason"] = f"unknown window role: {role!r}"
            return result

        key = id(window)
        already_installed = key in _INSTALLATIONS
        if not already_installed and (role in FRAMELESS_ROLES or self._is_frameless(window)):
            result["reason"] = "frameless window has no native caption to theme"
            return result
        if not already_installed and not window.isWindow():
            result["reason"] = "window is not a top-level window"
            return result

        inst = _INSTALLATIONS.get(key)
        effective_theme = theme or (inst.theme if inst else self.current_theme())
        chrome = install_chrome(window, role, effective_theme)
        result.update({
            "radius": chrome["radius"],
            "titlebar_height": chrome["titlebar_height"],
            "hwnd": chrome["hwnd"],
            "capabilities": dict(chrome["capabilities"]),
            "chrome": chrome,
            "theme": effective_theme,
        })
        self._roles[key] = role
        self._themes[key] = effective_theme
        if role in FRAMELESS_ROLES:
            result["reason"] = chrome["reason"]
            return result
        if not self._is_windows():
            result["applied"] = bool(chrome["applied"])
            result["reason"] = ("DWM is unavailable; self-drawn rounded chrome applied"
                                if chrome["applied"] else chrome["reason"])
            self._watch(window)
            return result

        self._applying.add(key)
        try:
            hwnd = chrome["hwnd"] or self._resolve_hwnd(window)
            colors = resolve_titlebar_colors(effective_theme)
            titlebar = apply_windows_titlebar_theme(
                hwnd, effective_theme, dwm_api=self._dwm_api, colors=colors)
            backdrop = self._apply_backdrop(hwnd, role)
        finally:
            self._applying.discard(key)

        attributes: dict[str, Any] = dict(titlebar.get("attributes") or {})
        attributes["backdrop"] = backdrop
        attributes["colors"] = dict(colors)
        attributes["hwnd"] = hwnd
        attributes["chrome"] = dict(chrome["capabilities"])

        dark_ok = bool(titlebar.get("supported"))
        caption_ok = bool((attributes.get("caption") or {}).get("ok"))
        applied = bool(chrome["applied"]) and dark_ok and caption_ok
        reason = ""
        if not applied:
            reason = str(titlebar.get("reason") or
                         "DWM caption attributes rejected; self-drawn rounded chrome active")
        result.update({"applied": applied, "reason": reason, "attributes": attributes})
        result["capabilities"]["gaps"] = list(dict.fromkeys(
            list(result["capabilities"].get("gaps", []))
            + ([] if applied else [reason])
        ))
        self._watch(window)
        return result

    def apply_all(self, windows: Iterable[QWidget], role: str = "") -> list[dict]:
        return [self.apply(window, self.current_theme(), role or self.infer_role(window))
                for window in list(windows or [])]

    def refresh(self, windows: Iterable[QWidget] | None = None) -> list[dict]:
        if windows is None:
            windows = list(self._watched.values())
        return self.apply_all(windows)

    def capabilities(self) -> dict:
        if self._capabilities is None:
            self._capabilities = _detect_capabilities()
        return dict(self._capabilities)

    def current_theme(self) -> str:
        if self._theme_provider is not None:
            try:
                value = str(self._theme_provider() or "").strip().lower()
            except Exception:  # pragma: no cover
                value = ""
            if value in ("light", "dark"):
                return value
        return _CURRENT_THEME or "light"

    def infer_role(self, window: QWidget) -> str:
        name = type(window).__name__
        role = ROLE_BY_CLASS.get(name)
        if role:
            return role
        if isinstance(window, QMainWindow):
            return "host"
        if isinstance(window, QDialog):
            return "dialog"
        return "dialog"

    def detach(self, window: QWidget) -> None:
        key = id(window)
        try:
            window.removeEventFilter(self)
        except RuntimeError:  # pragma: no cover
            pass
        self._watched.pop(key, None)
        self._roles.pop(key, None)
        self._themes.pop(key, None)
        self._pending.discard(key)
        _prune()

    def _is_windows(self) -> bool:
        if self._dwm_api is not None:
            return True
        if os.name != "nt":
            return False
        app = QApplication.instance()
        if app is None:
            return True
        return str(app.platformName()).lower() == "windows"

    @staticmethod
    def _is_frameless(window: QWidget) -> bool:
        return bool(window.windowFlags() & Qt.WindowType.FramelessWindowHint)

    @staticmethod
    def _resolve_hwnd(window: QWidget) -> int:
        return _resolve_hwnd(window)

    def _apply_backdrop(self, hwnd: int, role: str) -> dict:
        if not self._enable_system_backdrop:
            return {"applied": False, "reason": "system backdrop is disabled by the controller"}
        caps = self.capabilities()
        if caps.get("high_contrast"):
            return {"applied": False, "reason": "high contrast is enabled; solid caption fallback"}
        if caps.get("reduce_transparency"):
            return {"applied": False,
                    "reason": "transparency effects are disabled; solid caption fallback"}
        if caps.get("remote_session"):
            return {"applied": False,
                    "reason": "remote desktop session; solid caption fallback"}
        kind = "acrylic" if role in ("approval", "dialog", "settings") else "mica"
        result = apply_windows_system_backdrop(hwnd, kind, dwm_api=self._dwm_api)
        result["note"] = ("system material is only visible when the client area paints a "
                          "transparent background; otherwise the solid themed caption remains")
        return result

    def _watch(self, window: QWidget) -> None:
        key = id(window)
        if key in self._watched:
            return
        self._watched[key] = window
        window.installEventFilter(self)
        try:
            window.setProperty("rivulet.window_chrome_controller", self)
        except (AttributeError, TypeError):  # pragma: no cover
            pass

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        key = id(obj)
        if key in self._watched and event.type() in _REAPPLY_EVENTS:
            if key not in self._applying and key not in self._pending:
                self._pending.add(key)
                QTimer.singleShot(0, lambda w=obj: self._reapply(w))
        return super().eventFilter(obj, event)

    def _reapply(self, window: QWidget) -> None:
        key = id(window)
        self._pending.discard(key)
        if key in self._applying:
            return
        try:
            role = self._roles.get(key) or self.infer_role(window)
            theme = self._themes.get(key) or self.current_theme()
            self.apply(window, theme, role)
        except RuntimeError:  # pragma: no cover
            pass


# ── QMessageBox 统一工厂 ────────────────────────────────────────────────
_CHROME_CONTROLLER: WindowChromeController | None = None


def _default_controller() -> WindowChromeController:
    global _CHROME_CONTROLLER
    if _CHROME_CONTROLLER is None:
        _CHROME_CONTROLLER = WindowChromeController()
    return _CHROME_CONTROLLER


#: 进程内共用的窗口框架控制器公开入口
default_chrome_controller = _default_controller


def create_message_box(parent: QWidget | None, title: str, text: str, *,
                       buttons: Any = None,
                       icon: QMessageBox.Icon | None = None,
                       informative_text: str = "",
                       detailed_text: str = "",
                       default_button: QMessageBox.StandardButton | None = None,
                       role: str = "dialog",
                       theme: str | None = None,
                       chrome: WindowChromeController | None = None) -> QMessageBox:
    """与 ``install_chrome(..., "dialog", ...)`` 同工厂的主题化 QMessageBox。

    不调用 ``QMessageBox.warning/information/...`` 静态阻塞 API，
    保留既有测试中 monkeypatch 静态方法的可拦截性。
    """
    box = QMessageBox(parent)
    box.setWindowTitle(str(title or ""))
    box.setIcon(icon if icon is not None else QMessageBox.Icon.Information)
    box.setText(str(text or ""))
    if informative_text:
        box.setInformativeText(str(informative_text))
    if detailed_text:
        box.setDetailedText(str(detailed_text))
    if buttons is not None:
        if isinstance(buttons, dict):
            for standard, label in buttons.items():
                box.addButton(str(label), QMessageBox.ButtonRole(standard))
        elif isinstance(buttons, (list, tuple)):
            for standard in buttons:
                box.addButton(QMessageBox.StandardButton(standard))
        else:
            box.addButton(QMessageBox.StandardButton(buttons))
    if default_button is not None:
        box.setDefaultButton(QMessageBox.StandardButton(default_button))

    resolved_theme = theme or _CURRENT_THEME or _default_controller().current_theme()
    _style_message_box(box, resolved_theme)
    try:
        install_chrome(box, role, resolved_theme)
    except Exception:  # pragma: no cover - 主题化失败不阻断对话框
        pass
    if chrome is not None:
        try:
            chrome.apply(box, resolved_theme, role)
        except Exception:  # pragma: no cover
            pass
    return box


def _style_message_box(box: QMessageBox, theme: str) -> None:
    """按共享调色板给 QMessageBox 补一层控件样式（应用级 QSS 之外的兜底）。"""
    try:
        from rivulet.desktop.theme import palette

        c = palette(theme)
    except Exception:  # pragma: no cover
        return
    box.setStyleSheet(f"""
        QMessageBox {{ background: {c['surface']}; color: {c['text']}; }}
        QMessageBox QLabel {{ color: {c['text']}; background: transparent; }}
        QPushButton {{ min-width: 76px; }}
        QPushButton#Primary {{
            background: {c['accent_fill']}; color: {c['accent_on']};
            border: 1px solid {c['accent_fill']}; font-weight: 600;
        }}
    """)
