import hashlib
import io
import json
import re
import urllib.error
import urllib.request
import zipfile

import pytest

from rivulet import canvas
from rivulet.canvas import manager


def make_wheel(path, extra=None, corrupt=False):
    files = {
        "index.html": b'<html><script src="/v3/canvas/assets/index-test.js"></script></html>',
        "assets/index-test.js": b"console.log('canvas')",
        "LICENSES.txt": b"test license",
        "sbom.json": b"{}",
    }
    manifest = {"available": True, "version": "rivulet-canvas/3.4",
                "files": [{"path": n, "bytes": len(b), "sha256": hashlib.sha256(b).hexdigest()}
                          for n, b in files.items()]}
    if corrupt:
        manifest["files"][0]["sha256"] = "0" * 64
    files["manifest.json"] = json.dumps(manifest).encode()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr("rivulet_canvas_assets/__init__.py", "")
        out.writestr("rivulet_canvas-3.4.0.dist-info/METADATA",
                     "Name: rivulet-canvas\nVersion: 3.4.0\n")
        for name, data in files.items():
            out.writestr(manager.PREFIX + name, data)
        for name, data in (extra or {}).items():
            out.writestr(name, data)
    return path


def test_install_serves_only_public_assets_over_real_http(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "_root", lambda: tmp_path / "installed")
    path = make_wheel(tmp_path / "canvas.whl")
    installed = manager.install(path)
    assert manager.installed_dir() == installed
    assert canvas.available()
    assert canvas.read_static("design-lab.html") is None
    assert canvas.read_static("../config.yaml") is None
    from rivulet.stream.server import StreamServer
    server = StreamServer(object(), port=0, v3_api=object()).start_background()
    try:
        with urllib.request.urlopen(server.base_url + "/v3/canvas/index.html") as response:
            assert response.status == 200
            assert "Content-Security-Policy" in response.headers
            html = response.read().decode()
        asset = re.search(r'src="([^"]+)"', html).group(1)
        with urllib.request.urlopen(server.base_url + asset) as response:
            assert response.headers.get_content_type() == "text/javascript"
            assert response.read() == b"console.log('canvas')"
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(server.base_url + "/v3/canvas/design-lab.html")
        assert err.value.code == 404
    finally:
        server.shutdown()
    assert manager.install(path) == installed


@pytest.mark.parametrize("extra", [
    {"../outside.py": "print('bad')"},
    {"rivulet_canvas_assets/__init__.py": "raise RuntimeError()"},
    {manager.PREFIX + "design-lab.html": "private"},
    {manager.PREFIX + "assets/design-lab-secret.js": "private"},
    {"rivulet_canvas_assets/other.py": "print('bad')"},
])
def test_install_rejects_code_private_assets_and_paths(tmp_path, monkeypatch, extra):
    monkeypatch.setattr(manager, "_root", lambda: tmp_path / "installed")
    path = make_wheel(tmp_path / "canvas.whl", extra=extra)
    with pytest.raises(ValueError):
        manager.install(path)
    assert manager.installed_dir() is None


def test_install_rejects_corrupt_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "_root", lambda: tmp_path / "installed")
    with pytest.raises(ValueError, match="校验"):
        manager.install(make_wheel(tmp_path / "canvas.whl", corrupt=True))
    assert manager.installed_dir() is None


def test_workbench_install_button_and_open_signal(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from rivulet.desktop.windows.v3_workbench import V3Workbench
    app = QApplication.instance() or QApplication([])
    workbench = V3Workbench(canvas_available=False)
    events = []
    workbench.canvasInstallRequested.connect(lambda: events.append("install"))
    workbench.canvasUrlInstallRequested.connect(lambda: events.append("url"))
    workbench.openCanvasRequested.connect(lambda _: events.append("open"))
    workbench._btn_install_canvas.click()
    workbench._btn_canvas_url.click()
    workbench._btn_canvas.click()
    workbench.set_canvas_available(True)
    workbench._btn_canvas.click()
    assert events == ["install", "url", "install", "open"]
    workbench.close()


@pytest.mark.parametrize("url", [
    "http://github.com/ruohuawang/rivulet/releases/download/v1.0.0/" + manager.OFFICIAL_FILENAME,
    "https://github.com.evil.example/ruohuawang/rivulet/releases/download/v1.0.0/" + manager.OFFICIAL_FILENAME,
    manager.OFFICIAL_URL + "?redirect=evil",
    manager.OFFICIAL_URL.replace("ruohuawang", "other"),
    manager.OFFICIAL_URL.replace("v1.0.0", "../v1.0.0"),
    manager.OFFICIAL_URL.replace("github.com", "github.com@127.0.0.1"),
])
def test_url_install_rejects_untrusted_source(url):
    with pytest.raises(ValueError, match="官方"):
        manager.install_url(url)


def test_url_install_verifies_redirect_and_pinned_digest(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "_root", lambda: tmp_path / "installed")
    wheel = make_wheel(tmp_path / "canvas.whl")
    data = wheel.read_bytes()
    monkeypatch.setattr(manager, "OFFICIAL_SHA256", hashlib.sha256(data).hexdigest())
    target = "https://release-assets.githubusercontent.com/asset?signature=example"
    calls = []

    class Response(io.BytesIO):
        status = 200
        headers = {"Content-Length": str(len(data))}

    class Opener:
        def open(self, request, timeout):
            calls.append(request.full_url)
            if len(calls) == 1:
                raise urllib.error.HTTPError(request.full_url, 302, "redirect",
                                             {"Location": target}, io.BytesIO())
            return Response(data)

    monkeypatch.setattr(manager, "build_opener", lambda *args: Opener())
    assert manager.install(manager.OFFICIAL_URL) == manager.installed_dir()
    assert calls == [manager.OFFICIAL_URL, target]
    monkeypatch.setattr(manager, "OFFICIAL_SHA256", "0" * 64)
    with pytest.raises(ValueError, match="SHA-256"):
        manager.install_url(manager.OFFICIAL_URL)


def test_url_install_rejects_redirect_to_localhost(monkeypatch):
    class Opener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(request.full_url, 302, "redirect",
                                         {"Location": "https://127.0.0.1/private"}, io.BytesIO())

    monkeypatch.setattr(manager, "build_opener", lambda *args: Opener())
    with pytest.raises(ValueError, match="重定向"):
        manager.install_url(manager.OFFICIAL_URL)
