"""vision 工具定义与注册 — 供 cli.py 在 vision.enabled 时挂载到 Agent。

工具清单（17 个）:
  感知    screenshot / view(region=zoom) / cursor_position
  动作    click / move / drag / type_text / press_key / scroll / wait
  窗口    list_windows / activate_window / set_window_frame
  剪贴板  clipboard_read / clipboard_write
  验证    capture_state / verify_state

协议 v2（对齐 computer-use-demo 双帧缩放 / OpenAI 动作批量 / cua verify）：
- 坐标：view 生成模型帧（全屏缩小 / region 放大到 max_image_size 宽），
  click/move/drag/scroll 的 x/y 为"最近一次 view 帧坐标"，自动换算物理像素
- 闭环：动作执行后自动截图回填 [IMAGE:path]（config vision.auto_screenshot）
- 批量：动作类工具注册为串行集合（AgentLoop 批量 tool_calls 顺序执行），
  动作间防抖 action_debounce（120ms，防 UI 抖动）
- 历史：每步动作摘要注入工具结果（动作历史 N 行），模型持续可见
- 确认：config vision.confirmations 开启后，敏感键/超长输入走 TUI 审批
- 可视化：click/move/drag 前在目标显示高亮圆环（config vision.cursor_ring）
"""
import json
import re
from pathlib import Path

from rivulet.core import BeforeToolCallEvent, ask_user_handler, event_bus


def _blocked_key_reason(keys):
    from rivulet.cua_preferences import read_cua_preferences
    from rivulet.paths import resolve_workspace_dir
    from rivulet.vision.key_policy import check_combo
    blocked = read_cua_preferences(resolve_workspace_dir())["blocked_combos"]
    return check_combo(keys, blocked)[1]

from rivulet.vision import act, capture, overlay, protocol, verify, window

# ── OpenAI function schema 定义 ─────────────────────────────────────

