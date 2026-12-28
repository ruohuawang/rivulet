"""Strict adapter for model-emitted DSML computer actions."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from rivulet.stream.actions import ActionCommand, _int_like, _num

_TAG = re.compile(r"<(/?)[｜|]{2}DSML[｜|]{2}\s+(calls|invoke|parameter)\b")
DSML_START = re.compile(r"^\s*<[｜|]{2}DSML[｜|]{2}\s+calls\s*>")
DSML_END = re.compile(r"</[｜|]{2}DSML[｜|]{2}\s+calls\s*>")


def parse_dsml(block: str) -> list[ActionCommand]:
    """Parse a complete block. Reject the entire block on any invalid call."""
    if len(block) > 16384 or '<!' in block or '<?' in block:
        raise ValueError('DSML 内容非法或超长')
    normalized = _TAG.sub(r'<\1\2', block.strip())
    try:
        root = ET.fromstring(normalized)
    except ET.ParseError as exc:
        raise ValueError('DSML 格式不完整') from exc
    if root.tag != 'calls' or root.attrib or (root.text or '').strip() or len(root) > 16:
        raise ValueError('DSML 调用集合非法')
    out = []
    for call in root:
        if call.tag != 'invoke' or set(call.attrib) != {'name'} or (call.text or '').strip() or (call.tail or '').strip():
            raise ValueError('DSML 调用非法')
        params = {}
        for p in call:
            if (p.tag != 'parameter' or not {'name'} <= set(p.attrib) <= {'name', 'string'}
                    or len(p) or (p.tail or '').strip()
                    or p.attrib.get('string', 'true') not in ('true', 'false')):
                raise ValueError('DSML 参数非法')
            key = p.attrib['name']
            if key in params:
                raise ValueError('DSML 参数重复')
            params[key] = p.text or ''
        name = call.attrib['name'].lower()
        raw = 'DSML ' + name
        def check(allowed, required=()):
            if not set(params) <= set(allowed) or not set(required) <= set(params):
                raise ValueError('DSML 参数不匹配')
        def number(key):
            return _int_like(_num(params[key].strip()))
        if name in ('click', 'left_click', 'right_click', 'double_click', 'move', 'hover'):
            pointer = name in ('move', 'hover')
            check(('x', 'y') if pointer else ('x', 'y', 'button', 'clicks'), ('x', 'y'))
            args = {'x': number('x'), 'y': number('y')}
            if min(args.values()) < 0:
                raise ValueError('DSML 坐标非法')
            if pointer:
                name = 'move'
            else:
                button = params.get('button', 'right' if name == 'right_click' else 'left').strip().lower()
                clicks = number('clicks') if 'clicks' in params else (2 if name == 'double_click' else 1)
                if button not in ('left', 'right', 'middle') or clicks not in (1, 2):
                    raise ValueError('DSML 点击参数非法')
                args.update(button=button, clicks=clicks)
                name = 'click'
        elif name == 'open_url':
            check(('url',), ('url',))
            args = {'url': params['url']}
        elif name in ('type', 'type_text', 'write', 'say', 'done', 'finish'):
            check(('text', 'summary'))
            if len(params) != 1:
                raise ValueError('DSML 文本参数非法')
            value = next(iter(params.values()))
            name = 'type' if name in ('type', 'type_text', 'write') else 'done' if name == 'finish' else name
            args = {'summary' if name == 'done' else 'text': value}
        elif name in ('key', 'press', 'press_key', 'hotkey'):
            check(('key', 'keys'))
            if len(params) != 1:
                raise ValueError('DSML 按键参数非法')
            keys = next(iter(params.values())).strip().lower()
            if not re.fullmatch(r'[a-z0-9_]+(?:\+[a-z0-9_]+)*', keys):
                raise ValueError('DSML 按键格式非法')
            name, args = 'key', {'keys': keys}
        elif name in ('screenshot', 'observe', 'look'):
            check(())
            name, args = 'screenshot', {}
        elif name in ('wait', 'sleep'):
            check(('seconds',), ('seconds',))
            seconds = number('seconds')
            if not 0 <= seconds <= 30:
                raise ValueError('DSML 等待时间非法')
            name, args = 'wait', {'seconds': seconds}
        else:
            raise ValueError('不支持的 DSML 动作')
        out.append(ActionCommand(name, args, raw))
    if not out:
        raise ValueError('DSML 调用集合为空')
    return out
