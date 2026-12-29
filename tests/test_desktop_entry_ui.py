"""Regression coverage for desktop entry ownership and attachment interaction."""
import os
import subprocess
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QToolButton, QWidget

from rivulet.desktop.instance import DesktopInstance, _is_desktop_command
from rivulet.desktop.widgets.attachment_composer import AttachmentComposer, _AttachmentChip
from rivulet.desktop.widgets.command_bar import QuickCommand


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


def test_desktop_instance_activates_owner(qt_app, tmp_path):
    owner, other = DesktopInstance(tmp_path), DesktopInstance(tmp_path)
    activated = []
    try:
        assert owner.acquire()
        assert owner.listen(lambda: activated.append(True))
        assert not other.acquire()
        assert other.activate_existing()
        for _ in range(20):
            qt_app.processEvents()
            if activated:
                break
            QTest.qWait(10)
        assert activated == [True]
    finally:
        other.close()
        owner.close()
        qt_app.processEvents()
    replacement = DesktopInstance(tmp_path)
    try:
        assert replacement.acquire()
    finally:
        replacement.close()


def test_attachment_picker_and_chip(qt_app, tmp_path):
    path = tmp_path / "sample.txt"
    path.write_text("local draft", encoding="utf-8")
    host = QWidget()
    composer = AttachmentComposer(theme="light", parent=host)
    host.show()
    composer.open_dialog()
    qt_app.processEvents()
    dialog = composer._dialog
    assert dialog is not None and dialog.isVisible()
    dialog.findChild(QLineEdit, "fileNameEdit").setText(str(path))
    dialog.accept()
    qt_app.processEvents()
    assert composer._dialog is None
    assert len(composer.records()) == 1
    chip = composer.findChild(_AttachmentChip, "AttachmentChip")
    assert chip is not None
    assert "QFrame#AttachmentChip" in chip.styleSheet()
    assert len(chip.findChildren(QLabel)) == 3
    chip.findChild(QToolButton, "RemoveAttachment").click()
    assert not composer.records()
    host.close()


def test_quick_input_enter_and_attachment_enable_send(qt_app, tmp_path):
    quick = QuickCommand(theme="light")
    submitted = []
    quick.submitted.connect(submitted.append)
    quick.show()
    qt_app.processEvents()
    assert not quick._send.isEnabled()
    quick._input.setPlainText("打开浏览器")
    QTest.keyClick(quick._input, Qt.Key.Key_Return)
    assert len(submitted) == 1 and submitted[0].mode == "stream"
    quick._input.clear()
    path = tmp_path / "sample.txt"
    path.write_text("local", encoding="utf-8")
    quick._composer.add_paths([str(path)])
    assert quick._send.isEnabled()
    assert not hasattr(quick, "_mode")
    quick.close()


def test_quick_desktop_button_preserves_draft(qt_app):
    quick = QuickCommand(theme="light")
    opened = []
    quick.openDesktopRequested.connect(lambda: opened.append(True))
    quick.show()
    qt_app.processEvents()
    quick._input.setPlainText("尚未发送")
    assert quick._desktop.geometry().right() < quick._send.geometry().left()
    quick._desktop.click()
    assert opened == [True]
    assert not quick.isVisible()
    assert quick.draft().text == "尚未发送"
    quick.close()


def test_restart_handoff_between_processes(tmp_path):
    script = """
import sys
from pathlib import Path
from PySide6.QtCore import QCoreApplication
from rivulet.desktop.instance import DesktopInstance
app = QCoreApplication([])
directory = Path(sys.argv[1])
owner = DesktopInstance(directory)
assert owner.acquire()
def restart():
    (directory / 'restart-received').write_text('yes')
    app.quit()
assert owner.listen(lambda: None, restart=restart)
(directory / 'ready').write_text('yes')
app.exec()
owner.close()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    replacement = DesktopInstance(tmp_path)
    try:
        deadline = time.monotonic() + 10
        while not (tmp_path / "ready").exists() and process.poll() is None:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert (tmp_path / "ready").exists()
        assert not replacement.acquire()
        assert replacement.request_restart()
        assert replacement.wait_acquire(10)
        assert (tmp_path / "restart-received").exists()
        assert process.wait(timeout=10) == 0
    finally:
        replacement.close()
        if process.poll() is None:
            process.terminate()
        process.communicate(timeout=10)


@pytest.mark.parametrize(("image", "argv", "expected"), [
    (r"C:\Python313\pythonw.exe", ["pythonw.exe", "-m", "rivulet", "desktop"], True),
    (r"C:\Python313\python.exe", ["python.exe", r"C:\Scripts\rivulet-script.py", "desktop"], True),
    (r"C:\Python313\python.exe", ["python.exe", "-m", "rivulet", "cli"], False),
    (r"C:\Python313\python.exe", ["python.exe", "other.py", "desktop"], False),
    (r"C:\Tools\other.exe", ["other.exe", "-m", "rivulet", "desktop"], False),
])
def test_legacy_restart_command_identification(image, argv, expected):
    assert _is_desktop_command(image, argv) is expected


@pytest.mark.skipif(os.name != "nt", reason="Windows legacy process migration")
def test_restart_legacy_desktop_process(tmp_path):
    script = tmp_path / "rivulet-script.py"
    script.write_text("""
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QLocalServer
from rivulet.desktop.instance import DesktopInstance
app = QCoreApplication([])
directory = Path(__file__).parent
owner = DesktopInstance(directory)
assert owner.acquire()
server = QLocalServer()
assert server.listen(owner._name)
def activate():
    socket = server.nextPendingConnection()
    socket.disconnectFromServer()
    socket.deleteLater()
server.newConnection.connect(activate)
(directory / 'ready').write_text('yes')
app.exec()
""", encoding="utf-8")
    process = subprocess.Popen(
        [sys._base_executable, str(script), "desktop", str(Path(__file__).resolve().parents[1])],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    replacement = DesktopInstance(tmp_path)
    try:
        deadline = time.monotonic() + 10
        while not (tmp_path / "ready").exists() and process.poll() is None:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert (tmp_path / "ready").exists()
        assert replacement._lock.getLockInfo()[0] == process.pid
        assert not replacement.acquire()
        assert not replacement.request_restart()
        assert replacement.stop_legacy_owner()
        assert replacement.wait_acquire(10)
    finally:
        replacement.close()
        if process.poll() is None:
            process.terminate()
        process.communicate(timeout=10)
