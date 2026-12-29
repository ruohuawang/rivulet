"""Open a user-requested public website in the default browser."""
from __future__ import annotations

import ipaddress
import ntpath
import re
import webbrowser
from urllib.parse import urlsplit


def browser_focus_error(cmd, goal, snapshot):
    """Check the foreground already inspected by the desktop authority."""
    if not snapshot or not isinstance(snapshot[0], tuple):
        return ""
    from rivulet.vision.act import detect_browser_task_goal
    if not detect_browser_task_goal(goal)["is_browser_task"]:
        return ""
    exe = ntpath.basename(snapshot[0][1]).lower()
    if exe in {"codex.exe", "rivulet.exe", "chatgpt.exe"}:
        if cmd.name == "type" or cmd.args.get("keys", "").lower() in {"ctrl+a", "backspace", "enter", "del"}:
            return "当前焦点在对话窗口。请重新观察，先确认浏览器或系统搜索框已获得焦点。"
    if cmd.name == "type" and cmd.args.get("text", "").lower().startswith(("https://", "http://")):
        if "firefox" in goal.lower() and exe != "firefox.exe":
            return "当前前台窗口不是 Firefox，请先确认 Firefox 地址栏已获得焦点。"
    return ""


def launch_signature(cmd):
    """Count repeated launch attempts even when clicks and waits differ."""
    if cmd.name == "key":
        from rivulet.vision.key_policy import check_combo
        key, _ = check_combo(cmd.args.get("keys"), [])
        if key in {"ctrl+esc", "win", "win+r", "alt+tab"}:
            return key
    if cmd.name == "type":
        name = str(cmd.args.get("text", "")).strip().lower().removesuffix(".exe")
        if name in {"firefox", "chrome", "brave", "msedge", "opera", "vivaldi"}:
            return name
    return None


def validated_browser_url(value: object, goal: str) -> str | None:
    """Accept an explicit URL, or the home page of a site named in the goal."""
    if not isinstance(value, str) or len(value) > 2048 or not goal:
        return None
    url = value.strip()
    if not url or re.search(r"[\s\x00-\x1f\x7f\\]", url):
        return None
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        if (parts.scheme not in ("http", "https") or parts.username is not None
                or parts.password is not None or parts.port not in (None, 80 if parts.scheme == "http" else 443)):
            return None
        if not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}", host):
            return None
        try:
            ipaddress.ip_address(host)
            return None
        except ValueError:
            pass
        if host.endswith((".localhost", ".local", ".internal", ".test", ".invalid")):
            return None
    except ValueError:
        return None
    explicit = re.findall(r"https?://[^\s，。；、<>“”\"']+", goal, flags=re.I)
    if any(url.rstrip("/") == item.rstrip("/") for item in explicit):
        return url
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return None
    # Match a complete site name, including Chinese text adjacent to it.
    aliases = {"huggingface.co": ("huggingface", "hugging face")}
    names = {host, *aliases.get(host, ())}
    if any(re.search(r"(?<![a-z0-9-])" + re.escape(name) + r"(?![a-z0-9-])",
                     goal, flags=re.I) for name in names):
        return url
    return None


def open_browser_url(url: str) -> bool:
    """Ask the OS default browser to open a previously validated URL."""
    return bool(webbrowser.open(url, new=2))


def requested_homepage(goal: str) -> str | None:
    """Recognize a standalone request to open a known site, with no follow-up actions."""
    match = re.fullmatch(
        r"\s*(?:请\s*)?(?:打开|启动)(?:默认)?浏览器\s*[,，、。 ]*"
        r"(?:并)?(?:进入|访问|打开)\s*(hugging\s*face|https?://[^\s，。]+)\s*[。！!]?\s*",
        goal, flags=re.I)
    if not match:
        return None
    site = match.group(1)
    url = "https://huggingface.co" if re.fullmatch(r"hugging\s*face", site, re.I) else site
    return validated_browser_url(url, goal)
