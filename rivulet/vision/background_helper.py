"""Disposable process for potentially blocking window capture and UI Automation."""
from __future__ import annotations

import base64
import ctypes
import io
import json
import math
import queue
import re
import sys
import threading
import time
from contextlib import redirect_stdout

from rivulet.vision.background_win32 import BackgroundError, WindowApi
from rivulet.vision.desktop_actions import _SENSITIVE_RE

if "--serve" in sys.argv[1:]:
    # comtypes uses this flag on import; the serve worker is an MTA thread.
    sys.coinit_flags = 0

_MTA_STATE = threading.local()

_MIN_REGION_EDGE = 16
_MAX_REGION_EDGE = 4096
_MAX_REGION_AREA = 40_000_000
_VALID_MODES = frozenset({"semantic", "region", "full"})


def validate_region(region, orig_width=None, orig_height=None):
    """Normalize a region given in physical window pixels and reject invalid geometry."""
    if not isinstance(region, dict):
        raise BackgroundError("INVALID_PARAMETERS", "A region dict is required")
    if "width" not in region and "height" not in region and "right" in region and "bottom" in region:
        try:
            region = {**region, "width": region["right"] - region["left"],
                      "height": region["bottom"] - region["top"]}
        except (KeyError, TypeError):
            raise BackgroundError("INVALID_PARAMETERS", "Invalid region edges") from None
    values = {}
    for key in ("left", "top", "width", "height"):
        value = region.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise BackgroundError("INVALID_PARAMETERS", "Region coordinates must be finite numbers")
        values[key] = int(round(value))
    left, top, width, height = (values[k] for k in ("left", "top", "width", "height"))
    if (left < 0 or top < 0 or width < _MIN_REGION_EDGE or height < _MIN_REGION_EDGE
            or width > _MAX_REGION_EDGE or height > _MAX_REGION_EDGE
            or width * height > _MAX_REGION_AREA):
        raise BackgroundError("INVALID_PARAMETERS", "Region size is out of bounds")
    if orig_width is not None and left + width > orig_width:
        raise BackgroundError("INVALID_PARAMETERS", "Region exceeds window width")
    if orig_height is not None and top + height > orig_height:
        raise BackgroundError("INVALID_PARAMETERS", "Region exceeds window height")
    return {"left": left, "top": top, "width": width, "height": height}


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


def automation_call(api, method, window, request=None, reuse_mta=False):
    """UI Automation runs on a dedicated MTA thread, including in frozen builds.

    With reuse_mta=True on an already initialized MTA thread (the serve worker),
    run directly on that thread instead of spawning one per call.
    """
    if reuse_mta and getattr(_MTA_STATE, "ready", False):
        with api.physical_pixels():
            automation = Automation()
            try:
                return ((automation.tree(window), automation.complete) if method == "tree"
                        else (automation.focused(window), True) if method == "focused"
                        else (automation.act(window, request), True))
            finally:
                automation = None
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
                result["value"] = ((automation.tree(window), automation.complete) if method == "tree"
                                   else (automation.focused(window), True) if method == "focused"
                                   else (automation.act(window, request), True))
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

    def describe(self, element, origin, deadline=None):
        password = bool(element.CurrentIsPassword)
        name = str(element.CurrentName or "")
        sensitive = password or bool(_SENSITIVE.search(name))
        rect = element.CurrentBoundingRectangle
        bounds = {"left": int(rect.left) - origin["left"], "top": int(rect.top) - origin["top"],
                  "right": int(rect.right) - origin["left"], "bottom": int(rect.bottom) - origin["top"]}
        patterns = []
        if not sensitive:
            for name_key in _PATTERNS:
                if deadline is not None and time.monotonic() >= deadline:
                    self.complete = False
                    break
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

    def walk(self, hwnd, limit=500, depth=12, deadline=None):
        root = self.uia.ElementFromHandle(int(hwnd))
        queue = [(root, 0)]
        seen = set()
        while queue and len(seen) < limit:
            if deadline is not None and time.monotonic() >= deadline:
                self.complete = False
                break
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
        # Semantic snapshots can be partial. Leave time for the helper to
        # return its result before the host's process deadline. Visual capture
        # still requires a complete tree to mask sensitive controls.
        deadline = time.monotonic() + 4.0 if window.get("_semantic_snapshot") else None
        for element in self.walk(window["hwnd"], deadline=deadline):
            try:
                result.append(self.describe(element, window["bounds"], deadline=deadline))
            except Exception:
                self.complete = False
                continue
        return result

    def focused(self, window):
        """Read the focused control directly and prove it belongs to this window."""
        element = self.uia.GetFocusedElement()
        if not element:
            return None
        root = self.uia.ElementFromHandle(int(window["hwnd"]))
        root_id = self.element_id(root)
        current = element
        for _ in range(40):
            if not current:
                break
            if self.element_id(current) == root_id:
                return self.describe(element, window["bounds"])
            current = self.uia.RawViewWalker.GetParentElement(current)
        return None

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


