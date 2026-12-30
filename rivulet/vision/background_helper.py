"""Disposable process for potentially blocking window capture and UI Automation."""
from __future__ import annotations

import base64
import ctypes
import io
import json
import re
import sys
import threading
from contextlib import redirect_stdout

from rivulet.vision.background_win32 import BackgroundError, WindowApi
from rivulet.vision.desktop_actions import _SENSITIVE_RE


_SENSITIVE = re.compile(
    r"password|passwd|passcode|credential|secret|credit.?card|验证码|密码|银行卡|密钥", re.I)
_PATTERNS = {
    "invoke": (10000, "IUIAutomationInvokePattern"),
    "value": (10002, "IUIAutomationValuePattern"),
    "scroll": (10004, "IUIAutomationScrollPattern"),
    "expand": (10005, "IUIAutomationExpandCollapsePattern"),
    "toggle": (10015, "IUIAutomationTogglePattern"),
    "select": (10010, "IUIAutomationSelectionItemPattern"),
}


def automation_call(api, method, window, request=None):
    """UI Automation runs on a dedicated MTA thread, including in frozen builds."""
    result = {}

    def work():
        initialized = False
        ole = automation = None
        try:
            ole = ctypes.WinDLL("ole32")
            ole.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            ole.CoInitializeEx.restype = ctypes.c_long
            initialized = ole.CoInitializeEx(None, 0) in (0, 1)
            if not initialized:
                raise RuntimeError("Cannot initialize the UI Automation MTA")
            sys.coinit_flags = 0
            with api.physical_pixels():
                automation = Automation()
                result["value"] = (automation.tree(window), automation.complete) if method == "tree" else (
                    automation.act(window, request), True)
                automation = None
        except BaseException as exc:
            result["error"] = exc
        finally:
            automation = None
            if initialized:
                ole.CoUninitialize()

    thread = threading.Thread(target=work, name="window-uia", daemon=True)
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result["value"]


class Automation:
    def __init__(self):
        import comtypes.client
        self.module = comtypes.client.GetModule("UIAutomationCore.dll")
        self.uia = comtypes.client.CreateObject(
            self.module.CUIAutomation, interface=self.module.IUIAutomation)
        self.walker = self.uia.ControlViewWalker
        self.complete = True
        self.roles = {int(getattr(self.module, key)): key[4:].removesuffix("ControlTypeId")
                      for key in dir(self.module)
                      if key.startswith("UIA_") and key.endswith("ControlTypeId")}

    @staticmethod
    def element_id(element):
        return ".".join(str(int(part)) for part in element.GetRuntimeId())

    def pattern(self, element, name):
        pattern_id, interface = _PATTERNS[name]
        unknown = element.GetCurrentPattern(pattern_id)
        return unknown.QueryInterface(getattr(self.module, interface)) if unknown else None

    def describe(self, element, origin):
        password = bool(element.CurrentIsPassword)
        name = str(element.CurrentName or "")
        sensitive = password or bool(_SENSITIVE.search(name))
        rect = element.CurrentBoundingRectangle
        bounds = {"left": int(rect.left) - origin["left"], "top": int(rect.top) - origin["top"],
                  "right": int(rect.right) - origin["left"], "bottom": int(rect.bottom) - origin["top"]}
        patterns = []
        if not sensitive:
            for name_key in _PATTERNS:
                try:
                    if self.pattern(element, name_key):
                        patterns.append(name_key)
                except Exception:
                    pass
        automation_id = str(element.CurrentAutomationId or "")
        return {"id": self.element_id(element), "name": "" if sensitive else name,
                "automation_id": "" if sensitive else automation_id,
                "role": self.roles.get(int(element.CurrentControlType), "Control"),
                "patterns": patterns, "bounds": bounds, "is_password": password,
                "sensitive": sensitive, "restricted": bool(_SENSITIVE_RE.search(name + " " + automation_id)),
                "enabled": bool(element.CurrentIsEnabled),
                "focused": bool(element.CurrentHasKeyboardFocus)}

    def walk(self, hwnd, limit=500, depth=12):
        root = self.uia.ElementFromHandle(int(hwnd))
        queue = [(root, 0)]
        seen = set()
        while queue and len(seen) < limit:
            element, level = queue.pop(0)
            if not element:
                continue
            try:
                identity = self.element_id(element)
                if not identity or identity in seen:
                    continue
                seen.add(identity)
                yield element
                if level >= depth:
                    if self.walker.GetFirstChildElement(element):
                        self.complete = False
                    continue
                child = self.walker.GetFirstChildElement(element)
                while child and len(queue) + len(seen) < limit:
                    queue.append((child, level + 1))
                    child = self.walker.GetNextSiblingElement(child)
                if child:
                    self.complete = False
            except Exception:
                self.complete = False
                continue
        if queue:
            self.complete = False

    def tree(self, window):
        result = []
        self.complete = True
        for element in self.walk(window["hwnd"]):
            try:
                result.append(self.describe(element, window["bounds"]))
            except Exception:
                self.complete = False
                continue
        return result

    def act(self, window, request):
        target = str(request.get("element_id") or "")
        if not target:
            raise BackgroundError("INVALID_PARAMETERS", "An element ID is required")
        for element in self.walk(window["hwnd"]):
            if self.element_id(element) != target:
                continue
            info = self.describe(element, window["bounds"])
            signature = request.get("target_signature")
            if signature and any(info.get(k) != signature.get(k)
                                 for k in ("name", "role", "bounds", "automation_id")):
                raise BackgroundError("STALE_OBSERVATION", "Accessible target changed")
            if info["sensitive"] or info["restricted"] or not info["enabled"]:
                raise BackgroundError("BLOCKED_POLICY", "Target element is sensitive or disabled")
            action = request["action"]
            if action == "verify_value":
                pattern = self.pattern(element, "value")
                return {"matches": bool(pattern and str(pattern.CurrentValue) == request.get("value"))}
            name = {"invoke": "invoke", "set_value": "value", "type": "value",
                    "scroll": "scroll", "toggle": "toggle", "select": "select",
                    "expand": "expand"}.get(action)
            pattern = self.pattern(element, name) if name else None
            if not pattern:
                raise BackgroundError("UNSUPPORTED_ACTION", "Target does not support the requested pattern")
            if name == "value":
                if pattern.CurrentIsReadOnly:
                    raise BackgroundError("BLOCKED_POLICY", "Target value is read-only")
                value = request.get("value", request.get("text"))
                if not isinstance(value, str) or len(value) > 10000 or "\x00" in value:
                    raise BackgroundError("INVALID_PARAMETERS", "Invalid value")
                pattern.SetValue(value)
                return {"dispatched": True, "verified": str(pattern.CurrentValue) == value}
            if name == "invoke":
                pattern.Invoke()
            elif name == "toggle":
                pattern.Toggle()
            elif name == "select":
                pattern.Select()
            elif name == "expand":
                pattern.Expand()
            elif name == "scroll":
                amount = int(request.get("clicks") or 1)
                if not -20 <= amount <= 20 or amount == 0:
                    raise BackgroundError("INVALID_PARAMETERS", "Invalid scroll amount")
                # ScrollAmount_NoAmount=2, SmallIncrement=4, SmallDecrement=1.
                for _ in range(abs(amount)):
                    pattern.Scroll(2, 1 if amount > 0 else 4)
            return {"dispatched": True, "verified": False}
        raise BackgroundError("STALE_OBSERVATION", "Element no longer exists in selected window")


