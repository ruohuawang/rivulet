"""Stream CUA 动作 DSL — 行式增量解析 + 动作数据结构 + 帧坐标映射。

设计目标（对齐 MiniSkydive 的 fast no-CoT 行式动作协议，但收敛为安全白名单）：
1. 模型以纯文本逐行输出动作，每行一条；token 流到达换行符即"提交"该行并立刻执行，
   无需等待整段回复结束，也无需 OpenAI tool_calls 的 JSON 封装。
2. 行边界提交天然防御截断：`click 12` + 后续 `3 456` 不会把 12 当成完整坐标执行，
   只有换行（或流结束 flush）才解析；流结束仍未完整的行才尝试解析一次。
3. 解析失败的已知动词行不执行，只记录错误（由运行时发 parse.error 事件），
   未知首词视为模型散文/解释，静默忽略，不影响后续动作。

文法（EBNF 近似）::

    program   = { line } ;
    line      = verb , args , [ comment ] ;
    verb      = "click" | "right_click" | "double_click" | "move" | "drag"
              | "scroll" | "type" | "key" | "press" | "wait" | "say" | "done"
              | "screenshot" | "observe" | "read_artifact" ;
    coords    = number , number ;              (* 最近一帧模型帧的像素坐标 *)
    string    = '"' , { char | '\\"' | '\\\\' | '\\n' } , '"' | free_text ;
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "ActionCommand", "CoordMapper", "LineActionParser", "parse_action_line",
    "ACTION_VERBS",
]

# 已知动词（首词匹配后才会进入严格参数校验；不在表内的行视为散文忽略）
ACTION_VERBS = {
    "click", "left_click", "right_click", "rclick", "double_click", "dblclick",
    "move", "hover", "drag", "scroll", "type", "type_text", "write",
    "key", "press", "hotkey", "wait", "sleep", "say", "reply", "tell",
    "done", "finish", "task_done", "stop", "screenshot", "observe", "look",
    "read_artifact", "open_url",
}

# 不改变屏幕状态的动作（不需要动作后 settle 等待）
NON_GUI_VERBS = {"say", "done", "stop", "finish", "task_done", "wait", "sleep",
                 "screenshot", "observe", "look", "read_artifact"}

_QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"', re.S)
_LEADING_MARK_RE = re.compile(r"^(?:[-*•>]|\d+[.)])\s+")
_MAX_LINE_CHARS = 4096
_MAX_BUFFER_CHARS = 16384


@dataclass
class ActionCommand:
    """一条已解析的动作。name 为规范名（invalid 表示已知动词但参数错误）。"""
    name: str
    args: Dict[str, Any] = field(default_factory=dict)
    raw: str = ""
    error: str = ""
    frame_id: int = 0          # 关联的模型帧序号（观察屏障与过期坐标校验）

    @property
    def valid(self) -> bool:
        return self.name != "invalid" and not self.error

    def signature(self) -> str:
        """用于循环检测的动作签名（忽略纯说话/等待）。"""
        if self.name in ("say", "wait", "screenshot"):
            return ""
        parts = [self.name]
        for k in sorted(self.args):
            parts.append(f"{k}={self.args[k]}")
        return "|".join(parts)


@dataclass
class CoordMapper:
    """模型帧坐标 → 物理屏幕像素。

    模型观察的是下采样后的 JPEG 帧（长边 = max_edge），而 pyautogui 需要物理像素。
    两种坐标空间：
      - pixel   : 帧内像素坐标（默认，与 MiniSkydive 的 pixel 空间一致）
      - norm1000: 归一化 0..1000 坐标（与 OpenAI computer-use 工具约定一致）

    公式（pixel）:  px = x * phys_w / frame_w ,  py = y * phys_h / frame_h
    公式（norm） :  px = x / 1000 * phys_w  ,  py = y / 1000 * phys_h
    结果钳制在 [0, phys_w-1] / [0, phys_h-1]，防止越界点击落到屏幕外或负坐标。
    """
    frame_w: int
    frame_h: int
    phys_w: int
    phys_h: int
    space: str = "pixel"

    def to_phys(self, x: Any, y: Any) -> Tuple[int, int]:
        fx, fy = float(x), float(y)
        if self.space == "norm1000":
            px = fx / 1000.0 * self.phys_w
            py = fy / 1000.0 * self.phys_h
        else:
            px = fx * self.phys_w / max(1, self.frame_w)
            py = fy * self.phys_h / max(1, self.frame_h)
        px = max(0.0, min(px, self.phys_w - 1.0))
        py = max(0.0, min(py, self.phys_h - 1.0))
        return int(round(px)), int(round(py))


def _unescape(s: str) -> str:
    """反转义引号字符串中的 \\" \\\\ \\n \\t。"""
    out, i, n = [], 0, len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            nxt = s[i + 1]
            out.append({"n": "\n", "t": "\t", '"': '"', "\\": "\\"}.get(nxt, nxt))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _extract_string(rest: str) -> str:
    """取参数中的文本：优先第一个引号串，否则整段自由文本。

    流结束 flush 时可能遇到未闭合的引号（模型截断），此时去掉开头引号后按自由文本取。
    """
    m = _QUOTED_RE.search(rest)
    if m:
        return _unescape(m.group(1))
    s = rest.strip()
    if s.startswith('"'):
        s = s[1:]
    return s.strip()


