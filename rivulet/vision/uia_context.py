"""Windows UIA 可信桌面上下文（G1.1-R3 B 包）。

设计原则（严格对齐 ``docs/G1.1_R3_CONTRACTS.md`` §3 与整改指南 §6.1）：
- 身份只来自 Win32 进程/窗口对象与 Windows UI Automation 元数据：
  HWND、PID、进程创建时间、可执行文件路径、窗口矩形、DPI、控件类型、
  AutomationId、IsPassword、支持的控制模式、真实焦点控件。
- 窗口标题、模型输出、屏幕 OCR 与网页文字**仅作诊断**，绝不作为可信身份；
  ``origin`` / ``url`` 在本模块恒为空（桌面上下文不推断站点授权）。
- UIA 后端优先 ``pywinauto`` UIA，其次 ``comtypes`` UIAutomationCore；
  两者皆不可用或查询失败时 ``verified=False``、``reason=CONTEXT_UNKNOWN``，
  绝不把「只有 Win32 标题」的上下文伪装成已核验。
- 坐标统一为**物理像素**（``coordinate_space="physical"``）；提供
  ``frame_to_physical`` 与 ``CoordMapper`` 兼容的显式帧/逻辑 → 物理转换。
- 不 import PySide6；非 Windows 安全降级为 ``verified=False``。
"""
from __future__ import annotations

import atexit
import ctypes
import os
import json
import queue
import subprocess
import sys
import threading
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Optional

from rivulet.kernel.task_grants import TrustedContext

__all__ = [
    "DesktopTrustedContext",
    "WindowsUIAProvider",
    "UIAElementInfo",
    "ERR_CONTEXT_UNKNOWN",
    "default_control_identity",
    "is_sensitive_control",
]

ERR_CONTEXT_UNKNOWN = "CONTEXT_UNKNOWN"

# UIA 控件类型（小写）中天然敏感的类别
_SENSITIVE_CONTROL_TYPES = frozenset({
    "password", "passwordbox", "secureedit", "credential", "pin",
})
# UIA AutomationId 中的敏感语义标记（UIA 元数据，不是标题/OCR/模型文本）
_SENSITIVE_ID_TOKENS = (
    "password", "passwd", "pwd", "pin", "cvv", "cvc", "cardnumber",
    "card_number", "payment", "pay_", "checkout", "otp", "secret",
    "credential", "ssn", "bank_account", "private_key",
)

# UI Automation 已知 Pattern ID → 程序名
_PATTERN_NAMES = {
    10000: "InvokePattern",
    10001: "SelectionPattern",
    10002: "ValuePattern",
    10003: "RangeValuePattern",
    10004: "ScrollPattern",
    10005: "ExpandCollapsePattern",
    10006: "GridPattern",
    10007: "GridItemPattern",
    10008: "TablePattern",
    10009: "TableItemPattern",
    10010: "TogglePattern",
    10011: "LegacyIAccessiblePattern",
    10012: "MultipleViewPattern",
    10013: "WindowPattern",
    10014: "SelectionItemPattern",
    10015: "DockPattern",
    10016: "TransformPattern",
    10017: "ScrollItemPattern",
    10018: "TextPattern",
    10019: "AnimationPattern",
    10020: "ItemContainerPattern",
    10021: "VirtualizedItemPattern",
    10022: "SynchronizedInputPattern",
    10023: "ObjectModelPattern",
    10024: "AnnotationPattern",
    10025: "TextPattern2",
    10026: "StylesPattern",
    10027: "SpreadsheetPattern",
    10028: "SpreadsheetItemPattern",
    10029: "TransformPattern2",
    10030: "TextChildPattern",
    10031: "DragPattern",
    10032: "DropTargetPattern",
    10033: "TooltipPattern",
    10034: "KeyboardFocusablePattern",
}

_UIA_TYPE_PREFIX = "UIA_"
_UIA_TYPE_SUFFIX = "ControlTypeId"


def default_control_identity(pid: int, control_type: str,
                             automation_id: str) -> str:
    """控件身份由 PID、ControlType 和 UIA 标识组成。"""
    if not pid or not control_type or not automation_id:
        return ""
    return f"pid:{int(pid)}|type:{control_type}|id:{automation_id}"


