"""Windows 原生窗口框架主题底座（DWM）：标题栏配色、沉浸式深色、系统材质。

G1.1 B 包扩展（窗口框架主题化底座）：

- `DWMWA_USE_IMMERSIVE_DARK_MODE`（属性 20）在被拒绝时兼容探测旧属性 19；
- 新增 `apply_windows_system_backdrop()`：Win11 Mica / Acrylic 按能力探测启用，
  不支持时由调用方回退到主题实色标题栏；
- 新增 `detect_visual_capabilities()`：高对比度 / 降低透明度 / 远程桌面探测，
  任一命中即采用**不透明回退**——Qt 的 alpha 只是半透明绘制，**不等于桌面模糊**。

硬性约束：

- 只设置单个窗口的 DWM 属性，**不修改注册表全局主题**（仅只读探测项）；
- 所有 DWM 调用都检查 HRESULT，任何失败都降级而不是抛异常进入 UI 层；
- 保留原生窗口框架：系统菜单、拖动、双击最大化、Snap、边缘缩放、Alt+Space、
  DPI 缩放全部由系统提供，本模块不接管任何交互；
- ``dwm_api`` 可注入，便于确定性单测。
"""
from __future__ import annotations

import ctypes
import os
from typing import Any

# ── DWM 窗口属性编号 ────────────────────────────────────────────────────
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_USE_IMMERSIVE_DARK_MODE_LEGACY = 19
_DWMWA_BORDER_COLOR = 34
_DWMWA_CAPTION_COLOR = 35
_DWMWA_TEXT_COLOR = 36
_DWMWA_SYSTEMBACKDROP_TYPE = 38

# DWMWA_SYSTEMBACKDROP_TYPE 取值（winuser.h DWMSBT）
_BACKDROP_VALUES = {
    "auto": 0,
    "none": 1,
    "mica": 2,       # DWMSBT_MAIN
    "acrylic": 3,    # DWMSBT_TRANSIENT
    "tabbed": 4,
}

# 兼容保留色：既有调用方（scripts/g1_qt_window_check.py 与历史证据）依赖这组字面值。
_THEME_COLORS = {
    "dark": {"caption": "#15191C", "text": "#EEF3F1", "border": "#39454A"},
    "light": {"caption": "#F5F7F6", "text": "#202B28", "border": "#D9E2DE"},
}


def _colorref(value: str) -> int:
    """Convert #RRGGBB into the Windows COLORREF 0x00BBGGRR representation."""
    try:
        text = str(value).strip().lstrip("#")
        if len(text) == 3:
            text = "".join(ch * 2 for ch in text)
        red, green, blue = (int(text[index:index + 2], 16) for index in (0, 2, 4))
    except (TypeError, ValueError, IndexError):
        return 0
    return red | (green << 8) | (blue << 16)


# 公开别名：窗口框架控制器与测试都需要按 COLORREF（BGR）语义校验颜色。
colorref = _colorref


def resolve_titlebar_colors(theme: str) -> dict:
    """按主题返回标题栏 caption / text / border 的十六进制颜色。

    浅色主题 caption 取 ``canvas``，深色主题同理；文本色取 ``text-primary``，
    边框取 ``border``（来自 A 包共享调色板）。
    """
    name = "light" if str(theme or "").strip().lower() == "light" else "dark"
    fallback = dict(_THEME_COLORS[name])
    try:
        from rivulet.desktop.theme import palette
        colors = palette(name)
    except Exception:  # pragma: no cover - 调色板不可用时退回兼容色
        return fallback
    return {
        "caption": str(colors.get("canvas") or fallback["caption"]),
        "text": str(colors.get("text_primary") or fallback["text"]),
        "border": str(colors.get("border") or fallback["border"]),
    }


def _load_dwm() -> Any:
    if os.name != "nt":
        return None
    try:
        return ctypes.WinDLL("dwmapi")
    except (AttributeError, OSError):
        return None