def _num(tok: str) -> float:
    v = float(tok)
    if v != v or v in (float("inf"), float("-inf")):
        raise ValueError("非有限数字")
    return v


def _int_like(v: float) -> Any:
    return int(v) if float(v).is_integer() else v


def _invalid(raw: str, error: str) -> ActionCommand:
    return ActionCommand(name="invalid", raw=raw, error=error)


def parse_action_line(raw_line: str) -> Optional[ActionCommand]:
    """解析一行文本 → ActionCommand。

    返回 None 表示该行不是动作（空行/围栏/散文），调用方应忽略；
    返回 name="invalid" 表示首词是已知动词但参数非法，调用方应记录错误且不执行。
    """
    line = raw_line.strip()
    if not line or line.startswith("```") or line.startswith("#"):
        return None
    line = line.replace("**", "").replace("`", "").strip()
    line = _LEADING_MARK_RE.sub("", line).strip()
    if not line:
        return None
    # 去掉首词后的冒号，如 "click: 100 200"
    parts = line.split(None, 1)
    verb = parts[0].rstrip(":：").lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    if verb not in ACTION_VERBS:
        return None

    try:
        # ── 指针动作 ────────────────────────────────────────────────
        if verb in ("click", "left_click", "right_click", "rclick", "double_click", "dblclick"):
            toks = rest.split()
            if len(toks) < 2:
                return _invalid(line, f"{verb} 需要 x y 两个坐标")
            x, y = _num(toks[0]), _num(toks[1])
            extras = [t.lower() for t in toks[2:]]
            name = "click"
            button = "left"
            clicks = 1
            if verb in ("right_click", "rclick"):
                button = "right"
            elif verb in ("double_click", "dblclick"):
                clicks = 2
            if "right" in extras or "右键" in extras:
                button, clicks = "right", 1
            if "double" in extras or "双击" in extras or "2" in extras:
                clicks, button = 2, "left"
            return ActionCommand("click", {"x": _int_like(x), "y": _int_like(y),
                                           "button": button, "clicks": clicks}, line)

        if verb in ("move", "hover"):
            toks = rest.split()
            if len(toks) < 2:
                return _invalid(line, f"{verb} 需要 x y 两个坐标")
            return ActionCommand("move", {"x": _int_like(_num(toks[0])),
                                          "y": _int_like(_num(toks[1]))}, line)

        if verb == "drag":
            toks = rest.split()
            if len(toks) < 4:
                return _invalid(line, "drag 需要 x1 y1 x2 y2 四个坐标")
            vals = [_int_like(_num(t)) for t in toks[:4]]
            return ActionCommand("drag", {"x1": vals[0], "y1": vals[1],
                                          "x2": vals[2], "y2": vals[3]}, line)

        if verb == "scroll":
            toks = rest.split()
            if not toks:
                return _invalid(line, "scroll 需要 up|down N [at x y]")
            direction, n, i = 1, 3, 0
            if toks[0].lower() in ("up", "down"):
                direction = 1 if toks[0].lower() == "up" else -1
                i = 1
            if i < len(toks) and re.fullmatch(r"[+-]?\d+(?:\.\d+)?", toks[i]):
                n = abs(int(float(toks[i])))
                i += 1
            args: Dict[str, Any] = {"clicks": direction * max(1, n)}
            if i + 2 < len(toks) and toks[i].lower() in ("at", "on", "@"):
                args["x"] = _int_like(_num(toks[i + 1]))
                args["y"] = _int_like(_num(toks[i + 2]))
            return ActionCommand("scroll", args, line)

        # ── 文本/按键 ───────────────────────────────────────────────
        if verb == "open_url":
            url = _extract_string(rest)
            return ActionCommand("open_url", {"url": url}, line) if url else _invalid(line, "open_url 需要网址")

        if verb in ("type", "type_text", "write"):
            text = _extract_string(rest)
            if not text:
                return _invalid(line, "type 需要文本内容")
            return ActionCommand("type", {"text": text}, line)

        if verb in ("key", "press", "hotkey"):
            if not rest:
                return _invalid(line, "key 需要键名或组合键（如 ctrl+c）")
            keys = rest.replace(" ", "") if ("+" in rest or len(rest.split()) == 1) else "+".join(rest.split())
            return ActionCommand("key", {"keys": keys.lower()}, line)

        if verb in ("wait", "sleep"):
            toks = rest.split()
            secs = _num(toks[0]) if toks else 0.5
            secs = max(0.0, min(float(secs), 30.0))
            return ActionCommand("wait", {"seconds": secs}, line)

        # ── 对话/终止 ───────────────────────────────────────────────
        if verb in ("say", "reply", "tell"):
            text = _extract_string(rest)
            if not text:
                return _invalid(line, "say 需要文本内容")
            return ActionCommand("say", {"text": text}, line)

        if verb == "stop":
            return ActionCommand("stop", {"summary": _extract_string(rest)}, line)
        if verb in ("done", "finish", "task_done"):
            summary = _extract_string(rest) if rest else ""
            return ActionCommand("done", {"summary": summary}, line)

        if verb in ("screenshot", "observe", "look"):
            return ActionCommand("screenshot", {}, line)

        if verb == "read_artifact":
            # read_artifact <artifact_id> [max_bytes=N] [offset=N] [pages=A-B]
            #   [paragraphs=A-B] [sheet=NAME] [range=A1:C3]
            # task_id 由运行时绑定，模型只能提供 artifact_id 与读取范围（C05）
            toks = rest.split()
            if not toks:
                return _invalid(line, "read_artifact 需要 artifact_id")
            aid = toks[0].strip()
            args: Dict[str, Any] = {"artifact_id": aid, "max_bytes": 65536}
            for t in toks[1:]:
                low = t.lower()
                try:
                    if low.startswith("max_bytes="):
                        args["max_bytes"] = max(1, min(int(t.split("=", 1)[1]), 1048576))
                    elif low.startswith("offset="):
                        args["offset"] = max(0, int(t.split("=", 1)[1]))
                    elif low.startswith("pages="):
                        a, _, b = t.split("=", 1)[1].partition("-")
                        args["page_start"] = int(a)
                        args["page_end"] = int(b) if b else int(a)
                    elif low.startswith("paragraphs="):
                        a, _, b = t.split("=", 1)[1].partition("-")
                        args["para_start"] = int(a)
                        args["para_end"] = int(b) if b else int(a)
                    elif low.startswith("sheet="):
                        args["sheet"] = t.split("=", 1)[1]
                    elif low.startswith("range="):
                        args["cell_range"] = t.split("=", 1)[1]
                    else:
                        return _invalid(line, f"read_artifact 未知参数: {t}")
                except ValueError:
                    return _invalid(line, f"read_artifact 参数非法: {t}")
            return ActionCommand("read_artifact", args, line)

    except (ValueError, IndexError) as e:
        return _invalid(line, f"{verb} 参数非法: {e}")
    return None