def is_sensitive_control(control_type: str, automation_id: str = "") -> bool:
    """依据可信 UIA 元数据判定敏感控件（不读取标题、OCR 或网页文字）。"""
    ct = (control_type or "").strip().lower()
    aid = (automation_id or "").strip().lower()
    if ct in _SENSITIVE_CONTROL_TYPES:
        return True
    return any(tok in aid for tok in _SENSITIVE_ID_TOKENS)


@dataclass(frozen=True)
class DesktopTrustedContext:
    """冻结契约 §3 的桌面可信上下文快照。"""
    hwnd: int = 0
    pid: int = 0
    process_created_at: float = 0.0
    exe_path: str = ""
    app_identity: str = ""
    window_title: str = ""
    rect: tuple[int, int, int, int] = ()
    dpi: int = 0
    control_type: str = ""
    automation_id: str = ""
    is_password: bool = False
    control_patterns: tuple[str, ...] = ()
    focus_hwnd: int = 0
    focus_control_identity: str = ""
    coordinate_space: str = "physical"
    verified: bool = False
    sensitive: bool = False
    origin: str = ""
    url: str = ""
    window_identity: str = ""
    reason: str = ""
    control_name: str = ""

    @property
    def target_control_identity(self) -> str:
        """由 AutomationId + ControlType + PID 组成的目标控件身份。"""
        return default_control_identity(self.pid, self.control_type,
                                        self.automation_id)

    def to_task_grants_context(self, *, use_focus: bool = False) -> TrustedContext:
        """映射为 ``rivulet.kernel.task_grants.TrustedContext``。

        - ``app_identity``：可执行文件名（不是窗口标题）；
        - ``window_identity``：``f"hwnd:{hwnd}"``；
        - ``control_identity``：AutomationId + ControlType + pid 组成；
        - ``sensitive``：``IsPassword`` 或敏感控件；
        - ``verified``：仅在 UIA 与 Win32 进程身份核验成功时为真。
        """
        window = self.window_identity or (f"hwnd:{self.hwnd}" if self.hwnd else "")
        app = self.app_identity or (os.path.basename(self.exe_path) if self.exe_path else "")
        control = self.focus_control_identity if use_focus else self.target_control_identity
        if not control:
            control = self.target_control_identity if use_focus else self.focus_control_identity
        return TrustedContext(
            app_identity=app,
            window_identity=window,
            url=self.url,
            control_identity=control,
            sensitive=bool(self.sensitive or self.is_password),
            verified=bool(self.verified and window and app
                          and self.coordinate_space == "physical"),
        )

    def process_key(self) -> tuple[int, str, float]:
        """进程身份（窗口句柄复用时用于检测进程替换）。"""
        return (int(self.pid), str(self.exe_path or ""), float(self.process_created_at or 0.0))

    def identity_key(self) -> tuple:
        """临执行复核使用的完整快照指纹。"""
        return (
            int(self.hwnd), self.process_key(), self.rect, int(self.dpi),
            int(self.focus_hwnd), self.focus_control_identity,
            self.control_type, self.automation_id, bool(self.is_password),
            self.control_name,
            tuple(self.control_patterns), bool(self.sensitive),
            bool(self.verified), self.coordinate_space,
        )

    def same_target(self, other: "DesktopTrustedContext") -> bool:
        """目标窗口 + 进程身份是否一致（不含焦点/控件变化）。"""
        return (int(self.hwnd) == int(other.hwnd)
                and self.process_key() == other.process_key())


@dataclass(frozen=True)
class UIAElementInfo:
    """UIA 后端返回的真实控件元数据（``name`` 仅作诊断，不作身份）。"""
    control_type: str = ""
    automation_id: str = ""
    is_password: bool = False
    patterns: tuple[str, ...] = ()
    name: str = ""
    pid: int = 0
    hwnd: int = 0
    runtime_id: tuple[int, ...] = ()

    @property
    def identity_id(self) -> str:
        """优先使用 AutomationId，否则使用 UIA 提供的运行时标识。"""
        if self.automation_id:
            return self.automation_id
        if self.runtime_id:
            return "uia-runtime:" + ".".join(str(part) for part in self.runtime_id)
        return ""


def _unknown(reason: str = ERR_CONTEXT_UNKNOWN) -> DesktopTrustedContext:
    return DesktopTrustedContext(verified=False, reason=reason or ERR_CONTEXT_UNKNOWN)


