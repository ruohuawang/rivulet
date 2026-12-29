from rivulet.cua_preferences import read_cua_preferences, save_cua_preferences
from rivulet.vision.key_policy import DEFAULT_BLOCKED_COMBOS
from rivulet.stream.context_compaction import compact_cua_messages, estimated_tokens
from rivulet.stream.runtime import StreamConfig
import pytest


def test_preferences_default_and_persistence(tmp_path):
    assert read_cua_preferences(tmp_path) == {"auto_approve": False, "max_steps": 9999,
                                             "blocked_combos": list(DEFAULT_BLOCKED_COMBOS)}
    save_cua_preferences(tmp_path, auto_approve=True, max_steps=10**20)
    assert read_cua_preferences(tmp_path) == {"auto_approve": True, "max_steps": 10**20,
                                             "blocked_combos": list(DEFAULT_BLOCKED_COMBOS)}
    with pytest.raises(ValueError):
        save_cua_preferences(tmp_path, auto_approve=False, max_steps=0)


def test_stream_has_no_artificial_200_step_cap():
    assert StreamConfig.from_config({}).max_steps == 9999
    assert StreamConfig.from_config({"stream": {"max_steps": 1000000}}).max_steps == 1000000
    assert not StreamConfig.from_config({"stream": {"reflect": True}}).reflect
    assert StreamConfig.from_config({"stream": {"verify_completion": True}}).reflect


def test_compaction_preserves_system_goal_and_latest_turn():
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    messages = [
        {"role": "system", "content": "system instructions"},
        {"role": "user", "content": [{"type": "text", "text": "original goal"}, image]},
        {"role": "assistant", "content": "click 1 2 " * 900},
        {"role": "user", "content": [{"type": "text", "text": "old observation"}, image]},
        {"role": "assistant", "content": "key enter"},
        {"role": "user", "content": [{"type": "text", "text": "latest observation"}, image]},
    ]
    result, changed = compact_cua_messages(messages, 2048)
    assert changed and result[0] == messages[0]
    assert result[1]["content"] == "original goal"
    assert "old observation" in result[2]["content"]
    assert result[-2:] == messages[-2:]
    assert estimated_tokens(result) < estimated_tokens(messages)


def test_compaction_does_not_touch_small_history():
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    assert compact_cua_messages(messages, 2048) == (messages, False)

def test_auto_approval_is_opt_in_and_revocable(tmp_path):
    from rivulet.stream.actions import ActionCommand
    from tests.fakes.desktop_session import _mapper
    from tests.fakes.desktop_session import _Env
    from tests.test_unified_cua_chat_browser import authority_env
    auth, _, _ = authority_env()
    prompts = []
    enabled = [True]
    env = _Env(tmp_path, approval_cb=lambda req: prompts.append(req) or "allow_task")
    env.executor.desktop_authority = auth
    env.executor.cua_preferences = lambda: {"auto_approve": enabled[0]}
    env.mapper = _mapper()
    click = ActionCommand("click", {"x": 10, "y": 10}, "click 10 10")
    try:
        assert env.run(click, step=1)["ok"]
        assert not prompts
        enabled[0] = False
        assert not env.run(click, step=2)["ok"]
    finally:
        env.close()
