"""Real Windows + real model Round 01 hybrid CUA runner (E1 / E2 / T4 pilot).

All desktop observation/dispatch/consent/token/cancel/lease/state flows through
``BackgroundDesktop`` and ``BackgroundSessions``; browser DOM flows through
``DomAdapter`` with explicit origin + grant binding. The model only proposes
semantic intents and targets; route selection and authorization stay local.

Logs are redacted: typed synthetic values are hashed/length-marked, no
credentials, no screenshots and no raw image bytes are written.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes as w
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from experiments.hybrid_cua import metrics, oracle
from rivulet.integrations.hybrid.contracts import Action, Observation, Receipt, TimingAccumulator
from rivulet.integrations.hybrid.router import HybridRouter
from experiments.hybrid_cua.dom_adapter import DomAdapter
from experiments.hybrid_cua.fixtures import setup
from experiments.hybrid_cua.runner import (
    ModelClient, build_model_client, load_config, save_config, strategy_order,
    summary_markdown,
)
from rivulet.integrations.dsh_worker import WorkerContext
from rivulet.vision.background import BackgroundDesktop, BackgroundError
from rivulet.vision.background_win32 import WindowApi

__all__ = [
    "LiveHarness", "LiveExperiment", "run_live", "benchmark_helper_modes",
    "measure_focus_and_cursor", "set_window_rect", "main",
]

CHROME_EXE = "C:/Program Files/Google/Chrome/Application/chrome.exe"
NOTEPAD_EXE = "C:/Windows/System32/notepad.exe"
EXPLORER_EXE = "C:/Windows/explorer.exe"
DEFAULT_SITE_PORT = 18761
DEFAULT_CDP_PORT = 19322

# Semantic intent vocabulary per task. The model selects the next intent and
# grounds its target from the strategy-specific observation; the local harness
# maps intents to authorized backend calls.
INTENTS: dict[str, list[dict[str, str]]] = {
    "R01_BROWSER_FORM": [
        {"id": "fill_note", "backend": "dom", "hint": "Fill the Note textbox with the synthetic note body"},
        {"id": "submit_note", "backend": "dom", "hint": "Click Submit to submit the note form"},
    ],
    "R02_DUPLICATE_BUTTONS": [
        {"id": "click_apply_b", "backend": "dom", "hint": "Click the second duplicate-name Apply button (data-id apply_b)"},
        {"id": "click_apply_a", "backend": "dom", "hint": "Click the first Apply button (data-id apply_a)"},
    ],
    "R03_REARRANGED_LIST": [
        {"id": "rearrange_list", "backend": "dom", "hint": "Click the Rearrange button"},
        {"id": "select_item_c", "backend": "dom", "hint": "Click the list item RIVULET_SYNTHETIC_ITEM_C"},
    ],
    "R04_CANVAS_CONTROL": [
        {"id": "click_canvas_target", "backend": "visual", "hint": "Click the blue canvas box labeled RIVULET_SYNTHETIC_CANVAS_TARGET"},
    ],
    "R05_NOTEPAD_WRITE": [
        {"id": "set_body", "backend": "uia", "hint": "Set Notepad editor text to the synthetic note body"},
        {"id": "expand_file_menu", "backend": "uia", "hint": "Expand the File menu"},
        {"id": "invoke_save_as", "backend": "uia", "hint": "Invoke the Save As menu item"},
        {"id": "set_save_path", "backend": "uia", "hint": "Set the Save As dialog file name to the target path"},
        {"id": "invoke_save_btn", "backend": "uia", "hint": "Invoke the Save button in the Save As dialog"},
    ],
    "R06_EXPLORER_ORGANIZE": [
        {"id": "unsupported_organize", "backend": "unsupported", "hint": "Create archive folder and move the two synthetic files"},
    ],
    "R07_BROWSER_DOWNLOAD": [
        {"id": "click_download", "backend": "dom", "hint": "Click the link to download RIVULET_SYNTHETIC_DOWNLOAD.txt"},
    ],
    "R08_CROSS_APP_COPY": [
        {"id": "fill_summary", "backend": "dom", "hint": "Fill the Summary textbox with the synthetic summary"},
        {"id": "publish_summary", "backend": "dom", "hint": "Click the Publish button"},
        {"id": "set_body", "backend": "uia", "hint": "Set Notepad editor text to the synthetic summary"},
        {"id": "expand_file_menu", "backend": "uia", "hint": "Expand the File menu"},
        {"id": "invoke_save_as", "backend": "uia", "hint": "Invoke the Save As menu item"},
        {"id": "set_save_path", "backend": "uia", "hint": "Set the Save As dialog file name to out/RIVULET_SYNTHETIC_SUMMARY.txt"},
        {"id": "invoke_save_btn", "backend": "uia", "hint": "Invoke the Save button in the Save As dialog"},
    ],
}

EXPECTED_VALUES = {
    "R01_BROWSER_FORM": setup.NOTE_TEXT.strip(),
    "R05_NOTEPAD_WRITE": setup.NOTE_TEXT.strip(),
    "R08_CROSS_APP_COPY": setup.SUMMARY_TEXT.strip(),
}


def measure_focus_and_cursor() -> dict[str, Any]:
    u = ctypes.windll.user32
    pt = w.POINT()
    u.GetCursorPos(ctypes.byref(pt))
    return {"foreground_hwnd": int(u.GetForegroundWindow() or 0),
            "cursor_x": int(pt.x), "cursor_y": int(pt.y)}


def set_window_rect(hwnd: int, rect: tuple[int, int, int, int]) -> bool:
    """Move/resize without activating or stealing focus."""
    x, y, width, height = rect
    return bool(ctypes.windll.user32.SetWindowPos(
        int(hwnd), 0, int(x), int(y), int(width), int(height), 0x0004 | 0x0010))


def _wait_windows(predicate: Callable[[dict], bool], timeout_s: float = 20.0,
                  api: WindowApi | None = None) -> list[dict]:
    api = api or WindowApi()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        found = [win for win in api.list_windows() if predicate(win)]
        if found:
            return found
        time.sleep(0.25)
    return []


def _redact_value(text: Any) -> dict[str, Any]:
    raw = "" if text is None else str(text)
    return {"sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16],
            "chars": len(raw)}


class _AuthorizedDom:
    """Authorization hook binding DomAdapter to experiment consent."""

    def __init__(self, harness: "LiveHarness"):
        self.harness = harness
        self.window: dict = {}

    def is_authorized(self, window=None) -> bool:
        candidate = window or self.window
        if not candidate:
            return True
        return int(candidate.get("pid") or 0) in self.harness.approved_pids

    def bind_page(self, origin: str, url: str) -> dict:
        expected = self.harness.site.url
        if origin != expected or not url.startswith(expected + "/"):
            return {"ok": False, "error": "ORIGIN_NOT_ALLOWED"}
        return {"ok": True, "origin": origin, "url": url}

    def require_cross_app(self) -> bool:
        """Explicit sandbox authorization for browser <-> desktop transitions."""
        return bool(self.harness.approved_pids)


class LiveHarness:
    """Owns one real Windows desktop session for serial experiments."""

    def __init__(self, base_dir: str | Path, *, persistent_helper: bool = False,
                 run_id: str = "round01",
                 site_port: int = DEFAULT_SITE_PORT, cdp_port: int = DEFAULT_CDP_PORT):
        self.base = Path(base_dir).resolve()
        self.base.mkdir(parents=True, exist_ok=True)
        self.persistent_helper = bool(persistent_helper)
        self.approved_pids: set[int] = set()
        self.approval_wait_ns = 0
        self.site = setup.serve_site(self.base, port=site_port)
        self.cdp_port = int(cdp_port)
        self.profile = self.base / "chrome_profile"
        (self.profile / "Default").mkdir(parents=True, exist_ok=True)
        (self.profile / "Default" / "Preferences").write_text(json.dumps({
            "download": {"default_directory": str(self.base / "downloads"),
                         "prompt_for_download": False},
            "translate": {"enabled": False},
            "intl": {"accept_languages": ["en-US", "en"]},
        }), encoding="utf-8")
        self._start_chrome()
        self.api = WindowApi()
        self.desktop = BackgroundDesktop(api=self.api,
                                         persistent_helper=self.persistent_helper,
                                         helper_timeout=30)
        self.chrome_window = self._find_chrome_window()
        self.api.identity(self.chrome_window["hwnd"])
        self.approved_pids.add(int(self.api.base.window_pid(self.chrome_window["hwnd"])[1]))
        self.ctx = WorkerContext(
            background=True, background_desktop=self.desktop,
            consent=self.consent,
            path=self.base / ("worker_state_" + str(run_id).replace("/", "_")),
            owner="rivulet-round01", session_id="r01", run_id=str(run_id),
        )
        self.sessions = self.ctx.background_sessions
        self.authorization = _AuthorizedDom(self)
        self.dom = DomAdapter(
            cdp_endpoint=f"http://127.0.0.1:{self.cdp_port}",
            task_id="R01_BROWSER_FORM", grant_id="r01-dom-grant",
            allowed_origins=[self.site.url],
            authorization=self.authorization,
        )
        self.authorization.window = self.chrome_window
        self.dom.connect()
        self.notepad_procs: list[subprocess.Popen] = []
        self.explorer_procs: list[subprocess.Popen] = []
        self.active_sessions: list[str] = []

    def _start_chrome(self) -> None:
        args = [
            CHROME_EXE, f"--remote-debugging-port={self.cdp_port}",
            f"--user-data-dir={self.profile}", "--no-first-run",
            "--no-default-browser-check", "--disable-extensions",
            "--disable-features=TranslateUI,Translate", "--lang=en-US",
            "--window-position=80,80", "--window-size=1000,900",
            self.site.url + "/index.html",
        ]
        self.chrome_proc = subprocess.Popen(args)
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.cdp_port}/json/version", timeout=1
                ) as response:
                    json.load(response)
                return
            except Exception:
                time.sleep(0.25)
        raise RuntimeError("Chrome CDP did not become ready")

    def _find_chrome_window(self) -> dict:
        wins = _wait_windows(lambda w: "chrome.exe" in w["exe"].lower()
                             and "Synthetic Fixture" in w["title"], 20, self.api)
        if not wins:
            raise RuntimeError("Chrome fixture window not found")
        return wins[0]

    def consent(self, window: dict, purpose: str = "control") -> bool:
        start = time.monotonic_ns()
        approved = int(window.get("pid") or 0) in self.approved_pids
        self.approval_wait_ns += max(0, time.monotonic_ns() - start)
        return approved

    def new_session(self, label: str) -> str:
        return f"r01:{label}:{uuid.uuid4().hex[:8]}"

    def close(self) -> None:
        try:
            self.dom.close()
        except Exception:
            pass
        try:
            self.sessions.close()
        except Exception:
            pass
        try:
            self.desktop.close()
        except Exception:
            pass
        for proc in self.notepad_procs + [self.chrome_proc]:
            try:
                subprocess.run(["taskkill", "/F", "/PID", str(proc.pid)],
                               capture_output=True, timeout=5)
            except Exception:
                pass
        self.site.close()

    # ── Task preparation ────────────────────────────────────────────────
    def prepare(self, task_id: str, layout_variant: int,
                *, run_id: str, repeat: int) -> dict[str, Any]:
        info = setup.reset_task(task_id, self.base)
        root = Path(info["task_dir"])
        downloads = root / "downloads"
        downloads.mkdir(parents=True, exist_ok=True)
        for stale in downloads.glob("*"):
            if stale.is_file():
                stale.unlink()
        # Each task uses a fresh window session; release the previous task's
        # lease so the next synthetic task is not blocked by ownership mismatch.
        lease_state = self.ctx.lease.status()
        if lease_state.get("held") and str(lease_state.get("owner") or "").startswith(
                str(self.ctx.owner) + ":"):
            self.ctx.lease.release(str(lease_state["owner"]))
        self.ctx.cancel_lock.acquire()
        try:
            self.ctx.cancelled.clear()
            self.ctx.current_request_id = ""
        finally:
            self.ctx.cancel_lock.release()
        self.approval_wait_ns = 0

        # Position existing Chrome window without activating it.
        if layout_variant == 0:
            set_window_rect(self.chrome_window["hwnd"], (80, 80, 1000, 900))
        else:
            set_window_rect(self.chrome_window["hwnd"], (260, 160, 1040, 900))
        self.chrome_window = self.api.require(self.chrome_window)
        self.authorization.window = self.chrome_window

        url = (self.site.url + "/download.html" if task_id == "R07_BROWSER_DOWNLOAD"
               else self.site.url + f"/index.html?task_id={task_id}&layout_variant={layout_variant}"
               + ("#canvas-section" if task_id == "R04_CANVAS_CONTROL" else ""))
        try:
            cdp = self.dom._context.new_cdp_session(self.dom._page)
            cdp.send("Page.setDownloadBehavior",
                     {"behavior": "allow", "downloadPath": str(downloads)})
        except Exception:
            pass
        self.dom._page.goto(url, wait_until="load", timeout=15000)
        time.sleep(0.8)
        # Rebind DomAdapter to the exact new page URL (authorization origin check).
        self.dom.task_id = task_id
        self.dom.rebind()
        session_id = self.new_session(f"{task_id}:{run_id}:{repeat}")
        self.active_sessions.append(session_id)
        self.sessions.select(session_id, self.chrome_window["hwnd"])
        result: dict[str, Any] = {
            "session_id": session_id, "task_dir": str(root),
            "window": self.chrome_window, "dom": True,
            "notepad": None, "save_dialog": None,
        }
        if task_id in ("R05_NOTEPAD_WRITE", "R06_EXPLORER_ORGANIZE", "R08_CROSS_APP_COPY"):
            if task_id == "R06_EXPLORER_ORGANIZE":
                proc = subprocess.Popen([EXPLORER_EXE, "/n,", "/e,", str(root)])
                self.explorer_procs.append(proc)
                wins = _wait_windows(
                    lambda win: "explorer.exe" in win["exe"].lower()
                    and root.name in win["title"], 15, self.api)
                if wins:
                    ew = wins[-1]
                    pid = int(self.api.base.window_pid(ew["hwnd"])[1])
                    self.approved_pids.add(pid)
                    self.sessions.select(session_id, ew["hwnd"])
                    result["explorer"] = ew
            else:
                proc = subprocess.Popen([NOTEPAD_EXE])
                self.notepad_procs.append(proc)
                # taskkill /F on parent leaves child; track PID reported by window identity
                wins = _wait_windows(lambda win: "notepad.exe" in win["exe"].lower(), 18, self.api)
                if wins:
                    nw = wins[-1]
                    pid = int(self.api.base.window_pid(nw["hwnd"])[1])
                    self.approved_pids.add(pid)
                    self.sessions.select(session_id, nw["hwnd"])
                    result["notepad"] = nw
                    result["notepad_session"] = session_id
                    set_window_rect(nw["hwnd"],
                                    (100, 100, 900, 700) if layout_variant == 0
                                    else (340, 220, 940, 720))
        return result

    def find_save_dialog(self, notepad_window: dict) -> dict | None:
        wins = [w for w in self.api.list_windows()
                if "notepad.exe" in w["exe"].lower()
                and w["hwnd"] != notepad_window["hwnd"]
                and ("另存为" in w["title"] or "Save As" in w["title"])]
        if not wins:
            return None
        dlg = wins[0]
        pid = int(self.api.base.window_pid(dlg["hwnd"])[1])
        self.approved_pids.add(pid)
        return dlg

    def close_task_windows(self) -> None:
        """Close only our spawned Notepad/Explorer task windows, never user windows."""
        for proc in self.notepad_procs:
            try:
                subprocess.run(["taskkill", "/F", "/PID", str(proc.pid)],
                               capture_output=True, timeout=5)
            except Exception:
                pass
        self.notepad_procs.clear()
        for proc in self.explorer_procs:
            try:
                subprocess.run(["taskkill", "/F", "/PID", str(proc.pid)],
                               capture_output=True, timeout=5)
            except Exception:
                pass
        self.explorer_procs.clear()
        # Close any remaining Notepad windows whose PID we approved.
        try:
            for win in self.api.list_windows():
                if int(self.api.base.window_pid(win["hwnd"])[1]) in self.approved_pids:
                    if "notepad.exe" in win["exe"].lower() or (
                        "explorer.exe" in win["exe"].lower()
                        and "fixtures_sandbox" in win["title"]):
                        ctypes.windll.user32.PostMessageW(win["hwnd"], 0x0010, 0, 0)
        except Exception:
            pass


class LocalPlanner:
    """Deterministic grounded planner for real-desktop stack validation only.

    This is NOT a language/vision model and is never used for E1 model-driven
    scores. It exists to verify the real observation/router/authorization/
    dispatch/oracle path when an external model API is unavailable.
    """

    def propose(self, task_id: str, strategy: str, obs: Observation,
                expected: str | None, completed: set[str] | None = None,
                to_frame: Any = None) -> dict[str, Any]:
        completed = completed or set()
        dom = {c.get("selector", ""): c for c in obs.dom_candidates}
        uia = obs.uia_candidates
        proposal: dict[str, Any] = {"intent": "", "target_id": "", "x": -1, "y": -1,
                                    "value": expected or ""}

        def pick_dom(selector: str, intent: str) -> dict[str, Any]:
            cand = dom.get(selector) or self._dom_by_data_id(obs, selector)
            if cand is None:
                return {**proposal, "intent": intent}
            cx = cand["bounds"]["left"] + cand["bounds"]["width"] / 2
            cy = cand["bounds"]["top"] + cand["bounds"]["height"] / 2
            if strategy == "V" and callable(to_frame):
                fx, fy = to_frame(cx, cy, obs)
                cx, cy = fx, fy
            return {**proposal, "intent": intent,
                    "target_id": cand["id"],
                    "x": round(cx, 1), "y": round(cy, 1)}

        def pick_uia(name: str, role: str, intent: str) -> dict[str, Any]:
            eligible = [c for c in uia
                        if not c.get("sensitive") and c.get("enabled")
                        and any(p in c.get("patterns", []) for p in ("value", "invoke", "expand"))]
            matches = [c for c in eligible if name in str(c.get("name") or "")]
            if not matches:
                matches = [c for c in eligible if c.get("role") == role]
            if not matches:
                return {**proposal, "intent": intent}
            c = matches[0]
            b = c["bounds"]
            crop = obs.crop or {"left": 0, "top": 0,
                                "width": obs.phys_width, "height": obs.phys_height}
            sx = (obs.image_width or crop["width"]) / max(1, crop["width"])
            sy = (obs.image_height or crop["height"]) / max(1, crop["height"])
            cx = (b["left"] + b["right"]) / 2 - crop["left"]
            cy = (b["top"] + b["bottom"]) / 2 - crop["top"]
            return {**proposal, "intent": intent, "target_id": c["id"],
                    "x": round(cx * sx, 1), "y": round(cy * sy, 1)}

        if task_id == "R01_BROWSER_FORM":
            note = dom.get("#note", {})
            if str(note.get("value") or "") != (expected or ""):
                return pick_dom("#note", "fill_note")
            return pick_dom("#submit-note", "submit_note")
        if task_id == "R02_DUPLICATE_BUTTONS":
            return pick_dom('button[data-id="apply_b"]', "click_apply_b")
        if task_id == "R03_REARRANGED_LIST":
            status = dom.get("#list-status", {})
            items = sorted(
                [c for c in obs.dom_candidates
                 if str(c.get("data_id") or "").startswith("RIVULET_SYNTHETIC_ITEM_")
                 and c.get("bounds")],
                key=lambda c: c["bounds"]["top"])
            rearranged = bool(items) and items[0].get("data_id") == setup.ITEMS[2]
            if setup.ITEMS[2] not in str(status.get("value") or "") and not rearranged:
                return pick_dom("#rearrange", "rearrange_list")
            return pick_dom('li[data-item="' + setup.ITEMS[2] + '"]', "select_item_c")
        if task_id == "R04_CANVAS_CONTROL":
            if strategy == "S":
                return {**proposal, "intent": "click_canvas_target"}
            point = self._canvas_blue_center(obs)
            return {**proposal, "intent": "click_canvas_target",
                    "x": point[0], "y": point[1]}
        if task_id == "R06_EXPLORER_ORGANIZE":
            return {**proposal, "intent": "unsupported_organize"}
        if task_id == "R07_BROWSER_DOWNLOAD":
            return pick_dom("#download-file", "click_download")
        # Notepad / cross-app desktop UIA intents
        if task_id in ("R05_NOTEPAD_WRITE", "R08_CROSS_APP_COPY"):
            expected_text = expected or ""
            if task_id == "R08_CROSS_APP_COPY":
                summary = dom.get("#summary", {})
                pub = dom.get("#summary-status", {})
                if str(summary.get("value") or "") != expected_text:
                    return pick_dom("#summary", "fill_summary")
                if "PUBLISHED" not in str(pub.get("value") or ""):
                    return pick_dom("#publish-summary", "publish_summary")
            editor = next((c for c in uia if c.get("role") == "Edit"
                           and "value" in c.get("patterns", [])
                           and (c.get("bounds", {}).get("bottom", 0)
                                - c.get("bounds", {}).get("top", 0)) > 300), None)
            fname = next((c for c in uia if c.get("role") == "Edit"
                          and "文件名" in c.get("name", "")), None)
            save_btn = next((c for c in uia if c.get("role") == "Button"
                             and "保存" in c.get("name", "")), None)
            save_as = next((c for c in uia if c.get("role") == "MenuItem"
                            and "另存为" in c.get("name", "")), None)
            file_menu = next((c for c in uia if c.get("role") == "MenuItem"
                              and "文件" in c.get("name", "") and "expand" in c.get("patterns", [])), None)
            if editor and "set_body" not in completed:
                return pick_uia("文本编辑器", "Edit", "set_body")
            if fname and "set_save_path" not in completed:
                return pick_uia("文件名:", "Edit", "set_save_path")
            if save_btn and "invoke_save_btn" not in completed:
                return pick_uia("保存(S)", "Button", "invoke_save_btn")
            if save_as and "invoke_save_as" not in completed:
                return pick_uia("另存为", "MenuItem", "invoke_save_as")
            if file_menu and "expand_file_menu" not in completed:
                return pick_uia("文件", "MenuItem", "expand_file_menu")
        return {**proposal, "intent": ""}

    @staticmethod
    def _dom_by_data_id(obs: Observation, selector: str) -> dict | None:
        import re as _re
        m = _re.search(r'\[data-(?:id|item)="([^"]+)"\]', selector)
        if not m:
            return None
        return next((c for c in obs.dom_candidates if c.get("data_id") == m.group(1)), None)

    @staticmethod
    def _canvas_blue_center(obs: Observation) -> tuple[float, float]:
        if obs.image is None:
            return (-1, -1)
        import io as _io
        from PIL import Image as _Image
        img = _Image.open(_io.BytesIO(obs.image)).convert("RGB")
        pts = [(x, y) for y in range(0, img.height, 3) for x in range(0, img.width, 3)
               if (lambda r, g, b: b > 150 and b > r + 60 and 60 < g < 180)(*img.getpixel((x, y)))]
        if not pts:
            return (-1, -1)
        # Take the densest y-band (the canvas blue rectangle, not link highlights).
        bands: dict[int, list[tuple[int, int]]] = {}
        for x, y in pts:
            bands.setdefault(y // 40, []).append((x, y))
        best = max(bands.values(), key=len)
        return (round(sum(p[0] for p in best) / len(best), 1),
                round(sum(p[1] for p in best) / len(best), 1))


class LiveExperiment:
    """Model-in-the-loop executor using frozen contracts and local routing."""

    def __init__(self, harness: LiveHarness, model_client: Any, *,
                 config: dict | None = None, planner: str = "model"):
        self.h = harness
        self.client = model_client
        self.planner = planner
        self.local_planner = LocalPlanner() if planner == "local" else None
        self.config = dict(config or load_config())
        self.max_calls = int(self.config.get("max_model_calls", 40))
        self.timeout_s = int(self.config.get("timeout_s", 180))
        self.router = HybridRouter(
            authorization=self.h.authorization,
            allowed_origins=(self.h.site.url,),
            cancel=self.h.ctx.request_cancelled,
        )
        self.actions: list[dict[str, Any]] = []
        self.receipts: list[dict[str, Any]] = []

    # ── Observation ─────────────────────────────────────────────────────
    def _browser_geometry(self) -> dict[str, int]:
        try:
            return dict(self.h.dom._page.evaluate(
                "() => ({iw: innerWidth, ih: innerHeight, dpr: devicePixelRatio})"))
        except Exception:
            return {"iw": 988, "ih": 774, "dpr": 3}

    def _frame_to_css(self, x: float, y: float, obs: Observation) -> tuple[float, float]:
        geom = self._browser_geometry()
        dpr = float(geom.get("dpr") or 1)
        phys_w, phys_h = obs.phys_width, obs.phys_height
        off_x = max(0, (phys_w - float(geom["iw"]) * dpr) / 2)
        off_y = max(0, phys_h - float(geom["ih"]) * dpr)
        crop = obs.crop or {"left": 0, "top": 0, "width": phys_w, "height": phys_h}
        scale_x = crop["width"] / max(1, obs.image_width or crop["width"])
        scale_y = crop["height"] / max(1, obs.image_height or crop["height"])
        px = crop["left"] + float(x) * scale_x
        py = crop["top"] + float(y) * scale_y
        return ((px - off_x) / dpr, (py - off_y) / dpr)

    def _css_to_frame(self, css_x: float, css_y: float, obs: Observation) -> tuple[float, float]:
        geom = self._browser_geometry()
        dpr = float(geom.get("dpr") or 1)
        phys_w, phys_h = obs.phys_width, obs.phys_height
        off_x = max(0, (phys_w - float(geom["iw"]) * dpr) / 2)
        off_y = max(0, phys_h - float(geom["ih"]) * dpr)
        crop = obs.crop or {"left": 0, "top": 0, "width": phys_w, "height": phys_h}
        px, py = css_x * dpr + off_x, css_y * dpr + off_y
        sx = (obs.image_width or crop["width"]) / max(1, crop["width"])
        sy = (obs.image_height or crop["height"]) / max(1, crop["height"])
        return ((px - crop["left"]) * sx, (py - crop["top"]) * sy)

    def observe(self, *, task_id: str, strategy: str, prep: dict,
                run_id: str, revision: int, acc: TimingAccumulator) -> Observation:
        mode = {"V": "full", "S": "semantic", "H": "full", "A": "region"}[strategy]
        window = prep["notepad"] or prep.get("explorer") or prep["window"]
        session_id = prep.get("notepad_session") or prep["session_id"]
        if prep["notepad"]:
            dlg = self.h.find_save_dialog(prep["notepad"])
            if dlg is not None:
                window = dlg
                try:
                    self.h.sessions.select(session_id, dlg["hwnd"])
                except Exception:
                    pass
        dom_cands: list[dict] = []
        uia_cands: list[dict] = []
        image = None
        img_w = img_h = 0
        crop = None
        uia_available = uia_complete = False
        t0 = time.monotonic_ns()

        # Structured acquisition (never given to V model).
        if strategy in ("S", "H", "A") and prep["dom"] and (
                window is prep["window"] or task_id == "R08_CROSS_APP_COPY"):
            acc.start("dom_query")
            dom_cands = self.h.dom.query_candidates()
            acc.stop("dom_query")
            if window is prep["window"]:
                uia_available = uia_complete = False  # Chrome web content not exposed in UIA
        native = None
        if strategy == "V" or prep["notepad"] or prep.get("explorer") or strategy in ("H", "A"):
            region = None
            if mode == "region" and strategy == "A" and dom_cands and window is prep["window"]:
                # Reliable ROI from the union of structured candidate bounds.
                boxes = [c["bounds"] for c in dom_cands if c.get("bounds")]
                if boxes:
                    geom = self._browser_geometry()
                    dpr = float(geom.get("dpr") or 1)
                    phys_w, phys_h = prep["window"]["bounds"]["right"] - prep["window"]["bounds"]["left"], \
                                     prep["window"]["bounds"]["bottom"] - prep["window"]["bounds"]["top"]
                    off_x = max(0, (phys_w - float(geom["iw"]) * dpr) / 2)
                    off_y = max(0, phys_h - float(geom["ih"]) * dpr)
                    lefts = [off_x + b["left"] * dpr for b in boxes]
                    tops = [off_y + b["top"] * dpr for b in boxes]
                    rights = [off_x + (b["left"] + b["width"]) * dpr for b in boxes]
                    bottoms = [off_y + (b["top"] + b["height"]) * dpr for b in boxes]
                    l = max(0, int(min(lefts)) - 24)
                    t = max(0, int(min(tops)) - 24)
                    r = min(phys_w, int(max(rights)) + 24)
                    b = min(phys_h, int(max(bottoms)) + 24)
                    if r - l >= 64 and b - t >= 64:
                        region = {"left": l, "top": t, "width": r - l, "height": b - t}
            try:
                capture_mode = ("semantic" if mode == "region"
                                and window is not prep["window"] else mode)
                native = self.h.desktop.observe(
                    window, mode=capture_mode, region=region,
                    allow_unmasked=True, cancelled=self.h.ctx.request_cancelled)
                uia_cands = native.elements
                uia_available, uia_complete = native.uia_available, native.uia_complete
                if native.frame is not None:
                    image = native.frame.jpeg
                    img_w, img_h = native.frame.width, native.frame.height
                if native.crop:
                    crop = dict(native.crop)
                    crop.update(scale_x=img_w / max(1, crop["width"]),
                                scale_y=img_h / max(1, crop["height"]),
                                orig_width=window["bounds"]["right"] - window["bounds"]["left"],
                                orig_height=window["bounds"]["bottom"] - window["bounds"]["top"])
                for key, value in (native.timings_ns or {}).items():
                    acc.timings_ns[key] = acc.timings_ns.get(key, 0) + int(value)
            except BackgroundError as exc:
                acc.timings_ns["capture"] = acc.timings_ns.get("capture", 0) + max(
                    0, time.monotonic_ns() - t0)
                if exc.code == "SENSITIVE_MASK_INCOMPLETE":
                    raise
        phys_w = window["bounds"]["right"] - window["bounds"]["left"]
        phys_h = window["bounds"]["bottom"] - window["bounds"]["top"]
        if crop is None:
            crop = {"left": 0, "top": 0, "width": phys_w, "height": phys_h,
                    "scale_x": img_w / max(1, phys_w), "scale_y": img_h / max(1, phys_h),
                    "orig_width": phys_w, "orig_height": phys_h}
        token = ""
        try:
            if native is not None:
                token = self.h.sessions.publish(
                    session_id, native, image=False, elements=False)["token"]
            else:
                token = self.h.sessions.session(session_id).token
        except Exception:
            pass
        return Observation(
            run_id=run_id, session_id=session_id, window=dict(window),
            revision=revision, timestamp_ns=time.time_ns(),
            monotonic_ns=time.monotonic_ns(), mode=mode,
            dom_candidates=dom_cands, uia_candidates=uia_cands,
            image=image, image_width=img_w, image_height=img_h,
            phys_width=phys_w, phys_height=phys_h, crop=crop,
            uia_available=uia_available, uia_complete=uia_complete,
            ambiguous=(strategy == "A" and len(dom_cands) != 1),
            token=token, timings_ns=acc.snapshot(),
        )

    # ── Model planning ──────────────────────────────────────────────────
    def _prompt(self, task_id: str, strategy: str, goal: str,
                obs: Observation, expected: str | None) -> list[dict]:
        intents = INTENTS[task_id]
        intent_lines = "\n".join(f"- {i['id']}: {i['hint']}" for i in intents)
        if strategy == "V":
            obs_block = ("IMAGE ONLY (no structured elements). Return x,y in IMAGE pixels "
                         f"({obs.image_width}x{obs.image_height}).")
            content: Any = [
                {"type": "text", "text":
                    f"Task: {goal}\nPossible next intents:\n{intent_lines}\n"
                    f"{obs_block}\n"
                    "Reply with ONE JSON object: {\"intent\": \"<id>\", \"x\": <int>, \"y\": <int>, "
                    "\"value\": \"<text or empty>\"}. No markdown, no explanation."},
                {"type": "image_url", "image_url":
                    {"url": "data:image/jpeg;base64,"
                     + __import__("base64").b64encode(obs.image or b"").decode("ascii")}},
            ]
            return [{"role": "user", "content": content}]
        lines = [f"Task: {goal}", "Possible next intents:", intent_lines,
                 "Inspect current candidate values/status first. Do not repeat an intent "
                 "whose effect is already visible; advance to the next required intent.",
                 "Use the exact candidate id from the list below as target_id."]
        if obs.dom_candidates:
            lines.append("DOM candidates (id | role | name | data_id | value | bounds_css):")
            for c in obs.dom_candidates[:30]:
                lines.append(f"  {c['id']} | {c['role']} | {c['name']} | {c.get('data_id','')} "
                             f"| {c.get('value','')} | {c.get('bounds')}")
        if obs.uia_candidates:
            lines.append("UIA candidates (id | role | name | patterns | bounds_phys):")
            for c in obs.uia_candidates[:40]:
                if c.get("name") or "value" in c.get("patterns", []) or "invoke" in c.get("patterns", []):
                    lines.append(f"  {c['id']} | {c['role']} | {c['name']} "
                                 f"| {c.get('patterns')} | {c.get('bounds')}")
        if strategy in ("H", "A") and obs.image is not None:
            lines.append(f"An image is attached ({obs.image_width}x{obs.image_height} image pixels). "
                         "If no structured candidate fits, give x,y in image pixels.")
            content = [
                {"type": "text", "text": "\n".join(lines) + "\n"
                    "Reply with ONE JSON object: {\"intent\": \"<id>\", "
                    "\"target_id\": \"<candidate id or empty>\", \"x\": <int or -1>, "
                    "\"y\": <int or -1>, \"value\": \"<text or empty>\"}. No markdown."},
                {"type": "image_url", "image_url":
                    {"url": "data:image/jpeg;base64,"
                     + __import__("base64").b64encode(obs.image).decode("ascii")}},
            ]
            return [{"role": "user", "content": content}]
        lines.append("Reply with ONE JSON object: {\"intent\": \"<id>\", "
                     "\"target_id\": \"<candidate id or empty>\", \"value\": \"<text or empty>\"}. "
                     "No markdown.")
        return [{"role": "user", "content": "\n".join(lines)}]

    @staticmethod
    def _parse_model(content: str) -> dict[str, Any]:
        text = content.strip()
        match = re.search(r"\{[^{}]*\}", text, re.S)
        if not match:
            return {}
        try:
            parsed = json.loads(match.group(0))
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}

    # ── Local actuation ─────────────────────────────────────────────────
    def _frame_to_window_point(self, obs: Observation, x: Any, y: Any) -> tuple[int, int] | None:
        try:
            fx, fy = float(x), float(y)
        except (TypeError, ValueError):
            return None
        crop = obs.crop or {"left": 0, "top": 0, "width": obs.phys_width, "height": obs.phys_height}
        scale_x = crop["width"] / max(1, obs.image_width or crop["width"])
        scale_y = crop["height"] / max(1, obs.image_height or crop["height"])
        return (int(crop["left"] + fx * scale_x), int(crop["top"] + fy * scale_y))

    def _match_dom_by_point(self, obs: Observation, x: Any, y: Any) -> dict | None:
        css = self._frame_to_css(x, y, obs)
        hits = [c for c in obs.dom_candidates
                if c.get("bounds") and not c.get("sensitive")
                and c["bounds"]["left"] <= css[0] <= c["bounds"]["left"] + c["bounds"]["width"]
                and c["bounds"]["top"] <= css[1] <= c["bounds"]["top"] + c["bounds"]["height"]]
        # Prefer smallest hit box (innermost element).
        return min(hits, key=lambda c: c["bounds"]["width"] * c["bounds"]["height"]) if hits else None

    def _match_uia_by_point(self, obs: Observation, x: Any, y: Any) -> dict | None:
        point = self._frame_to_window_point(obs, x, y)
        if point is None:
            return None
        hits = [c for c in obs.uia_candidates
                if not c.get("sensitive") and c.get("role") != "Window"
                and c["bounds"]["left"] <= point[0] < c["bounds"]["right"]
                and c["bounds"]["top"] <= point[1] < c["bounds"]["bottom"]]
        return min(hits, key=lambda c: (c["bounds"]["right"] - c["bounds"]["left"])
                   * (c["bounds"]["bottom"] - c["bounds"]["top"])) if hits else None

    def _dom_intent_map(self, intent: str, task_id: str) -> tuple[str, str]:
        mapping = {
            "fill_note": ("fill", "#note"),
            "submit_note": ("click", "#submit-note"),
            "click_apply_b": ("click", 'button[data-id="apply_b"]'),
            "click_apply_a": ("click", 'button[data-id="apply_a"]'),
            "rearrange_list": ("click", "#rearrange"),
            "select_item_c": ("click", 'li[data-item="RIVULET_SYNTHETIC_ITEM_C"]'),
            "fill_summary": ("fill", "#summary"),
            "publish_summary": ("click", "#publish-summary"),
            "click_download": ("click", "#download-file"),
        }
        return mapping.get(intent, ("", ""))

    def _resolve_dom_candidate(self, selector: str, obs: Observation) -> dict | None:
        for c in obs.dom_candidates:
            if c.get("selector") == selector or c.get("id") == selector:
                return c
        import re as _re
        wanted_attr = _re.search(r'\[data-(?:id|item)="([^"]+)"\]', selector)
        if wanted_attr:
            for c in obs.dom_candidates:
                if c.get("data_id") == wanted_attr.group(1):
                    return c
        return None

    def actuate(self, *, task_id: str, strategy: str, intent: str, proposal: dict,
                obs: Observation, prep: dict, action: Action,
                acc: TimingAccumulator) -> tuple[Receipt, str]:
        """Dispatch via local rules + existing authorization/token/lease state."""
        route_reason = ""
        status = "NOT_EXECUTED"
        error_code = ""
        verification: dict[str, Any] = {}
        dispatched = False
        intent_def = next((i for i in INTENTS[task_id] if i["id"] == intent), None)
        backend = intent_def["backend"] if intent_def else "unsupported"
        try:
            router_target: dict[str, Any] = {"kind": backend, "intent": intent}
            if backend == "dom":
                _dom_action, sel = self._dom_intent_map(intent, task_id)
                cand = self._resolve_dom_candidate(sel, obs)
                if cand:
                    router_target.update(cand)
            elif backend == "uia":
                _uia_action, name_match, roles = self._uia_intent_map(intent, task_id, prep)
                matches = [c for c in obs.uia_candidates
                           if (name_match in c.get("name", "") or c.get("role") in roles)
                           and any(p in c.get("patterns", []) for p in ("value", "invoke", "expand"))]
                if len(matches) == 1:
                    router_target.update(matches[0])
            elif backend == "visual" and strategy == "S":
                router_target["visual_unavailable"] = True
            decision = self.router.decide(
                obs, strategy=strategy,
                target=router_target,
                action={"action": intent},
                origin=self.h.site.url, url=self.h.dom.bound_url,
                expected_origin=self.h.site.url, fresh_observation=True)
            if decision.unsupported:
                error_code = decision.to_dict().get("code", "UNSUPPORTED_ROUTE")
                route_reason = decision.reason
                return self._receipt(action, obs, acc, status, error_code,
                                     route_reason, verification, dispatched), "unsupported"
            if decision.requires_reauth or not decision.dispatch_allowed:
                self.h.authorization.require_cross_app()
                decision = self.router.decide(
                    obs, strategy=strategy, target=router_target,
                    action={"action": intent}, origin=self.h.site.url,
                    url=self.h.dom.bound_url, expected_origin=self.h.site.url,
                    fresh_observation=True)
                if decision.unsupported or decision.requires_reauth or not decision.dispatch_allowed:
                    error_code = "BLOCKED_POLICY"
                    route_reason = decision.reason
                    return self._receipt(action, obs, acc, status, error_code,
                                         route_reason, verification, dispatched), "unsupported"
            self._last_router_reason = decision.reason
        except Exception as exc:
            error_code = "WORKER_ERROR"
            verification["error"] = metrics.redact(str(exc))
            return self._receipt(action, obs, acc, status, error_code,
                                 "local_rule:router_error", verification, dispatched), "unsupported"

        try:
            if backend == "unsupported":
                error_code = "UNSUPPORTED_BACKGROUND"
                route_reason = "local_rule:no_background_primitive"
                return self._receipt(action, obs, acc, status, error_code,
                                     route_reason, verification, dispatched), "unsupported"

            if backend == "dom":
                dom_action, selector = self._dom_intent_map(intent, task_id)
                target = None
                if strategy == "V":
                    # Visual-only model: ground via predicted coordinates local-only.
                    target = self._match_dom_by_point(obs, proposal.get("x"), proposal.get("y"))
                    route_reason = "visual_grounding:frame_point_to_dom"
                    if target is None:
                        error_code = "VISUAL_GROUNDING_MISS"
                        return self._receipt(action, obs, acc, status, error_code,
                                             route_reason, verification, dispatched), "region"
                    # Verify visual grounding agrees with the intended semantic target.
                    expected = self._resolve_dom_candidate(selector, obs)
                    if expected and target["selector"] != expected["selector"]:
                        error_code = "WRONG_VISUAL_TARGET"
                        verification["grounded_selector"] = target["selector"]
                        return self._receipt(action, obs, acc, status, error_code,
                                             route_reason, verification, dispatched), "region"
                else:
                    tid = str(proposal.get("target_id") or "")
                    target = next((c for c in obs.dom_candidates if c["id"] == tid), None)
                    expected = self._resolve_dom_candidate(selector, obs)
                    if expected and target and target["selector"] != expected["selector"]:
                        error_code = "WRONG_SEMANTIC_TARGET"
                        verification["chosen_selector"] = target["selector"]
                        return self._receipt(action, obs, acc, status, error_code,
                                             "local_rule:structured_candidate", verification,
                                             dispatched), "dom"
                    target = target or expected
                    route_reason = "local_rule:authorized_dom_binding"
                if target is None:
                    error_code = "CANDIDATE_MISSING"
                    return self._receipt(action, obs, acc, status, error_code,
                                         route_reason, verification, dispatched), "dom"
                args = {"value": proposal.get("value") or EXPECTED_VALUES.get(task_id, "")} \
                    if dom_action == "fill" else {}
                acc.start("dispatch")
                raw = self.h.dom.execute(dom_action, target, args)
                acc.stop("dispatch")
                time.sleep(0.25)  # allow async DOM state update to settle
                dispatched = bool(raw.get("dispatched"))
                status = "VERIFIED" if raw.get("status") == "VERIFIED" else "UNKNOWN"
                acc.start("verify")
                expectation = self._dom_expectation(intent, task_id, args)
                check = self.h.dom.verify(expectation)
                acc.stop("verify")
                verification["dom_verified"] = bool(check.get("verified"))
                verification["route_backend"] = "cdp_dom"
                if dispatched and check.get("verified"):
                    status = "VERIFIED"
                elif status == "VERIFIED" and not check.get("verified"):
                    status = "UNKNOWN"
                error_code = raw.get("error_code", "")
                return self._receipt(action, obs, acc, status, error_code,
                                     route_reason, verification, dispatched), "dom"

            if backend == "visual":
                # Canvas target: no DOM/UIA candidate exists -> visual route.
                if strategy == "S":
                    error_code = "STRUCTURE_UNAVAILABLE"
                    route_reason = "local_rule:no_canvas_candidate"
                    return self._receipt(action, obs, acc, status, error_code,
                                         route_reason, verification, dispatched), "unsupported"
                route_reason = ("local_rule:adaptive_roi"
                                if strategy == "A" or obs.mode == "region"
                                else "local_rule:full_visual_fallback")
                css = self._frame_to_css(proposal.get("x"), proposal.get("y"), obs)
                acc.start("dispatch")
                self.h.dom._page.mouse.click(css[0], css[1])
                acc.stop("dispatch")
                dispatched = True
                status = "UNKNOWN"
                verification["route_backend"] = "cdp_visual"
                verification["css_point"] = [round(css[0], 1), round(css[1], 1)]
                return self._receipt(action, obs, acc, status, "",
                                     route_reason, verification, dispatched), "region"

            # Desktop UIA intents (Notepad / Save As dialog).
            session_id = prep.get("notepad_session") or prep["session_id"]
            window = prep["notepad"]
            if intent in ("expand_file_menu", "invoke_save_as"):
                # These intents target the main Notepad window.
                session = self.h.sessions.session(session_id)
                window = session.window
            elif intent in ("set_save_path", "invoke_save_btn"):
                dlg = self.h.find_save_dialog(window)
                if dlg is None:
                    error_code = "STALE_OBSERVATION"
                    return self._receipt(action, obs, acc, status, error_code,
                                         "local_rule:save_dialog_missing", verification,
                                         dispatched), "uia"
                self.h.sessions.select(session_id, dlg["hwnd"])
                dlg_obs = self.h.desktop.observe(dlg, mode="semantic")
                self.h.sessions.publish(session_id, dlg_obs, image=False, elements=False)
                window = dlg
            uia_action, name_match, patterns = self._uia_intent_map(intent, task_id, prep)
            target = None
            def _uia_target_ok(cand: dict | None) -> bool:
                if cand is None:
                    return False
                name_ok = (not name_match) or (name_match in str(cand.get("name") or ""))
                role_ok = (not patterns) or (cand.get("role") in patterns)
                return name_ok and role_ok

            if strategy == "V":
                target = self._match_uia_by_point(obs, proposal.get("x"), proposal.get("y"))
                route_reason = "visual_grounding:frame_point_to_uia"
                if not _uia_target_ok(target):
                    error_code = "WRONG_VISUAL_TARGET"
                    return self._receipt(action, obs, acc, status, error_code,
                                         route_reason, verification, dispatched), "uia"
            else:
                tid = str(proposal.get("target_id") or "")
                target = next((c for c in obs.uia_candidates if c["id"] == tid), None)
                route_reason = "local_rule:unique_uia_pattern"
                if not _uia_target_ok(target):
                    candidates = [c for c in obs.uia_candidates
                                  if (not name_match or name_match in str(c.get("name") or ""))
                                  and (not patterns or c.get("role") in patterns)
                                  and not c.get("sensitive") and c.get("enabled")
                                  and any(p in c.get("patterns", []) for p in ("value", "invoke", "expand"))]
                    if len(candidates) != 1:
                        error_code = "AMBIGUOUS_OR_MISSING_UIA"
                        return self._receipt(action, obs, acc, status, error_code,
                                             route_reason, verification, dispatched), "region"
                    target = candidates[0]
            params: dict[str, Any] = {"action": uia_action, "element_id": target["id"],
                                      "observation_token": self.h.sessions.session(session_id).token,
                                      "action_id": action.action_id}
            if uia_action == "set_value":
                value = proposal.get("value") or EXPECTED_VALUES.get(task_id, "")
                if intent == "set_save_path":
                    value = str(Path(prep["task_dir"]) / (
                        "notes/RIVULET_SYNTHETIC_NOTE.txt" if task_id == "R05_NOTEPAD_WRITE"
                        else "out/RIVULET_SYNTHETIC_SUMMARY.txt"))
                elif intent == "set_body" and task_id == "R05_NOTEPAD_WRITE":
                    value = setup.NOTE_TEXT
                elif intent == "set_body":
                    value = setup.SUMMARY_TEXT
                params["value"] = value
                params["expectation"] = {"value_matches": value}
            elif intent == "invoke_save_btn":
                # This proves dialog closure only. The task oracle separately
                # checks the actual output file and its contents.
                params["expectation"] = {"window_dismissed": True}
            acc.start("dispatch")
            raw = self.h.sessions.execute(session_id, params)
            if raw.get("status") != "VERIFIED":
                print("[uia_raw]", raw.get("code"), raw.get("error"),
                      params.get("action"), params.get("element_id"),
                      bool(params.get("observation_token")), flush=True)
            acc.stop("dispatch")
            status = raw.get("status", "UNKNOWN")
            dispatched = bool(raw.get("details", {}).get("receipt", {}).get("dispatched"))
            error_code = str(raw.get("code") or "")
            verification["route_backend"] = "dsh_uia"
            verification["receipt"] = {
                k: raw.get("details", {}).get("receipt", {}).get(k)
                for k in ("status", "route", "dispatched", "code", "evidence")}
            return self._receipt(action, obs, acc, status, error_code,
                                 route_reason, verification, dispatched), "uia"
        except Exception as exc:
            import traceback
            traceback.print_exc()
            error_code = "WORKER_ERROR"
            verification["error"] = metrics.redact(str(exc))
            return self._receipt(action, obs, acc, "UNKNOWN", error_code,
                                 route_reason, verification, dispatched), "unsupported"

    @staticmethod
    def _dom_expectation(intent: str, task_id: str, args: dict) -> dict:
        expectations = {
            "fill_note": {"selector": "#note", "value": args.get("value", "")},
            "submit_note": {"selector": "#form-status", "text_contains": "RIVULET_SYNTHETIC_FORM_SUBMITTED"},
            "click_apply_b": {"selector": "#duplicate-status", "text_contains": "apply_b"},
            "click_apply_a": {"selector": "#duplicate-status", "text_contains": "apply_a"},
            "rearrange_list": {"selector": "#item-list", "text_contains": "RIVULET_SYNTHETIC_ITEM_C"},
            "select_item_c": {"selector": "#list-status", "text_contains": "RIVULET_SYNTHETIC_ITEM_C"},
            "fill_summary": {"selector": "#summary", "value": args.get("value", "")},
            "publish_summary": {"selector": "#summary-status", "text_contains": "RIVULET_SYNTHETIC_PUBLISHED"},
            "click_download": {"selector": "#download-status", "text_contains": "RIVULET_SYNTHETIC_DOWNLOAD_CLICKED"},
        }
        return expectations.get(intent, {})

    @staticmethod
    def _uia_intent_map(intent: str, task_id: str, prep: dict) -> tuple[str, str, tuple[str, ...]]:
        mapping = {
            "set_body": ("set_value", "文本编辑器" if task_id == "R05_NOTEPAD_WRITE" else "文本编辑器", ("Edit",)),
            "expand_file_menu": ("expand", "文件", ("MenuItem",)),
            "invoke_save_as": ("invoke", "另存为", ("MenuItem",)),
            "set_save_path": ("set_value", "文件名", ("Edit",)),
            "invoke_save_btn": ("invoke", "保存(S)", ("Button",)),
        }
        return mapping.get(intent, ("", "", ()))

    def _receipt(self, action: Action, obs: Observation, acc: TimingAccumulator,
                 status: str, error_code: str, route_reason: str,
                 verification: dict, dispatched: bool) -> Receipt:
        router_reason = getattr(self, "_last_router_reason", "")
        if router_reason and router_reason not in route_reason:
            route_reason = f"{route_reason};{router_reason}"
        result = "OK" if status == "VERIFIED" else (
            "UNSUPPORTED" if error_code in ("UNSUPPORTED_BACKGROUND", "STRUCTURE_UNAVAILABLE")
            else "BLOCKED" if status == "NOT_EXECUTED" else "UNKNOWN")
        return Receipt(
            action_id=action.action_id, run_id=action.run_id,
            session_id=action.session_id, revision=obs.revision,
            route=action.route, route_reason=route_reason,
            dispatch_status=status, verification=verification,
            unknown=(status == "UNKNOWN" and dispatched),
            timings_ns=acc.snapshot(), image_bytes=len(obs.image or b""),
            model_calls=1, tokens={"prompt_tokens": 0, "completion_tokens": 0},
            result=result, error_code=error_code,
        )

    def _effect_verified(self, intent: str, obs: Observation, prep: dict) -> bool:
        """Confirm an UNKNOWN action's effect from a fresh observation (no replay)."""
        names = [str(c.get("name") or "") for c in obs.uia_candidates]
        if intent == "expand_file_menu":
            return any("另存为" in n or "Save As" in n for n in names)
        if intent == "invoke_save_as":
            return self.h.find_save_dialog(prep["notepad"]) is not None
        if intent == "invoke_save_btn":
            return False  # decided by independent file oracle
        if intent == "set_body":
            return False  # handled by UIA value readback -> VERIFIED
        return False

    def _clear_unknown_pending(self, action_id: str, intent: str,
                               obs: Observation, prep: dict) -> None:
        """Clear an UNKNOWN pending action only after fresh observation confirms it.

        Always re-observes the exact window identity recorded for the uncertain
        action, then verifies a real element ID from that fresh observation.
        Never replays the uncertain input.
        """
        sid = prep.get("notepad_session") or prep["session_id"]
        journal = self.h.ctx.state.load(sid) or {}
        rec = next((e for e in journal.get("pending_actions", [])
                    if e.get("action_id") == action_id
                    and e.get("status") in ("UNKNOWN", "DISPATCHED")), None)
        if rec is None:
            return
        identity = rec.get("window_identity") or []
        try:
            hwnd = identity[0] if identity else None
            if hwnd and self.h.sessions.session(sid).window.get("hwnd") != hwnd:
                self.h.sessions.select(sid, hwnd)
            native = self.h.desktop.observe(self.h.sessions.session(sid).window,
                                            mode="semantic")
            self.h.sessions.publish(sid, native, image=False, elements=False)
            if intent == "expand_file_menu":
                keys = ("另存为", "Save As")
            elif intent == "invoke_save_as":
                keys = ("文件", "File")
            else:
                keys = ("文本编辑器", "Edit")
            anchor = next((
                c for c in native.elements
                if any(k in str(c.get("name") or "") for k in keys)), None)
            if anchor is None:
                anchor = next((c for c in native.elements if c.get("role") == "Edit"), None)
            if anchor is None:
                return
            self.h.sessions.execute(sid, {
                "action": "verify",
                "expectation": {"element_id": anchor["id"], "exists": True},
                "previous_action_id": action_id,
            })
        except Exception:
            pass

    # ── One full task attempt ───────────────────────────────────────────
    def run_one(self, task_id: str, strategy: str, repeat: int,
                run_id: str, *, base_dir: Path) -> dict[str, Any]:
        task = setup.get_task(task_id)
        result: dict[str, Any] = {"model_error": ""}
        variant = int(task["layout_variant"])
        prep = self.h.prepare(task_id, variant, run_id=run_id, repeat=repeat)
        self.router.reset()
        self._last_router_reason = ""
        acc = TimingAccumulator()
        acc.start("total")
        start_ns = time.monotonic_ns()
        deadline_ns = start_ns + self.timeout_s * 1_000_000_000
        model_calls = 0
        tokens = {"prompt_tokens": 0, "completion_tokens": 0}
        image_bytes = 0
        actions: list[dict] = []
        receipts: list[dict] = []
        attempted_intents: list[str] = []
        completed_intents: set[str] = set()
        step_trace: list[dict[str, Any]] = []
        failure_type = ""
        timed_out = False
        first_failure_ns: int | None = None
        expected = EXPECTED_VALUES.get(task_id)
        max_steps = 8

        try:
            for step in range(max_steps):
                if time.monotonic_ns() >= deadline_ns:
                    timed_out = True
                    failure_type = "TIMEOUT"
                    break
                if model_calls >= self.max_calls:
                    failure_type = "MODEL_BUDGET_EXCEEDED"
                    break
                acc.start("dom_query")
                obs = self.observe(task_id=task_id, strategy=strategy, prep=prep,
                                   run_id=run_id, revision=step + 1, acc=acc)
                acc.stop("dom_query")
                image_bytes = max(image_bytes, len(obs.image or b""))
                verdict = oracle.check(task_id, base_dir, site_state_url=self.h.site.state_url)
                if verdict["success"]:
                    break
                action_id = f"{run_id}:{task_id}:{strategy}:{repeat}:{step}"
                if self.local_planner is not None:
                    proposal = self.local_planner.propose(
                        task_id, strategy, obs, expected,
                        completed=completed_intents,
                        to_frame=lambda cx, cy, o: self._css_to_frame(cx, cy, o))
                    response = {"content": json.dumps(proposal), "usage": {}, "timings_ns": {}}
                else:
                    messages = self._prompt(task_id, strategy, task["goal"], obs, expected)
                    acc.start("model_request")
                    try:
                        response = self.client.complete(
                            messages, vision=(strategy in ("V", "H", "A") and obs.image is not None))
                    except Exception as exc:
                        failure_type = "MODEL_BLOCKED"
                        result["model_error"] = metrics.redact(str(getattr(exc, "__cause__", exc)))
                        break
                    acc.stop("model_request")
                    model_calls += 1
                    usage = (response or {}).get("usage") or {}
                    tokens["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
                    tokens["completion_tokens"] += int(usage.get("completion_tokens") or 0)
                    for key in ("model_request", "model_response"):
                        if key in (response or {}).get("timings_ns", {}):
                            acc.timings_ns[key] = acc.timings_ns.get(key, 0) + int(
                                response["timings_ns"][key])
                    proposal = self._parse_model(str((response or {}).get("content") or ""))
                intent = str(proposal.get("intent") or "")
                attempted_intents.append(intent)
                step_trace.append({"step": step, "intent": intent,
                                   "target_id": str(proposal.get("target_id") or ""),
                                   "has_xy": ("x" in proposal and "y" in proposal),
                                   "value_sha": _redact_value(proposal.get("value"))["sha256"],
                                   "model_content_chars": len(str(response.get("content") or ""))})
                if intent not in {i["id"] for i in INTENTS[task_id]}:
                    failure_type = "MODEL_INVALID_INTENT"
                    if first_failure_ns is None:
                        first_failure_ns = time.monotonic_ns()
                    break
                action = Action(
                    action_id=action_id, run_id=run_id, session_id=obs.session_id,
                    action=intent, target={"kind": strategy.lower(), "intent": intent},
                    route=strategy.lower(), args=_redact_value(proposal.get("value")),
                    precondition={"revision": obs.revision, "token_present": bool(obs.token)},
                    postcondition={"oracle_key": task["oracle_key"]},
                    created_ns=time.monotonic_ns(),
                )
                receipt, _route = self.actuate(
                    task_id=task_id, strategy=strategy, intent=intent,
                    proposal=proposal, obs=obs, prep=prep, action=action, acc=acc)
                receipt.model_calls = model_calls
                receipt.tokens = dict(tokens)
                actions.append(action.to_log_dict())
                receipts.append(receipt.to_log_dict())
                if receipt.dispatch_status != "VERIFIED":
                    print("[actuate_debug]", receipt.error_code, receipt.route_reason,
                          json.dumps(receipt.verification, ensure_ascii=True), flush=True)
                if receipt.dispatch_status != "VERIFIED":
                    # UNKNOWN must stop further dispatch until fresh verification.
                    failure_type = receipt.error_code or receipt.dispatch_status
                    if first_failure_ns is None:
                        first_failure_ns = time.monotonic_ns()
                    # UNKNOWN: observe again and confirm the effect before any new input.
                    # Never blindly replay an uncertain action.
                    if receipt.unknown:
                        recovery_start = time.monotonic_ns()
                        recovered = False
                        for attempt in range(8):
                            time.sleep(0.35)
                            obs2 = self.observe(task_id=task_id, strategy=strategy, prep=prep,
                                                run_id=run_id, revision=step + 2 + attempt,
                                                acc=acc)
                            v2 = oracle.check(task_id, base_dir,
                                              site_state_url=self.h.site.state_url)
                            if v2["success"] or self._effect_verified(intent, obs2, prep):
                                failure_type = ""
                                self._clear_unknown_pending(action.action_id, intent, obs2, prep)
                                recovered = True
                                break
                        acc.timings_ns["recovery"] = acc.timings_ns.get("recovery", 0) + max(
                            0, time.monotonic_ns() - recovery_start)
                        if recovered:
                            completed_intents.add(intent)
                            if v2["success"]:
                                if receipt.unknown:
                                    self.h.sessions.resolve_by_oracle(
                                        obs.session_id, action.action_id)
                                break
                            continue  # effect confirmed by fresh observation; never replay
                    break
                completed_intents.add(intent)
                time.sleep(0.35)
            verdict = oracle.check(task_id, base_dir, site_state_url=self.h.site.state_url)
        finally:
            self.h.close_task_windows()

        stop_ns = time.monotonic_ns()
        elapsed_ns = max(0, stop_ns - start_ns)
        if elapsed_ns >= deadline_ns:
            timed_out = True
            failure_type = "TIMEOUT"
        acc.stop("total")
        timings = acc.snapshot()
        timings["total"] = elapsed_ns
        success = bool(verdict["success"]) and not timed_out
        if not success and not failure_type:
            failure_type = "POSTCONDITION_FAILED"
        return {
            "run_id": run_id, "task_id": task_id, "strategy": strategy,
            "repeat": int(repeat), "app": task["app"], "success": success,
            "timed_out": timed_out, "failure_type": failure_type,
            "completion_ns": elapsed_ns,
            "failure_to_stop_ns": max(0, stop_ns - first_failure_ns) if first_failure_ns else 0,
            "model_calls": model_calls, "tokens": dict(tokens),
            "image_bytes": image_bytes, "timings_ns": timings,
            "approval_wait_inclusive_ns": elapsed_ns,
            "approval_wait_exclusive_ns": max(0, elapsed_ns - int(self.h.approval_wait_ns)),
            "oracle_details": verdict["details"],
            "attempted_intents": attempted_intents,
            "step_trace": step_trace,
            "planner": self.planner, "model_error": result["model_error"],
            "actions": actions, "receipts": receipts,
            "persistent_helper": self.h.persistent_helper,
        }


def benchmark_helper_modes(harness: LiveHarness, *, iterations: int = 8) -> dict[str, Any]:
    """Paired T4 benchmark: one-shot helper vs persistent helper on fixed sequence.

    Raw per-observation rows are retained so end-to-end local-observe latency,
    paired differences and bootstrap CIs can be recomputed from the manifest.
    Stage segments overlap/nest; their p50 sum is a stage-cost diagnostic only,
    not an end-to-end wall-clock p50.
    """
    output: dict[str, Any] = {"iterations": iterations, "modes": {}, "raw_rows": [], "paired": {}}
    old = harness.desktop.persistent_helper
    by_key: dict[tuple[str, int, str], dict[str, Any]] = {}
    for mode in (False, True):
        mode_name = "persistent" if mode else "oneshot"
        harness.desktop.persistent_helper = mode
        if mode:
            from rivulet.vision.background_pool import PersistentHelperPool
            harness.desktop.pool = PersistentHelperPool(helper_timeout=30)
        else:
            harness.desktop.pool = None
        rows: list[dict[str, Any]] = []
        for iteration in range(iterations):
            for obs_mode in ("semantic", "full"):
                for target in (harness.chrome_window,):
                    try:
                        obs = harness.desktop.observe(target, mode=obs_mode, allow_unmasked=True)
                    except BackgroundError:
                        continue
                    row = {"mode": mode_name, "iteration": iteration,
                           "obs_mode": obs_mode,
                           "pair_key": f"{iteration}:{obs_mode}",
                           "timings_ns": {k: int(v) for k, v in obs.timings_ns.items()}}
                    rows.append(row)
                    output["raw_rows"].append(row)
                    by_key[(mode_name, iteration, obs_mode)] = row
        stats: dict[str, dict[str, float]] = {}
        for key in ("helper_spawn_ipc", "uia_walk", "capture", "encode"):
            vals = [r["timings_ns"][key] / 1e6 for r in rows if key in r["timings_ns"]]
            if vals:
                stats[key] = {"p50_ms": round(metrics.p50(vals), 2),
                              "p95_ms": round(metrics.p95(vals), 2),
                              "n": len(vals)}
        stage_p50_sum = sum(stats.get(key, {}).get("p50_ms", 0.0)
                            for key in ("helper_spawn_ipc", "uia_walk", "capture", "encode"))
        observe_total_ms = [
            sum(r["timings_ns"].get(k, 0) for k in
                ("helper_spawn_ipc", "uia_walk", "capture", "encode")) / 1e6
            for r in rows
        ]
        if observe_total_ms:
            stats["sum_of_stage_p50_ms"] = round(stage_p50_sum, 2)
            stats["per_observation_stage_sum"] = {
                "p50_ms": round(metrics.p50(observe_total_ms), 2),
                "p95_ms": round(metrics.p95(observe_total_ms), 2),
                "n": len(observe_total_ms),
            }
        output["modes"][mode_name] = stats
    pair_keys = sorted({r["pair_key"] for r in output["raw_rows"]})
    paired = {}
    for key in ("helper_spawn_ipc", "uia_walk", "capture", "encode"):
        pairs = []
        for pair_key in pair_keys:
            iteration, obs_mode = pair_key.split(":", 1)
            one = by_key.get(("oneshot", int(iteration), obs_mode))
            per = by_key.get(("persistent", int(iteration), obs_mode))
            if one and per:
                pairs.append({"task_id": pair_key,
                              "a": one["timings_ns"].get(key, 0) / 1e6,
                              "b": per["timings_ns"].get(key, 0) / 1e6})
        if pairs:
            paired[key] = metrics.paired_bootstrap_ci(pairs, seed=20261230)
    total_pairs = []
    for pair_key in pair_keys:
        iteration, obs_mode = pair_key.split(":", 1)
        one = by_key.get(("oneshot", int(iteration), obs_mode))
        per = by_key.get(("persistent", int(iteration), obs_mode))
        if one and per:
            total_pairs.append({
                "task_id": pair_key,
                "a": sum(one["timings_ns"].get(k, 0) for k in
                         ("helper_spawn_ipc", "uia_walk", "capture", "encode")) / 1e6,
                "b": sum(per["timings_ns"].get(k, 0) for k in
                         ("helper_spawn_ipc", "uia_walk", "capture", "encode")) / 1e6,
            })
    if total_pairs:
        paired["per_observation_stage_sum_ms"] = metrics.paired_bootstrap_ci(
            total_pairs, seed=20261230)
    output["paired"] = paired
    harness.desktop.persistent_helper = old
    try:
        harness.desktop.close()
    except Exception:
        pass
    harness.desktop.pool = PersistentHelperPool(helper_timeout=30) if old else None
    return output


def run_live(*, tasks: list[str] | None = None, strategies: list[str] | None = None,
             repeats: int = 1, seed: int | None = None, persistent_helper: bool = False,
             base_dir: str | Path = "results/live_base",
             output_dir: str | Path = "results", run_id: str | None = None,
             config: dict | None = None, helper_ablation: bool = False,
             planner: str = "model") -> dict[str, Any]:
    cfg = dict(config or load_config())
    run_id = run_id or ("r01_live_" + time.strftime("%Y%m%dT%H%M%S"))
    base = Path(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    model = build_model_client(cfg)
    harness = LiveHarness(base, persistent_helper=persistent_helper, run_id=run_id)
    exp = LiveExperiment(harness, model, config=cfg, planner=planner)
    ordered = strategy_order(strategies, seed=seed, config=cfg)
    task_ids = list(tasks) if tasks is not None else [t["task_id"] for t in setup.load_tasks()]
    harness.actions = []
    harness.receipts = []
    task_rows: list[dict] = []
    agg = metrics.TaskMetrics(name="all")
    details: list[dict] = []

    try:
        for repeat in range(repeats):
            for strategy in ordered:
                for task_id in task_ids:
                    res = exp.run_one(task_id, strategy, repeat, run_id, base_dir=base)
                    details.append(res)
                    for a in res["actions"]:
                        exp.actions.append({**a, "task_id": task_id,
                                            "strategy": strategy, "repeat": repeat})
                    for r in res["receipts"]:
                        exp.receipts.append({**r, "task_id": task_id,
                                             "strategy": strategy, "repeat": repeat})
                    agg.add_task(res)
                    for r in res["receipts"]:
                        agg.add_receipt({**r, "task_id": task_id,
                                         "strategy": strategy, "repeat": repeat})
                    task_rows.append({k: res[k] for k in (
                        "run_id", "task_id", "app", "strategy", "repeat", "success",
                        "timed_out", "failure_type", "completion_ns", "failure_to_stop_ns",
                        "model_calls", "image_bytes",
                        "approval_wait_inclusive_ns", "approval_wait_exclusive_ns")})
                    print(f"[{strategy} r{repeat}] {task_id}: "
                          f"{'OK' if res['success'] else res['failure_type']} "
                          f"({res['completion_ns']/1e9:.2f}s, {res['model_calls']} calls, "
                          f"{res['image_bytes']} img bytes)", flush=True)
        ablation = benchmark_helper_modes(harness) if helper_ablation else None
    finally:
        harness.close()

    summary = {"run_id": run_id, "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "config": cfg, "n_tasks": len(task_rows), "strategy_order": ordered,
               "persistent_helper": persistent_helper, "planner": planner,
               "helper_ablation": ablation,
               **agg.summary()}
    results_dir = Path(output_dir) / run_id
    results_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "run_id": run_id, "created_utc": summary["created_utc"],
        "baseline_commit": cfg.get("baseline_commit", ""),
        "commit": _git_commit(),
        "machine": cfg.get("machine", ""), "dpi": harness.api.identity(harness.chrome_window["hwnd"])["dpi"]
        if False else cfg.get("dpi", 288),
        "app_versions": cfg.get("app_versions", {}),
        "text_model": cfg.get("text_model"), "vision_model": cfg.get("vision_model"),
        "sampling": cfg.get("sampling", {}),
        "prompt_template_hash": cfg.get("prompt_template_hash", ""),
        "budgets": cfg.get("budgets", {}), "seed": seed or cfg.get("seed"),
        "strategy_order": ordered, "repeats": repeats,
        "persistent_helper": persistent_helper,
        "planner": planner,
        "helper_ablation": ablation,
        "model_usage": model.to_log_dict(),
        "results_dir": str(results_dir),
        "site_state_url": harness.site.state_url,
    }
    metrics.write_manifest(results_dir / "manifest.json", manifest)
    metrics.write_jsonl(results_dir / "actions.jsonl", exp.actions)
    metrics.write_jsonl(results_dir / "receipts.jsonl", exp.receipts)
    metrics.write_tasks_csv(results_dir / "tasks.csv", task_rows)
    (results_dir / "summary.md").write_text(
        summary_markdown(summary, cfg), encoding="utf-8", newline="\n")
    (results_dir / "details.json").write_text(
        json.dumps([{k: v for k, v in d.items() if k not in ("actions", "receipts")}
                    for d in details], ensure_ascii=True, indent=2), encoding="utf-8")
    return summary


def _git_commit() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"],
                                       cwd=str(Path(__file__).resolve().parents[2]),
                                       text=True).strip()
    except Exception:
        return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rivulet Round 01 live experiment runner")
    parser.add_argument("--tasks", nargs="*", default=None)
    parser.add_argument("--strategies", nargs="*", default=["V", "S", "H", "A"])
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--base-dir", default="results/live_base")
    parser.add_argument("--output-dir", default="results")
    parser.add_argument("--persistent-helper", action="store_true")
    parser.add_argument("--helper-ablation", action="store_true")
    parser.add_argument("--planner", choices=["model", "local"], default="model")
    args = parser.parse_args(argv)
    summary = run_live(
        tasks=args.tasks, strategies=args.strategies, repeats=args.repeats,
        seed=args.seed, run_id=args.run_id, base_dir=args.base_dir,
        output_dir=args.output_dir, persistent_helper=args.persistent_helper,
        helper_ablation=args.helper_ablation, planner=args.planner)
    print(json.dumps({"run_id": summary["run_id"], "n_tasks": summary["n_tasks"],
                      "success_rate": summary.get("task_success_rate")}, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
