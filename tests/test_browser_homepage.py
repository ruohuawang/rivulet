from unittest.mock import patch

import pytest

from rivulet.stream.actions import CoordMapper, parse_action_line
from rivulet.stream.browser_launch import requested_homepage, validated_browser_url
from rivulet.stream.executor import ActionExecutor
from rivulet.stream.runtime import parse_reflect_json


def test_requested_homepage_is_narrow():
    assert requested_homepage("打开浏览器，进入huggingface") == "https://huggingface.co"
    assert requested_homepage("请打开浏览器，访问 https://example.com") == "https://example.com"
    assert requested_homepage("打开浏览器，进入huggingface，然后搜索模型") is None
    assert requested_homepage("不要打开浏览器，进入huggingface") is None


@pytest.mark.parametrize("url", [
    "file:///C:/Windows", "javascript:alert(1)", "http://127.0.0.1",
    "https://localhost", "https://example.com@evil.com", "https://huggingface.evil.com",
    "https://huggingface.co/private", "https://huggingface.co:1234",
])
def test_unrequested_or_unsafe_urls_are_rejected(url):
    assert validated_browser_url(url, "打开浏览器，进入huggingface") is None


def test_open_url_dispatch_reports_request_not_page_completion():
    cmd = parse_action_line('open_url "https://huggingface.co"')
    mapper = CoordMapper(100, 100, 100, 100)
    with patch("rivulet.stream.browser_launch.open_browser_url", return_value=True) as launch:
        result = ActionExecutor().execute(cmd, mapper)
    launch.assert_called_once_with("https://huggingface.co")
    assert result["ok"] and "确认" in result["detail"]
    with patch("rivulet.stream.browser_launch.open_browser_url", return_value=False):
        assert not ActionExecutor().execute(cmd, mapper)["ok"]


def test_reflection_requires_real_booleans():
    assert parse_reflect_json('{"task_completed":"false","should_continue":false}')["unverified"]
    assert not parse_reflect_json('{"task_completed":false,"should_continue":true}')["unverified"]
