"""Small Markdown-to-safe-HTML renderer with no remote resources or raw HTML."""
from __future__ import annotations

import html
import re
from urllib.parse import urlsplit


_INLINE = re.compile(
    r"`([^`]+)`|(?<!!)\[([^\]]+)\]\(([^)]+)\)|(\*\*\*[^*\n]+\*\*\*|\*\*[^*\n]+\*\*|\*[^*\n]+\*)")
_HEADING = re.compile(r"^(#{1,6})\s+(.+)$")
_ULIST = re.compile(r"^\s*[-*+]\s+(.+)$")
_OLIST = re.compile(r"^\s*\d+\.\s+(.+)$")
_TABLE_DIVIDER = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")


def _safe_link(label: str, raw_url: str, fallback: str) -> str:
    url = raw_url.strip()
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        host = parts.hostname
        # 触发端口/用户信息解析（部分畸形 netloc 在访问时才抛 ValueError）
        _ = parts.port
        username, password = parts.username, parts.password
    except Exception:
        # 畸形 IPv6 / NFKC netloc / 非法端口等任何解析异常均降级为转义原文
        return html.escape(fallback)
    if (scheme in ("http", "https") and host
            and not username and not password
            and not any(char.isspace() or ord(char) < 32 or char == "\\" for char in url)):
        return f'<a href="{html.escape(url, quote=True)}">{html.escape(label)}</a>'
    return html.escape(fallback)


def _inline(text: str) -> str:
    result = []
    cursor = 0
    for match in _INLINE.finditer(text):
        result.append(html.escape(text[cursor:match.start()]))
        if match.group(1) is not None:
            result.append("<code>" + html.escape(match.group(1)) + "</code>")
        elif match.group(2) is not None:
            result.append(_safe_link(match.group(2), match.group(3), match.group(0)))
        else:
            token = match.group(4)
            if token.startswith("***") and token.endswith("***") and len(token) > 6:
                result.append("<b><i>" + html.escape(token[3:-3]) + "</i></b>")
            elif token.startswith("**") and token.endswith("**") and len(token) > 4:
                result.append("<b>" + html.escape(token[2:-2]) + "</b>")
            else:
                result.append("<i>" + html.escape(token[1:-1]) + "</i>")
        cursor = match.end()
    result.append(html.escape(text[cursor:]))
    return "".join(result)


def _cells(line: str) -> list[str]:
    return [part.strip() for part in line.strip().strip("|").split("|")]


def render_markdown(source: str) -> tuple[str, list[str]]:
    """Return locally generated HTML and exact code blocks for copy buttons."""
    if len(source) > 200_000:
        return "<pre>" + html.escape(source) + "</pre>", []
    lines = source.splitlines()
    output: list[str] = []
    codes: list[str] = []
    index = 0
    list_tag: str | None = None

    def close_list():
        nonlocal list_tag
        if list_tag:
            output.append(f"</{list_tag}>")
            list_tag = None

    def open_list(tag: str):
        nonlocal list_tag
        if list_tag != tag:
            close_list()
            output.append(f"<{tag}>")
            list_tag = tag

    while index < len(lines):
        line = lines[index]
        if line.startswith("```"):
            close_list()
            index += 1
            block = []
            while index < len(lines) and not lines[index].startswith("```"):
                block.append(lines[index])
                index += 1
            code = "\n".join(block)
            codes.append(code)
            output.append("<pre><code>" + html.escape(code) + "</code></pre>")
            index += 1
            continue
        if not line.strip():
            close_list()
            index += 1
            continue
        if (index + 1 < len(lines) and "|" in line
                and _TABLE_DIVIDER.match(lines[index + 1])):
            close_list()
            headers = _cells(line)
            output.append('<table border="1" cellspacing="0" cellpadding="5"><thead><tr>')
            output.extend("<th>" + _inline(cell) + "</th>" for cell in headers)
            output.append("</tr></thead><tbody>")
            index += 2
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                output.append("<tr>")
                output.extend("<td>" + _inline(cell) + "</td>" for cell in _cells(lines[index]))
                output.append("</tr>")
                index += 1
            output.append("</tbody></table>")
            continue
        heading = _HEADING.match(line)
        if heading:
            close_list()
            depth = len(heading.group(1))
            output.append(f"<h{depth}>" + _inline(heading.group(2)) + f"</h{depth}>")
            index += 1
            continue
        item = _ULIST.match(line)
        if item:
            open_list("ul")
            output.append("<li>" + _inline(item.group(1)) + "</li>")
            index += 1
            continue
        ordered = _OLIST.match(line)
        if ordered:
            open_list("ol")
            output.append("<li>" + _inline(ordered.group(1)) + "</li>")
            index += 1
            continue
        close_list()
        if line.startswith(">"):
            output.append("<blockquote>" + _inline(line[1:].lstrip()) + "</blockquote>")
        else:
            output.append("<p>" + _inline(line) + "</p>")
        index += 1
    close_list()
    return "".join(output), codes
