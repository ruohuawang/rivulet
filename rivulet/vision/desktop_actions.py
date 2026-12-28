"""Desktop action normalization and read-only coordinate conversion."""
from __future__ import annotations

import re
from typing import Any, Mapping


_SENSITIVE_RE = re.compile(
    r"(?i)\b(?:password|passwd|pwd|pin|cvv|cvc|otp|credit.?card|payment|pay|"
    r"purchase|buy|checkout|send|submit|delete|remove|erase|overwrite|replace|"
    r"install|uninstall|chmod|chown|sudo|runas|format|reg\s+add|net\s+user|"
    r"rm\s+-rf|del\s+/f|elevate|admin|grant|permission|credential|secret|"
    r"transfer|withdraw)\b|"
    r"(密码|付款|支付|转账|发送|提交|删除|移除|覆盖|覆盖保存|安装|卸载|"
    r"权限|提权|管理员|授权|凭据|银行卡|验证码)",
)

def _normalize_kind(cmd: Any) -> str:
    name = str(getattr(cmd, "name", "") or "").strip().lower()
    aliases = {
        "left_click": "click", "right_click": "click", "rclick": "click",
        "double_click": "click", "dblclick": "click", "hover": "move",
        "type_text": "type", "write": "type", "press": "key", "hotkey": "key",
        "sleep": "wait", "look": "observe", "screenshot": "observe",
    }
    return aliases.get(name, name)


def _command_text(cmd: Any) -> str:
    parts = [str(getattr(cmd, "raw", "") or "")]
    args = getattr(cmd, "args", None)
    if isinstance(args, Mapping):
        for key in ("text", "keys", "label", "title", "value", "target"):
            val = args.get(key)
            if val is not None:
                parts.append(str(val))
    return " ".join(parts)



class DesktopActionReader:
    def __init__(self, provider=None):
        from rivulet.vision.uia_context import WindowsUIAProvider
        self.provider = provider if provider is not None else WindowsUIAProvider()

    def physical_coords(self, cmd, mapper):
        args = getattr(cmd, "args", None)
        if not isinstance(args, Mapping):
            return None
        if args.get("x") is not None and args.get("y") is not None:
            return self.provider.frame_to_physical(args["x"], args["y"], mapper=mapper)
        if args.get("x1") is not None and args.get("y1") is not None:
            return self.provider.frame_to_physical(args["x1"], args["y1"], mapper=mapper)
        return None
