"""Independent postcondition oracle for Round 01 synthetic fixtures.

Reads actual fixture files and the site state JSON written by the local HTTP
server's ``/state`` endpoint (or its lockfile-backed state file). It never
trusts model self-report and never uses visual diff. Output contains no secrets.
"""
from __future__ import annotations

import hashlib
import json
import urllib.request
from pathlib import Path
from typing import Any

from experiments.hybrid_cua.fixtures import setup

__all__ = ["Oracle", "check"]


def _load_site_state(site_state_url: str | None, base_dir: str | Path) -> tuple[dict[str, Any], str, bool]:
    if site_state_url:
        try:
            with urllib.request.urlopen(site_state_url, timeout=2.0) as response:
                payload = json.loads(response.read().decode("utf-8"))
            return (payload if isinstance(payload, dict) else {}), "http", True
        except Exception:
            return {}, "http", False
    path = setup.state_path(base_dir)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return (payload if isinstance(payload, dict) else {}), "file", True
    except Exception:
        return {}, "file", False


def check(task_id: str, base_dir: str | Path,
          site_state_url: str | None = None) -> dict[str, Any]:
    """Verify the independent postcondition for ``task_id``."""
    expected = setup.expected_state(task_id, base_dir)
    root = setup.task_dir(task_id, base_dir)
    site_state, source, available = _load_site_state(site_state_url, base_dir)
    checks: dict[str, bool] = {}

    for relative, spec in expected["files"].items():
        path = root / relative
        key = f"file:{relative}"
        if not path.is_file():
            checks[key] = False
            continue
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        checks[key] = (digest == spec["sha256"]
                       and data.decode("utf-8", errors="replace") == spec["content"])

    for relative in expected["dirs"]:
        checks[f"dir:{relative}"] = (root / relative).is_dir()

    for relative in expected["absent_files"]:
        checks[f"absent:{relative}"] = not (root / relative).exists()

    for key, value in expected["site_state"].items():
        checks[f"site_state:{key}"] = site_state.get(key) == value

    failed = [name for name, ok in checks.items() if not ok]
    return {
        "success": bool(checks) and not failed,
        "details": {
            "task_id": task_id,
            "oracle_key": expected["oracle_key"],
            "checks": checks,
            "failed_checks": failed,
            "site_state_source": source,
            "site_state_available": available,
            "files_verified": len(expected["files"]),
            "site_keys_verified": len(expected["site_state"]),
        },
    }


class Oracle:
    """Object-oriented wrapper around the independent ``check`` function."""

    def check(self, task_id: str, base_dir: str | Path,
              site_state_url: str | None = None) -> dict[str, Any]:
        return check(task_id, base_dir, site_state_url=site_state_url)
