"""Desktop navigation must be performed through observed CUA actions."""
from rivulet.stream.actions import parse_action_line
from rivulet.stream.runtime import parse_reflect_json
from rivulet.desktop.native_adapter import NATIVE_TOOL_DEFS


def test_no_direct_url_action_or_browser_tool():
    assert parse_action_line('open_url "https://example.com"') is None
    assert "cua_browser" not in NATIVE_TOOL_DEFS


def test_reflection_requires_real_booleans():
    assert parse_reflect_json('{"task_completed":"false","should_continue":false}')["unverified"]
    assert not parse_reflect_json('{"task_completed":false,"should_continue":true}')["unverified"]
