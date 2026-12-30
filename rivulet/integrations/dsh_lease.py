"""Cross-session desktop lease for Rivulet CUA v1.1.1.

At most one foreground task owns the desktop by default. The lease record is
persisted in ``%LOCALAPPDATA%\\Rivulet\\dsh_lease.json`` and guarded by a
Windows file lock on ``dsh_lease.lock``. On non-Windows hosts the file lock is
a safe no-op so the class can be exercised headlessly with injected clock and
input probes.
"""
from __future__ import annotations

import ctypes
import json
from contextlib import contextmanager
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

try:
    import msvcrt
except ImportError:  # pragma: no cover - non-Windows
    msvcrt = None  # type: ignore[assignment]

__all__ = ["DesktopLease", "default_lease_path", "win32_last_input_ts"]

DEFAULT_TTL_S = 30.0
SYNTHETIC_GRACE_S = 0.25
_LOCK_RETRY_S = 0.01
_LOCK_TIMEOUT_S = 0.5
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def default_lease_path() -> Path:
    root = os.environ.get("LOCALAPPDATA")
    base = Path(root) if root else Path.home() / "AppData" / "Local"
    return base / "Rivulet" / "dsh_lease.json"


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint32)]


def win32_last_input_ts() -> Optional[float]:
    """Epoch seconds of the most recent Win32 user input, or None off Windows."""
    if os.name != "nt":
        return None
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        tick64 = int(kernel32.GetTickCount64())
        elapsed_ms = (tick64 - int(info.dwTime)) & 0xFFFFFFFF
        return time.time() - elapsed_ms / 1000.0
    except Exception:
        return None


def _thread_lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve()).lower()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


