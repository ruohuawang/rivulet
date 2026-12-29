"""Install a trusted Canvas wheel as data only, including in frozen builds."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from rivulet.paths import user_config_dir

VERSION = "3.4.0"
PREFIX = "rivulet_canvas_assets/static/"
MAX_BYTES = 5 * 1024 * 1024
MAX_WHEEL_BYTES = 10 * 1024 * 1024
OFFICIAL_FILENAME = "rivulet_canvas-3.4.0-py3-none-any.whl"
OFFICIAL_SHA256 = "830f5d99a27cecdfc289bb89d404f007476f33848fac25913241a3314f689636"
OFFICIAL_URL = (
    "https://github.com/ruohuawang/rivulet/releases/download/v1.0.0/" + OFFICIAL_FILENAME
)
_RELEASE_URL = re.compile(
    r"https://github\.com/ruohuawang/rivulet/releases/download/"
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}/" + re.escape(OFFICIAL_FILENAME) + r"\Z")
_CDN_HOSTS = frozenset(("release-assets.githubusercontent.com", "objects.githubusercontent.com"))
_ASSET = re.compile(r"assets/[A-Za-z0-9_-]+\.(?:js|css|svg|png|woff2|json)\Z")
_ROOT_FILES = {"index.html", "manifest.json", "LICENSES.txt", "sbom.json"}
_DIST = f"rivulet_canvas-{VERSION}.dist-info/"


def _root() -> Path:
    return user_config_dir() / "extensions" / "canvas"


def _safe_name(name: str) -> bool:
    return (name in _ROOT_FILES or bool(_ASSET.fullmatch(name))) and "design-lab" not in name.lower()


def _validate(files: dict[str, bytes]) -> None:
    if not {"index.html", "manifest.json"}.issubset(files):
        raise ValueError("画布缺少入口或清单")
    if sum(map(len, files.values())) > MAX_BYTES or any(not _safe_name(n) for n in files):
        raise ValueError("画布包含不允许的资源或超出大小限制")
    try:
        manifest = json.loads(files["manifest.json"])
        if manifest["version"] != "rivulet-canvas/3.4" or not manifest["available"]:
            raise ValueError("画布版本不兼容")
        entries = manifest["files"]
        listed = {e["path"]: e for e in entries}
        if len(listed) != len(entries) or set(listed) != set(files) - {"manifest.json"}:
            raise ValueError("画布清单与资源不一致")
        for name, entry in listed.items():
            data = files[name]
            if len(data) != entry["bytes"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise ValueError("画布资源校验失败")
        html = files["index.html"].decode("utf-8")
        if "design-lab" in html.lower():
            raise ValueError("画布入口包含私有资源")
        for ref in re.findall(r'(?:src|href)="(/v3/canvas/[^"]+)"', html):
            if ref.removeprefix("/v3/canvas/") not in files:
                raise ValueError("画布入口引用了缺失资源")
    except (KeyError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("画布清单格式无效") from exc


def read_wheel(path: Path) -> dict[str, bytes]:
    """Read only known static files; never import or execute wheel contents."""
    if path.stat().st_size > MAX_WHEEL_BYTES:
        raise ValueError("画布安装包过大")
    files: dict[str, bytes] = {}
    seen: set[str] = set()
    with zipfile.ZipFile(path) as wheel:
        infos = wheel.infolist()
        if len(infos) > 100 or sum(i.file_size for i in infos) > MAX_WHEEL_BYTES:
            raise ValueError("画布安装包内容过大")
        metadata = None
        for item in infos:
            name = item.filename
            if name in seen or "\\" in name or name.startswith("/") or ".." in PurePosixPath(name).parts:
                raise ValueError("画布安装包路径无效")
            seen.add(name)
            if item.is_dir() or ((item.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError("画布安装包包含不允许的条目")
            if name.startswith(PREFIX):
                rel = name[len(PREFIX):]
                if not _safe_name(rel):
                    raise ValueError("画布安装包包含不允许的资源")
                files[rel] = wheel.read(item)
            elif name == "rivulet_canvas_assets/__init__.py":
                if wheel.read(item).strip():
                    raise ValueError("画布安装包包含代码")
            elif name in {_DIST + n for n in ("METADATA", "WHEEL", "RECORD", "top_level.txt")}:
                if name == _DIST + "METADATA":
                    metadata = wheel.read(item).decode("utf-8")
            else:
                raise ValueError("画布安装包包含未知文件")
    if not metadata or f"Name: rivulet-canvas\n" not in metadata or f"Version: {VERSION}\n" not in metadata:
        raise ValueError("画布安装包名称或版本不匹配")
    _validate(files)
    return files


def install(path: str | Path) -> Path:
    if isinstance(path, str) and path.lower().startswith(("http://", "https://")):
        return install_url(path)
    files = read_wheel(Path(path).expanduser())
    digest = hashlib.sha256()
    for name, data in sorted(files.items()):
        digest.update(name.encode("utf-8") + b"\0" + hashlib.sha256(data).digest())
    key = digest.hexdigest()
    root = _root()
    root.mkdir(parents=True, exist_ok=True)
    target = root / key
    if not target.exists():
        staging = Path(tempfile.mkdtemp(prefix="install-", dir=root))
        try:
            for name, data in files.items():
                dest = staging.joinpath(*PurePosixPath(name).parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            os.rename(staging, target)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
    # Replace only the small pointer. Existing installations remain usable if
    # installation is interrupted or a different process has files open.
    fd, tmp = tempfile.mkstemp(prefix="active-", suffix=".json", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump({"digest": key, "version": VERSION}, out)
        os.replace(tmp, root / "active.json")
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return target


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _safe_download_redirect(url: str) -> bool:
    if len(url) > 8192 or any(ord(c) <= 0x20 or ord(c) == 0x7f for c in url):
        return False
    try:
        u = urlsplit(url)
        return (u.scheme == "https" and u.hostname in _CDN_HOSTS
                and u.username is None and u.password is None
                and u.port in (None, 443) and not u.fragment)
    except ValueError:
        return False


def install_url(url: str) -> Path:
    """Download the pinned official release asset, checking every redirect."""
    if not isinstance(url, str) or not _RELEASE_URL.fullmatch(url):
        raise ValueError("仅支持官方 GitHub Rivulet Canvas 发布链接")
    opener = build_opener(_NoRedirect())
    current = url
    with tempfile.TemporaryDirectory(prefix="rivulet-canvas-") as tmp:
        path = Path(tmp) / OFFICIAL_FILENAME
        for _ in range(4):
            try:
                request = Request(current, headers={"User-Agent": "Rivulet-Canvas-Installer/1.0"})
                with opener.open(request, timeout=30) as response:
                    if response.status != 200:
                        raise ValueError("画布下载响应无效")
                    length = response.headers.get("Content-Length")
                    if length is not None and (not length.isdecimal() or int(length) > MAX_WHEEL_BYTES):
                        raise ValueError("画布安装包过大或长度无效")
                    digest = hashlib.sha256()
                    size = 0
                    with path.open("wb") as out:
                        while chunk := response.read(64 * 1024):
                            size += len(chunk)
                            if size > MAX_WHEEL_BYTES:
                                raise ValueError("画布安装包过大")
                            digest.update(chunk)
                            out.write(chunk)
                    if length is not None and size != int(length):
                        raise ValueError("画布下载不完整")
                    if digest.hexdigest() != OFFICIAL_SHA256:
                        raise ValueError("官方画布 SHA-256 校验失败")
                    return install(path)
            except HTTPError as exc:
                try:
                    if exc.code not in (301, 302, 303, 307, 308):
                        raise ValueError(f"画布下载失败（HTTP {exc.code}）") from None
                    location = exc.headers.get("Location", "")
                    target = urljoin(current, location)
                    if not location or not _safe_download_redirect(target):
                        raise ValueError("画布下载重定向地址不受信任") from None
                    current = target
                finally:
                    exc.close()
            except URLError:
                raise ValueError("无法连接 GitHub 下载画布") from None
        raise ValueError("画布下载重定向次数过多")


def installed_dir() -> Path | None:
    try:
        info = json.loads((_root() / "active.json").read_text(encoding="utf-8"))
        key = info["digest"]
        if info.get("version") != VERSION or not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
            return None
        path = _root() / key
        return path if (path / "index.html").is_file() else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="rivulet canvas")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("install").add_argument("wheel")
    sub.add_parser("status")
    args = parser.parse_args(argv)
    try:
        if args.action == "install":
            print(install(args.wheel))
        else:
            print(installed_dir() or "未安装外部画布")
        return 0
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"画布安装失败：{exc}\n")
