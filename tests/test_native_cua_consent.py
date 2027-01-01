from rivulet.cua_preferences import save_cua_preferences
from rivulet.desktop import native_composition
from rivulet.integrations import dsh_background
from rivulet.integrations.hybrid.contracts import ObservationMetrics, UnifiedReceipt


def test_native_control_uses_live_cua_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("RIVULET_WORKSPACE", str(tmp_path))
    prompts = []
    monkeypatch.setattr(dsh_background, "_prompt_desktop_consent",
                        lambda window, purpose: prompts.append(purpose) or False)
    save_cua_preferences(tmp_path, auto_approve=True, max_steps=9999)
    assert native_composition.native_control_consent({"hwnd": 1}, "control")
    assert prompts == []
    assert not native_composition.native_control_consent({"hwnd": 1}, "record")
    assert prompts == ["record"]
    save_cua_preferences(tmp_path, auto_approve=False, max_steps=9999)
    assert not native_composition.native_control_consent({"hwnd": 1}, "control")
    assert prompts == ["record", "control"]


def test_receipt_serializes_redacted_metric_snapshots():
    metrics = ObservationMetrics(total_ms=12, route="uia")
    assert UnifiedReceipt(metrics=metrics).to_dict()["metrics"]["total_ms"] == 12
    snapshot = metrics.to_log_dict()
    assert UnifiedReceipt(metrics=snapshot).to_dict()["metrics"] == snapshot