def apply_windows_titlebar_theme(hwnd: int, theme: str, *, dwm_api: Any = None,
                                 colors: dict | None = None) -> dict:
    """Apply native dark mode and caption colors without changing global OS theme.

    Unsupported attributes are reported independently so older Windows versions can
    still use the native dark-mode flag. This helper never raises into the UI layer.
    ``dwm_api`` is injectable for deterministic tests; ``colors`` lets the caller
    supply palette-derived caption/text/border hex values (COLORREF is BGR).
    """
    if not hwnd:
        return {"supported": False, "reason": "window handle is not available", "attributes": {}}
    if theme not in ("dark", "light"):
        theme = "dark"
    if dwm_api is None:
        dwm_api = _load_dwm()
        if dwm_api is None:
            return {"supported": False, "reason": "Windows DWM is unavailable", "attributes": {}}

    setter = getattr(dwm_api, "DwmSetWindowAttribute", None)
    if setter is None:
        return {"supported": False, "reason": "DwmSetWindowAttribute is unavailable", "attributes": {}}

    resolved = dict(_THEME_COLORS[theme])
    for key in ("caption", "text", "border"):
        candidate = (colors or {}).get(key)
        if candidate:
            resolved[key] = str(candidate)

    dark_value = ctypes.c_int(1 if theme == "dark" else 0)
    results: dict[str, dict] = {}

    def set_attribute(name: str, attribute: int, value) -> dict:
        try:
            status = int(setter(ctypes.c_void_p(int(hwnd)), attribute,
                                ctypes.byref(value), ctypes.sizeof(value)))
            info = {"ok": status >= 0, "hresult": status, "attribute": attribute}
        except (TypeError, ValueError, OSError, ctypes.ArgumentError) as exc:
            info = {"ok": False, "error": type(exc).__name__, "attribute": attribute}
        results[name] = info
        return info

    dark = set_attribute("immersive_dark_mode", _DWMWA_USE_IMMERSIVE_DARK_MODE, dark_value)
    if not dark["ok"]:
        # Windows 10 2004 之前只认属性 19；失败时兼容探测一次。
        legacy = set_attribute("immersive_dark_mode_legacy",
                               _DWMWA_USE_IMMERSIVE_DARK_MODE_LEGACY, dark_value)
        if legacy["ok"]:
            results["immersive_dark_mode"] = {
                "ok": True,
                "hresult": legacy["hresult"],
                "attribute": _DWMWA_USE_IMMERSIVE_DARK_MODE_LEGACY,
                "probed_attribute": _DWMWA_USE_IMMERSIVE_DARK_MODE,
            }
            dark = results["immersive_dark_mode"]

    for name, attribute in (("caption", _DWMWA_CAPTION_COLOR),
                            ("text", _DWMWA_TEXT_COLOR),
                            ("border", _DWMWA_BORDER_COLOR)):
        set_attribute(name, attribute, ctypes.c_uint32(_colorref(resolved[name])))

    supported = bool(results.get("immersive_dark_mode", {}).get("ok"))
    reason = "" if supported else "immersive dark mode attribute was rejected by DWM"
    return {
        "supported": supported,
        "reason": reason,
        "attributes": results,
        "colors": dict(resolved),
    }


def apply_windows_system_backdrop(hwnd: int, kind: str = "mica", *, dwm_api: Any = None) -> dict:
    """Try to enable the Win11 system backdrop (Mica / Acrylic).

    The backdrop only becomes visible when the client area paints a transparent
    background; otherwise the window simply keeps the solid themed caption.
    Failure is reported, never raised, so callers can fall back to a solid title bar.
    """
    if not hwnd:
        return {"applied": False, "reason": "window handle is not available",
                "value": None, "kind": kind}
    name = str(kind or "mica").strip().lower()
    if name not in _BACKDROP_VALUES:
        name = "mica"
    if dwm_api is None:
        dwm_api = _load_dwm()
        if dwm_api is None:
            return {"applied": False, "reason": "Windows DWM is unavailable",
                    "value": None, "kind": name}
    setter = getattr(dwm_api, "DwmSetWindowAttribute", None)
    if setter is None:
        return {"applied": False, "reason": "DwmSetWindowAttribute is unavailable",
                "value": None, "kind": name}

    value = ctypes.c_int(_BACKDROP_VALUES[name])
    try:
        status = int(setter(ctypes.c_void_p(int(hwnd)), _DWMWA_SYSTEMBACKDROP_TYPE,
                            ctypes.byref(value), ctypes.sizeof(value)))
    except (TypeError, ValueError, OSError, ctypes.ArgumentError) as exc:
        return {"applied": False, "reason": f"system backdrop call failed: {type(exc).__name__}",
                "value": None, "kind": name}
    if status < 0:
        return {"applied": False,
                "reason": "system backdrop is not supported by this Windows build",
                "hresult": status, "value": _BACKDROP_VALUES[name], "kind": name}
    return {"applied": True, "reason": "", "hresult": status,
            "value": _BACKDROP_VALUES[name], "kind": name}


def detect_visual_capabilities() -> dict:
    """探测系统是否允许使用半透明材质。

    - ``high_contrast``：系统高对比度开启（SPI_GETHIGHCONTRAST）；
    - ``reduce_transparency``：用户关闭了「transparency effects」（只读注册表探测）；
    - ``remote_session``：当前是远程桌面会话（SM_REMOTESESSION）。

    任一命中都应回退**不透明**标题栏；探测失败一律按“不限制”处理并保持实色回退能力。
    """
    caps = {
        "high_contrast": False,
        "reduce_transparency": False,
        "remote_session": False,
        "platform": os.name,
    }
    if os.name != "nt":
        return caps
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
    except (AttributeError, OSError):
        return caps

    # 高对比度
    try:
        class _HIGHCONTRASTW(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwFlags", ctypes.c_uint),
                        ("lpszDefaultScheme", ctypes.c_void_p)]

        hcf = _HIGHCONTRASTW()
        hcf.cbSize = ctypes.sizeof(hcf)
        spi = user32.SystemParametersInfoW
        spi.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
        spi.restype = ctypes.c_bool
        if spi(0x0042, 0, ctypes.byref(hcf), 0):  # SPI_GETHIGHCONTRAST
            caps["high_contrast"] = bool(hcf.dwFlags & 0x00000001)  # HCF_HIGHCONTRASTON
    except Exception:  # pragma: no cover - 探测失败不阻断主题化
        pass

    # 降低透明度（只读；不写注册表）
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            value, _ = winreg.QueryValueEx(key, "EnableTransparency")
        caps["reduce_transparency"] = not bool(int(value))
    except (OSError, ImportError, ValueError, TypeError):
        pass

    # 远程桌面会话
    try:
        caps["remote_session"] = bool(user32.GetSystemMetrics(0x1000))  # SM_REMOTESESSION
    except Exception:  # pragma: no cover
        pass
    return caps
