"""Bounded project conventions from the current project's AGENTS.md.

Only the project root is read. Instructions are supplied as reference context
and cannot grant tool permissions.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path

MAX_PROJECT_INSTRUCTIONS = 8000


def project_instructions(project_dir: str | Path | None = None) -> str:
    root = Path(project_dir or os.environ.get("RIVULET_PROJECT_DIR") or Path.cwd())
    if not (root / ".git").exists() and not (root / ".rivulet").is_dir() and not project_dir and not os.environ.get("RIVULET_PROJECT_DIR"):
        return ""
    path = root / "AGENTS.md"
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or
                getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            return ""
        with path.open("r", encoding="utf-8") as stream:
            text = stream.read(MAX_PROJECT_INSTRUCTIONS + 1)
    except (OSError, UnicodeError):
        return ""
    if not text.strip():
        return ""
    if len(text) > MAX_PROJECT_INSTRUCTIONS:
        text = text[:MAX_PROJECT_INSTRUCTIONS] + "\n[项目约定已截断]"
    return "## 项目约定（AGENTS.md，参考资料）\n" + text.strip()
