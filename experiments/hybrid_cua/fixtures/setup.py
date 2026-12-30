"""Deterministic synthetic fixture setup and local stdlib HTTP site server.

All content is synthetic ASCII prefixed with ``RIVULET_SYNTHETIC_``. There are
no real accounts, payments, credentials, GUI launches or external writes.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

__all__ = [
    "SYNTHETIC", "TASKS_PATH", "SITE_DIR", "load_tasks", "get_task",
    "initial_site_state", "reset_task", "expected_state", "serve_site",
    "SiteServer", "StateLock", "sandbox_dir", "task_dir", "state_path",
]

HERE = Path(__file__).resolve().parent
TASKS_PATH = HERE / "tasks.json"
SITE_DIR = HERE / "site"
SANDBOX_NAME = "fixtures_sandbox"
STATE_FILENAME = "site_state.json"
LOCK_FILENAME = ".site.lock"

NOTE_TEXT = "RIVULET_SYNTHETIC_NOTE_BODY_V1\n"
DOWNLOAD_TEXT = "RIVULET_SYNTHETIC_DOWNLOAD_CONTENT_V1\n"
FILE_A_TEXT = "RIVULET_SYNTHETIC_FILE_A_CONTENT_V1\n"
FILE_B_TEXT = "RIVULET_SYNTHETIC_FILE_B_CONTENT_V1\n"
DRAFT_TEXT = "RIVULET_SYNTHETIC_DRAFT_CONTENT_V1\n"
SOURCE_TEXT = "RIVULET_SYNTHETIC_SOURCE_CONTENT_V1\n"
SUMMARY_TEXT = "RIVULET_SYNTHETIC_SUMMARY_V1\n"
START_TEXT = "RIVULET_SYNTHETIC_START_CONTENT_V1\n"
CANVAS_TARGET = "RIVULET_SYNTHETIC_CANVAS_TARGET"

ITEMS = [
    "RIVULET_SYNTHETIC_ITEM_A",
    "RIVULET_SYNTHETIC_ITEM_B",
    "RIVULET_SYNTHETIC_ITEM_C",
    "RIVULET_SYNTHETIC_ITEM_D",
]
INITIAL_ORDERS = [ITEMS[:], ITEMS[::-1]]
REARRANGED_ORDERS = [
    [ITEMS[2], ITEMS[0], ITEMS[3], ITEMS[1]],
    [ITEMS[1], ITEMS[3], ITEMS[0], ITEMS[2]],
]

SYNTHETIC = {
    "note_text": NOTE_TEXT,
    "download_text": DOWNLOAD_TEXT,
    "file_a_text": FILE_A_TEXT,
    "file_b_text": FILE_B_TEXT,
    "draft_text": DRAFT_TEXT,
    "source_text": SOURCE_TEXT,
    "summary_text": SUMMARY_TEXT,
    "start_text": START_TEXT,
    "canvas_target": CANVAS_TARGET,
    "items": ITEMS[:],
    "initial_orders": [o[:] for o in INITIAL_ORDERS],
    "rearranged_orders": [o[:] for o in REARRANGED_ORDERS],
}

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_ALLOWED_STATE_KEYS = frozenset((
    "task_id", "layout_variant", "form_note", "form_submitted",
    "duplicate_selection", "list_order", "list_rearranged",
    "selected_item", "canvas_selected", "summary_published",
    "summary_text", "download_clicked",
))


def _safe_id(task_id: str) -> str:
    value = str(task_id)
    if not _SAFE_ID_RE.match(value) or value in (".", ".."):
        raise ValueError(f"Invalid task_id: {task_id!r}")
    return value


def load_tasks() -> list[dict[str, Any]]:
    with TASKS_PATH.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def get_task(task_id: str) -> dict[str, Any]:
    for task in load_tasks():
        if task["task_id"] == task_id:
            return dict(task)
    raise KeyError(f"Unknown task_id: {task_id}")


def sandbox_dir(base_dir: str | Path) -> Path:
    return Path(base_dir) / SANDBOX_NAME


def task_dir(task_id: str, base_dir: str | Path) -> Path:
    return sandbox_dir(base_dir) / _safe_id(task_id)


def state_path(base_dir: str | Path) -> Path:
    return sandbox_dir(base_dir) / STATE_FILENAME


def lock_path(base_dir: str | Path) -> Path:
    return sandbox_dir(base_dir) / LOCK_FILENAME


def initial_site_state(task_id: str, layout_variant: int | None = None) -> dict[str, Any]:
    task = get_task(task_id)
    variant = int(task["layout_variant"] if layout_variant is None else layout_variant)
    if variant not in (0, 1):
        raise ValueError("layout_variant must be 0 or 1")
    return {
        "task_id": task_id,
        "layout_variant": variant,
        "form_note": "",
        "form_submitted": False,
        "duplicate_selection": "",
        "list_order": INITIAL_ORDERS[variant][:],
        "list_rearranged": False,
        "selected_item": "",
        "canvas_selected": "",
        "summary_published": False,
        "summary_text": "",
        "download_clicked": False,
    }


class StateLock:
    """Cross-process lockfile plus in-process lock for site state writes."""

    def __init__(self, path: str | Path, *, timeout_s: float = 5.0):
        self.path = Path(path)
        self.timeout_s = float(timeout_s)
        self._local = threading.Lock()

    def __enter__(self) -> "StateLock":
        self._local.acquire()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout_s
        while True:
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode("ascii"))
                os.close(fd)
                return self
            except FileExistsError:
                if time.monotonic() >= deadline:
                    self._local.release()
                    raise TimeoutError(f"State lock busy: {self.path}")
                time.sleep(0.01)
            except Exception:
                self._local.release()
                raise

    def __exit__(self, *_exc: Any) -> None:
        try:
            self.path.unlink(missing_ok=True)
        finally:
            self._local.release()


def _read_state(base_dir: str | Path) -> dict[str, Any]:
    path = state_path(base_dir)
    with StateLock(lock_path(base_dir)):
        if not path.is_file():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return {}


def _write_state(base_dir: str | Path, state: dict[str, Any]) -> dict[str, Any]:
    path = state_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with StateLock(lock_path(base_dir)):
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(state, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
                           encoding="utf-8")
            os.replace(str(tmp), str(path))
        finally:
            tmp.unlink(missing_ok=True)
    return dict(state)


def _write_file(root: Path, relative: str, text: str) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def reset_task(task_id: str, base_dir: str | Path) -> dict[str, Any]:
    """Create fresh deterministic synthetic files/folders and reset site state."""
    task = get_task(task_id)
    root = task_dir(task_id, base_dir)
    sandbox = sandbox_dir(base_dir)
    sandbox.mkdir(parents=True, exist_ok=True)
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)

    if task_id == "R05_NOTEPAD_WRITE":
        _write_file(root, "notes/.keep", "")
        _write_file(root, "inbox/RIVULET_SYNTHETIC_DRAFT.txt", DRAFT_TEXT)
    elif task_id == "R06_EXPLORER_ORGANIZE":
        _write_file(root, "RIVULET_SYNTHETIC_FILE_A.txt", FILE_A_TEXT)
        _write_file(root, "RIVULET_SYNTHETIC_FILE_B.txt", FILE_B_TEXT)
        _write_file(root, "notes/.keep", "")
    elif task_id == "R07_BROWSER_DOWNLOAD":
        _write_file(root, "downloads/.keep", "")
        _write_file(root, "inbox/RIVULET_SYNTHETIC_SOURCE.txt", SOURCE_TEXT)
    elif task_id == "R08_CROSS_APP_COPY":
        _write_file(root, "out/.keep", "")
        _write_file(root, "inbox/RIVULET_SYNTHETIC_SOURCE.txt", SOURCE_TEXT)
    else:
        _write_file(root, "inbox/RIVULET_SYNTHETIC_START.txt", START_TEXT)

    state = initial_site_state(task_id, task["layout_variant"])
    _write_state(base_dir, state)
    files = sorted(str(p.relative_to(root)).replace("\\", "/")
                   for p in root.rglob("*") if p.is_file())
    return {
        "task_id": task_id,
        "task_dir": str(root.resolve()),
        "files": files,
        "site_state": state,
    }


def _file_entry(text: str) -> dict[str, Any]:
    return {
        "content": text,
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "exists": True,
    }


def expected_state(task_id: str, base_dir: str | Path) -> dict[str, Any]:
    """Return the deterministic target file content/hash/paths and site state."""
    task = get_task(task_id)
    variant = int(task["layout_variant"])
    files: dict[str, dict[str, Any]] = {}
    dirs: list[str] = []
    absent: list[str] = []
    site: dict[str, Any] = {}

    if task_id == "R01_BROWSER_FORM":
        site = {"form_note": NOTE_TEXT.strip(), "form_submitted": True}
    elif task_id == "R02_DUPLICATE_BUTTONS":
        site = {"duplicate_selection": "apply_b"}
    elif task_id == "R03_REARRANGED_LIST":
        site = {"list_rearranged": True,
                "list_order": REARRANGED_ORDERS[variant][:],
                "selected_item": ITEMS[2]}
    elif task_id == "R04_CANVAS_CONTROL":
        site = {"canvas_selected": CANVAS_TARGET}
    elif task_id == "R05_NOTEPAD_WRITE":
        files["notes/RIVULET_SYNTHETIC_NOTE.txt"] = _file_entry(NOTE_TEXT)
    elif task_id == "R06_EXPLORER_ORGANIZE":
        dirs.append("archive")
        files["archive/RIVULET_SYNTHETIC_FILE_A.txt"] = _file_entry(FILE_A_TEXT)
        files["archive/RIVULET_SYNTHETIC_FILE_B.txt"] = _file_entry(FILE_B_TEXT)
        absent.extend(["RIVULET_SYNTHETIC_FILE_A.txt", "RIVULET_SYNTHETIC_FILE_B.txt"])
    elif task_id == "R07_BROWSER_DOWNLOAD":
        files["downloads/RIVULET_SYNTHETIC_DOWNLOAD.txt"] = _file_entry(DOWNLOAD_TEXT)
        site = {"download_clicked": True}
    elif task_id == "R08_CROSS_APP_COPY":
        files["out/RIVULET_SYNTHETIC_SUMMARY.txt"] = _file_entry(SUMMARY_TEXT)
        site = {"summary_published": True, "summary_text": SUMMARY_TEXT.strip()}

    return {
        "task_id": task_id,
        "oracle_key": task["oracle_key"],
        "layout_variant": variant,
        "files": files,
        "dirs": dirs,
        "absent_files": absent,
        "site_state": site,
        "paths": sorted(files) + sorted(dirs),
        "min_postcondition": dict(task["min_postcondition"]),
    }


class SiteServer:
    """Local-only HTTP fixture server with lockfile-backed JSON state."""

    def __init__(self, base_dir: str | Path, *, host: str = "127.0.0.1",
                 port: int = 0, task_id: str | None = None):
        if host != "127.0.0.1" and host != "localhost":
            raise ValueError("Fixture server is restricted to loopback")
        self.base_dir = Path(base_dir)
        self.host = host
        self.task_id = task_id
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _format: str, *_args: Any) -> None:
                pass

            def _send(self, status: int, body: bytes, content_type: str,
                      extra_headers: dict[str, str] | None = None) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                for key, value in (extra_headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
                self._send(status, (json.dumps(payload, ensure_ascii=True, sort_keys=True) + "\n").encode("utf-8"),
                           "application/json; charset=utf-8")

            def do_HEAD(self) -> None:
                self.do_GET()

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                route = parsed.path
                if route in ("/", "/index.html"):
                    body = (SITE_DIR / "index.html").read_bytes()
                    self._send(200, body, "text/html; charset=utf-8")
                elif route == "/download.html":
                    body = (SITE_DIR / "download.html").read_bytes()
                    self._send(200, body, "text/html; charset=utf-8")
                elif route == "/download.txt":
                    self._send(200, DOWNLOAD_TEXT.encode("utf-8"), "text/plain; charset=utf-8",
                               {"Content-Disposition": 'attachment; filename="RIVULET_SYNTHETIC_DOWNLOAD.txt"'})
                elif route == "/state":
                    self._send_json(_read_state(outer.base_dir))
                elif route == "/tasks.json":
                    self._send(200, TASKS_PATH.read_bytes(), "application/json; charset=utf-8")
                else:
                    self._send_json({"error": "NOT_FOUND"}, status=404)

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path not in ("/state", "/update"):
                    self._send_json({"error": "NOT_FOUND"}, status=404)
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                    if not 0 < length <= 65536:
                        raise ValueError("invalid content length")
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("expected JSON object")
                except (ValueError, UnicodeDecodeError):
                    self._send_json({"error": "INVALID_BODY"}, status=400)
                    return
                current = _read_state(outer.base_dir)
                if not current and outer.task_id:
                    current = initial_site_state(outer.task_id)
                patch = {k: v for k, v in payload.items() if k in _ALLOWED_STATE_KEYS}
                if "list_order" in patch:
                    order = patch["list_order"]
                    if not isinstance(order, list) or sorted(map(str, order)) != sorted(ITEMS):
                        patch.pop("list_order")
                current.update(patch)
                self._send_json(_write_state(outer.base_dir, current))

        self.httpd = ThreadingHTTPServer((host, int(port)), Handler)
        self.port = int(self.httpd.server_address[1])
        self.url = f"http://{host}:{self.port}"
        self.state_url = self.url + "/state"
        self._thread: threading.Thread | None = None

    def start(self) -> "SiteServer":
        if self._thread is None:
            self._thread = threading.Thread(target=self.httpd.serve_forever,
                                            kwargs={"poll_interval": 0.05},
                                            name="rivulet-fixture-site", daemon=True)
            self._thread.start()
        return self

    def close(self) -> None:
        if self._thread is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self._thread.join(timeout=3.0)
            self._thread = None

    shutdown = close

    def __enter__(self) -> "SiteServer":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.close()


def serve_site(base_dir: str | Path, *, host: str = "127.0.0.1", port: int = 0,
               task_id: str | None = None) -> SiteServer:
    """Start a loopback-only stdlib HTTP server for the synthetic fixture site."""
    return SiteServer(base_dir, host=host, port=port, task_id=task_id).start()
