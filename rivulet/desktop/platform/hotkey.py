"""全局快捷键（Ctrl+Space 唤起，可配置；冲突时提示并允许改绑）。

跨平台优先使用 PySide6 的 QHotkey 并不可用，故提供 Windows RegisterHotKey 实现，
失败（冲突/无权限）时返回明确原因，不静默忽略。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
from typing import Tuple

DEFAULT_HOTKEY = ("ctrl", "space")

_MOD = {"ctrl": 0x0002, "alt": 0x0001, "shift": 0x0010, "win": 0x0008}
_VK = {"space": 0x20, "enter": 0x0D, "k": 0x4B, "j": 0x4A, "l": 0x4C}


def parse_hotkey(combo: str) -> Tuple[int, int]:
    """解析 'ctrl+space' → (modifiers, vk)；非法组合抛 ValueError。"""
    parts = [p.strip().lower() for p in str(combo).split("+") if p.strip()]
    if not parts:
        raise ValueError("空快捷键")
    mods = 0
    for p in parts[:-1]:
        if p not in _MOD:
            raise ValueError(f"未知修饰键: {p}")
        mods |= _MOD[p]
    key = parts[-1]
    if key not in _VK:
        raise ValueError(f"不支持的按键: {key}")
    return mods, _VK[key]


class GlobalHotkey:
    """Windows 全局热键注册器；非 Windows 或冲突时优雅降级并返回原因。"""

    def __init__(self, combo: str = "ctrl+space"):
        self.combo = combo
        self._id = 1
        self._registered = False
        self._reason = ""

    @property
    def registered(self) -> bool:
        return self._registered

    @property
    def reason(self) -> str:
        return self._reason

    def register(self) -> bool:
        import sys
        if sys.platform != "win32":
            self._reason = "仅 Windows 支持全局热键"
            return False
        try:
            mods, vk = parse_hotkey(self.combo)
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            ok = user32.RegisterHotKey(None, self._id, mods, vk)
            if not ok:
                err = ctypes.get_last_error()
                self._reason = ("快捷键已被其它程序占用，可在设置中改绑" if err == 1409
                                else f"注册失败（错误码 {err}）")
                return False
            self._registered = True
            self._reason = ""
            return True
        except Exception as e:  # noqa: BLE001
            self._reason = f"全局热键不可用: {e}"
            return False

    def unregister(self) -> None:
        if self._registered:
            try:
                ctypes.windll.user32.UnregisterHotKey(None, self._id)
            except Exception:
                pass
            self._registered = False

    def poll(self) -> bool:
        """在 Qt 定时器中轮询是否有热键触发。"""
        if not self._registered:
            return False
        msg = ctypes.wintypes.MSG()
        user32 = ctypes.windll.user32
        while user32.PeekMessageW(ctypes.byref(msg), None, 0x0312, 0x0312, 1):
            if msg.message == 0x0312 and msg.wParam == self._id:
                return True
        return False


def install_qt_hotkey_filter(app, callback, hotkey_provider):
    """Handle WM_HOTKEY in Qt's message loop before it consumes the message."""
    from PySide6.QtCore import QAbstractNativeEventFilter, QTimer

    class HotkeyFilter(QAbstractNativeEventFilter):
        def nativeEventFilter(self, event_type, message):  # noqa: N802
            if bytes(event_type) in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
                msg = ctypes.wintypes.MSG.from_address(int(message))
                hotkey = hotkey_provider()
                if (msg.message == 0x0312 and hotkey and hotkey.registered
                        and msg.wParam == hotkey._id):
                    QTimer.singleShot(0, callback)
                    return True, 0
            return False, 0

    event_filter = HotkeyFilter()
    app.installNativeEventFilter(event_filter)
    return event_filter
