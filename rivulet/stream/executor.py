"""Stream CUA 动作执行器 — 把已解析的 ActionCommand 映射到真实桌面操作。

- ActionExecutor  : 复用 rivulet.vision.act（pyautogui / 剪贴板）与 overlay 高亮圈
- DryRunExecutor  : 只记录不执行（--dry-run / --mock / 单元测试），零副作用

统一返回结构（运行时据此生成观察文本与事件）::

    {"ok": bool, "action": "click(100,200)", "name": "click",
     "detail": "物理(400,300)", "gui": True, "phys": [400, 300]}

只有 gui=True 的动作才会改变屏幕，运行时据此决定是否等待 settle 并抓取新帧。
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, List

from rivulet.stream.actions import ActionCommand, CoordMapper

__all__ = ["ActionExecutor", "DryRunExecutor", "GUI_ACTIONS"]

GUI_ACTIONS = {"click", "move", "drag", "scroll", "type", "key", "open_url"}


def _fmt_num(v: Any) -> str:
    return str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)


class ActionExecutor:
    """真实桌面执行器。所有坐标经 CoordMapper 从模型帧坐标换算为物理像素。"""

    def __init__(self, action_delay: float = 0.12, overlay_ring: bool = True):
        self.action_delay = max(0.0, float(action_delay))
        self.overlay_ring = bool(overlay_ring)
        self._last_ts = 0.0
        self._lock = threading.Lock()

    # ── 内部工具 ────────────────────────────────────────────────
    def _debounce(self) -> None:
        if self.action_delay <= 0:
            return
        with self._lock:
            elapsed = time.time() - self._last_ts
            wait = self.action_delay - elapsed
            self._last_ts = time.time() + max(0.0, wait)
        if wait > 0:
            time.sleep(wait)

    def _ring(self, px: int, py: int) -> None:
        if not self.overlay_ring:
            return
        try:
            from rivulet.vision import overlay
            overlay.show_ring(px, py)
        except Exception:
            pass

    @staticmethod
    def _merge(action_label: str, name: str, result_json: str, gui: bool,
               detail: str = "", phys=None) -> Dict[str, Any]:
        ok = True
        try:
            d = json.loads(result_json)
            if isinstance(d, dict) and d.get("error"):
                ok = False
                detail = f"{detail} 错误: {d['error']}".strip()
        except Exception:
            pass
        out: Dict[str, Any] = {"ok": ok, "action": action_label, "name": name,
                               "detail": detail, "gui": gui}
        if phys is not None:
            out["phys"] = list(phys)
        return out

    # ── 主入口 ──────────────────────────────────────────────────
    def execute(self, cmd: ActionCommand, mapper: CoordMapper) -> Dict[str, Any]:
        from rivulet.vision.overlay import agent_cursor
        with agent_cursor(self.overlay_ring and cmd.name in GUI_ACTIONS - {"open_url"}):
            return self._execute(cmd, mapper)

    def _execute(self, cmd: ActionCommand, mapper: CoordMapper) -> Dict[str, Any]:
        name = cmd.name
        a = cmd.args
        if name in ("say", "done", "screenshot"):
            return {"ok": True, "action": name, "name": name, "detail": "", "gui": False}
        if name == "open_url":
            from rivulet.stream.browser_launch import open_browser_url, validated_browser_url
            # The guarded runtime checks the requested destination against the task.
            # Direct execution still validates URL syntax.
            url = a.get("url", "")
            if not validated_browser_url(url, str(url)):
                return {"ok": False, "action": name, "name": name, "detail": "网址无效", "gui": False}
            try:
                ok = open_browser_url(url)
                return {"ok": ok, "action": name, "name": name, "gui": True,
                        "detail": "已请求默认浏览器打开网页，请观察页面确认" if ok else "默认浏览器未能启动"}
            except Exception as exc:
                return {"ok": False, "action": name, "name": name, "gui": True, "detail": str(exc)}
        try:
            from rivulet.vision import act
        except Exception as e:  # pragma: no cover - 依赖安装环境
            return {"ok": False, "action": name, "name": name, "gui": name in GUI_ACTIONS,
                    "detail": f"vision 模块不可用: {e}"}

        self._debounce()
        try:
            if name == "click":
                px, py = mapper.to_phys(a["x"], a["y"])
                self._ring(px, py)
                r = act.click(px, py, button=a.get("button", "left"), clicks=int(a.get("clicks", 1)))
                label = f"click({_fmt_num(a['x'])},{_fmt_num(a['y'])})"
                return self._merge(label, name, r, True, f"物理({px},{py})", (px, py))

            if name == "move":
                px, py = mapper.to_phys(a["x"], a["y"])
                self._ring(px, py)
                r = act.move(px, py)
                return self._merge(f"move({_fmt_num(a['x'])},{_fmt_num(a['y'])})", name, r, True,
                                   f"物理({px},{py})", (px, py))

            if name == "drag":
                x1, y1 = mapper.to_phys(a["x1"], a["y1"])
                x2, y2 = mapper.to_phys(a["x2"], a["y2"])
                self._ring(x1, y1)
                r1 = act.move(x1, y1)
                try:
                    if json.loads(r1).get("error"):
                        return self._merge("drag", name, r1, True, "移动到起点失败")
                except Exception:
                    pass
                self._ring(x2, y2)
                r = act.drag(x2, y2)
                label = (f"drag({_fmt_num(a['x1'])},{_fmt_num(a['y1'])})→"
                         f"({_fmt_num(a['x2'])},{_fmt_num(a['y2'])})")
                return self._merge(label, name, r, True, f"物理({x1},{y1})→({x2},{y2})", (x2, y2))

            if name == "scroll":
                clicks = int(a.get("clicks", 0))
                px = py = None
                if a.get("x") is not None and a.get("y") is not None:
                    px, py = mapper.to_phys(a["x"], a["y"])
                    self._ring(px, py)
                r = act.scroll(clicks, x=px, y=py)
                label = f"scroll({'up' if clicks > 0 else 'down'} {abs(clicks)})"
                return self._merge(label, name, r, True,
                                   f"物理({px},{py})" if px is not None else "", (px, py) if px is not None else None)

            if name == "type":
                text = str(a.get("text", ""))
                if self.overlay_ring:
                    from rivulet.vision.overlay import show_cursor_ring
                    show_cursor_ring()
                r = act.type_text(text)
                preview = text[:16] + ("…" if len(text) > 16 else "")
                return self._merge(f"type({preview!r})", name, r, True, f"{len(text)} 字")

            if name == "key":
                keys = str(a.get("keys", ""))
                if self.overlay_ring:
                    from rivulet.vision.overlay import show_cursor_ring
                    show_cursor_ring()
                r = act.press_key(keys)
                return self._merge(f"key({keys})", name, r, True)

            if name == "wait":
                secs = float(a.get("seconds", 0))
                r = act.wait(secs)
                return self._merge(f"wait({secs}s)", name, r, False)

            return {"ok": False, "action": name, "name": name, "gui": False,
                    "detail": f"未支持的动作: {name}"}
        except Exception as e:
            return {"ok": False, "action": name, "name": name, "gui": name in GUI_ACTIONS,
                    "detail": f"执行异常: {e}"}


class DryRunExecutor:
    """干跑执行器：不触碰真实桌面，只记录动作与换算后的物理坐标。"""

    def __init__(self):
        self.records: List[Dict[str, Any]] = []

    def execute(self, cmd: ActionCommand, mapper: CoordMapper) -> Dict[str, Any]:
        name = cmd.name
        a = cmd.args
        gui = name in GUI_ACTIONS
        phys = None
        if name in ("click", "move"):
            phys = list(mapper.to_phys(a["x"], a["y"]))
        elif name == "drag":
            phys = [*mapper.to_phys(a["x1"], a["y1"]), *mapper.to_phys(a["x2"], a["y2"])]
        elif name == "scroll" and a.get("x") is not None and a.get("y") is not None:
            phys = list(mapper.to_phys(a["x"], a["y"]))
        rec = {"ok": True, "action": name, "name": name, "gui": gui, "dry_run": True,
               "detail": f"dry-run {cmd.raw[:80]}", "args": dict(a), "phys": phys}
        self.records.append(rec)
        return rec
