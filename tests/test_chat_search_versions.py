from __future__ import annotations

import pytest

from rivulet.core import LLMResponse
from rivulet.desktop.chat import ChatService, ChatStore


def test_search_is_project_scoped_and_regeneration_selects_one_version(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    p1 = store.create_project("same")
    p2 = store.create_project("same")
    c1 = store.create_conversation(p1, "default/fake")
    c2 = store.create_conversation(p2, "default/fake")
    answers = iter(["first answer", "new answer", "private answer", "follow answer"])
    seen = []

    class Fake:
        model_label = "fake-model"

        def stream(self, messages, on_token=None, interrupt_event=None):
            seen.append(messages)
            return LLMResponse(content=next(answers), stop_reason="stop",
                               usage={"prompt_tokens": 3, "completion_tokens": 4})

    service = ChatService(store, client_factory=lambda _: Fake())
    service.reply(c1, "中文关键词", "default/fake")
    user_id = store.last_user_message_id(c1)
    assert service.regenerate(c1, user_id, "default/fake") == "new answer"
    service.reply(c2, "中文关键词", "default/fake")
    assert store.history(c1) == [("user", "中文关键词"), ("assistant", "new answer")]
    assert len(store.requests(c1)) == 2
    assert sum(r["selected"] for r in store.requests(c1)) == 1
    assert store.requests(c1)[-1]["resolved_model"] == "fake-model"
    assert store.search(p1, "关键词") == [(c1, "中文关键词", "default/fake")]
    assert store.search(p1, "private") == []
    assert store.search(p2, "private") == [(c2, "中文关键词", "default/fake")]
    service.reply(c1, "follow-up", "default/fake")
    assert seen[-1] == [
        {"role": "user", "content": "中文关键词"},
        {"role": "assistant", "content": "new answer"},
        {"role": "user", "content": "follow-up"},
    ]
    with pytest.raises(ValueError, match="后续消息"):
        store.begin_request(c1, "", "default/fake", user_message_id=user_id)


def test_regenerate_forbids_rewriting_earlier_turn(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "default/fake")
    rid1, uid1 = store.begin_request(cid, "one", "default/fake")
    store.finish_request(rid1, "completed", "answer one")
    rid2, _ = store.begin_request(cid, "two", "default/fake")
    store.finish_request(rid2, "completed", "answer two")
    with pytest.raises(ValueError, match="后续消息"):
        store.begin_request(cid, "", "default/fake", user_message_id=uid1, regenerate=True)