# ── Win32 ctypes 封装 ─────────────────────────────────────────────────
class _RECT(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD),
                ("dwHighDateTime", wintypes.DWORD)]


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", _RECT),
    ]


class Win32Api:
    """Win32 只读查询（GetForegroundWindow / OpenProcess / UIA 辅助 API）。"""

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    GA_ROOT = 2
    GUI_THREAD_INFO = 0x00000001
    _WINDOWS_EPOCH_100NS = 116444736000000000

    def __init__(self):
        if os.name != "nt":
            raise RuntimeError("Win32Api 仅支持 Windows")
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._setup_signatures()

    def _setup_signatures(self) -> None:
        u, k = self.user32, self.kernel32
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetForegroundWindow.argtypes = []
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        u.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowRect.restype = wintypes.BOOL
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
        u.GetWindowTextW.restype = ctypes.c_int
        u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetClassNameW.restype = ctypes.c_int
        u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.WindowFromPoint.restype = wintypes.HWND
        u.WindowFromPoint.argtypes = [_POINT]
        u.GetAncestor.restype = wintypes.HWND
        u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetParent.restype = wintypes.HWND
        u.GetParent.argtypes = [wintypes.HWND]
        u.IsWindow.restype = wintypes.BOOL
        u.IsWindow.argtypes = [wintypes.HWND]
        u.IsWindowVisible.restype = wintypes.BOOL
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.GetGUIThreadInfo.restype = wintypes.BOOL
        u.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(_GUITHREADINFO)]
        if hasattr(u, "GetDpiForWindow"):
            u.GetDpiForWindow.restype = wintypes.UINT
            u.GetDpiForWindow.argtypes = [wintypes.HWND]
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.CloseHandle.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        k.GetProcessTimes.restype = wintypes.BOOL
        k.GetProcessTimes.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME)]

    def foreground_hwnd(self) -> int:
        return int(self.user32.GetForegroundWindow() or 0)

    def window_pid(self, hwnd: int) -> tuple[int, int]:
        pid = wintypes.DWORD()
        tid = self.user32.GetWindowThreadProcessId(
            wintypes.HWND(int(hwnd)), ctypes.byref(pid))
        return int(tid or 0), int(pid.value or 0)

    def process_identity(self, pid: int) -> tuple[str, float]:
        """返回 ``(exe_path, process_created_at_epoch_s)``；失败返回空。"""
        if not pid:
            return ("", 0.0)
        handle = self.kernel32.OpenProcess(
            self.PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle or handle == wintypes.HANDLE(-1).value:
            return ("", 0.0)
        try:
            buf = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buf))
            exe = ""
            if self.kernel32.QueryFullProcessImageNameW(
                    handle, 0, buf, ctypes.byref(size)):
                exe = buf.value or ""
            created = _FILETIME()
            created_at = 0.0
            if self.kernel32.GetProcessTimes(
                    handle, ctypes.byref(created), ctypes.byref(_FILETIME()),
                    ctypes.byref(_FILETIME()), ctypes.byref(_FILETIME())):
                ft = ((created.dwHighDateTime << 32) | created.dwLowDateTime)
                created_at = (ft - self._WINDOWS_EPOCH_100NS) / 1e7
            return (exe, created_at)
        finally:
            self.kernel32.CloseHandle(handle)

    def window_rect(self, hwnd: int) -> tuple[int, int, int, int]:
        rect = _RECT()
        if not self.user32.GetWindowRect(wintypes.HWND(int(hwnd)), ctypes.byref(rect)):
            return ()
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))

    def window_dpi(self, hwnd: int) -> int:
        fn = getattr(self.user32, "GetDpiForWindow", None)
        if fn is None:
            return 0
        try:
            return int(fn(wintypes.HWND(int(hwnd))) or 0)
        except Exception:
            return 0

    def window_title(self, hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(1024)
        self.user32.GetWindowTextW(wintypes.HWND(int(hwnd)), buf, len(buf))
        return buf.value or ""

    def window_class(self, hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(256)
        self.user32.GetClassNameW(wintypes.HWND(int(hwnd)), buf, len(buf))
        return buf.value or ""

    def window_from_point(self, px: int, py: int) -> int:
        return int(self.user32.WindowFromPoint(_POINT(int(px), int(py))) or 0)

    def ancestor_root(self, hwnd: int) -> int:
        return int(self.user32.GetAncestor(wintypes.HWND(int(hwnd)), self.GA_ROOT) or 0)

    def ancestor_chain(self, hwnd: int) -> tuple[int, ...]:
        chain = []
        cur = int(hwnd or 0)
        seen: set[int] = set()
        while cur and cur not in seen and len(chain) < 64:
            chain.append(cur)
            seen.add(cur)
            cur = int(self.user32.GetParent(wintypes.HWND(cur)) or 0)
        return tuple(chain)

    def is_window(self, hwnd: int) -> bool:
        return bool(hwnd and self.user32.IsWindow(wintypes.HWND(int(hwnd))))

    def gui_thread_info(self, tid: int) -> tuple[int, int]:
        info = _GUITHREADINFO()
        info.cbSize = ctypes.sizeof(_GUITHREADINFO)
        if not self.user32.GetGUIThreadInfo(int(tid), ctypes.byref(info)):
            return (0, 0)
        return (int(info.hwndFocus or 0), int(info.hwndActive or 0))


# ── UIA 后端 ──────────────────────────────────────────────────────────
def _normalize_control_type(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.startswith(_UIA_TYPE_PREFIX) and text.endswith(_UIA_TYPE_SUFFIX):
        return text[len(_UIA_TYPE_PREFIX):-len(_UIA_TYPE_SUFFIX)]
    return text


def _normalize_pattern_name(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.endswith("Pattern"):
        return text
    if text.isdigit():
        return _PATTERN_NAMES.get(int(text), f"Pattern:{text}")
    return f"{text}Pattern" if text else ""


class _PywinautoUIABackend:
    """优先后端：pywinauto UIA（真实查询 ControlType / AutomationId / IsPassword / Patterns）。"""
    name = "pywinauto-uia"

    def __init__(self):
        from pywinauto import Desktop  # 延迟导入：缺失时不阻塞模块加载
        self._desktop = Desktop(backend="uia")

    @staticmethod
    def _info(wrapper: Any) -> Optional[UIAElementInfo]:
        if wrapper is None:
            return None
        try:
            ei = wrapper.element_info
        except Exception:
            return None
        raw_type = getattr(ei, "control_type", "")
        control_type = _normalize_control_type(raw_type)
        automation_id = str(getattr(ei, "automation_id", "") or "")
        is_password = False
        for source in (getattr(ei, "is_password", None),
                       getattr(wrapper, "is_password", None)):
            if source is None:
                continue
            try:
                is_password = bool(source() if callable(source) else source)
                break
            except Exception:
                continue
        if not is_password:
            try:
                props = wrapper.get_properties()
                is_password = bool(props.get("is_password", False))
            except Exception:
                pass
        patterns: list[str] = []
        try:
            com_el = ei.element
            ids = com_el.GetSupportedPatterns() or ()
            for pid in ids:
                try:
                    v = getattr(pid, "value", pid)
                    name = _PATTERN_NAMES.get(int(v))
                    if name and name not in patterns:
                        patterns.append(name)
                except Exception:
                    continue
        except Exception:
            # 没有 GetSupportedPatterns 时退回 wrapper 接口属性探测
            for key in ("iface_value", "iface_invoke", "iface_scroll",
                        "iface_toggle", "iface_selection", "iface_text"):
                if getattr(wrapper, key, None) is not None:
                    patterns.append(key.replace("iface_", "").title() + "Pattern")
        try:
            pid = int(getattr(ei, "process_id", 0) or 0)
        except Exception:
            pid = 0
        try:
            handle = int(getattr(ei, "handle", 0) or 0)
        except Exception:
            handle = 0
        if not control_type:
            return None
        try:
            runtime_id = tuple(int(v) for v in ei.element.GetRuntimeId())
        except Exception:
            runtime_id = ()
        return UIAElementInfo(
            control_type=control_type, automation_id=automation_id,
            is_password=is_password, patterns=tuple(patterns),
            name=str(getattr(ei, "name", "") or ""), pid=pid, hwnd=handle,
            runtime_id=runtime_id,
        )

    def element_for_handle(self, hwnd: int) -> Optional[UIAElementInfo]:
        if not hwnd:
            return None
        try:
            return self._info(self._desktop.window(handle=int(hwnd)).wrapper_object())
        except Exception:
            return None

    def element_for_point(self, px: int, py: int) -> Optional[UIAElementInfo]:
        try:
            from pywinauto.uia_element_info import UIAElementInfo as _EI
            el = _EI.from_point(int(px), int(py))
            return self._info(type("_W", (), {"element_info": el})())
        except Exception:
            return None


class _ComtypesUIABackend:
    """次选后端：comtypes + UIAutomationCore.dll。"""
    name = "comtypes-uia"

    def __init__(self):
        import comtypes.client  # 延迟导入
        module = comtypes.client.GetModule("UIAutomationCore.dll")
        self._control_types = {
            int(getattr(module, name)): name[len("UIA_"):-len("ControlTypeId")]
            for name in dir(module)
            if name.startswith("UIA_") and name.endswith("ControlTypeId")
        }
        self._uia = comtypes.client.CreateObject(
            module.CUIAutomation, interface=module.IUIAutomation)

    def _info(self, elem: Any) -> Optional[UIAElementInfo]:
        if elem is None:
            return None
        try:
            # IUIAutomation exposes control type IDs, but has no
            # GetControlTypeProgrammaticName method.
            ctype = self._control_types.get(int(elem.CurrentControlType), "")
            aid = str(elem.CurrentAutomationId or "")
            is_password = bool(elem.CurrentIsPassword)
            patterns: list[str] = []
            # IUIAutomationElement exposes GetCurrentPattern, not
            # GetSupportedPatterns. Probe the patterns used by the policy.
            for pid in (10000, 10001, 10002, 10004, 10005, 10010, 10014, 10018):
                try:
                    if elem.GetCurrentPattern(pid):
                        patterns.append(_PATTERN_NAMES[pid])
                except Exception:
                    continue
            pid = 0
            hwnd = 0
            try:
                pid = int(elem.CurrentProcessId or 0)
            except Exception:
                pass
            try:
                hwnd = int(elem.CurrentNativeWindowHandle or 0)
            except Exception:
                pass
            if not ctype:
                return None
            try:
                runtime_id = tuple(int(v) for v in elem.GetRuntimeId())
            except Exception:
                runtime_id = ()
            return UIAElementInfo(
                control_type=ctype, automation_id=aid, is_password=is_password,
                patterns=tuple(patterns), name=str(elem.CurrentName or ""),
                pid=pid, hwnd=hwnd, runtime_id=runtime_id,
            )
        except Exception:
            return None

    def element_for_handle(self, hwnd: int) -> Optional[UIAElementInfo]:
        if not hwnd:
            return None
        try:
            return self._info(self._uia.ElementFromHandle(wintypes.HWND(int(hwnd))))
        except Exception:
            return None

    def element_for_point(self, px: int, py: int) -> Optional[UIAElementInfo]:
        try:
            return self._info(self._uia.ElementFromPoint(_POINT(int(px), int(py))))
        except Exception:
            return None

    def focused_element(self) -> Optional[UIAElementInfo]:
        try:
            return self._info(self._uia.GetFocusedElement())
        except Exception:
            return None


class _UIAProcessService:
    """Isolate Windows COM interfaces from application threads and garbage collection."""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None
        self._responses = None

    def _start(self):
        if getattr(sys, "frozen", False):
            return False
        executable = sys.executable
        if os.path.basename(executable).lower() == "pythonw.exe":
            executable = os.path.join(os.path.dirname(executable), "python.exe")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                [executable, "-m", "rivulet.vision.uia_worker"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", bufsize=1, creationflags=flags,
            )
        except OSError:
            return False
        responses = queue.Queue()
        def read_responses():
            try:
                for line in proc.stdout:
                    responses.put(line)
            except (OSError, ValueError):
                pass
            finally:
                responses.put(None)
        threading.Thread(target=read_responses, name="rivulet-uia-reader", daemon=True).start()
        self._proc, self._responses = proc, responses
        return True

    def _stop(self):
        proc, self._proc = self._proc, None
        self._responses = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.stdin.close()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            if proc.stdout:
                proc.stdout.close()

    def close(self):
        with self._lock:
            self._stop()

    def call(self, method, *args):
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._stop()
                if not self._start():
                    return None
            try:
                self._proc.stdin.write(json.dumps([method, args]) + "\n")
                self._proc.stdin.flush()
                line = self._responses.get(timeout=5)
                if line is None:
                    self._stop()
                    return None
                value = json.loads(line)
                if value is None:
                    return None
                value["patterns"] = tuple(value.get("patterns") or ())
                value["runtime_id"] = tuple(value.get("runtime_id") or ())
                return UIAElementInfo(**value)
            except (OSError, ValueError, TypeError, queue.Empty):
                self._stop()
                return None


_uia_service = _UIAProcessService()
atexit.register(_uia_service.close)


class _ProcessOwnedUIABackend:
    name = "isolated-windows-uia"

    def element_for_handle(self, hwnd):
        return _uia_service.call("element_for_handle", hwnd)

    def element_for_point(self, px, py):
        return _uia_service.call("element_for_point", px, py)

    def focused_element(self):
        return _uia_service.call("focused_element")


# ── Provider ──────────────────────────────────────────────────────────
class WindowsUIAProvider:
    """Win32 + Windows UI Automation 的可信桌面上下文提供器。"""

    def __init__(self, *, win32: Any = None, uia: Any = None,
                 api: Any = None):
        """允许注入 Win32 / UIA 替身用于单元测试；默认按本机依赖探测。"""
        self._win32 = win32 if win32 is not None else api
        self._uia = uia
        self._uia_tried = uia is not None
        self._win32_tried = win32 is not None or api is not None

    # ── 依赖与坐标转换 ──────────────────────────────────────────
    @property
    def win32(self) -> Optional[Any]:
        if self._win32 is None and not self._win32_tried:
            self._win32_tried = True
            if os.name == "nt":
                try:
                    self._win32 = Win32Api()
                except Exception:
                    self._win32 = None
        return self._win32

    @property
    def uia(self) -> Optional[Any]:
        if not self._uia_tried:
            self._uia_tried = True
            if os.name == "nt":
                self._uia = _ProcessOwnedUIABackend()
        return self._uia

    @property
    def uia_backend(self) -> str:
        backend = self.uia
        return str(getattr(backend, "name", "") or "")

    @staticmethod
    def logical_to_physical(x: float, y: float, dpi: int) -> tuple[int, int]:
        """逻辑像素 → 物理像素（96 DPI = 100% 缩放）。"""
        scale = (float(dpi or 96) / 96.0)
        return int(round(float(x) * scale)), int(round(float(y) * scale))

    @staticmethod
    def physical_to_logical(x: float, y: float, dpi: int) -> tuple[int, int]:
        """物理像素 → 逻辑像素。"""
        scale = (float(dpi or 96) / 96.0)
        return int(round(float(x) / scale)), int(round(float(y) / scale))

    def frame_to_physical(self, x: float, y: float, *, mapper: Any = None,
                          frame_w: int = 0, frame_h: int = 0,
                          phys_w: int = 0, phys_h: int = 0,
                          space: str = "pixel", dpi: int = 0,
                          window_dpi: int = 0) -> tuple[int, int]:
        """把模型帧 / 逻辑坐标显式换算为物理像素（与 ``CoordMapper`` 兼容）。

        优先级：
        1. ``mapper`` 带 ``to_phys``（``rivulet.stream.actions.CoordMapper``）：直接复用；
        2. 显式给出 ``frame_w/frame_h`` 与 ``phys_w/phys_h``：按帧缩放换算；
        3. 否则按 DPI（``window_dpi`` 优先于 ``dpi``，默认 96）做逻辑→物理缩放。
        """
        if mapper is not None and hasattr(mapper, "to_phys"):
            px, py = mapper.to_phys(x, y)
            return int(round(float(px))), int(round(float(py)))
        if frame_w > 0 and frame_h > 0 and phys_w > 0 and phys_h > 0:
            fx, fy = float(x), float(y)
            if space == "norm1000":
                px = fx / 1000.0 * phys_w
                py = fy / 1000.0 * phys_h
            else:
                px = fx * phys_w / float(frame_w)
                py = fy * phys_h / float(frame_h)
            px = max(0.0, min(px, phys_w - 1.0))
            py = max(0.0, min(py, phys_h - 1.0))
            return int(round(px)), int(round(py))
        return self.logical_to_physical(x, y, window_dpi or dpi or 96)

    # ── 内部构建 ───────────────────────────────────────────────
    def _build(self, hwnd: int, *, point: Optional[tuple[int, int]] = None,
               expected_hwnd: int = 0,
               expected_process: Optional[tuple[int, str, float]] = None,
               focus_override: int = 0,
               reason_override: str = "") -> DesktopTrustedContext:
        api = self.win32
        if api is None or not hwnd:
            return _unknown(reason_override or ERR_CONTEXT_UNKNOWN)
        try:
            tid, pid = api.window_pid(hwnd)
            exe_path, created_at = api.process_identity(pid)
            rect = api.window_rect(hwnd)
            dpi = api.window_dpi(hwnd)
            title = api.window_title(hwnd)  # 仅诊断，不参与可信身份
            root = api.ancestor_root(hwnd) or hwnd
            focus_hwnd = focus_override or api.gui_thread_info(tid)[0]
        except Exception:
            return _unknown(reason_override or ERR_CONTEXT_UNKNOWN)

        reason = reason_override
        verified_shape = bool(
            pid and exe_path and created_at > 0 and rect and dpi > 0
            and api.is_window(hwnd))

        # 遮挡检测：WindowFromPoint 的祖先链必须能追溯到同一顶层 HWND
        if point is not None:
            px, py = point
            try:
                hit = api.window_from_point(px, py)
                hit_chain = api.ancestor_chain(hit)
                hit_root = api.ancestor_root(hit) or hit
                expected_root = api.ancestor_root(expected_hwnd or hwnd) or (expected_hwnd or hwnd)
                if (not hit or expected_hwnd and expected_root not in hit_chain
                        and hit_root != expected_root):
                    reason = reason or "OCCLUDED"
                    verified_shape = False
                elif hit_root != root:
                    reason = reason or "OCCLUDED"
                    verified_shape = False
                elif rect and not (rect[0] <= px < rect[2] and rect[1] <= py < rect[3]):
                    reason = reason or "COORD_OUT_OF_WINDOW"
                    verified_shape = False
            except Exception:
                reason = reason or "OCCLUDED"
                verified_shape = False

        # 弹窗 / 焦点切换检测：焦点窗口的根必须与目标窗口根一致
        if focus_hwnd:
            try:
                focus_root = api.ancestor_root(focus_hwnd) or focus_hwnd
                if focus_root != root:
                    reason = reason or "FOCUS_ELSEWHERE"
                    verified_shape = False
            except Exception:
                reason = reason or "FOCUS_ELSEWHERE"
                verified_shape = False

        # 进程替换检测：窗口句柄可能复用，必须比对 pid + exe_path + created_at
        if expected_process is not None and (pid, exe_path, created_at) != expected_process:
            reason = reason or "PROCESS_REPLACED"
            verified_shape = False

        uia = self.uia
        elem: Optional[UIAElementInfo] = None
        focus_elem: Optional[UIAElementInfo] = None
        if uia is not None and verified_shape:
            try:
                # Browser and other virtual controls often have no native HWND.
                # Query the focused UIA element before falling back to the HWND,
                # which can identify only the containing window.
                if focus_hwnd and hasattr(uia, "focused_element"):
                    focus_elem = uia.focused_element()
                    if focus_elem is not None and focus_elem.pid and focus_elem.pid != pid:
                        focus_elem = None
                if focus_hwnd and focus_elem is None:
                    focus_elem = uia.element_for_handle(focus_hwnd)
                if point is not None:
                    elem = uia.element_for_point(point[0], point[1])
                else:
                    elem = focus_elem or uia.element_for_handle(focus_hwnd or hwnd)
            except Exception:
                elem, focus_elem = None, None

        # UIA 不可用 / 控件语义不完整 ⇒ UNKNOWN（绝不静默放行）
        control_type = ""
        automation_id = ""
        is_password = False
        patterns: tuple[str, ...] = ()
        if elem is not None:
            control_type = elem.control_type
            automation_id = elem.identity_id
            is_password = bool(elem.is_password)
            patterns = tuple(elem.patterns)
        if focus_elem is not None:
            is_password = is_password or bool(focus_elem.is_password)
        uia_ok = bool(elem is not None and control_type and automation_id
                      and (not elem.pid or elem.pid == pid))
        sensitive = bool(is_password or is_sensitive_control(control_type, automation_id)
                         or (focus_elem is not None
                             and is_sensitive_control(focus_elem.control_type,
                                                      focus_elem.automation_id)))
        verified = bool(verified_shape and uia_ok and not reason)
        focus_pid = pid
        if focus_hwnd and focus_hwnd != hwnd:
            try:
                _, focus_pid = api.window_pid(focus_hwnd)
            except Exception:
                focus_pid = pid
        focus_identity = default_control_identity(
            focus_pid,
            focus_elem.control_type if focus_elem is not None else "",
            focus_elem.identity_id if focus_elem is not None else "",
        )
        app = os.path.basename(exe_path) if exe_path else ""
        return DesktopTrustedContext(
            hwnd=int(root if point is not None else hwnd),
            pid=int(pid),
            process_created_at=float(created_at),
            exe_path=str(exe_path),
            app_identity=app,
            window_title=title,
            rect=rect,
            dpi=int(dpi),
            control_type=control_type,
            automation_id=automation_id,
            is_password=is_password,
            control_patterns=patterns,
            focus_hwnd=int(focus_hwnd or 0),
            focus_control_identity=focus_identity,
            coordinate_space="physical",
            verified=verified,
            sensitive=sensitive,
            origin="",
            url="",
            window_identity=f"hwnd:{int(root if point is not None else hwnd)}",
            reason=reason or ("" if verified else ERR_CONTEXT_UNKNOWN),
            control_name=elem.name if elem is not None else "",
        )

    # ── 冻结契约方法 ───────────────────────────────────────────
    def foreground_context(self) -> DesktopTrustedContext:
        api = self.win32
        if api is None:
            return _unknown(ERR_CONTEXT_UNKNOWN)
        try:
            hwnd = api.foreground_hwnd()
        except Exception:
            return _unknown(ERR_CONTEXT_UNKNOWN)
        if not hwnd:
            return _unknown(ERR_CONTEXT_UNKNOWN)
        return self._build(hwnd)

    def context_at(self, px: int, py: int) -> DesktopTrustedContext:
        """坐标所对应的真实窗口与控件；检测遮挡、焦点切换与进程替换。"""
        api = self.win32
        if api is None:
            return _unknown(ERR_CONTEXT_UNKNOWN)
        try:
            fg = self.foreground_context()
            hit = api.window_from_point(int(px), int(py))
            root = api.ancestor_root(hit) or hit
            if not root:
                return _unknown(ERR_CONTEXT_UNKNOWN)
            expected_process = fg.process_key() if fg.hwnd else None
            return self._build(
                root, point=(int(px), int(py)),
                expected_hwnd=fg.hwnd or root,
                expected_process=expected_process,
            )
        except Exception:
            return _unknown(ERR_CONTEXT_UNKNOWN)

    def focused_control(self) -> DesktopTrustedContext:
        """核实 GetGUIThreadInfo 报告的真实焦点控件。"""
        api = self.win32
        if api is None:
            return _unknown(ERR_CONTEXT_UNKNOWN)
        try:
            hwnd = api.foreground_hwnd()
            if not hwnd:
                return _unknown(ERR_CONTEXT_UNKNOWN)
            tid, _ = api.window_pid(hwnd)
            focus_hwnd, _active_hwnd = api.gui_thread_info(tid)
            return self._build(hwnd, focus_override=focus_hwnd or hwnd)
        except Exception:
            return _unknown(ERR_CONTEXT_UNKNOWN)

    def verify_stable(self, snapshot: DesktopTrustedContext) -> bool:
        """临执行复核：窗口、进程身份、焦点控件、矩形、DPI 均未变化。"""
        if snapshot is None or not snapshot.verified or not snapshot.hwnd:
            return False
        api = self.win32
        if api is None:
            return False
        try:
            current = self.foreground_context()
            if not current.verified or current.identity_key() != snapshot.identity_key():
                return False
            # 复核目标窗口进程是否仍为同一进程（防 HWND 复用 / 进程替换）
            _, pid = api.window_pid(snapshot.hwnd)
            exe_path, created_at = api.process_identity(pid)
            if (int(pid), exe_path, created_at) != snapshot.process_key():
                return False
            if snapshot.focus_hwnd:
                focus = self.focused_control()
                if (not focus.verified
                        or focus.focus_hwnd != snapshot.focus_hwnd
                        or focus.focus_control_identity != snapshot.focus_control_identity
                        or focus.process_key() != snapshot.process_key()):
                    return False
            # 对坐标型快照再核验顶层根与矩形
            if api.is_window(snapshot.hwnd):
                root = api.ancestor_root(snapshot.hwnd) or snapshot.hwnd
                if root != api.ancestor_root(current.hwnd):
                    return False
            return True
        except Exception:
            return False