class LineActionParser:
    """增量行解析器：feed(token) → 已提交的完整动作列表。

    - 内部维护跨 token 的行缓冲；只有收到换行符才提交一行（防截断坐标被执行）
    - flush() 在 LLM 流结束时解析残余未换行文本（模型最后一行常无换行）
    - errors 收集 invalid 行（由运行时 drain_errors() 发事件）
    """

    def __init__(self) -> None:
        self._buf: str = ""
        self._dsml: str = ""
        self.errors: List[Dict[str, str]] = []
        self._overflowed: bool = False

    @property
    def pending(self) -> str:
        return self._buf

    def feed(self, delta: str) -> List[ActionCommand]:
        if not delta:
            return []
        self._buf += delta
        out: List[ActionCommand] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            out.extend(self._accept_line(line))
        # 单行超长保护：模型跑飞输出整段文章时不无限吃内存
        if len(self._buf) > _MAX_BUFFER_CHARS:
            self._buf = ""
            self._overflowed = True
            self.errors.append({"line": "<buffer>", "error": "单行输出超长已丢弃"})
        return out

    def flush(self) -> List[ActionCommand]:
        rest = self._buf.strip()
        self._buf = ""
        out = self._accept_line(rest) if rest else []
        if self._dsml:
            self.errors.append({"line": "<DSML>", "error": "DSML 调用未结束，已丢弃"})
            self._dsml = ""
        return out

    def _accept_line(self, line: str) -> List[ActionCommand]:
        from rivulet.stream.dsml import DSML_END, DSML_START, parse_dsml

        if self._dsml or DSML_START.match(line):
            self._dsml += line + "\n"
            if len(self._dsml) > _MAX_BUFFER_CHARS:
                self.errors.append({"line": "<DSML>", "error": "DSML 调用超长"})
                self._dsml = ""
                return []
            if DSML_END.search(self._dsml):
                block, self._dsml = self._dsml, ""
                try:
                    return parse_dsml(block)
                except ValueError as exc:
                    self.errors.append({"line": "<DSML>", "error": str(exc)})
            return []
        cmd = self._handle_line(line)
        return [cmd] if cmd is not None else []

    def _handle_line(self, line: str) -> Optional[ActionCommand]:
        if len(line) > _MAX_LINE_CHARS:
            self.errors.append({"line": line[:80], "error": "单行超长"})
            return None
        cmd = parse_action_line(line)
        if cmd is None:
            return None
        if not cmd.valid:
            self.errors.append({"line": cmd.raw[:200], "error": cmd.error})
            return None
        return cmd

    def drain_errors(self) -> List[Dict[str, str]]:
        errs, self.errors = self.errors, []
        return errs
