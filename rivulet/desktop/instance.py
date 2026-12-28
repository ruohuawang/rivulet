"""Per-user desktop instance ownership and activation."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import socket as host_socket
import time

from PySide6.QtCore import QLockFile, QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket


def _is_desktop_command(image: str, argv: list[str]) -> bool:
    """Recognize only Rivulet's desktop entry points in a Windows process."""
    from pathlib import PureWindowsPath

    executable = PureWindowsPath(image).name.casefold()
    if executable == "rivulet-desktop.exe":
        return True
    if executable == "rivulet.exe":
        return len(argv) > 1 and argv[1].casefold() == "desktop"
    if not re.fullmatch(r"pythonw?(?:\d+(?:\.\d+)*)?\.exe", executable):
        return False
    args = argv[1:]
    if len(args) >= 3 and args[0] == "-m":
        return args[1].casefold() in ("rivulet", "rivulet.__main__") and args[2].casefold() == "desktop"
    return (len(args) >= 2
            and PureWindowsPath(args[0]).name.casefold() in ("rivulet.exe", "rivulet-script.py")
            and args[1].casefold() == "desktop")


def _stop_verified_windows_desktop(pid: int, lock: QLockFile) -> bool:
    """Legacy migration only. Hold the process handle across verification and termination."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes
    import subprocess

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    handle = kernel.OpenProcess(0x0001 | 0x1000 | 0x100000, False, pid)
    if not handle:
        return False
    try:
        size = wintypes.DWORD(32768)
        image = ctypes.create_unicode_buffer(size.value)
        if not kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(size)):
            return False
        # CIM supplies the command line. A retained handle prevents PID reuse from
        # redirecting termination to a different process during this check.
        command = (
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            f"(Get-CimInstance Win32_Process -Filter 'ProcessId = {int(pid)}').CommandLine"
        )
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True, encoding="utf-8", timeout=8,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode or not result.stdout.strip():
            return False
        shell = ctypes.WinDLL("shell32", use_last_error=True)
        shell.CommandLineToArgvW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
        shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
        kernel.LocalFree.argtypes = (wintypes.HLOCAL,)
        kernel.LocalFree.restype = wintypes.HLOCAL
        count = ctypes.c_int()
        parsed = shell.CommandLineToArgvW(result.stdout.strip(), ctypes.byref(count))
        if not parsed:
            return False
        try:
            argv = [parsed[i] for i in range(count.value)]
        finally:
            kernel.LocalFree(ctypes.cast(parsed, wintypes.HLOCAL))
        current_pid, _, _ = lock.getLockInfo()
        if current_pid != pid or not _is_desktop_command(image.value, argv):
            return False
        if kernel.WaitForSingleObject(handle, 0) != 0x102:
            return False
        return bool(kernel.TerminateProcess(handle, 0))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    finally:
        kernel.CloseHandle(handle)


class DesktopInstance:
    """Keep the lock for the GUI lifetime. Repeated launches activate its window."""

    def __init__(self, directory: Path | None = None):
        if directory is None and os.environ.get("RIVULET_INSTANCE_DIR"):
            directory = Path(os.environ["RIVULET_INSTANCE_DIR"])
        if directory is None:
            base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
            directory = base / "rivulet"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory.resolve() / "desktop-instance.lock"
        self._lock = QLockFile(str(path))
        self._lock.setStaleLockTime(0)
        self._name = "rivulet-desktop-" + hashlib.sha256(
            os.path.normcase(str(path)).encode("utf-8")).hexdigest()[:24]
        self._server = None
        self._owned = False
        self._legacy_owner = False

    def acquire(self) -> bool:
        self._owned = self._lock.tryLock(0)
        return self._owned

    def activate_existing(self) -> bool:
        # The owner may still be constructing its windows during startup.
        for _ in range(12):
            socket = QLocalSocket()
            socket.connectToServer(self._name)
            if socket.waitForConnected(150):
                socket.disconnectFromServer()
                return True
            socket.abort()
            time.sleep(0.1)
        return False

    def request_restart(self, timeout_ms: int = 3000) -> bool:
        """Ask the owner to exit gracefully. Older owners cannot acknowledge this."""
        self._legacy_owner = False
        socket = QLocalSocket()
        socket.connectToServer(self._name)
        if not socket.waitForConnected(timeout_ms):
            return False
        socket.write(b"restart-v1\n")
        socket.flush()
        if not socket.bytesAvailable() and not socket.waitForReadyRead(timeout_ms):
            # The old activation server closes the connection without replying.
            self._legacy_owner = socket.state() == QLocalSocket.LocalSocketState.UnconnectedState
            socket.abort()
            return False
        reply = bytes(socket.readAll())
        self._legacy_owner = not reply and socket.state() == QLocalSocket.LocalSocketState.UnconnectedState
        socket.disconnectFromServer()
        return reply.startswith(b"accepted-v1\n")

    def stop_legacy_owner(self) -> bool:
        """Stop a verified pre-restart-protocol Windows GUI after its server closed the connection."""
        if os.name != "nt" or not self._legacy_owner:
            return False
        pid, host, _ = self._lock.getLockInfo()
        if not pid or pid == os.getpid() or host.casefold() != host_socket.gethostname().casefold():
            return False
        return _stop_verified_windows_desktop(pid, self._lock)

    def wait_acquire(self, timeout_s: float = 20.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.acquire():
                return True
            time.sleep(0.1)
        return False

    def listen(self, activate, restart=None) -> bool:
        if not self._owned:
            return False
        server = QLocalServer()
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        QLocalServer.removeServer(self._name)
        if not server.listen(self._name):
            return False

        def connected():
            while server.hasPendingConnections():
                socket = server.nextPendingConnection()
                if socket is None:
                    continue

                def read_request(sock=socket, handled=None):
                    if sock.property("handled") or not sock.canReadLine():
                        return
                    sock.setProperty("handled", True)
                    request = bytes(sock.readLine()).strip()
                    if request == b"restart-v1" and restart is not None:
                        sock.write(b"accepted-v1\n")
                        sock.flush()
                        sock.disconnectFromServer()
                        QTimer.singleShot(0, restart)
                    else:
                        sock.disconnectFromServer()
                        activate()

                def disconnected(sock=socket):
                    if not sock.property("handled"):
                        # Legacy clients connect and disconnect without a message.
                        activate()
                    sock.deleteLater()

                socket.readyRead.connect(read_request)
                socket.disconnected.connect(disconnected)
                read_request()

        server.newConnection.connect(connected)
        self._server = server
        return True

    def close(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server.deleteLater()
            self._server = None
        if self._owned:
            self._lock.unlock()
            self._owned = False
