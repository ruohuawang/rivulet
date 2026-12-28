"""Bound CUA conversation history without retaining old screen images."""
from __future__ import annotations

import json

_MARKER = "[Earlier CUA conversation summary]"


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text", "")) for p in content
                         if isinstance(p, dict) and p.get("type") == "text")
    return ""


def estimated_tokens(messages: list[dict]) -> int:
    # Conservative approximation for mixed Chinese/English. Images use a fixed
    # allowance because providers tokenize vision inputs differently.
    total = 0
    for message in messages:
        content = message.get("content", "")
        total += 8 + (len(_text(content).encode("utf-8")) + 2) // 3
        if isinstance(content, list):
            total += 1024 * sum(isinstance(p, dict) and p.get("type") == "image_url" for p in content)
    return total


def compact_cua_messages(messages: list[dict], context_window: int) -> tuple[list[dict], bool]:
    """At 80%, keep the system, original task, and the latest complete turn.

    The summary is an extractive record of prior actions and observations.
    Old screenshots are deliberately excluded. The most recent screenshot remains.
    """
    # Keep the newest two screen frames. Earlier observations remain as text.
    # Vision providers often impose a separate image-count limit per request.
    remaining = 2
    pruned = []
    for message in reversed(messages):
        content = message.get("content")
        if isinstance(content, list):
            parts = []
            for part in reversed(content):
                if isinstance(part, dict) and part.get("type") == "image_url":
                    if remaining <= 0:
                        continue
                    remaining -= 1
                parts.append(part)
            message = {**message, "content": list(reversed(parts))}
        pruned.append(message)
    messages = list(reversed(pruned))
    if len(messages) < 5 or estimated_tokens(messages) < max(2048, context_window) * .8:
        return messages, False
    last_assistant = next((i for i in range(len(messages) - 1, 1, -1)
                           if messages[i].get("role") == "assistant"), None)
    if last_assistant is None or last_assistant <= 2:
        return messages, False
    earlier = messages[2:last_assistant]
    entries = []
    for message in earlier:
        text = _text(message.get("content", ""))
        if not text:
            continue
        if text.startswith(_MARKER):
            entries.append(text[len(_MARKER):].strip())
        else:
            entries.append(f'{message.get("role", "unknown")}: {text[:1800]}')
    budget = min(16000, max(512, int(context_window * .10) * 2))
    summary = "\n".join(entries)[-budget:]
    # The initial frame is superseded by the latest observation.
    task = {"role": "user", "content": _text(messages[1].get("content", ""))}
    return [messages[0], task, {"role": "user", "content": _MARKER + "\n" + summary},
            *messages[last_assistant:]], True


def resolve_context_window(default: int) -> int:
    """Use DSH's selected model capacity when its authenticated local bridge reports it."""
    import json
    import os
    from urllib.parse import urlsplit
    from urllib.request import Request, ProxyHandler, build_opener
    url = os.environ.get("RIVULET_DSH_CAPABILITIES", "")
    token = os.environ.get("RIVULET_API_KEY", "")
    if not url or not token:
        return default
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1"
                or parsed.path != "/v1/capabilities" or not parsed.port):
            return default
        request = Request(url, headers={"Authorization": "Bearer " + token})
        with build_opener(ProxyHandler({})).open(request, timeout=5) as response:
            value = json.loads(response.read(4096)).get("context_window")
        return value if type(value) is int and value >= 2048 else default
    except (OSError, ValueError, TypeError):
        return default
