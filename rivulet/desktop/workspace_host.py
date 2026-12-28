"""Restricted Qt WebEngine host for the locally packaged React canvas.

This is a G1 host-validation surface, not the G2 chat workspace. It exposes no
chat, filesystem, shell, network, or model operations through its bridge.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SCHEME = "rivulet-workspace"
HOST = "workspace"
CANVAS_PREFIX = "/v3/canvas/"
ENTRY_PATH = "/v3/canvas/index.html"
ENTRY_CHOICES = {"canvas": ENTRY_PATH}
BRIDGE_VERSION = 1
# Worst-case JSON escaping of 1 MiB of control characters is ~6 MiB; the
# decoded UTF-8 length is checked separately against MAX_CLIPBOARD_WRITE_BYTES.
MAX_BRIDGE_REQUEST_BYTES = 6 * 1048576 + 4096
MAX_CLIPBOARD_WRITE_BYTES = 1048576
SANDBOX_DISABLE_ENV = "QTWEBENGINE_DISABLE_SANDBOX"
SANDBOX_FAILURE_EXIT_CODE = 3
_DIAGNOSTIC_NO_SANDBOX = False
_DIAGNOSTIC_ISOLATION_DIR: Path | None = None
_CSP = (
    "default-src 'none'; "
    "base-uri 'none'; form-action 'none'; "
    "frame-src 'none'; object-src 'none'; "
    "script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self'; font-src 'self'; connect-src 'self'; "
    "worker-src 'none'; manifest-src 'self'"
)
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


def resolve_workspace_asset_path(scheme: str, host: str, path: str, *, port: int = -1,
                                 has_query: bool = False, has_userinfo: bool = False) -> str | None:
    """Map an exact workspace-origin URL path to an allowlisted canvas asset.

    Returns a path relative to ``rivulet.canvas.static`` or ``None``. The
    downstream ``read_static`` function performs the final filename/suffix and
    traversal check as a second boundary.
    """
    if scheme.lower() != SCHEME or host.lower() != HOST or port != -1 or has_userinfo:
        return None
    if has_query or "\\" in path or "\x00" in path or "%" in path:
        return None
    if not path.startswith(CANVAS_PREFIX):
        return None
    relative = path[len(CANVAS_PREFIX):]
    if not relative or any(part in ("", ".", "..") for part in relative.split("/")):
        return None
    return relative


def is_safe_external_link_url(raw_url: str, *, is_main_frame: bool = True,
                              is_link_click: bool = True) -> bool:
    """Return True only for explicit user-clicked, main-frame http(s) URLs.

    Rejects userinfo (``https://user:pass@host``), raw or percent-encoded control
    characters/whitespace, non-http(s) schemes, backslash parser differentials,
    missing hosts, invalid ports, sub-frame navigations and non-click (script /
    redirect / form / timer) navigations. Caller passes ``QUrl.toString(FullyEncoded)``
    for Qt navigations so embedded NUL/control bytes are still rejected.
    """
    if not is_main_frame or not is_link_click:
        return False
    if not isinstance(raw_url, str) or not raw_url or len(raw_url) > 2048:
        return False
    # Check raw characters before urlsplit (which strips leading C0 controls
    # and embedded CR/LF/TAB in Python 3.12+).
    for ch in raw_url:
        code = ord(ch)
        if code <= 0x20 or code == 0x7F:
            return False
    if "\\" in raw_url:
        return False
    # Qt's QUrl(FullyEncoded) percent-encodes embedded NUL/CR/LF/TAB, so check
    # encoded C0 controls and DEL as well (e.g. %00, %09, %0A, %0D, %7F).
    if re.search(r"%(?:0[0-9A-Fa-f]|1[0-9A-Fa-f]|7[Ff])", raw_url):
        return False
    try:
        parts = urlsplit(raw_url)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https"):
            return False
        if raw_url[:len(scheme) + 3].lower() != f"{scheme}://":
            return False
        netloc_upper = parts.netloc.upper()
        if ("@" in parts.netloc or any(tok in netloc_upper for tok in
                ("%40", "%2F", "%5C", "%00", "%09", "%0D", "%0A"))
                or parts.username is not None or parts.password is not None):
            return False
        if not parts.hostname or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in parts.hostname):
            return False
        # Accessing .port validates numeric range (0..65535) and raises ValueError otherwise.
        port = parts.port
    except ValueError:
        return False
    return port != 0


def native_fallback_hint() -> str:
    """Return the native Qt fallback commands when Chromium sandbox spawn fails."""
    return (
        "原生 Qt 回退 / native Qt fallback: "
        "C:/Python313/python.exe -m rivulet.desktop.chat_window  "
        "或 C:/Python313/python.exe scripts/debug_desktop.py"
    )


def sandbox_failure_message(*, detail: str | None = None) -> str:
    """Clear failure message for Chromium OS sandbox child-process spawn failure."""
    suffix = f" ({detail})" if detail else ""
    return (
        "Chromium OS 沙箱子进程创建失败 / Chromium OS sandbox child process creation failed"
        f"{suffix}。未自动禁用沙箱（CSP 不等价于 OS 沙箱）；"
        "本会话的正式沙箱启用验收为 NOT RUN。\n" + native_fallback_hint()
    )


def is_diagnostic_no_sandbox() -> bool:
    """True only when the explicit isolated no-sandbox diagnostic was opted into.

    Qt checks ``qEnvironmentVariableIsSet("QTWEBENGINE_DISABLE_SANDBOX")``, so
    ANY ambient value (including "0" or an empty string) disables Chromium's
    OS sandbox. Treat presence of the variable as an explicit diagnostic opt-in
    so the host can never claim sandbox-enabled while Qt runs unsandboxed.
    """
    return _DIAGNOSTIC_NO_SANDBOX or SANDBOX_DISABLE_ENV in os.environ


def diagnostic_profile_dir() -> Path | None:
    return _DIAGNOSTIC_ISOLATION_DIR


def enable_isolated_no_sandbox_diagnostic(*, user_data_path: str | Path | None = None,
                                          base_dir: str | Path | None = None) -> Path:
    """EXPLICIT opt-in for isolated no-sandbox WebEngine diagnostics only.

    Never called by the default host. Requires explicit caller opt-in (CLI
    ``--diagnostic-no-sandbox`` or direct call). Forces an isolated temporary
    profile/storage directory, refuses any real user data path, prints a loud
    banner, and sets ``QTWEBENGINE_DISABLE_SANDBOX=1`` only on this path.

    No business bridge is exposed in this host: only read-only ``host.ping`` /
    ``host.info`` and the narrow text-only ``host.clipboard.writeText`` exist;
    there is no chat, filesystem, shell, network, or clipboard-read API.
    """
    global _DIAGNOSTIC_NO_SANDBOX, _DIAGNOSTIC_ISOLATION_DIR
    if user_data_path is not None:
        raise RuntimeError(
            "Refusing to load any user data path in no-sandbox diagnostic mode; "
            "use only the generated isolated temporary profile"
        )
    try:
        from PySide6.QtCore import QCoreApplication
    except ImportError:
        QCoreApplication = None
    if QCoreApplication is not None and QCoreApplication.instance() is not None:
        raise RuntimeError("enable_isolated_no_sandbox_diagnostic() must run before QApplication")
    root = Path(base_dir) if base_dir is not None else Path(tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    isolated = Path(tempfile.mkdtemp(prefix="rivulet-g1-no-sandbox-", dir=str(root)))
    for sub in ("AppData", "LocalAppData", "Config", "Cache", "Data", "Temp"):
        (isolated / sub).mkdir(parents=True, exist_ok=True)
    banner = (
        "======================================================================\n"
        "DIAGNOSTIC ONLY | CHROMIUM OS SANDBOX DISABLED\n"
        "Isolated diagnostic mode: isolated test data only, no real user data,\n"
        "no business bridge (only read-only host.ping/host.info and text-only\n"
        "host.clipboard.writeText; no chat/file/shell/network/clipboard-read).\n"
        "This is NOT formal sandbox-enabled acceptance.\n"
        f"Isolated profile/storage: {isolated}\n"
        "======================================================================"
    )
    print(banner, file=sys.stderr, flush=True)
    os.environ[SANDBOX_DISABLE_ENV] = "1"
    os.environ["HOME"] = str(isolated)
    os.environ["USERPROFILE"] = str(isolated)
    os.environ["APPDATA"] = str(isolated / "AppData")
    os.environ["LOCALAPPDATA"] = str(isolated / "LocalAppData")
    os.environ["XDG_CONFIG_HOME"] = str(isolated / "Config")
    os.environ["XDG_CACHE_HOME"] = str(isolated / "Cache")
    os.environ["XDG_DATA_HOME"] = str(isolated / "Data")
    os.environ["TEMP"] = str(isolated / "Temp")
    os.environ["TMP"] = str(isolated / "Temp")
    _DIAGNOSTIC_ISOLATION_DIR = isolated
    _DIAGNOSTIC_NO_SANDBOX = True
    return isolated


def build_content_security_policy_page(html: str, *, theme: str = "dark") -> str:
    """Inject a restrictive CSP and first-paint theme into a packaged HTML entry."""
    if theme not in ("light", "dark"):
        raise ValueError("theme must be 'light' or 'dark'")
    match = re.search(r"<head(?:\s[^>]*)?>", html, flags=re.IGNORECASE)
    if match is None:
        raise ValueError("workspace entry page has no head element")
    from rivulet.desktop.generated_design_tokens import DESIGN_TOKENS
    rules = []
    for name in ("dark", "light"):
        palette = DESIGN_TOKENS[name]
        rules.append(f'html[data-theme="{name}"] body{{background:{palette["canvas"]};'
                     f'color:{palette["text-primary"]};}}')
    initial = DESIGN_TOKENS[theme]
    rules.append(f'html:not([data-theme]) body{{background:{initial["canvas"]};'
                 f'color:{initial["text-primary"]};}}')
    injected = (
        f'<meta http-equiv="Content-Security-Policy" content="{_CSP}">'
        f'<meta name="rivulet-theme" content="{theme}">'
        f'<style>html,body{{margin:0;}}' + ''.join(rules) + '</style>'
    )
    return html[:match.end()] + injected + html[match.end():]


def _qt_clipboard_writer(text: str) -> None:
    """Default Qt text-only clipboard writer; never reads clipboard contents."""
    from PySide6.QtGui import QGuiApplication

    clipboard = QGuiApplication.clipboard()
    if clipboard is None:
        raise RuntimeError("Qt clipboard is unavailable")
    clipboard.setText(text)


def handle_bridge_request(request_json: str, *, theme: str = "dark",
                          clipboard_writer=None) -> str:
    """Handle the bridge's deliberately tiny method allowlist.

    Allowed methods: read-only ``host.ping`` / ``host.info`` (empty params) and
    ``host.clipboard.writeText`` (text-only write, no clipboard read, no file
    read/write, no exec). Callers pass ``clipboard_writer`` for tests/injection;
    the default writes text via ``QGuiApplication.clipboard().setText``.
    """
    request_id = ""
    error: dict[str, str] | None = None
    result: dict[str, Any] | None = None
    if not isinstance(request_json, str) or len(request_json.encode("utf-8", "ignore")) > MAX_BRIDGE_REQUEST_BYTES:
        error = {"code": "invalid_request", "message": "Invalid request"}
    else:
        try:
            request = json.loads(request_json)
        except (TypeError, ValueError, UnicodeError):
            request = None
        if not isinstance(request, dict) or set(request) != {"version", "requestId", "method", "params"}:
            error = {"code": "invalid_request", "message": "Invalid request"}
        else:
            candidate_id = request.get("requestId")
            if isinstance(candidate_id, str) and _REQUEST_ID.fullmatch(candidate_id):
                request_id = candidate_id
            if request.get("version") != BRIDGE_VERSION or isinstance(request.get("version"), bool):
                error = {"code": "unsupported_version", "message": "Unsupported bridge version"}
            elif not request_id or not isinstance(request.get("method"), str) or not isinstance(request.get("params"), dict):
                error = {"code": "invalid_request", "message": "Invalid request"}
            elif request["method"] == "host.ping":
                if request["params"]:
                    error = {"code": "invalid_params", "message": "Invalid parameters"}
                else:
                    result = {"pong": True}
            elif request["method"] == "host.info":
                if request["params"]:
                    error = {"code": "invalid_params", "message": "Invalid parameters"}
                else:
                    result = {"bridgeVersion": BRIDGE_VERSION, "theme": theme if theme in ("light", "dark") else "dark"}
            elif request["method"] == "host.clipboard.writeText":
                params = request["params"]
                text = params.get("text")
                if (set(params) != {"text"} or not isinstance(text, str)
                        or "\x00" in text):
                    error = {"code": "invalid_params",
                             "message": "Expected exactly one string parameter 'text' without NUL"}
                else:
                    encoded = text.encode("utf-8")
                    if len(encoded) > MAX_CLIPBOARD_WRITE_BYTES:
                        error = {"code": "payload_too_large", "message": "Clipboard text exceeds 1 MiB"}
                    else:
                        writer = clipboard_writer if clipboard_writer is not None else _qt_clipboard_writer
                        try:
                            writer(text)
                        except Exception as exc:
                            error = {"code": "clipboard_unavailable",
                                     "message": f"Clipboard write failed: {exc}"}
                        else:
                            result = {"written": True, "bytes": len(encoded)}
            else:
                error = {"code": "unknown_method", "message": "Method not allowed"}
    response: dict[str, Any] = {"requestId": request_id, "ok": error is None}
    if error is not None:
        response["error"] = error
    else:
        response["result"] = result
    return json.dumps(response, ensure_ascii=False, separators=(",", ":"))


try:
    from PySide6.QtCore import QByteArray, QBuffer, QEvent, QIODevice, QObject, Qt, QUrl, Signal, Slot
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import QApplication, QMainWindow, QWidget
    from PySide6.QtWebChannel import QWebChannel
    from PySide6.QtWebEngineCore import (
        QWebEnginePage, QWebEngineProfile, QWebEngineScript,
        QWebEngineSettings, QWebEngineUrlRequestInterceptor,
        QWebEngineUrlRequestJob, QWebEngineUrlScheme,
        QWebEngineUrlSchemeHandler,
    )
    from PySide6.QtWebEngineWidgets import QWebEngineView
except ImportError as _qt_import_error:  # Keep non-desktop CLI imports optional.
    _WEBENGINE_AVAILABLE = False
    _WEBENGINE_ERROR = _qt_import_error
else:
    _WEBENGINE_AVAILABLE = True
    _WEBENGINE_ERROR = None


_SCHEME_REGISTERED = False


def register_workspace_scheme() -> bool:
    """Register the secure local scheme; call before constructing QApplication.

    Returns False when the optional WebEngine module is not installed. Late
    registration is rejected rather than silently producing an insecure or
    partially working page.
    """
    global _SCHEME_REGISTERED
    if not _WEBENGINE_AVAILABLE:
        return False
    if _SCHEME_REGISTERED:
        return True
    from PySide6.QtCore import QCoreApplication
    if QCoreApplication.instance() is not None:
        raise RuntimeError("register_workspace_scheme() must run before QApplication")
    # Default host always runs with the Chromium OS sandbox enabled: this
    # function never mutates QTWEBENGINE_DISABLE_SANDBOX. The only no-sandbox
    # opt-in is enable_isolated_no_sandbox_diagnostic() / --diagnostic-no-sandbox.
    scheme = QWebEngineUrlScheme(SCHEME.encode("ascii"))
    scheme.setSyntax(QWebEngineUrlScheme.Syntax.HostAndPort)
    # Keep Qt's default port (-1). Setting defaultPort(0) makes Chromium crash
    # the renderer with STATUS_BREAKPOINT (0x80000003) on first document load.
    scheme.setDefaultPort(-1)
    # Only SecureScheme (secure context). Do NOT set LocalScheme: Chromium then
    # classifies the origin as local-file-like and refuses to load the bundled
    # qrc:///qtwebchannel/qwebchannel.js transport ("Not allowed to load local resource").
    scheme.setFlags(QWebEngineUrlScheme.Flag.SecureScheme)
    QWebEngineUrlScheme.registerScheme(scheme)
    _SCHEME_REGISTERED = True
    return True


def open_external_url(url) -> bool:
    """Single call site for handing an explicitly approved external URL to the OS."""
    return bool(QDesktopServices.openUrl(url))


def confirm_external_url(target_url: str, host_name: str) -> bool:
    """Show the complete destination before opening an external browser."""
    from rivulet.desktop.windows.surface_dialogs import confirm
    return confirm(None, "打开外部链接", f"域名  {host_name}\n\n{target_url}",
                   action="在浏览器中打开")


if _WEBENGINE_AVAILABLE:
    class _WorkspaceBridge(QObject):
        """Narrow bridge endpoint with a fixed method allowlist.

        Only read-only ``host.ping`` / ``host.info`` (empty params) and the
        text-only ``host.clipboard.writeText`` are allowed. Clipboard write
        requires an explicit user-initiated call from a frontend button handler;
        no clipboard read, file read/write, arbitrary exec, chat, shell, or
        network method is exposed. ``clipboard_writer`` is injectable for tests;
        ``None`` (default) uses ``QGuiApplication.clipboard().setText``.
        """

        themeChanged = Signal(str)

        def __init__(self, parent=None, *, theme: str = "dark", clipboard_writer=None):
            super().__init__(parent)
            self._theme = theme
            self._clipboard_writer = clipboard_writer

        @Slot(str, result=str)
        def request(self, request_json: str) -> str:
            return handle_bridge_request(
                request_json, theme=self._theme, clipboard_writer=self._clipboard_writer,
            )

        def set_theme(self, theme: str) -> None:
            normalized = theme if theme in ("light", "dark") else "dark"
            if normalized != self._theme:
                self._theme = normalized
                self.themeChanged.emit(normalized)


    class _WorkspaceRequestInterceptor(QWebEngineUrlRequestInterceptor):
        def interceptRequest(self, info) -> None:
            url = info.requestUrl()
            path = url.path(QUrl.ComponentFormattingOption.FullyDecoded)
            relative = resolve_workspace_asset_path(
                url.scheme(), url.host(), path,
                port=url.port(-1), has_query=url.hasQuery(),
                has_userinfo=bool(url.userName() or url.password()),
            )
            # Only workspace-origin canvas assets pass. QWebChannel's client
            # library is injected from Qt resources as a QWebEngineScript, so
            # not even qrc: URLs are requested or allowlisted over the network.
            if relative is None:
                info.block(True)


    class _WorkspaceSchemeHandler(QWebEngineUrlSchemeHandler):
        def __init__(self, parent=None, *, theme: str = "dark"):
            super().__init__(parent)
            self._theme = theme

        def set_theme(self, theme: str) -> None:
            self._theme = theme if theme in ("light", "dark") else "dark"

        def requestStarted(self, job) -> None:
            url = job.requestUrl()
            path = url.path(QUrl.ComponentFormattingOption.FullyDecoded)
            relative = resolve_workspace_asset_path(
                url.scheme(), url.host(), path,
                port=url.port(-1), has_query=url.hasQuery(),
                has_userinfo=bool(url.userName() or url.password()),
            )
            if relative is None:
                job.fail(QWebEngineUrlRequestJob.Error.RequestDenied)
                return
            try:
                from rivulet.canvas import read_static
                resource = read_static(relative)
                if resource is None:
                    job.fail(QWebEngineUrlRequestJob.Error.UrlNotFound)
                    return
                data, content_type = resource
                if relative == "index.html":
                    data = build_content_security_policy_page(
                        data.decode("utf-8"), theme=self._theme,
                    ).encode("utf-8")
                    content_type = "text/html; charset=utf-8"
                device = QBuffer(job)
                device.setData(QByteArray(data))
                device.open(QIODevice.OpenModeFlag.ReadOnly)
                job.reply(QByteArray(content_type.encode("ascii")), device)
            except (OSError, UnicodeError, ValueError):
                job.fail(QWebEngineUrlRequestJob.Error.RequestFailed)


    class _WorkspacePage(QWebEnginePage):
        # Override on the instance in tests to count/control confirmations.
        _confirm: Any = staticmethod(confirm_external_url)

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._dialog_open = False

        def acceptNavigationRequest(self, url, navigation_type, is_main_frame) -> bool:
            path = url.path(QUrl.ComponentFormattingOption.FullyDecoded)
            if resolve_workspace_asset_path(
                url.scheme(), url.host(), path,
                port=url.port(-1), has_query=url.hasQuery(),
                has_userinfo=bool(url.userName() or url.password()),
            ) is not None:
                return True
            # Check both the encoded URL and the original string representation
            # for control characters and userinfo before asking for confirmation.
            raw_encoded = url.toString(QUrl.ComponentFormattingOption.FullyEncoded)
            raw_original = url.toString()
            is_click = navigation_type == QWebEnginePage.NavigationType.NavigationTypeLinkClicked
            if (is_safe_external_link_url(raw_encoded, is_main_frame=bool(is_main_frame),
                                          is_link_click=is_click)
                    and is_safe_external_link_url(raw_original, is_main_frame=bool(is_main_frame),
                                                  is_link_click=is_click)):
                return self._open_external(url)
            return False

        def _open_external(self, url) -> bool:
            # Reentrancy guard: no stacked dialogs and no approval reuse while
            # a confirmation dialog is already open.
            if self._dialog_open:
                return False
            self._dialog_open = True
            try:
                approved = bool(self._confirm(
                    url.toString(QUrl.ComponentFormattingOption.FullyEncoded),
                    url.host(),
                ))
            finally:
                self._dialog_open = False
            if approved:
                open_external_url(url)
            # Never let the external URL load inside the workspace WebEngine.
            return False

        def createWindow(self, window_type):
            # No in-engine child windows; window.open / target=_blank never open.
            return None


    class WorkspaceHost(QMainWindow):
        """Standalone local-resource host for G1 WebEngine validation only."""

        def __init__(self, *, theme: str = "dark", parent=None,
                     entry_path: str = ENTRY_PATH):
            super().__init__(parent)
            if not _SCHEME_REGISTERED:
                raise RuntimeError("Call register_workspace_scheme() before QApplication")
            if theme not in ("light", "dark"):
                raise ValueError("theme must be 'light' or 'dark'")
            if entry_path not in ENTRY_CHOICES.values():
                raise ValueError("entry_path must be an allowlisted canvas entry")
            from rivulet.canvas import available
            if not available():
                raise FileNotFoundError("Rivulet canvas assets are not installed; install the canvas extra")
            if is_diagnostic_no_sandbox() and not _DIAGNOSTIC_NO_SANDBOX:
                # Fail closed: QTWEBENGINE_DISABLE_SANDBOX=1 in the ambient
                # environment must never silently run a non-isolated host.
                raise RuntimeError(
                    "Chromium OS sandbox is disabled in the environment without "
                    "explicit isolation. Call enable_isolated_no_sandbox_diagnostic() "
                    "before QApplication or pass --diagnostic-no-sandbox."
                )
            self.diagnostic_no_sandbox = is_diagnostic_no_sandbox()
            self.sandbox_enabled = not self.diagnostic_no_sandbox
            self.diagnostic_profile_dir = _DIAGNOSTIC_ISOLATION_DIR
            self._theme = theme
            self._entry_path = entry_path
            self.setWindowTitle("Rivulet · Workspace Host (G1 validation)")
            self.resize(1120, 760)
            self.setMinimumSize(760, 480)
            try:
                from rivulet.desktop.windows.window_chrome import install_chrome
                install_chrome(self, "host", theme)
            except Exception:  # pragma: no cover - 兼容旧控制器 / 测试环境
                pass

            self._profile = QWebEngineProfile(self)
            self._handler = _WorkspaceSchemeHandler(self._profile, theme=theme)
            self._profile.installUrlSchemeHandler(SCHEME.encode("ascii"), self._handler)
            self._interceptor = _WorkspaceRequestInterceptor(self._profile)
            self._profile.setUrlRequestInterceptor(self._interceptor)
            cookie_policy = getattr(QWebEngineProfile, "PersistentCookiesPolicy", None)
            set_cookie_policy = getattr(self._profile, "setPersistentCookiesPolicy", None)
            if cookie_policy is not None and set_cookie_policy is not None:
                set_cookie_policy(cookie_policy.NoPersistentCookies)

            self._page = _WorkspacePage(self._profile, self)
            self._configure_page()
            self._channel = QWebChannel(self._page)
            self._bridge = _WorkspaceBridge(self._channel, theme=theme)
            self._channel.registerObject("rivuletHost", self._bridge)
            self._page.setWebChannel(self._channel)
            self._install_channel_bootstrap()

            self._view = QWebEngineView(self)
            self._view.setPage(self._page)
            self.setCentralWidget(self._view)
            self._view.loadFinished.connect(self._on_load_finished)
            self._view.setUrl(QUrl(f"{SCHEME}://{HOST}{entry_path}"))

            download_requested = getattr(self._profile, "downloadRequested", None)
            if download_requested is not None:
                download_requested.connect(lambda download: download.cancel())
            permission_requested = getattr(self._page, "permissionRequested", None)
            if permission_requested is not None:
                permission_requested.connect(lambda permission: permission.deny())
            legacy_permission = getattr(self._page, "featurePermissionRequested", None)
            if legacy_permission is not None:
                legacy_permission.connect(self._deny_legacy_permission)

        def _configure_page(self) -> None:
            settings = self._page.settings()
            enabled = getattr(QWebEngineSettings, "WebAttribute", QWebEngineSettings)
            policies = {
                "JavascriptEnabled": True,
                "LocalContentCanAccessRemoteUrls": False,
                "LocalContentCanAccessFileUrls": False,
                "JavascriptCanOpenWindows": False,
                "JavascriptCanAccessClipboard": False,
                "PluginsEnabled": False,
                "FullScreenSupportEnabled": False,
                "DnsPrefetchEnabled": False,
                "LocalStorageEnabled": False,
                "HyperlinkAuditingEnabled": False,
                "ScreenCaptureEnabled": False,
                "ErrorPageEnabled": False,
            }
            for name, value in policies.items():
                attribute = getattr(enabled, name, None)
                if attribute is not None:
                    settings.setAttribute(attribute, value)

        def _install_channel_bootstrap(self) -> None:
            # Load Qt's bundled qwebchannel.js from Qt resources and inject it as
            # an engine script at DocumentCreation (before page module scripts
            # render React). This avoids cross-scheme qrc: loads (blocked from a
            # SecureScheme origin) and keeps CSP script-src 'self'.
            from PySide6.QtCore import QFile
            qfile = QFile(":/qtwebchannel/qwebchannel.js")
            if not qfile.open(QIODevice.OpenModeFlag.ReadOnly):
                raise RuntimeError("Qt WebChannel client library is missing from Qt resources")
            channel_js = bytes(qfile.readAll()).decode("utf-8")
            qfile.close()
            # Expose a synchronous facade immediately at DocumentCreation so the
            # frontend's initial isHostMode() check sees window.rivuletHost before
            # the asynchronous QWebChannel handshake finishes. Method calls are
            # forwarded verbatim to the real Python bridge object (Promise /
            # callback pass-through; nothing is answered locally).
            bootstrap_js = """(() => {
              if (window.rivuletHost && window.rivuletHost.__rivuletFacade) return;
              const themeListeners = new Set();
              let real = null;
              const facade = {
                __rivuletFacade: true,
                themeChanged: {
                  connect: (cb) => { if (typeof cb === 'function') themeListeners.add(cb); },
                  disconnect: (cb) => { themeListeners.delete(cb); }
                },
                request: function() {
                  if (!real) return undefined;
                  return real.request.apply(real, arguments);
                }
              };
              Object.defineProperty(window, 'rivuletHost', {
                value: facade, writable: false, configurable: false
              });
              if (typeof qt === 'undefined' || typeof QWebChannel === 'undefined') return;
              new QWebChannel(qt.webChannelTransport, channel => {
                const host = channel.objects.rivuletHost;
                if (!host) return;
                real = host;
                if (host.themeChanged && typeof host.themeChanged.connect === 'function') {
                  host.themeChanged.connect(theme => {
                    for (const cb of Array.from(themeListeners)) {
                      try { cb(theme); } catch (e) {}
                    }
                    window.dispatchEvent(new CustomEvent('rivulet:theme-changed', {detail: theme}));
                  });
                }
                window.dispatchEvent(new CustomEvent('rivulet:host-ready', {detail: {ready: true}}));
              });
            })();"""
            script = QWebEngineScript()
            script.setName("rivulet-workspace-channel-bootstrap")
            script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
            script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
            script.setRunsOnSubFrames(False)
            script.setSourceCode(channel_js + "\n" + bootstrap_js)
            self._page.scripts().insert(script)

        def _deny_legacy_permission(self, origin, feature) -> None:
            policy = getattr(QWebEnginePage, "PermissionPolicy", None)
            if policy is not None:
                self._page.setFeaturePermission(origin, feature, policy.PermissionDeniedByUser)

        def _on_load_finished(self, ok: bool) -> None:
            if not ok:
                self.setWindowTitle("Rivulet · Workspace Host — local assets unavailable")
            else:
                self.setWindowTitle("Rivulet · Workspace Host (G1 validation)")

        def set_theme(self, theme: str) -> None:
            if theme not in ("light", "dark"):
                raise ValueError("theme must be 'light' or 'dark'")
            self._theme = theme
            self._handler.set_theme(theme)
            self._bridge.set_theme(theme)

else:
    class WorkspaceHost:
        """Helpful failure surface when optional Qt WebEngine is unavailable."""

        def __init__(self, *, theme: str = "dark", parent=None,
                     entry_path: str = ENTRY_PATH):
            detail = f": {_WEBENGINE_ERROR}" if _WEBENGINE_ERROR else ""
            raise RuntimeError(
                "Qt WebEngine is unavailable; install the desktop extra with PySide6 Addons" + detail
            )


class _HostVerifier:
    """Drive a visible WorkspaceHost through the G1 host acceptance steps."""

    POLL_MS = 200
    TIMEOUT_S = 30

    def __init__(self, host, *, evidence_dir: Path, app):
        from PySide6.QtCore import QTimer

        self._host = host
        self._app = app
        self._evidence_dir = evidence_dir
        self._evidence_dir.mkdir(parents=True, exist_ok=True)
        self._theme = host._theme
        self._other_theme = "light" if self._theme == "dark" else "dark"
        self._stage = "initial"
        self._page_load_reported = False
        self._busy = False
        self._busy_since = 0.0
        self._load_ok: bool | None = None
        self._sandbox_failure = False
        self._sandbox_enabled = bool(getattr(host, "sandbox_enabled", not is_diagnostic_no_sandbox()))
        self._diagnostic_no_sandbox = bool(getattr(host, "diagnostic_no_sandbox", is_diagnostic_no_sandbox()))
        self._deadline = time.monotonic() + self.TIMEOUT_S
        self._checks: list[dict[str, Any]] = []
        host._view.loadFinished.connect(self._on_load_finished)
        self._timer = QTimer()
        self._timer.timeout.connect(self._poll)
        self._timer.start(self.POLL_MS)

    def _on_load_finished(self, ok: bool) -> None:
        self._load_ok = ok
        if not ok and self._sandbox_enabled:
            self._sandbox_failure = True
            message = sandbox_failure_message(detail="loadFinished=False")
            self._record("sandbox_child_spawn", False, message)
            print(f"FATAL: {message}", file=sys.stderr, flush=True)
            exit_code = self._finish()
            self._app.exit(exit_code)

    def _record(self, name: str, ok: bool, detail: Any) -> None:
        self._checks.append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            print(f"VERIFY FAIL [{name}]: {detail}", file=sys.stderr)

    def _finish(self) -> int:
        self._timer.stop()
        screenshot = self._evidence_dir / "workspace-host.png"
        self._host.grab().save(str(screenshot))
        passed = all(item["ok"] for item in self._checks) and bool(self._checks)
        report = {
            "entry": self._host._entry_path,
            "initial_theme": self._theme,
            "qt_platform": self._app.platformName(),
            "offscreen": self._app.platformName() in ("offscreen", "minimal"),
            "window_visible": self._host.isVisible(),
            "diagnostic_no_sandbox": self._diagnostic_no_sandbox,
            "sandbox_enabled": self._sandbox_enabled,
            "diagnostic_profile_dir": str(getattr(self._host, "diagnostic_profile_dir", None) or ""),
            "formal_sandbox_acceptance": bool(
                self._sandbox_enabled and not self._diagnostic_no_sandbox
                and not self._sandbox_failure and passed),
            "qtwebengine_disable_sandbox": os.environ.get(SANDBOX_DISABLE_ENV),
            "sandbox_child_spawn_failure": self._sandbox_failure,
            "native_fallback_hint": native_fallback_hint() if self._sandbox_failure else None,
            "checks": self._checks,
            "screenshot": str(screenshot),
            "screenshot_sha256": (hashlib.sha256(screenshot.read_bytes()).hexdigest()
                                  if screenshot.is_file() else None),
            "passed": passed,
        }
        (self._evidence_dir / "workspace-host-verify.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        self._host.close()
        if self._sandbox_failure:
            return SANDBOX_FAILURE_EXIT_CODE
        return 0 if report["passed"] else 1

    def _eval(self, script: str, callback) -> None:
        self._busy = True
        self._busy_since = time.monotonic()
        self._host._page.runJavaScript(script, lambda value: (setattr(self, "_busy", False), callback(value)))

    @staticmethod
    def _document_js() -> str:
        return ("JSON.stringify({"
                "theme: document.documentElement.dataset.theme || null, "
                "meta: (document.querySelector('meta[name=\"rivulet-theme\"]') || {}).content || null, "
                "background: getComputedStyle(document.body).backgroundColor, "
                "title: document.title, "
                "rootChildren: (document.getElementById('root') || {}).children ? "
                "document.getElementById('root').children.length : 0"
                "})")

    def _poll(self) -> None:
        if self._busy:
            if time.monotonic() - self._busy_since > 2.0:
                self._record("javascript_response", False, {"stage": self._stage})
                self._app.exit(self._finish())
            return
        if self._load_ok is False:
            self._record("page_load", False, {"entry": self._host._entry_path})
            self._app.exit(self._finish())
            return
        if self._load_ok is True and not self._page_load_reported:
            self._page_load_reported = True
            self._record("page_load", True, {"entry": self._host._entry_path})
        if time.monotonic() > self._deadline:
            if self._sandbox_enabled and self._load_ok is None:
                self._sandbox_failure = True
                message = sandbox_failure_message(detail="no loadFinished within timeout")
                self._record("sandbox_child_spawn", False, message)
                print(f"FATAL: {message}", file=sys.stderr, flush=True)
            else:
                self._record("timeout", False, {"stage": self._stage})
            self._app.exit(self._finish())
            return
        if self._stage == "initial":
            self._eval("JSON.stringify({ready: typeof window.rivuletHost === 'object' && "
                       "typeof window.rivuletHost.request === 'function'})", self._on_ready_js)
        elif self._stage == "ping":
            self._host._page.runJavaScript(
                "window.__vPing = null; window.rivuletHost.request(JSON.stringify({version:1,"
                "requestId:'v-ping',method:'host.ping',params:{}})).then(v => { window.__vPing = v; });")
            self._stage = "ping-poll"
        elif self._stage == "ping-poll":
            self._eval("window.__vPing", self._on_ping)
        elif self._stage == "info":
            self._host._page.runJavaScript(
                "window.__vInfo = null; window.rivuletHost.request(JSON.stringify({version:1,"
                "requestId:'v-info',method:'host.info',params:{}})).then(v => { window.__vInfo = v; });")
            self._stage = "info-poll"
        elif self._stage == "info-poll":
            self._eval("window.__vInfo", self._on_info)
        elif self._stage == "dom-initial":
            self._eval(self._document_js(), self._on_dom_initial)
        elif self._stage == "switch":
            self._host.set_theme(self._other_theme)
            self._stage = "dom-switched"
        elif self._stage == "dom-switched":
            self._eval(self._document_js(), self._on_dom_switched)
        elif self._stage == "reload":
            self._host._view.reload()
            self._stage = "reload-ready"
        elif self._stage == "reload-ready":
            self._eval("typeof window.rivuletHost === 'object' && "
                       "typeof window.rivuletHost.request === 'function'", self._on_reload_ready)
        elif self._stage == "dom-reloaded":
            self._eval(self._document_js(), self._on_dom_reloaded)
        else:
            self._app.exit(self._finish())

    def _on_ready_js(self, value) -> None:
        try:
            ready = json.loads(value or "{}").get("ready") is True
        except (TypeError, ValueError):
            ready = False
        if not ready:
            return
        self._record("bridge_ready", True, {"entry": self._host._entry_path})
        self._stage = "ping"

    def _on_ping(self, value) -> None:
        if not value:
            return
        try:
            response = json.loads(value)
        except (TypeError, ValueError):
            response = {}
        self._record("host_ping", response.get("ok") is True and response.get("result") == {"pong": True}, response)
        self._stage = "info"

    def _on_info(self, value) -> None:
        if not value:
            return
        try:
            response = json.loads(value)
        except (TypeError, ValueError):
            response = {}
        expected = {"bridgeVersion": BRIDGE_VERSION, "theme": self._theme}
        self._record("host_info", response.get("ok") is True and response.get("result") == expected, response)
        self._stage = "dom-initial"

    def _on_dom_initial(self, value) -> None:
        try:
            dom = json.loads(value or "{}")
        except (TypeError, ValueError):
            dom = {}
        ok = (dom.get("theme") == self._theme and dom.get("meta") == self._theme
              and dom.get("rootChildren", 0) > 0
              and (self._host._entry_path == ENTRY_PATH or dom.get("designLab") is True))
        self._record("initial_theme_and_entry", ok, dom)
        self._stage = "switch"

    def _on_dom_switched(self, value) -> None:
        try:
            dom = json.loads(value or "{}")
        except (TypeError, ValueError):
            dom = {}
        self._record("runtime_theme_switch", dom.get("theme") == self._other_theme, dom)
        self._stage = "reload"

    def _on_reload_ready(self, value) -> None:
        if value is not True:
            return
        self._stage = "dom-reloaded"

    def _on_dom_reloaded(self, value) -> None:
        try:
            dom = json.loads(value or "{}")
        except (TypeError, ValueError):
            dom = {}
        from rivulet.desktop.generated_design_tokens import DESIGN_TOKENS
        hex_color = DESIGN_TOKENS[self._other_theme]["canvas"].lstrip("#")
        expected_rgb = f"rgb({int(hex_color[0:2], 16)}, {int(hex_color[2:4], 16)}, {int(hex_color[4:6], 16)})"
        ok = (dom.get("theme") == self._other_theme
              and dom.get("meta") == self._other_theme
              and dom.get("background") == expected_rgb)
        self._record("reload_theme_no_flash", ok, {"expected_background": expected_rgb, "dom": dom})
        self._app.exit(self._finish())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rivulet G1 restricted WorkspaceHost")
    parser.add_argument("--entry", choices=tuple(ENTRY_CHOICES), default="canvas")
    parser.add_argument("--theme", choices=("light", "dark"), default="dark")
    parser.add_argument("--verify", action="store_true",
                        help="run automated host acceptance checks and exit")
    parser.add_argument("--evidence-dir", default=None,
                        help="directory for verification JSON and window screenshot")
    parser.add_argument("--diagnostic-no-sandbox", action="store_true",
                        help="EXPLICIT isolated diagnostic opt-in only: disables Chromium OS sandbox "
                             "with a loud banner and isolated temporary profile; NOT formal acceptance")
    args = parser.parse_args(argv)
    if args.diagnostic_no_sandbox or is_diagnostic_no_sandbox():
        # Explicit CLI flag or explicit ambient opt-in; both get the same loud
        # banner and isolated temporary profile before QApplication is created.
        enable_isolated_no_sandbox_diagnostic()
    if not register_workspace_scheme():
        print("Qt WebEngine is unavailable; install PySide6 with Addons.WebEngine", file=sys.stderr)
        return 2
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication(["rivulet-workspace-host"])
    host = WorkspaceHost(theme=args.theme, entry_path=ENTRY_CHOICES[args.entry])
    host.show()
    if not args.verify:
        # Default startup must fail clearly when the Chromium OS sandbox cannot
        # spawn child processes, never silently disable the sandbox.
        watchdog = {"load_ok": None, "failed": False}

        def _fail_sandbox(detail: str) -> None:
            if watchdog["failed"]:
                return
            watchdog["failed"] = True
            message = sandbox_failure_message(detail=detail)
            print(f"FATAL: {message}", file=sys.stderr, flush=True)
            host.close()
            app.exit(SANDBOX_FAILURE_EXIT_CODE)

        def _on_load(ok: bool) -> None:
            watchdog["load_ok"] = ok
            if not ok and host.sandbox_enabled:
                _fail_sandbox("loadFinished=False")

        host._view.loadFinished.connect(_on_load)
        QTimer.singleShot(20000, lambda: _fail_sandbox("no loadFinished within 20s")
                          if host.sandbox_enabled and watchdog["load_ok"] is None else None)
        return app.exec()
    evidence_dir = Path(args.evidence_dir) if args.evidence_dir else Path.cwd() / "g1-evidence"
    # Keep the verifier alive for the entire event loop; PySide6 signal
    # connections do not own the Python-side receiver object.
    verifier = _HostVerifier(host, evidence_dir=evidence_dir, app=app)
    exit_code = app.exec()
    del verifier
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