TOOL_DEFS = {
    "screenshot": {
        "description": (
            "截取当前屏幕，PNG 保存到 screenshots/（时间戳文件名，物理全尺寸）。"
            "只落盘不直接展示——要看图请随后调用 view(path)。"
            "操作坐标请一律基于 view 返回的可视帧。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "region": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "可选截取区域 [left, top, width, height]（默认全屏）",
                },
            },
        },
    },
    "view": {
        "description": (
            "读取本地图片并生成\"模型帧\"发送给视觉模型观察（自动等比缩放省 token）。"
            "屏幕操作闭环：screenshot → view → click/type。"
            "可选 region=[left,top,width,height] 裁剪放大该区域（zoom 看小字/细节）。"
            "★ 每次 view 更新坐标系：之后 click/move/drag/scroll 的 x/y 一律基于本帧"
            "（0~帧宽/0~帧高），系统自动换算物理像素；返回含帧尺寸与物理区域，据此估坐标。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "图片文件路径（绝对或相对）"},
                "region": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "可选 zoom 区域 [left, top, width, height]（裁剪放大）",
                },
            },
            "required": ["path"],
        },
    },
    "click": {
        "description": (
            "鼠标点击。x/y 基于最近一次 view 的帧坐标（0~帧宽/0~帧高），自动换算物理像素；"
            "尚未 view 时按物理像素。button: left/right/middle，clicks 双击=2。"
            "执行前目标处会短暂显示红色高亮圈，执行后自动截图回填验证。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "description": "帧内横坐标"},
                "y": {"type": "integer", "description": "帧内纵坐标"},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "按键（默认 left）"},
                "clicks": {"type": "integer", "description": "点击次数（默认 1，双击用 2）"},
            },
            "required": ["x", "y"],
        },
    },
    "move": {
        "description": (
            "移动鼠标到坐标（不点击）。x/y 基于最近 view 帧坐标。"
            "移动后自动截图回填（可见悬停状态变化）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "description": "帧内横坐标"},
                "y": {"type": "integer", "description": "帧内纵坐标"},
            },
            "required": ["x", "y"],
        },
    },
    "drag": {
        "description": (
            "按住左键从当前位置拖拽到目标坐标（选择文本/拖动元素）。x/y 基于最近 view 帧坐标。"
            "拖拽后自动截图回填。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "description": "目标帧内横坐标"},
                "y": {"type": "integer", "description": "目标帧内纵坐标"},
            },
            "required": ["x", "y"],
        },
    },
    "type_text": {
        "description": (
            "向当前焦点输入文本（中文/非 ASCII 自动剪贴板粘贴，免疫输入法）。"
            "输入前请先 click 聚焦目标输入框。输入后自动截图回填。"
            "注意：中文输入法下回车可能被候选栏吃掉，输入后无反应先 esc 或点空白再试。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要输入的文本"},
            },
            "required": ["text"],
        },
    },
    "press_key": {
        "description": (
            "按键/组合键：组合用 '+'（'ctrl+c'、'win+r'、'alt+tab'），"
            "单键：enter/tab/win/esc/backspace/up/down/delete 等。操作后自动截图回填。"
            "提交类按键（enter）可能被中文输入法候选栏吃掉，无反应时先 esc 或点空白重试。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "keys": {"type": "string", "description": "键名或组合（如 'ctrl+c'）"},
                "presses": {"type": "integer", "description": "连续按次数（默认 1）"},
            },
            "required": ["keys"],
        },
    },
    "scroll": {
        "description": (
            "滚轮滚动（正数向上，负数向下）。x/y 可选：基于最近 view 帧坐标，"
            "提供则先移动鼠标到该处再滚动。滚动后自动截图回填。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "clicks": {"type": "integer", "description": "滚动格数（正上负下）"},
                "x": {"type": "integer", "description": "可选：帧内横坐标"},
                "y": {"type": "integer", "description": "可选：帧内纵坐标"},
            },
            "required": ["clicks"],
        },
    },
    "wait": {
        "description": "等待指定秒数（界面渲染/动画需要时间）。等待后请自行截图或 verify 验证状态。",
        "parameters": {
            "type": "object",
            "properties": {
                "seconds": {"type": "number", "description": "等待秒数（建议 0.5~2）"},
            },
            "required": ["seconds"],
        },
    },
    "list_windows": {
        "description": "列出当前可见的桌面窗口（标题、PID、物理位置 rect）。桌面操作前先找目标窗口。",
        "parameters": {
            "type": "object",
            "properties": {
                "max_results": {"type": "integer", "description": "最多返回窗口数（默认 20）"},
            },
        },
    },
    "activate_window": {
        "description": "按标题子串激活窗口（恢复最小化并置前）。未命中返回窗口列表供参考。",
        "parameters": {
            "type": "object",
            "properties": {
                "title_contains": {"type": "string", "description": "窗口标题包含的文本（如 '记事本'）"},
            },
            "required": ["title_contains"],
        },
    },
    "clipboard_read": {
        "description": "读取系统剪贴板文本。用于：验证复制是否成功、取回别处复制的内容处理。",
        "parameters": {"type": "object", "properties": {}},
    },
    "clipboard_write": {
        "description": (
            "把文本写入系统剪贴板（免疫中文输入法）。"
            "用法：写剪贴板 → click 目标输入框 → press_key('ctrl+v') 粘贴，"
            "比逐字输入可靠（参考 IME 陷阱规避）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要写入剪贴板的文本"},
            },
            "required": ["text"],
        },
    },
    "cursor_position": {
        "description": "查询当前鼠标指针的物理像素坐标。用于验证悬停/移动效果、判断下一步落点。",
        "parameters": {"type": "object", "properties": {}},
    },
    "capture_state": {
        "description": (
            "把当前屏幕存为命名状态快照（capture_state('login_before')）。"
            "配合 verify_state 做确定性验证：操作前后各存/比一次，不靠肉眼猜。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "快照名（字母/数字/_-，如 login_before）"},
                "region": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "可选只快照区域 [left, top, width, height]",
                },
            },
            "required": ["name"],
        },
    },
    "verify_state": {
        "description": (
            "像素级断言：当前屏幕 vs capture_state 命名的快照。"
            "changed=true 表示界面已明显变化（操作生效/弹窗/跳转）；false 表示没动静（操作可能失败）。"
            "region 可选只比较局部；threshold=差异像素比例判定阈值（默认 0.02）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "capture_state 的快照名"},
                "region": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "可选只比较屏幕区域 [left, top, width, height]",
                },
                "threshold": {"type": "number", "description": "变化阈值 0~1（默认 0.02）"},
            },
            "required": ["name"],
        },
    },
    "set_window_frame": {
        "description": (
            "移动/缩放窗口。rect=[left, top, width, height]（与 region 同语义）。"
            "先恢复最小化再调整，返回实际几何。可把窗口摆到屏幕中央便于点击。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title_contains": {"type": "string", "description": "窗口标题包含的文本"},
                "rect": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "[left, top, width, height]",
                },
            },
            "required": ["title_contains", "rect"],
        },
    },
}

TOOL_NAMES = list(TOOL_DEFS)

