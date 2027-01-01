"""Shared authorization, host isolation and cross-process lease coordination.

Both hosts (native client and DSH plugin) use the same state directory and
cross-process locking for window leases and the skill registry. Authorization
is strictly scoped by ``host / conversation_id / run_id`` and is NEVER reused
across hosts or browser origins.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

try:
    import msvcrt
except ImportError:  # pragma: no cover - non-Windows
    msvcrt = None  # type: ignore[assignment]

from rivulet.integrations.hybrid.contracts import HostScope, _strip_secrets

try:
    from rivulet.kernel.task_grants import normalize_origin
except ImportError:  # pragma: no cover
    from urllib.parse import urlsplit

    def normalize_origin(raw: str) -> str:
        text = str(raw or "").strip()
        if not text:
            return ""
        parts = urlsplit(text if "://" in text else "http://" + text)
        return f"{parts.scheme.lower()}://{parts.netloc.lower()}" if parts.netloc else ""

__all__ = [
    "CORE_VERSION", "controlled_state_dir", "atomic_json_transaction",
    "HostAuthorization", "VersionMismatchError",
]

CORE_VERSION = "1.5.6"
_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def controlled_state_dir() -> Path:
    """Single controlled local state directory shared by both hosts."""
    override = os.environ.get("RIVULET_CUA_STATE_DIR")
    if override:
        return Path(override)
    root = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(root) / "Rivulet" / "cua_core"


def _thread_lock(path: Path) -> threading.RLock:
    key = str(path.resolve()).lower()
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[key] = lock
        return lock


@contextmanager
def atomic_json_transaction(path: Path, *, default: Any = None,
                            mutate: Optional[Callable[[Any], Any]] = None) -> Iterator[dict]:
    """Cross-process lock + atomic JSON replace for controlled shared state.

    Yields a mutable ``{"data": ..., "dirty": False}`` transaction box; on
    normal exit the data is written atomically. ``mutate`` may be supplied for
    a single read-modify-write call.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    guard = _thread_lock(lock_path)
    box: dict[str, Any] = {"data": default, "dirty": False}
    with guard:
        with open(lock_path, "a+b") as lock_file:
            if msvcrt is not None:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    loaded = default
                box["data"] = loaded
                yield box
                if mutate is not None and not box["dirty"]:
                    updated = mutate(loaded)
                    # A mutate callback may refuse a change by returning False/None;
                    # never overwrite the state file with a non-dict sentinel.
                    if isinstance(updated, dict):
                        box["data"] = updated
                        box["dirty"] = True
                if box["dirty"]:
                    tmp = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
                    try:
                        tmp.write_text(json.dumps(box["data"], ensure_ascii=False,
                                                  sort_keys=True, indent=2), encoding="utf-8")
                        os.replace(tmp, path)
                    finally:
                        try:
                            tmp.unlink(missing_ok=True)
                        except OSError:
                            pass
            finally:
                if msvcrt is not None:
                    try:
                        lock_file.seek(0)
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass


class VersionMismatchError(Exception):
    """Raised when a host's CUA Core version differs; never silently degrade."""

    def __init__(self, expected: str, received: Any):
        self.expected = expected
        self.received = received
        super().__init__(f"CUA Core version mismatch: host={received!r}, core={expected!r}")


