from __future__ import annotations

import hashlib

import pytest
import yaml

from rivulet.conf import config_digest, read_cfg_file, save_cfg
from rivulet.desktop.chat import model_config
from rivulet.desktop.model_profiles import save_model_profile


def test_display_name_does_not_change_request_model(tmp_path):
    from rivulet.desktop.chat import available_models

    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"llm": {"models": {"deepseek": {
        "model": "deepseek-flash", "base_url": "https://example.com/v1"}}}}), encoding="utf-8")
    save_model_profile(path, "default", "deepseek", {"display_name": "deepseek-v4.1-flash-1214"},
                       expected_digest=config_digest(path))
    cfg = read_cfg_file(path)
    assert available_models(cfg) == [("default/deepseek", "deepseek-v4.1-flash-1214")]
    assert model_config("default/deepseek", cfg).model == "deepseek-flash"


def test_default_inner_and_env_model_resolution(monkeypatch):
    cfg = {"llm": {"mode": "default", "model": "d", "models": {
        "d": {"base_url": "https://example.com/v1", "api_key": "file-key", "model": "file-model"},
        "env": {"base_url": "https://env.example/v1", "api_key": "env-key", "model": "env-model"},
    }}, "llm-inner": {"models": {"i": {"api_base": "https://inner.example/v1/chat/completions",
        "api-key": "inner-key", "model_name": "inner-model", "token": True,
        "verify_ssl": True, "headers": {"X-Test": "one"}}}}}
    monkeypatch.setenv("RIVULET_API_KEY", "should-not-override-explicit-selection")
    assert model_config("default/d", cfg).model == "file-model"
    assert model_config("default/env", cfg).model == "env-model"
    inner = model_config("inner/i", cfg)
    assert inner.model == "inner-model" and inner.token_auth and inner.verify_ssl
    assert inner.extra_headers == {"X-Test": "one"}


def test_profile_save_preserves_unknown_fields_and_rejects_stale_editor(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"llm": {"models": {"d": {"model": "old",
                                                             "base_url": "https://example.com/v1",
                                                             "api_key": "keep", "custom": 3}}},
                                    "unknown": {"field": 7}}), encoding="utf-8")
    digest = config_digest(path)
    save_model_profile(path, "default", "d", {"model": "new", "base_url": "https://example.com/v1"},
                       expected_digest=digest)
    cfg = read_cfg_file(path)
    assert cfg["unknown"]["field"] == 7
    assert cfg["llm"]["models"]["d"]["custom"] == 3
    assert cfg["llm"]["models"]["d"]["api_key"] == "keep"
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="已变化"):
        save_model_profile(path, "default", "d", {"model": "stale"}, expected_digest=digest)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    with pytest.raises(ValueError, match="已存在"):
        save_model_profile(path, "default", "d", {"model": "duplicate"},
                           expected_digest=config_digest(path), create=True)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_invalid_yaml_and_replace_failure_leave_original_file(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("llm: [broken\n", encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="YAML"):
        read_cfg_file(path)
    assert path.read_bytes() == before
    path.write_text("llm: {}\n", encoding="utf-8")
    before = path.read_bytes()
    monkeypatch.setattr("rivulet.conf.os.replace", lambda *args: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(PermissionError):
        save_cfg({"llm": {"mode": "inner"}}, path)
    assert path.read_bytes() == before


def test_plain_chat_passes_through_real_egress_guard_without_sending(tmp_path, monkeypatch):
    from rivulet.desktop import chat
    from rivulet.effects.egress_guard import EgressDenied, EgressGuard

    cfg = {"llm": {"models": {"d": {"model": "fake", "base_url": "https://example.com/v1",
                                   "api_key": "test-only"}}}}
    monkeypatch.setattr(chat, "load_cfg", lambda: cfg)
    seen = []

    class DeniedModel:
        def __init__(self, *, llm_config, egress_guard):
            assert isinstance(egress_guard, EgressGuard)
            seen.append(egress_guard)

        def stream(self, messages, on_token=None, interrupt_event=None):
            # An invalid endpoint is rejected before any transport is created.
            seen[0].authorize(task_id="chat", request_id="r", endpoint="invalid",
                              provider="fake", payload={"messages": messages})

    monkeypatch.setattr(chat, "StreamLLM", DeniedModel)
    store = chat.ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "default/d")
    service = chat.ChatService(store)
    with pytest.raises(EgressDenied):
        service.reply(cid, "hello", "default/d")
    assert store.requests(cid)[0]["status"] == "failed"