# 串行执行集合：动作/写类工具（批量 tool_calls 时必须顺序执行，防乱序竞态；
# 并行仅留给只读查询类）——参考 OpenAI computer_call 的 parallel_tool_calls:false
SERIAL_TOOLS = {"click", "move", "drag", "type_text", "press_key", "scroll",
                "wait", "clipboard_write", "set_window_frame"}

# 动作后自动截图回填集合（wait/查询类不自动截）
_AUTO_SHOT_TOOLS = {"click", "move", "drag", "type_text", "press_key", "scroll",
                    "set_window_frame"}

# 记录到动作历史的工具
_HISTORY_TOOLS = {"click", "move", "drag", "type_text", "press_key", "scroll",
                  "wait", "set_window_frame"}

# 带坐标（帧→物理换算 + 高亮圈）的工具
_POINT_TOOLS = {"click", "move", "drag", "scroll"}

# ── handler 辅助 ────────────────────────────────────────────────────

def _region_arg(args, key="region"):
    region = args.get(key)
    if region and len(region) == 4:
        try:
            return tuple(int(v) for v in region)
        except (TypeError, ValueError):
            return None
    return None


def _ok_merge(result_json: str, **extra) -> str:
    """把附加字段合并进成功 JSON 结果（失败结果原样保留）。"""
    try:
        d = json.loads(result_json)
        if isinstance(d, dict) and not d.get("error"):
            d.update(extra)
            return json.dumps(d, ensure_ascii=False)
    except Exception:
        pass
    return result_json


def _annotate(body: str, history_line: str, shot: bool = True) -> str:
    """工具结果统一收尾：动作历史行 + 自动截图回填。"""
    if history_line:
        body = f"{body}\n{history_line}"
    return protocol.auto_shot(body) if shot else body


def _point_handler(name, args, act_fn, save_dir, debounce_s):
    """坐标动作统一包装：帧→物理换算 / 高亮圈 / 防抖 / 执行 / 历史 / 自动截图。"""
    x, y = args.get("x"), args.get("y")
    try:
        fx, fy = int(float(x)), int(float(y))
    except (TypeError, ValueError):
        return json.dumps({"error": f"{name} 需要数字 x/y"}, ensure_ascii=False)
    px, py = protocol.to_phys(fx, fy)
    if name in ("click", "move", "drag"):
        overlay.show_ring(px, py)
    protocol.debounce(debounce_s)
    result = act_fn(int(round(px)), int(round(py)))
    body = _ok_merge(result, physical=[int(round(px)), int(round(py))],
                     frame=[fx, fy])
    hist = protocol.record_action(name, f"{fx},{fy}")
    return _annotate(body, hist)


# ── handlers ─────────────────────────────────────────────────────────

def _screenshot(args, save_dir):
    body = capture.screenshot(save_dir=save_dir, region=_region_arg(args))
    return _ok_merge(body, hint="看图请调 view(path)，操作坐标基于 view 帧")


def _view(args, save_dir, model_width):
    path = args.get("path", "")
    if not path:
        return json.dumps({"error": "path 不能为空"}, ensure_ascii=False)
    p = Path(path)
    if not p.is_file():
        return json.dumps({"error": f"图片不存在: {path}"}, ensure_ascii=False)
    region = _region_arg(args)
    try:
        frame_path, rect, fw, fh = capture.make_frame(
            p, region=region, save_dir=save_dir, model_width=model_width)
    except Exception as e:
        return json.dumps({"error": f"view 帧生成失败: {e}"}, ensure_ascii=False)
    protocol.set_view_context(rect, fw, fh)
    kind = "zoom 区域" if region else "全屏"
    return (
        f"已查看图片: {p.resolve()}\n"
        f"可视帧 {fw}x{fh}（{kind}对应物理区域 [{rect[0]},{rect[1]},{rect[2]},{rect[3]}]）\n"
        f"坐标系: {protocol.view_context_desc()}\n"
        f"[IMAGE:{frame_path}]"
    )