def process_window(api, request, reuse_mta=False):
    window = api.require(request["window"])
    operation = request["operation"]
    result = {}
    if operation == "observe":
        mode = request.get("mode", "full")
        if mode not in _VALID_MODES:
            raise BackgroundError("INVALID_PARAMETERS", "Invalid observation mode")
        include_uia = bool(request.get("include_uia", True))
        allow_unmasked = bool(request.get("allow_unmasked", False))
        # Only the host's scoped visual authorization may set this flag.
        # Known sensitive controls are still masked below.
        allow_partial_mask = request.get("allow_partial_mask") is True
        limit = int(request.get("max_edge", 1600))
        quality = int(request.get("quality", 75))
        timings = {"capture": 0, "uia_walk": 0, "encode": 0}
        image = None
        if mode != "semantic":
            capture_start = time.monotonic_ns()
            image = api.capture(window)
            timings["capture"] = time.monotonic_ns() - capture_start
            size = image.size
        else:
            bounds = window["bounds"]
            size = (bounds["right"] - bounds["left"], bounds["bottom"] - bounds["top"])
        uia_start = time.monotonic_ns()
        if include_uia:
            try:
                tree_window = {**window, "_semantic_snapshot": mode == "semantic"}
                elements, complete = (automation_call(api, "tree", tree_window, reuse_mta=True)
                                      if reuse_mta else automation_call(api, "tree", tree_window))
                result["elements"] = elements
                result["uia_available"] = True
                result["uia_complete"] = complete
                if not complete:
                    # A bounded tree walk may miss the focused address field.
                    # Query it directly for local masking and input validation.
                    try:
                        focused, _ = (automation_call(api, "focused", window, reuse_mta=True)
                                      if reuse_mta else automation_call(api, "focused", window))
                        if isinstance(focused, dict) and focused.get("id"):
                            elements[:] = [e for e in elements if e.get("id") != focused["id"]]
                            elements.append(focused)
                    except Exception:
                        pass
            except Exception:
                result["elements"] = []
                result["uia_available"] = False
                result["uia_complete"] = False
        else:
            result["elements"] = []
            result["uia_available"] = False
            result["uia_complete"] = False
        timings["uia_walk"] = time.monotonic_ns() - uia_start
        if mode == "semantic":
            # No capture and no image bytes; report UIA status truthfully.
            result.update(image=None, crop=None, width=0, height=0,
                          physical_width=size[0], physical_height=size[1], timings_ns=timings)
        else:
            if not (include_uia and result["uia_available"] and result["uia_complete"]) and not (
                    allow_unmasked or allow_partial_mask):
                raise BackgroundError("SENSITIVE_MASK_INCOMPLETE",
                                      "Cannot guarantee sensitive element masking before emitting image bytes")
            # Mask known sensitive and restricted controls before producing any image bytes.
            from PIL import ImageDraw
            draw = ImageDraw.Draw(image)
            for element in result["elements"]:
                if element.get("sensitive") or element.get("restricted") or element.get("is_password"):
                    b = element["bounds"]
                    if b["right"] > b["left"] and b["bottom"] > b["top"]:
                        draw.rectangle((int(b["left"]), int(b["top"]), int(b["right"]), int(b["bottom"])), fill="black")
            crop = None
            if mode == "region":
                box = validate_region(request.get("region"), size[0], size[1])
                image = image.crop((box["left"], box["top"],
                                    box["left"] + box["width"], box["top"] + box["height"]))
                crop = dict(box)
            image.thumbnail((limit, limit))
            if crop is not None:
                # scale_x/scale_y map physical crop pixels to returned frame pixels.
                crop.update(scale_x=image.width / crop["width"],
                            scale_y=image.height / crop["height"],
                            orig_width=size[0], orig_height=size[1])
            encode_start = time.monotonic_ns()
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=quality)
            jpeg = base64.b64encode(output.getvalue()).decode("ascii")
            timings["encode"] = time.monotonic_ns() - encode_start
            result.update(image=jpeg, width=image.width, height=image.height,
                          physical_width=size[0], physical_height=size[1],
                          crop=crop, timings_ns=timings)
    elif operation in {"action", "verify"}:
        uia_start = time.monotonic_ns()
        result, _ = (automation_call(api, "action", window, request, reuse_mta=True)
                     if reuse_mta else automation_call(api, "action", window, request))
        result["timings_ns"] = {"uia_walk": time.monotonic_ns() - uia_start}
    else:
        raise BackgroundError("INVALID_PARAMETERS", "Unknown helper operation")
    try:
        api.require(window)
    except BackgroundError as exc:
        if operation == "action":
            # An invoked modal button may destroy its own window. Preserve the
            # completed dispatch so the caller can check an explicit closure
            # postcondition against the native handle.
            if result.get("dispatched") and exc.code == "STALE_OBSERVATION" and api.is_window_dismissed(window["hwnd"]):
                return result
            raise BackgroundError(exc.code, str(exc), dispatched=True) from exc
        raise
    return result


