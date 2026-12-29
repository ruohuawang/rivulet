import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel

from rivulet.core import LLMConfig
from rivulet.desktop.browser_task_runner import BrowserTaskService
from rivulet.desktop.windows.settings import SettingsWindow
from rivulet.desktop.windows.chat_window import ChatWindow
from rivulet.desktop.chat import ChatStore


def test_browser_proxy_gets_guarded_transport_without_network(tmp_path, monkeypatch):
    from tests.fakes.http import FakeSession, make_real_llm_client
    monkeypatch.setenv("RIVULET_WORKSPACE", str(tmp_path))
    monkeypatch.setattr("rivulet.stream.llm.build_stream_llm_config", lambda: (
        LLMConfig(base_url="https://example.com/v1", model="test"), "test"))
    service = BrowserTaskService(runtime=SimpleNamespace())
    session = FakeSession()
    monkeypatch.setattr("rivulet.core.LLMClient", lambda cfg, *, egress_guard:
                        make_real_llm_client(cfg, guard=egress_guard, fake_session=session))
    client = service._default_llm()
    response = client._post({"model": "test", "messages": []})
    assert response.status_code == 200
    assert len(session.calls) == 1
    assert session.calls[0]["url"] == "https://example.com/v1/chat/completions"
    assert service._browser_egress_guard.records()[-1]["state"] == "SENT"
    from rivulet.effects.egress_guard import EgressDenied
    with pytest.raises(EgressDenied):
        service._browser_egress_guard.authorize(task_id="browser-test", request_id="restricted",
            endpoint="https://example.com/v1", provider="test", payload={},
            attachments=[{"artifact_id": "local-file"}])
    assert service.close()["ok"]


def test_settings_and_conversation_menu(tmp_path):
    app = QApplication.instance() or QApplication([])
    settings = SettingsWindow(theme="light")
    settings.show()
    app.processEvents()
    headings = [label.text() for label in settings.findChildren(QLabel, "SettingsHeading")]
    assert headings == ["外观与动效", "全局唤起", "权限与数据"]
    window = ChatWindow(ChatStore(tmp_path / "chat.sqlite3"), theme="light")
    window.show()
    app.processEvents()
    assert window._conversation_menu_button.isEnabled()
    assert [a.text() for a in window._conversation_menu_button.menu().actions() if a.isEnabled() and not a.isSeparator()] == ["能力", "设置"]
    cid = window.store.create_conversation("default", "default/test")
    window._load_conversations(cid)
    assert window._conversation_menu_button.isEnabled()
    assert [a.text() for a in window._conversation_menu_button.menu().actions() if not a.isSeparator()] == [
        "重命名对话", "移动到项目", "历史版本", "删除对话", "能力", "设置"]
    window._exiting = True
    window.close()
    settings.close()