def _make_handlers(save_dir, model_width, debounce_s):
    """构建 handler 表（绑定截图目录/帧宽/防抖间隔等运行时参数）。"""

    def _click(args):
        return _point_handler("click", args,
                              lambda px, py: act.click(px, py, button=args.get("button", "left"),
                                                       clicks=args.get("clicks", 1)),
                              save_dir, debounce_s)

    def _move(args):
        return _point_handler("move", args,
                              lambda px, py: act.move(px, py),
                              save_dir, debounce_s)

    def _drag(args):
        return _point_handler("drag", args,
                              lambda px, py: act.drag(px, py),
                              save_dir, debounce_s)

    def _scroll(args):
        px = py = None
        try:
            clicks = int(args.get("clicks", 0))
        except (TypeError, ValueError):
            return json.dumps({"error": "clicks 需要数字"}, ensure_ascii=False)
        if args.get("x") is not None and args.get("y") is not None:
            try:
                sx, sy = float(args["x"]), float(args["y"])
            except (TypeError, ValueError):
                return json.dumps({"error": "scroll 的 x/y 需要数字"}, ensure_ascii=False)
            # to_phys 对非法输入兜底 (0,0)——先校验数字，避免鼠标被移去屏幕左上角
            px, py = protocol.to_phys(sx, sy)
            overlay.show_ring(px, py)
        protocol.debounce(debounce_s)
        result = act.scroll(clicks, x=int(round(px)) if px is not None else None,
                            y=int(round(py)) if py is not None else None)
        hist = protocol.record_action("scroll", f"{clicks}格" +
                                      (f"@{args['x']},{args['y']}" if px is not None else ""))
        return _annotate(result, hist)

    def _type_text(args):
        text = str(args.get("text", ""))
        if not text:
            return json.dumps({"error": "text 不能为空"}, ensure_ascii=False)
        if not text.isascii():
            reason = _blocked_key_reason("ctrl+v")
            if reason:
                return json.dumps({"error": "非 ASCII 输入需要 Ctrl+V。" + reason}, ensure_ascii=False)
        protocol.debounce(debounce_s)
        result = act.type_text(text)
        preview = text[:20] + ("…" if len(text) > 20 else "")
        hist = protocol.record_action("type_text", f"'{preview}'({len(text)}字)")
        return _annotate(result, hist)

    def _press_key(args):
        keys = str(args.get("keys", ""))
        if not keys.strip():
            return json.dumps({"error": "keys 不能为空"}, ensure_ascii=False)
        reason = _blocked_key_reason(keys)
        if reason:
            return json.dumps({"error": reason}, ensure_ascii=False)
        protocol.debounce(debounce_s)
        result = act.press_key(keys, presses=args.get("presses", 1))
        hist = protocol.record_action("press_key", keys)
        return _annotate(result, hist)

    def _wait(args):
        result = act.wait(args.get("seconds", 0))
        try:
            s = float(args.get("seconds", 0))
        except (TypeError, ValueError):
            s = 0
        hist = protocol.record_action("wait", f"{s}s")
        return _annotate(result, hist, shot=False)

    def _clipboard_write(args):
        text = str(args.get("text", ""))
        if not text:
            return json.dumps({"error": "text 不能为空"}, ensure_ascii=False)
        result = act.clipboard_write(text)
        hist = protocol.record_action("clipboard_write", f"{len(text)}字")
        return _annotate(result, hist, shot=False)

    def _set_window_frame(args):
        rect = args.get("rect")
        if not rect or len(rect) != 4:
            return json.dumps({"error": "rect 需要 [left, top, width, height]"},
                              ensure_ascii=False)
        result = window.set_window_frame(args.get("title_contains", ""), rect)
        hist = protocol.record_action("set_window_frame",
                                      f"{args.get('title_contains', '')} {list(rect)}")
        return _annotate(result, hist)

    return {
        "screenshot": lambda args: _screenshot(args, save_dir),
        "view": lambda args: _view(args, save_dir, model_width),
        "click": _click,
        "move": _move,
        "drag": _drag,
        "type_text": _type_text,
        "press_key": _press_key,
        "scroll": _scroll,
        "wait": _wait,
        "list_windows": lambda args: window.list_windows(args.get("max_results", 20)),
        "activate_window": lambda args: window.activate_window(args.get("title_contains", "")),
        "clipboard_read": lambda args: act.clipboard_read(),
        "clipboard_write": _clipboard_write,
        "cursor_position": lambda args: act.cursor_position(),
        "capture_state": lambda args: verify.capture_state(args.get("name", ""),
                                                           region=_region_arg(args),
                                                           save_dir=save_dir),
        "verify_state": lambda args: verify.verify_state(args.get("name", ""),
                                                         region=_region_arg(args),
                                                         threshold=args.get("threshold", 0.02),
                                                         save_dir=save_dir),
        "set_window_frame": _set_window_frame,
    }


# ── 安全确认监听（config vision.confirmations: true 时启用） ─────────

_confirm_listener = None  # 模块级引用，unregister 时退订


