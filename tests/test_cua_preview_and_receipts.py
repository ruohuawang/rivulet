import json
import threading
from types import SimpleNamespace

from rivulet.core import expand_inline_tool_images
from rivulet.desktop.native_adapter import compact_cua_result
from rivulet.integrations.hybrid.service import SharedCuaService


def test_compact_receipt_keeps_valid_json_and_transient_image():
    result = compact_cua_result({
        "status": "VERIFIED", "observation_token": "token", "image": "YWJj",
        "observation": {"uia_candidates": ["x" * 100000],
                        "ui_elements": [{"name": "x" * 2000}] * 80}})
    data = json.loads(result)
    assert data["observation_token"] == "token"
    assert "uia_candidates" not in data["observation"]
    assert data["observation"]["ui_elements_truncated"]
    assert len(result) < 50000 and "image" not in data
    payload = expand_inline_tool_images([
        {"role": "tool", "tool_call_id": "1", "content": result},
        {"role": "tool", "tool_call_id": "2", "content": "{}"}])
    assert [m["role"] for m in payload] == ["tool", "tool", "user"]
    assert payload[-1]["content"][-1]["image_url"]["url"] == "data:image/jpeg;base64,YWJj"
    assert "YWJj" not in str(payload[0])


def test_preview_is_scoped_and_never_published_to_observation():
    service = SharedCuaService.__new__(SharedCuaService)
    service._scope_cancelled = lambda scope: False
    service._fresh_window = lambda scope: {"hwnd": 1}
    service.authorization_for = lambda scope: SimpleNamespace(is_authorized=lambda w: False)
    calls = []
    service.provider = SimpleNamespace(observe=lambda *a, **k: calls.append(k) or
                                       SimpleNamespace(frame=SimpleNamespace(jpeg=b"test")))
    assert service.preview_window(object()) == ""
    assert not calls
    service.authorization_for = lambda scope: SimpleNamespace(is_authorized=lambda w: True)
    assert service.preview_window(object()) == "dGVzdA=="
    assert calls[0]["allow_unmasked"] is True
    assert calls[0]["include_uia"] is False


def test_verify_reports_pending_action_without_recovering_it():
    service = SharedCuaService.__new__(SharedCuaService)
    service.observe = lambda *a: SimpleNamespace(status="VERIFIED", observation={},
        route="uia", reason="", reason_code="OK", mode="semantic", capability="uia",
        token="token", frame=None)
    service._check_expectation = lambda *a, **k: True
    service._fresh_window = lambda scope: {"hwnd": 1}
    service.recovery = SimpleNamespace(unresolved=lambda *a: [SimpleNamespace(action_id="a1")])
    service._metrics = []
    result = service.verify(object(), {"window_title": "test"})
    assert result.status == "UNKNOWN"
    assert result.details["pending_action_ids"] == ["a1"]

def test_preview_dialog_lifecycle(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QApplication
    from rivulet.desktop.windows.execution_monitor import ExecutionMonitor
    import base64
    app = QApplication.instance() or QApplication([])
    monitor = ExecutionMonitor()
    requested = []
    monitor.previewRequested.connect(requested.append)
    assert monitor.preview_opt.isChecked()
    assert monitor._preview_window is None
    monitor.set_active(True)
    assert monitor._preview_window is not None
    monitor.preview_opt.setChecked(False)
    monitor.preview_opt.setChecked(True)
    assert monitor._preview_window is not None and requested == [False, True]
    image = QImage(20, 20, QImage.Format.Format_RGB32)
    image.fill(0xff123456)
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    monitor.activity({"kind": "preview", "image": base64.b64encode(bytes(buffer.data())).decode()})
    assert not monitor._preview_window._image.isNull()
    monitor.set_active(False)
    assert monitor._preview_window is None and monitor.preview_opt.isChecked()
    monitor.set_active(True)
    monitor._preview_window.close()
    assert monitor._preview_window is None and requested[-1] is False
    monitor.close()
    app.processEvents()


def test_default_preview_pauses_and_resumes_without_stealing_focus(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from rivulet.desktop.windows.execution_monitor import ExecutionMonitor
    app = QApplication.instance() or QApplication([])
    monitor = ExecutionMonitor()
    requested = []
    monitor.previewRequested.connect(requested.append)
    monitor.set_active(True)
    assert monitor._preview_window.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus
    assert monitor._preview_window.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    monitor.set_paused(True)
    assert not monitor.preview_opt.isChecked() and monitor._preview_window is None
    monitor.set_paused(False)
    assert monitor.preview_opt.isChecked() and monitor._preview_window is not None
    assert requested == [False, True]
    monitor.set_active(False)
    monitor.close()
    app.processEvents()
