"""Open a user-requested public website in the default browser."""
from __future__ import annotations

import ipaddress
import re
import webbrowser
from urllib.parse import urlsplit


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
