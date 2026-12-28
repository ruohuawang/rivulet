"""Unified Organic Flow brand icon resolver and privacy-safe startup diagnostics.

Single source of truth for static system/window/tray icons (``rivulet.ico`` /
``rivulet.png``). Never falls back to ``robot.ico`` or any legacy cartoon robot
asset; failures are explicit ``{"ok": False, "reason": ...}`` results.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EXPECTED_ROOT = Path(__file__).resolve().parents[2]
ASSETS_DIR = Path(__file__).resolve().parent / "assets"
BRAND_ICO = ASSETS_DIR / "rivulet.ico"
BRAND_PNG = ASSETS_DIR / "rivulet.png"

# Pre-Organic-Flow cartoon robot assets from git commit 8fd3c7c.
LEGACY_CARTOON_SHA256 = frozenset({
    "0e23db15507cdcd08f762c8f1214b0aee75d6df96b13d4dfaed1f8a45d309b70",
    "499c32e1704cb0f77585b3d09647ccdde9e2c3886ef6bfad94d8e001ac535d64",
})

SENSITIVE_KEY_PARTS = (
    "key", "token", "secret", "password", "passwd", "message", "prompt",
    "authorization", "cookie", "credential",
)
SENSITIVE_ARG_PARTS = (
    "api-key", "api_key", "apikey", "token", "secret", "password", "passwd",
    "credential",
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _validate_brand_file(path: Path) -> tuple[str, str]:
    """Return (sha256_or_empty, error_reason_or_empty). Never falls back."""
    try:
        if not path.is_file():
            return "", f"brand asset missing: {path}"
        raw = path.read_bytes()
    except Exception as exc:
        return "", f"cannot read brand asset {path}: {type(exc).__name__}: {exc}"
    if not raw:
        return "", f"brand asset empty: {path}"
    digest = _sha256_bytes(raw)
    if digest in LEGACY_CARTOON_SHA256:
        return digest, f"brand asset matches legacy cartoon robot sha256: {path}"
    try:
        from PySide6.QtGui import QImage
        img = QImage(str(path))
        if img.isNull() or img.width() <= 0 or img.height() <= 0:
            return digest, f"QImage failed to decode brand asset: {path}"
    except Exception as exc:
        return digest, f"cannot validate brand asset with QImage ({path}): {type(exc).__name__}: {exc}"
    return digest, ""


def brand_icon_paths() -> dict:
    """Resolve packaged brand ``rivulet.ico`` and ``rivulet.png`` with integrity checks."""
    ico_sha, ico_err = _validate_brand_file(BRAND_ICO)
    png_sha, png_err = _validate_brand_file(BRAND_PNG)
    reasons = [r for r in (ico_err, png_err) if r]
    return {
        "ico": str(BRAND_ICO),
        "png": str(BRAND_PNG),
        "ico_sha256": ico_sha,
        "png_sha256": png_sha,
        "source": "brand_resolver",
        "ok": not reasons,
        "reason": "; ".join(reasons),
    }


def apply_brand_icon(app_or_window=None, tray_icon=None) -> dict:
    """Apply brand ``rivulet.ico`` to QApplication, window(s), and/or QSystemTrayIcon.

    Accepts a ``QApplication``, a ``QWidget`` window, a ``DesktopApp``-like object
    (optional convenience), or ``None`` (uses ``QApplication.instance()``).
    """
    paths = brand_icon_paths()
    ico_path = paths["ico"]
    if not paths["ok"]:
        return {
            "ok": False,
            "icon": ico_path,
            "ico_sha256": paths["ico_sha256"],
            "applied_to": [],
            "reason": paths["reason"],
        }
    try:
        from PySide6.QtGui import QIcon
        from PySide6.QtWidgets import QApplication, QSystemTrayIcon, QWidget
    except Exception as exc:
        return {
            "ok": False,
            "icon": ico_path,
            "ico_sha256": paths["ico_sha256"],
            "applied_to": [],
            "reason": f"PySide6 unavailable: {type(exc).__name__}: {exc}",
        }

    icon = QIcon(ico_path)
    if icon.isNull():
        return {
            "ok": False,
            "icon": ico_path,
            "ico_sha256": paths["ico_sha256"],
            "applied_to": [],
            "reason": f"QIcon failed to load brand ico: {ico_path}",
        }

    applied_to: list[str] = []
    qapp = None
    windows: list[Any] = []
    if isinstance(app_or_window, QApplication):
        qapp = app_or_window
    elif isinstance(app_or_window, QWidget):
        windows.append(app_or_window)
    elif app_or_window is not None:
        candidate_app = getattr(app_or_window, "_qapp", None)
        if isinstance(candidate_app, QApplication):
            qapp = candidate_app
        for attr in ("_ambient", "_workbench", "_chat_window", "_settings"):
            w = getattr(app_or_window, attr, None)
            if isinstance(w, QWidget) and w not in windows:
                windows.append(w)
        tray_icon = tray_icon if tray_icon is not None else getattr(app_or_window, "_tray", None)

    if qapp is None:
        qapp = QApplication.instance()
    if qapp is not None:
        qapp.setWindowIcon(QIcon(ico_path))
        if not qapp.windowIcon().isNull():
            applied_to.append("QApplication")

    for w in windows:
        w.setWindowIcon(QIcon(ico_path))
        if not w.windowIcon().isNull():
            applied_to.append(type(w).__name__)

    if tray_icon is not None and isinstance(tray_icon, QSystemTrayIcon):
        tray_icon.setIcon(QIcon(ico_path))
        if not tray_icon.icon().isNull():
            applied_to.append("QSystemTrayIcon")

    window_icon_non_null = all(not w.windowIcon().isNull() for w in windows) if windows else True
    tray_icon_non_null = (not tray_icon.icon().isNull()) if isinstance(tray_icon, QSystemTrayIcon) else None
    ok = bool(applied_to) or (qapp is None and not windows and tray_icon is None)
    result = {
        "ok": ok and window_icon_non_null and tray_icon_non_null is not False,
        "icon": ico_path,
        "ico_sha256": paths["ico_sha256"],
        "applied_to": applied_to,
        "window_icon_non_null": window_icon_non_null,
        "tray_icon_non_null": tray_icon_non_null,
    }
    if not result["ok"]:
        result["reason"] = "brand icon applied but a target reported a null icon"
    return result


def _is_under(path_str: str | None, root: Path) -> bool:
    if not path_str:
        return False
    try:
        p = Path(path_str).resolve()
    except Exception:
        return False
    target = os.path.normcase(str(p))
    prefix = os.path.normcase(str(root.resolve())) + os.sep
    return target.startswith(prefix) and p.is_file()


def _module_file(name: str) -> str | None:
    mod = sys.modules.get(name)
    if mod is not None:
        f = getattr(mod, "__file__", None)
        if f:
            return str(f)
        return None
    try:
        import importlib.util
        spec = importlib.util.find_spec(name)
        return str(spec.origin) if spec is not None and spec.origin else None
    except Exception:
        return None


def _redact_argv(argv: list[str]) -> list[str]:
    redacted: list[str] = []
    redact_next = False
    for raw in argv:
        s = str(raw)
        if redact_next:
            redacted.append("<redacted>")
            redact_next = False
            continue
        low = s.lower()
        if "=" in s and low.startswith("-"):
            flag, _val = s.split("=", 1)
            if any(part in flag.lower() for part in SENSITIVE_ARG_PARTS):
                redacted.append(f"{flag}=<redacted>")
                continue
        if s.startswith("-") and any(part in low for part in SENSITIVE_ARG_PARTS):
            redacted.append(s)
            redact_next = True
            continue
        if s.startswith("sk-") and len(s) > 12:
            redacted.append("<redacted>")
            continue
        redacted.append(s)
    return redacted


def _source_digest(root: Path) -> str:
    h = hashlib.sha256()
    pkg = root / "rivulet"
    for py in sorted(pkg.rglob("*.py")):
        try:
            rel = py.relative_to(root).as_posix().encode("utf-8")
            h.update(rel + b"\0" + _sha256_file(py).encode("ascii") + b"\n")
        except OSError:
            continue
    return h.hexdigest()


def _build_sha(root: Path) -> tuple[str, str]:
    for env_name in ("RIVULET_BUILD_SHA", "RIVULET_BUILD_REVISION"):
        val = (os.environ.get(env_name) or "").strip()
        if val:
            return val, f"env:{env_name}"
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(root),
            encoding="utf-8", stderr=subprocess.DEVNULL, timeout=5,
        ).strip()
        if sha:
            return sha, "git rev-parse HEAD"
    except Exception:
        pass
    return _source_digest(root), "source_py_files_sha256_digest"


def brand_diagnostics() -> dict:
    """Privacy-safe brand/runtime provenance snapshot (never dumps os.environ)."""
    module_names = (
        "rivulet", "rivulet.desktop.app", "rivulet.desktop.pet",
        "rivulet.desktop.icon", "rivulet.desktop.orb",
    )
    modules = {}
    for name in module_names:
        f = _module_file(name)
        modules[name] = {"__file__": f, "file": f, "exists": bool(f and Path(f).is_file())}

    rivulet_root = EXPECTED_ROOT / "rivulet"
    rivulet_file = modules["rivulet"]["__file__"]
    app_file = modules["rivulet.desktop.app"]["__file__"]
    module_under_expected_root = bool(
        _is_under(rivulet_file, rivulet_root)
        and _is_under(app_file, rivulet_root)
        and rivulet_file is not None
        and Path(rivulet_file).resolve() == (rivulet_root / "__init__.py").resolve()
    )

    icon_info: dict[str, Any] = {
        "path": str(BRAND_ICO),
        "ico": str(BRAND_ICO),
        "png": str(BRAND_PNG),
        "sha256": "",
        "ico_sha256": "",
        "png_sha256": "",
        "mtime": None,
        "size": 0,
    }
    try:
        if BRAND_ICO.is_file():
            st = BRAND_ICO.stat()
            icon_info["mtime"] = st.st_mtime
            icon_info["size"] = st.st_size
            icon_info["ico_sha256"] = _sha256_file(BRAND_ICO)
            icon_info["sha256"] = icon_info["ico_sha256"]
        if BRAND_PNG.is_file():
            icon_info["png_sha256"] = _sha256_file(BRAND_PNG)
    except Exception as exc:
        icon_info["error"] = f"{type(exc).__name__}: {exc}"

    build_sha, build_sha_source = _build_sha(EXPECTED_ROOT)
    scripts_dir = Path(sys.executable).resolve().parent / "Scripts"
    return {
        "build_sha": build_sha,
        "build_sha_source": build_sha_source,
        "sys.executable": sys.executable,
        "python_executable": sys.executable,
        "sys.argv": _redact_argv(list(sys.argv)),
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "cwd": os.getcwd(),
        "modules": modules,
        "icon": icon_info,
        "expected_root": str(EXPECTED_ROOT),
        "module_under_expected_root": bool(module_under_expected_root),
        "entry_points": {
            "rivulet": str(scripts_dir / "rivulet.exe"),
            "rivulet-desktop": str(scripts_dir / "rivulet-desktop.exe"),
            "debug_desktop": str(EXPECTED_ROOT / "scripts" / "debug_desktop.py"),
        },
        "entry_point_path": str(sys.argv[0]) if sys.argv else "",
    }


def _sanitize_extra(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            ks = str(k)
            if any(part in ks.lower() for part in SENSITIVE_KEY_PARTS):
                out[ks] = "<redacted>"
            else:
                out[ks] = _sanitize_extra(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_extra(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def write_brand_diagnostic(event: str = "startup", extra: dict | None = None,
                           log_path: str | None = None) -> dict:
    """Append one redacted UTF-8 JSON line to brand_diagnostic.jsonl."""
    base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
    path = Path(log_path) if log_path else base / "Rivulet" / "logs" / "brand_diagnostic.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": str(event),
        "diagnostics": brand_diagnostics(),
        "extra": _sanitize_extra(extra if isinstance(extra, dict) else ({} if extra is None else {"value": extra})),
    }
    line = json.dumps(record, ensure_ascii=False, default=str)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return record