def _mta_init():
    """Initialize COM MTA once on the dedicated serve worker thread."""
    ole = ctypes.WinDLL("ole32")
    ole.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    ole.CoInitializeEx.restype = ctypes.c_long
    if ole.CoInitializeEx(None, 0) not in (0, 1):
        raise RuntimeError("Cannot initialize the UI Automation MTA")
    return ole


def serve():
    """Serve newline-delimited JSON requests on one long-lived MTA thread."""
    sys.coinit_flags = 0
    requests = queue.Queue()
    replies = queue.Queue()
    fatal = []

    def worker():
        ole = None
        initialized = False
        try:
            ole = _mta_init()
            initialized = True
            sys.coinit_flags = 0
            _MTA_STATE.ready = True
            api = WindowApi()
            while True:
                item = requests.get()
                if item is None:
                    return
                request_id, request = item
                try:
                    with redirect_stdout(sys.stderr):
                        result = process_window(api, request, reuse_mta=True)
                    response = {"ok": True, "result": result, "request_id": request_id}
                except BackgroundError as exc:
                    response = {"ok": False, "code": exc.code, "error": str(exc),
                                "dispatched": exc.dispatched, "request_id": request_id}
                except Exception as exc:
                    # A COM method may have started before reporting an error.
                    response = {"ok": False, "code": "WORKER_ERROR", "error": str(exc),
                                "dispatched": True, "request_id": request_id}
                replies.put(response)
        except BaseException as exc:
            fatal.append(exc)
            replies.put(None)
        finally:
            _MTA_STATE.ready = False
            if initialized:
                try:
                    ole.CoUninitialize()
                except Exception:
                    pass

    thread = threading.Thread(target=worker, name="window-helper-mta", daemon=True)
    thread.start()
    try:
        while True:
            line = sys.stdin.readline()
            if not line:  # EOF: shut down cleanly
                break
            try:
                parsed = json.loads(line)
                if not isinstance(parsed, dict):
                    raise ValueError("Request must be an object")
            except (ValueError, UnicodeError):
                print(json.dumps({"ok": False, "code": "WORKER_ERROR", "error": "Invalid request",
                                  "dispatched": False, "request_id": None}, ensure_ascii=True), flush=True)
                continue
            request_id = parsed.get("request_id")
            requests.put((request_id, {k: v for k, v in parsed.items() if k != "request_id"}))
            while True:
                try:
                    response = replies.get(timeout=0.02)
                except queue.Empty:
                    if not thread.is_alive():
                        return 1
                    continue
                if response is None:
                    return 1
                print(json.dumps(response, ensure_ascii=True), flush=True)
                break
    finally:
        requests.put(None)
        thread.join(timeout=2)
    return 1 if fatal or thread.is_alive() else 0


def main():
    if "--serve" in sys.argv[1:]:
        return serve()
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