def process(request):
    api = WindowApi()
    with api.physical_pixels():
        return process_window(api, request)


def process_window(api, request):
    window = api.require(request["window"])
    operation = request["operation"]
    result = {}
    if operation == "observe":
        image = api.capture(window)
        size = image.size
        limit = int(request.get("max_edge", 1600))
        image.thumbnail((limit, limit))
        if request.get("include_uia", True):
            try:
                elements, complete = automation_call(api, "tree", window)
                result["elements"] = elements
                result["uia_available"] = True
                result["uia_complete"] = complete
            except Exception:
                result["elements"] = []
                result["uia_available"] = False
                result["uia_complete"] = False
            # Mask known sensitive controls before producing any image bytes.
            from PIL import ImageDraw
            draw = ImageDraw.Draw(image)
            sx, sy = image.width / size[0], image.height / size[1]
            for element in result["elements"]:
                if element["sensitive"]:
                    b = element["bounds"]
                    if b["right"] > b["left"] and b["bottom"] > b["top"]:
                        draw.rectangle((int(b["left"] * sx), int(b["top"] * sy),
                                        int(b["right"] * sx), int(b["bottom"] * sy)), fill="black")
        output = io.BytesIO()
        image.save(output, format="JPEG", quality=int(request.get("quality", 75)))
        result.update(image=base64.b64encode(output.getvalue()).decode("ascii"),
                      width=image.width, height=image.height, physical_width=size[0], physical_height=size[1])
    elif operation in {"action", "verify"}:
        result, _ = automation_call(api, "action", window, request)
    else:
        raise BackgroundError("INVALID_PARAMETERS", "Unknown helper operation")
    try:
        api.require(window)
    except BackgroundError as exc:
        if operation == "action":
            raise BackgroundError(exc.code, str(exc), dispatched=True) from exc
        raise
    return result


def main():
    try:
        request = json.loads(sys.stdin.read(1024 * 1024))
        with redirect_stdout(sys.stderr):
            result = process(request)
        response = {"ok": True, "result": result}
    except BackgroundError as exc:
        response = {"ok": False, "code": exc.code, "error": str(exc), "dispatched": exc.dispatched}
    except Exception as exc:
        # A COM method may have started before reporting an error.
        response = {"ok": False, "code": "WORKER_ERROR", "error": str(exc), "dispatched": True}
    print(json.dumps(response, ensure_ascii=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
