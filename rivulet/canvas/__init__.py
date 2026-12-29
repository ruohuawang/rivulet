"""Rivulet 可选 React Flow 画布包（第12章）。

运行时通过 importlib.resources 发现 ``static/`` 构建产物；本模块缺失或静态资源
未安装时不影响 Daemon / Qt / CLI。静态资源路径严格白名单，禁止目录遍历。
"""
from __future__ import annotations

import hashlib
import mimetypes
from pathlib import Path
from typing import Dict, Optional, Tuple

_PKG = Path(__file__).resolve().parent
STATIC_DIR = _PKG / "static"
ALLOWED_SUFFIXES = frozenset((".html", ".js", ".css", ".svg", ".png", ".woff2", ".json", ".txt"))
ALLOWED_NAMES = frozenset((
    "index.html", "manifest.json", "sbom.json", "LICENSES.txt",
))


def static_dir() -> Path:
    """Resolve the active user-installed data bundle on every request."""
    from rivulet.canvas.manager import installed_dir
    return installed_dir() or STATIC_DIR


def available() -> bool:
    return (static_dir() / "index.html").is_file()


def _safe_rel(rel: str) -> Optional[Path]:
    """白名单路径解析；返回相对 static 的路径或 None（拒绝）。"""
    s = str(rel or "").lstrip("/")
    if not s or ".." in s or "\\" in s or "\x00" in s or "%2e" in s.lower():
        return None
    parts = Path(s).parts
    if len(parts) > 4:
        return None
    for p in parts:
        if p.startswith(".") or "/" in p:
            return None
    target = static_dir().joinpath(*parts)
    if not target.is_file():
        return None
    if s in ALLOWED_NAMES:
        return target
    if parts[0] == "assets" and target.suffix.lower() in ALLOWED_SUFFIXES:
        return target
    return None


def read_static(rel: str) -> Optional[Tuple[bytes, str]]:
    p = _safe_rel(rel)
    if p is None:
        return None
    ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    if p.suffix.lower() == ".js":
        ctype = "text/javascript; charset=utf-8"
    elif p.suffix.lower() == ".css":
        ctype = "text/css; charset=utf-8"
    elif p.suffix.lower() == ".svg":
        ctype = "image/svg+xml"
    return p.read_bytes(), ctype


def manifest() -> Dict[str, object]:
    """SHA256 清单与包体大小（第12章）。"""
    files = []
    total = 0
    root = static_dir()
    if root.is_dir():
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if _safe_rel(rel) is None:
                continue
            data = p.read_bytes()
            total += len(data)
            files.append({"path": rel, "bytes": len(data),
                          "sha256": hashlib.sha256(data).hexdigest()})
    return {"available": available(), "version": "rivulet-canvas/3.4",
            "files": files, "total_bytes": total}