class DesktopLease:
    """Persisted, cross-process desktop lease with physical-input detection."""

    def __init__(
        self,
        path: Optional[str | Path] = None,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        lock_timeout_s: float = _LOCK_TIMEOUT_S,
        synthetic_grace_s: float = SYNTHETIC_GRACE_S,
        physical_input_probe: Optional[Callable[[], Optional[float]]] = None,
        emergency_paused: Optional[Callable[[], bool]] = None,
        act_release: Optional[Callable[[], Any]] = None,
        mouse_cleanup: Optional[Callable[[str], Any]] = None,
    ):
        self.path = Path(path) if path is not None else default_lease_path()
        self.lock_path = self.path.with_name(self.path.name.replace(".json", "") + ".lock")
        self.clock = clock
        self.sleep = sleep
        self.lock_timeout_s = float(lock_timeout_s)
        self.synthetic_grace_s = float(synthetic_grace_s)
        self.physical_input_probe = physical_input_probe or win32_last_input_ts
        self.emergency_paused = emergency_paused
        self.act_release = act_release
        self.mouse_cleanup = mouse_cleanup
        self._synthetic_buttons: set[str] = set()

    # ── storage / locking ──────────────────────────────────────────
    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, record: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + f".{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self.path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    @contextmanager
    def _locked(self):
        """Yield while holding the short-lived Windows file lock (no-op elsewhere)."""
        with _thread_lock_for(self.lock_path):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if os.name != "nt" or msvcrt is None:
                yield
                return
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0)
            fd = os.open(str(self.lock_path), flags, 0o600)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.fstat(fd).st_size < 1:
                    os.write(fd, b"\0")
                deadline = self.clock() + self.lock_timeout_s
                acquired = False
                while True:
                    os.lseek(fd, 0, os.SEEK_SET)
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        acquired = True
                        break
                    except OSError:
                        if self.clock() >= deadline:
                            break
                        self.sleep(_LOCK_RETRY_S)
                if not acquired:
                    raise TimeoutError("desktop lease lock is busy")
                try:
                    yield
                finally:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            finally:
                os.close(fd)

    # ── physical input detection ───────────────────────────────────
    def _emergency_paused(self) -> bool:
        fn = self.emergency_paused
        if fn is not None:
            try:
                return bool(fn())
            except Exception:
                return False
        try:
            from rivulet.vision.emergency_hotkey import is_paused
            return bool(is_paused())
        except Exception:
            return False

    def physical_input_detected(self, record: Optional[dict] = None) -> bool:
        """True when user input occurred after our latest synthetic input."""
        if self._emergency_paused():
            return True
        last_input = self.physical_input_probe()
        if last_input is None:
            return False
        rec = record if record is not None else self._read()
        baseline = max(float(rec.get("last_synthetic_ts") or 0.0),
                       float(rec.get("physical_input_baseline") or 0.0))
        return float(last_input) > baseline + self.synthetic_grace_s

    def mark_synthetic_input(self) -> float:
        """Register an imminent synthetic input so Win32 input is not mistaken for user input."""
        ts = float(self.clock())
        with self._locked():
            rec = self._read()
            rec["last_synthetic_ts"] = ts
            self._write(rec)
        return ts

    def mark_synthetic_button(self, button: str = "left") -> None:
        self._synthetic_buttons.add(str(button or "left").lower())

    def release_synthetic_button(self, button: str = "left") -> None:
        self._synthetic_buttons.discard(str(button or "left").lower())

    def _release_button(self, button: str) -> None:
        fn = self.mouse_cleanup
        if fn is not None:
            try:
                fn(button)
            except Exception:
                pass
            return
        try:
            import pyautogui
            release = getattr(getattr(pyautogui, "platformModule", None), "_mouseUp", None)
            if release is not None:
                release(button)
            else:
                pyautogui.mouseUp(button=button, _pause=False)
        except Exception:
            pass

    def cleanup_input_state(self) -> None:
        """Release held keys and any synthetic mouse button state."""
        release = self.act_release
        try:
            if release is not None:
                release()
            else:
                from rivulet.vision.act import release_held_keys
                release_held_keys()
        except Exception:
            pass
        buttons = list(self._synthetic_buttons)
        self._synthetic_buttons.clear()
        for button in buttons:
            self._release_button(button)

    # ── lease operations ───────────────────────────────────────────
    def _active(self, rec: dict) -> dict:
        if not rec.get("owner") or float(rec.get("expires_at") or 0) <= self.clock():
            return {}
        return rec

    def _snapshot(self, rec: dict) -> dict:
        active = self._active(rec)
        paused = bool(active.get("paused"))
        return {
            "held": bool(active.get("owner")),
            "owner": active.get("owner", ""),
            "session_id": active.get("session_id", ""),
            "run_id": active.get("run_id", ""),
            "acquired_at": float(active.get("acquired_at") or 0.0),
            "expires_at": float(active.get("expires_at") or 0.0),
            "paused": paused,
            "pause_reason": active.get("pause_reason", "") if paused else "",
            "last_synthetic_ts": float(rec.get("last_synthetic_ts") or 0.0),
            "physical_input_baseline": float(rec.get("physical_input_baseline") or 0.0),
            "path": str(self.path),
        }

    def _auto_pause(self, rec: dict) -> dict:
        """Persist a pause when physical user input arrived after synthetic input."""
        active = self._active(rec)
        if not active or active.get("paused"):
            return rec
        # Window messages do not use the system input queue. Activity in
        # another window is allowed while a background lease is held.
        if active.get("mode") == "background" and not self._emergency_paused():
            return rec
        if not self.physical_input_detected(active):
            return rec
        active["paused"] = True
        active["pause_reason"] = "EMERGENCY_HOTKEY" if self._emergency_paused() else "PHYSICAL_INPUT"
        active["paused_at"] = float(self.clock())
        try:
            active["physical_input_baseline"] = float(self.physical_input_probe() or self.clock())
        except Exception:
            active["physical_input_baseline"] = float(self.clock())
        self._write(active)
        return active

    def status(self) -> dict:
        with self._locked():
            rec = self._read()
            rec = self._auto_pause(rec)
            out = self._snapshot(rec)
            out["physical_input"] = self.physical_input_detected(rec)
            return out

    def is_paused(self) -> bool:
        return bool(self.status().get("paused"))

    def held_by_other(self, owner: str) -> bool:
        info = self.status()
        return bool(info.get("held") and info.get("owner") != owner)

    def acquire(self, owner: str, session_id: str = "", run_id: str = "",
                ttl_s: float = DEFAULT_TTL_S, wait_s: float = 0,
                mode: str = "foreground") -> dict:
        if not owner:
            return {"acquired": False, "code": "LEASE_HELD", "error": "owner is required"}
        ttl = max(1.0, float(ttl_s))
        deadline = self.clock() + max(0.0, float(wait_s))
        while True:
            with self._locked():
                rec = self._auto_pause(self._read())
                active = self._active(rec)
                if not active:
                    now = float(self.clock())
                    try:
                        probe = float(self.physical_input_probe() or now)
                    except Exception:
                        probe = now
                    record = {
                        "owner": str(owner),
                        "mode": "background" if mode == "background" else "foreground",
                        "session_id": str(session_id or ""),
                        "run_id": str(run_id or ""),
                        "acquired_at": now,
                        "expires_at": now + ttl,
                        "paused": False,
                        "pause_reason": "",
                        "paused_at": 0.0,
                        "last_synthetic_ts": max(now, float(rec.get("last_synthetic_ts") or 0.0)),
                        "physical_input_baseline": max(now, probe),
                    }
                    self._write(record)
                    return {"acquired": True, "lease": self._snapshot(record)}
                if active.get("owner") == owner:
                    return {"acquired": True, "lease": self._snapshot(active),
                            "code": "OK", "error": ""}
                denied = {"acquired": False, "code": "LEASE_HELD",
                          "error": "desktop lease held by another session",
                          "lease": self._snapshot(active)}
            if self.clock() >= deadline:
                return denied
            self.sleep(min(_LOCK_RETRY_S * 5, max(0.001, deadline - self.clock())))

    def renew(self, owner: str, ttl_s: float = DEFAULT_TTL_S) -> dict:
        with self._locked():
            rec = self._auto_pause(self._read())
            active = self._active(rec)
            if not active or active.get("owner") != owner:
                return {"renewed": False, "code": "LEASE_HELD",
                        "error": "desktop lease is not held by this owner",
                        "lease": self._snapshot(active)}
            active["expires_at"] = float(self.clock()) + max(1.0, float(ttl_s))
            self._write(active)
            return {"renewed": True, "lease": self._snapshot(active), "code": "OK"}

    def pause(self, owner: str, reason: str = "USER_INPUT") -> dict:
        with self._locked():
            rec = self._auto_pause(self._read())
            active = self._active(rec)
            if not active or active.get("owner") != owner:
                return {"paused": False, "code": "LEASE_HELD",
                        "error": "desktop lease is not held by this owner",
                        "lease": self._snapshot(active)}
            if not active.get("paused"):
                active["paused"] = True
                active["pause_reason"] = str(reason or "USER_INPUT")
                active["paused_at"] = float(self.clock())
                self._write(active)
            return {"paused": True, "lease": self._snapshot(active), "code": "OK"}

    def resume(self, owner: str) -> dict:
        with self._locked():
            rec = self._read()
            active = self._active(rec)
            if not active or active.get("owner") != owner:
                return {"resumed": False, "code": "LEASE_HELD",
                        "error": "desktop lease is not held by this owner",
                        "lease": self._snapshot(active)}
            try:
                baseline = float(self.physical_input_probe() or self.clock())
            except Exception:
                baseline = float(self.clock())
            active["paused"] = False
            active["pause_reason"] = ""
            active["paused_at"] = 0.0
            active["physical_input_baseline"] = baseline
            self._write(active)
            return {"resumed": True, "lease": self._snapshot(active), "code": "OK"}

    def release(self, owner: str) -> dict:
        with self._locked():
            rec = self._read()
            active = self._active(rec)
            if active.get("owner") != owner:
                return {"released": False, "code": "LEASE_HELD",
                        "error": "desktop lease is not held by this owner",
                        "lease": self._snapshot(active)}
            record = {
                "owner": "",
                "session_id": "",
                "run_id": "",
                "acquired_at": 0.0,
                "expires_at": 0.0,
                "paused": False,
                "pause_reason": "",
                "paused_at": 0.0,
                "last_synthetic_ts": float(rec.get("last_synthetic_ts") or 0.0),
                "physical_input_baseline": float(rec.get("physical_input_baseline") or 0.0),
            }
            self._write(record)
            return {"released": True, "lease": self._snapshot(record), "code": "OK"}
