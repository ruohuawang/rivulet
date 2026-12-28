"""窗口管理 — 纯 ctypes user32（Windows），零额外依赖。

用于模型定位目标窗口：list_windows 找标题 → activate_window 激活置前 → 截图操作。
"""
import ctypes
import json
from ctypes import wintypes

try:
    _user32 = ctypes.windll.user32
except AttributeError:
    _user32 = None  # 非 Windows 平台

_EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


if _user32 is not None:
    # 显式声明签名，避免 64 位 HWND 被默认当 c_int 转换导致 OverflowError
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.EnumWindows.argtypes = [_EnumWindowsProc, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, wintypes.UINT]
    _user32.SetWindowPos.restype = wintypes.BOOL


def _win_list(max_results=20) -> list:
    """枚举可见顶层窗口: [{hwnd, title, pid, rect:[l,t,r,b]}]。"""
    if _user32 is None:
        return []
    wins = []

    @_EnumWindowsProc
    def _cb(hwnd, lparam):
        if len(wins) >= max_results:
            return False
        if not _user32.IsWindowVisible(hwnd):
            return True
        length = _user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        _user32.GetWindowTextW(hwnd, buf, length + 1)
        rect = wintypes.RECT()
        _user32.GetWindowRect(hwnd, ctypes.byref(rect))
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        wins.append({
            "hwnd": int(hwnd),
            "title": buf.value,
            "pid": int(pid.value),
            "rect": [rect.left, rect.top, rect.right, rect.bottom],
        })
        return True

    _user32.EnumWindows(_cb, 0)
    return wins


def list_windows(max_results=20) -> str:
    """列出可见窗口（默认最多 20 个），返回 JSON 字符串。"""
    try:
        wins = _win_list(max_results)
        return json.dumps({"ok": True, "count": len(wins), "windows": wins}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"list_windows 失败: {e}"}, ensure_ascii=False)


def activate_window(title_contains) -> str:
    """按标题子串激活窗口（恢复最小化 + 置前），返回 JSON 字符串。

    - 匹配到多个时激活第一个，并在结果中列出全部命中
    - 未命中时返回错误 + 当前窗口标题前 10 条（辅助模型纠正）
    """
    if _user32 is None:
        return json.dumps({"error": "窗口管理仅支持 Windows"}, ensure_ascii=False)
    try:
        wins = _win_list(100)
        kw = (title_contains or "").lower()
        if not kw:
            return json.dumps({"error": "title_contains 不能为空"}, ensure_ascii=False)
        hits = [w for w in wins if kw in w["title"].lower()]
        if not hits:
            return json.dumps({
                "error": f"未找到标题包含 '{title_contains}' 的窗口",
                "windows": [w["title"] for w in wins[:10]],
            }, ensure_ascii=False)
        target = hits[0]
        hwnd = wintypes.HWND(target["hwnd"])
        _user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        _user32.SetForegroundWindow(hwnd)
        return json.dumps({
            "ok": True,
            "activated": target["title"],
            "matches": [w["title"] for w in hits],
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"activate_window 失败: {e}"}, ensure_ascii=False)


def set_window_frame(title_contains, rect) -> str:
    """移动/缩放窗口（窗口帧管理）。

    rect 语义 [left, top, width, height]（与 screenshot region 一致）；
    会先恢复最小化再 SetWindowPos；返回新窗口几何供验证。
    """
    if _user32 is None:
        return json.dumps({"error": "窗口管理仅支持 Windows"}, ensure_ascii=False)
    if not rect or len(rect) != 4:
        return json.dumps({"error": f"rect 需要 [left, top, width, height]: {rect}"}, ensure_ascii=False)
    try:
        l, t, w, h = (int(v) for v in rect)
        if w <= 0 or h <= 0:
            return json.dumps({"error": f"宽高必须为正: {rect}"}, ensure_ascii=False)
        wins = _win_list(100)
        kw = (title_contains or "").lower()
        if not kw:
            return json.dumps({"error": "title_contains 不能为空"}, ensure_ascii=False)
        hits = [win for win in wins if kw in win["title"].lower()]
        if not hits:
            return json.dumps({
                "error": f"未找到标题包含 '{title_contains}' 的窗口",
                "windows": [win["title"] for win in wins[:10]],
            }, ensure_ascii=False)
        target = hits[0]
        hwnd = wintypes.HWND(target["hwnd"])
        _user32.ShowWindow(hwnd, 9)  # SW_RESTORE（先恢复，最小化窗口无法移动）
        # SWP_NOZORDER|SWP_SHOWWINDOW：不改变 Z 序，立即生效
        ok = _user32.SetWindowPos(hwnd, None, l, t, w, h, 0x0004 | 0x0040)
        if not ok:
            return json.dumps({"error": "SetWindowPos 失败"}, ensure_ascii=False)
        new_rect = wintypes.RECT()
        _user32.GetWindowRect(hwnd, ctypes.byref(new_rect))
        return json.dumps({
            "ok": True,
            "window": target["title"],
            "requested": [l, t, w, h],
            "actual_rect": [new_rect.left, new_rect.top, new_rect.right, new_rect.bottom],
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"set_window_frame 失败: {e}"}, ensure_ascii=False)
