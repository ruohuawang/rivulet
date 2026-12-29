"""One desktop operation for DSH. The caller owns planning and conversation."""
from __future__ import annotations

import base64
import json
import math
import sys

from rivulet.stream.actions import ActionCommand, CoordMapper
from rivulet.stream.executor import ActionExecutor
from rivulet.stream.screen import capture_frame


def _coordinate(value, limit):
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValueError("坐标必须为数字")
    if not math.isfinite(value) or not 0 <= value < limit:
        raise ValueError("坐标超出最近截图范围")
    return value


def run(request):
    action = request.get("action")
    if action != "screenshot":
        if action not in {"click", "right_click", "double_click", "move", "drag", "scroll", "type", "key"}:
            raise ValueError("不支持的桌面动作")
        frame = request.get("frame") or {}
        width, height = int(frame["width"]), int(frame["height"])
        physical_width, physical_height = int(frame["phys_width"]), int(frame["phys_height"])
        if min(width, height, physical_width, physical_height) <= 0:
            raise ValueError("截图尺寸无效")
        # A display change invalidates the coordinate mapping.
        from rivulet.stream.screen import screen_size
        if screen_size() != (physical_width, physical_height):
            raise ValueError("屏幕尺寸已变化，请重新截图")
        mapper = CoordMapper(width, height, physical_width, physical_height)
        args = {}
        if action in {"click", "right_click", "double_click", "move", "scroll"}:
            args = {"x": _coordinate(request.get("x"), width),
                    "y": _coordinate(request.get("y"), height)}
        if action == "drag":
            args = {k: _coordinate(request.get(k), width if k.startswith("x") else height)
                    for k in ("x1", "y1", "x2", "y2")}
        if action in {"right_click", "double_click"}:
            args.update(button="right" if action == "right_click" else "left",
                        clicks=2 if action == "double_click" else 1)
            action = "click"
        if action == "scroll":
            clicks = request.get("clicks")
            if type(clicks) is not int or not -20 <= clicks <= 20 or clicks == 0:
                raise ValueError("滚动量必须为 -20 到 20 的非零整数")
            args["clicks"] = clicks
        if action in {"type", "key"}:
            key = "text" if action == "type" else "keys"
            value = request.get(key)
            if not isinstance(value, str) or not value or len(value) > 10000:
                raise ValueError("输入内容为空或过长")
            args[key] = value
        result = ActionExecutor().execute(ActionCommand(action, args), mapper)
        if not result.get("ok"):
            raise RuntimeError(result.get("detail") or "桌面动作失败")
        import time
        time.sleep(0.3)
    frame = capture_frame(max_edge=1600, quality=75)
    return {"frame": {"width": frame.width, "height": frame.height,
                      "phys_width": frame.phys_width, "phys_height": frame.phys_height},
            "image": base64.b64encode(frame.jpeg).decode("ascii")}


def main():
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        raw = sys.stdin.read(65537)
        if len(raw) > 65536:
            raise ValueError("请求过大")
        result = run(json.loads(raw))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), flush=True)
        return 1
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0