class HostAuthorization:
    """Per-scope authorization, origin binding and exclusive window ownership."""

    IDENTITY_KEYS = ("hwnd", "pid", "process_started", "exe")

    def __init__(self, scope: HostScope, *, state_dir: Optional[Path] = None,
                 consent: Optional[Callable[[dict, str], bool]] = None,
                 lease: Any = None, allowed_origins: tuple[str, ...] = (),
                 core_version: str = CORE_VERSION,
                 clock: Callable[[], float] = time.time):
        self.scope = scope
        self.state_dir = Path(state_dir) if state_dir is not None else controlled_state_dir()
        self.consent = consent or (lambda _window, _purpose: False)
        self.lease = lease
        self.allowed_origins = tuple(
            o for o in (normalize_origin(str(x)) for x in allowed_origins) if o
        )
        self.core_version = core_version
        self.clock = clock
        self.lease_path = self.state_dir / "window_leases.json"
        self.scope_path = self.state_dir / "authorizations.json"
        # Visual fallback grants live only for this authorization instance and
        # window identity. Never persist them or reuse them across tasks.
        self._visual_grants: dict[str, bool] = {}
        self._visual_lock = threading.RLock()

    def authorize_partial_visual_capture(self, window: dict) -> bool:
        """Ask once before exporting a frame whose UIA mask may be incomplete."""
        if not self.is_authorized(window):
            return False
        key = json.dumps(self.identity(window), ensure_ascii=False, sort_keys=True)
        with self._visual_lock:
            if key not in self._visual_grants:
                self._visual_grants[key] = bool(self.consent(window, "visual_capture"))
            return self._visual_grants[key]

    def has_partial_visual_capture(self, window: dict) -> bool:
        if not self.is_authorized(window):
            return False
        key = json.dumps(self.identity(window), ensure_ascii=False, sort_keys=True)
        with self._visual_lock:
            return self._visual_grants.get(key) is True

    def check_version(self, peer_version: Any) -> None:
        if str(peer_version or "") != str(self.core_version):
            raise VersionMismatchError(self.core_version, peer_version)

    def _scope_id(self) -> str:
        return _strip_secrets(self.scope.key)

    @staticmethod
    def identity(window: dict) -> list[Any]:
        return [window.get(k) for k in HostAuthorization.IDENTITY_KEYS]

    def _read_scopes(self) -> dict:
        with atomic_json_transaction(self.scope_path, default={}) as box:
            return dict(box["data"] or {})

    def _update_scopes(self, mutate: Callable[[dict], Any]) -> dict:
        with atomic_json_transaction(self.scope_path, default={}, mutate=mutate) as box:
            return box["data"]

    def authorize_window(self, window: dict, purpose: str = "control") -> dict:
        """Require interactive consent and exclusive ownership of this window.

        In-scope reuse: a window already authorized and owned by this exact
        scope is renewed without prompting again. Sensitive purposes and a
        window owned by another host/conversation still require consent.
        """
        identity = self.identity(window)
        key = json.dumps(identity, ensure_ascii=False, sort_keys=True)
        with atomic_json_transaction(self.lease_path, default={}) as box:
            owners = dict(box["data"] or {})
            current = owners.get(key)
            owned_by_scope = bool(current and current.get("owner") == self._scope_id()
                                  and float(current.get("expires_at") or 0) > self.clock())
            scopes = self._read_scopes()
            entry = scopes.get(self._scope_id())
            recorded = bool(isinstance(entry, dict)
                            and key in (entry.get("windows") or {})
                            and (entry.get("windows") or {})[key].get("purpose") == purpose)
            if current and current.get("owner") != self._scope_id():
                if float(current.get("expires_at") or 0) > self.clock():
                    raise PermissionError("Another host or conversation owns this window")
            if not (owned_by_scope and recorded) and not self.consent(window, purpose):
                raise PermissionError("Window access was not approved")
            owners[key] = {
                "owner": self._scope_id(),
                "host": _strip_secrets(self.scope.host),
                "conversation_id": _strip_secrets(self.scope.conversation_id),
                "run_id": _strip_secrets(self.scope.run_id),
                "expires_at": self.clock() + 7200,
                "updated_at": self.clock(),
            }
            box["data"] = owners
            box["dirty"] = True

        def _set(scope_map: dict) -> dict:
            entry = scope_map.setdefault(self._scope_id(), {"windows": {}, "pages": {}})
            entry["windows"][key] = {"identity": identity, "purpose": purpose,
                                     "authorized_at": self.clock()}
            return scope_map

        self._update_scopes(_set)
        return {"window": dict(window), "authorized": True, "scope": self.scope.to_dict()}

    def is_authorized(self, window: dict) -> bool:
        key = json.dumps(self.identity(window), ensure_ascii=False, sort_keys=True)
        scopes = self._read_scopes()
        entry = scopes.get(self._scope_id())
        if not isinstance(entry, dict) or key not in (entry.get("windows") or {}):
            return False
        with atomic_json_transaction(self.lease_path, default={}) as box:
            owners = dict(box["data"] or {})
        owner = owners.get(key)
        return bool(owner and owner.get("owner") == self._scope_id())

    def bind_page(self, origin: Any, url: Any, *, allowed_origins: tuple[str, ...] = (),
                  replace_existing: bool = False) -> dict | bool:
        """Bind a browser page explicitly; never reuse authorization across origins.

        A different origin requires ``reverify_origin`` (explicit consent);
        an existing binding for another origin is never silently replaced.
        """
        origin_norm = normalize_origin(str(origin or ""))
        url_text = str(url or "")
        if not origin_norm or not url_text:
            return False
        allowed = tuple(o for o in (normalize_origin(str(x)) for x in allowed_origins) if o)
        if self.allowed_origins and origin_norm not in self.allowed_origins:
            return False
        if allowed and origin_norm not in allowed:
            return False
        if normalize_origin(url_text) != origin_norm:
            return False
        current = self.page_binding()
        if current and current.get("origin") != origin_norm and not replace_existing:
            return False

        def _bind(scope_map: dict) -> dict:
            entry = scope_map.setdefault(self._scope_id(), {"windows": {}, "pages": {}})
            pages = entry.setdefault("pages", {})
            pages[origin_norm] = {"origin": origin_norm, "url": url_text,
                                  "bound_at": self.clock(),
                                  "scope": self._scope_id()}
            return scope_map

        result = self._update_scopes(_bind)
        pages = (result.get(self._scope_id()) or {}).get("pages") or {}
        return dict(pages.get(origin_norm)) if origin_norm in pages else False

    def page_binding(self) -> dict:
        """Return the single current page binding for this scope (if any)."""
        scopes = self._read_scopes()
        pages = ((scopes.get(self._scope_id()) or {}).get("pages") or {})
        for value in pages.values():
            if isinstance(value, dict):
                return dict(value)
        return {}

    def reverify_origin(self, origin: Any, url: Any, *,
                        allowed_origins: tuple[str, ...] = ()) -> dict | bool:
        """Cross-origin navigation: drop the old binding and ask the user again."""
        origin_norm = normalize_origin(str(origin or ""))
        url_text = str(url or "")
        if not origin_norm or normalize_origin(url_text) != origin_norm:
            return False
        allowed = tuple(o for o in (normalize_origin(str(x)) for x in allowed_origins) if o)
        if (self.allowed_origins and origin_norm not in self.allowed_origins) or (
                allowed and origin_norm not in allowed):
            return False
        if not self.consent({"title": url_text, "origin": origin_norm}, "control"):
            return False

        def _replace(scope_map: dict) -> dict:
            entry = scope_map.setdefault(self._scope_id(), {"windows": {}, "pages": {}})
            entry["pages"] = {origin_norm: {"origin": origin_norm, "url": url_text,
                                            "bound_at": self.clock(),
                                            "scope": self._scope_id()}}
            return scope_map

        result = self._update_scopes(_replace)
        pages = (result.get(self._scope_id()) or {}).get("pages") or {}
        return dict(pages.get(origin_norm)) if origin_norm in pages else False

    def require_cross_app(self) -> bool:
        """Re-request consent for an application/domain transition; never auto-switch."""
        return bool(self.consent({"title": "cross-app transition"}, "control"))

    def release(self) -> None:
        """Release only resources owned by this exact scope."""
        scope_id = self._scope_id()
        with atomic_json_transaction(self.lease_path, default={}) as box:
            owners = dict(box["data"] or {})
            for key, value in list(owners.items()):
                if isinstance(value, dict) and value.get("owner") == scope_id:
                    owners.pop(key, None)
            box["data"] = owners
            box["dirty"] = True
        with atomic_json_transaction(self.scope_path, default={}) as box:
            scopes = dict(box["data"] or {})
            scopes.pop(scope_id, None)
            box["data"] = scopes
            box["dirty"] = True