def _make_confirm_listener(vcfg: dict):
    """构建 BeforeToolCallEvent 监听：敏感按键/超长输入 → TUI 审批。"""
    sensitive_keys = {k.strip().lower() for k in
                      str(vcfg.get("sensitive_keys", "")).split(",") if k.strip()}
    text_len = int(vcfg.get("sensitive_text_len") or 300)

    def _listener(ev):
        if ev.cancelled or not sensitive_keys:
            return
        hit = ""
        if ev.tool_name == "press_key":
            keys = str(ev.args.get("keys", "")).lower().replace(" ", "")
            if keys in sensitive_keys:
                hit = f"按键 {keys}"
        elif ev.tool_name == "type_text":
            text = str(ev.args.get("text", ""))
            if text_len > 0 and len(text) >= text_len:
                hit = f"输入 {len(text)} 字符（超 {text_len}）"
        if not hit:
            return
        reply = ask_user_handler({
            "question": f"桌面操作确认: agent 要执行「{hit}」",
            "options": [{"label": "允许", "description": "执行此操作"},
                        {"label": "拒绝", "description": "取消此操作"}],
            "context": f"工具: {ev.tool_name}，参数: {json.dumps(ev.args, ensure_ascii=False)[:200]}",
        })
        try:
            ans = json.loads(reply).get("answer", "")
        except Exception:
            ans = ""
        if ans != "允许":
            ev.cancelled = True
            ev.cancel_reason = f"用户拒绝（{hit}）"

    return _listener


def _ensure_confirm_listener(vcfg: dict):
    global _confirm_listener
    _remove_confirm_listener()
    if not vcfg.get("confirmations"):
        return
    _confirm_listener = _make_confirm_listener(vcfg)
    event_bus.subscribe(BeforeToolCallEvent, _confirm_listener)


def _remove_confirm_listener():
    global _confirm_listener
    if _confirm_listener is not None:
        try:
            event_bus.unsubscribe(BeforeToolCallEvent, _confirm_listener)
        except Exception:
            pass
        _confirm_listener = None


# ── 注册入口 ─────────────────────────────────────────────────────────

def register_vision_tools(agent, config=None):
    """把 17 个 vision 工具注册到 agent.tools（幂等，重复注册自动覆盖）。

    config: 完整配置 dict（含 vision 节）或 None。注册时同步：
    - 动作类工具 → agent.serial_tool_names（AgentLoop 批量动作顺序执行）
    - 运行时参数（自动截图/防抖/帧宽/高亮圈/安全确认）按 config vision 节设置
    """
    vcfg = {}
    if isinstance(config, dict):
        vcfg = config.get("vision", {}) or {}
    save_dir = (vcfg.get("screenshots_dir") or "").strip() or None
    model_width = int(vcfg.get("max_image_size") or 1280)
    debounce_s = float(vcfg.get("action_debounce") or 0.12)
    protocol.configure_auto_shot(bool(vcfg.get("auto_screenshot", True)),
                                 float(vcfg.get("auto_shot_delay") or 0.35), save_dir)
    protocol.reset_view_context()
    protocol.history_reset()
    overlay.set_enabled(bool(vcfg.get("cursor_ring", True)))

    handlers = _make_handlers(save_dir, model_width, debounce_s)
    for name in TOOL_NAMES:
        tdef = TOOL_DEFS[name]
        agent.tools.register(name, tdef["description"], tdef["parameters"], handlers[name])

    # 串行集合同步 + loop 工具表快照刷新（AgentLoop 每次请求按快照发工具表；
    # 这里同步后，非 cli 调用方（测试/嵌入式）注册完即可直接 agent.run 生效）
    if hasattr(agent, "serial_tool_names"):
        agent.serial_tool_names.update(SERIAL_TOOLS)
        loop = getattr(agent, "loop", None)
        if loop is not None:
            loop.serial_tool_names = agent.serial_tool_names
            loop.tool_defs = agent.tools.get_definitions()

    # 安全确认（opt-in：config vision.confirmations）
    _ensure_confirm_listener(vcfg)
    return list(TOOL_NAMES)


def unregister_vision_tools(agent):
    """移除全部 vision 工具并清理注册副作用（/vision off 时使用）。"""
    for name in TOOL_NAMES:
        agent.tools.unregister(name)
    if hasattr(agent, "serial_tool_names"):
        agent.serial_tool_names.difference_update(SERIAL_TOOLS)
        loop = getattr(agent, "loop", None)
        if loop is not None:
            loop.serial_tool_names = agent.serial_tool_names
            loop.tool_defs = agent.tools.get_definitions()
    _remove_confirm_listener()
    protocol.reset_view_context()
