"""vision 会话协议状态 — 坐标上下文 / 动作历史 / 防抖 / 自动截图。

坐标协议 v2（参考 computer-use-demo 双帧缩放 + OpenAI 120ms 防抖）：
- 模型只观察 view 生成的"模型帧"（缩放到 max_image_size 宽）
- click/move/drag/scroll 收到的是帧坐标 → to_phys() 换算回物理像素
- 换算上下文（phys_rect + frame 尺寸）由 view 工具每次设置
- 未 view 过时坐标直通（向后兼容纯物理调用）

所有状态为模块级单例：rivulet 一次只跑一个主 agent，且工具注册是幂等的。
线程安全：动作可能来自 AgentLoop 的并行/串行线程，防抖用锁保护。
"""
import json
import threading
import time
from collections import deque
from typing import Optional

_lock = threading.Lock()
_last_action_ts: float = 0.0

# 最近一次 view 的坐标映射：{"rect": [l,t,r,b](物理), "fw": int, "fh": int}
_ctx: dict = {"rect": None, "fw": 0, "fh": 0}

# 动作历史（结构化回放，最近 N 步）
_action_hist: deque = deque(maxlen=10)

# 自动截图运行时参数（register_vision_tools 时按 config 设置）
_auto = {"enabled": False, "delay": 0.35, "save_dir": None}

_ACTION_SUMMARY_MAX = 60


def set_view_context(phys_rect, frame_w: int, frame_h: int) -> None:
    """view 工具调用后设置坐标映射上下文。phys_rect=[l,t,r,b] 物理像素。"""
    with _lock:
        _ctx["rect"] = [int(v) for v in phys_rect]
        _ctx["fw"] = int(frame_w)
        _ctx["fh"] = int(frame_h)


def reset_view_context() -> None:
    with _lock:
        _ctx["rect"] = None
        _ctx["fw"] = 0
        _ctx["fh"] = 0


def view_context_desc() -> str:
    """当前坐标上下文的文本描述（view 返回中附带，提示模型坐标系）。"""
    with _lock:
        rect, fw, fh = _ctx["rect"], _ctx["fw"], _ctx["fh"]
    if not rect:
        return "（尚无 view 帧，坐标 = 物理像素）"
    return (f"当前帧 {fw}x{fh} 对应物理区域 [{rect[0]},{rect[1]}]-[{rect[2]},{rect[3]}]"
            f"；x/y 请用帧内坐标 0~{fw - 1}/0~{fh - 1}，系统自动换算物理像素")


def to_phys(x, y) -> tuple:
    """帧坐标 → 物理坐标。无上下文时原样返回（兼容旧调用）。"""
    with _lock:
        rect, fw, fh = _ctx["rect"], _ctx["fw"], _ctx["fh"]
    if not rect or fw <= 0:
        try:
            return float(x), float(y)
        except (TypeError, ValueError):
            return 0.0, 0.0
    try:
        fx, fy = float(x), float(y)
    except (TypeError, ValueError):
        return 0.0, 0.0
    rw, rh = rect[2] - rect[0], rect[3] - rect[1]
    px = rect[0] + fx * rw / fw
    py = rect[1] + fy * rh / fh
    # 越界钳制：帧外坐标不会落到屏幕外太远
    px = max(rect[0], min(px, rect[2] - 1))
    py = max(rect[1], min(py, rect[3] - 1))
    return px, py


def record_action(name: str, summary: str) -> str:
    """记录一步动作，返回最近 N 步的结构化历史摘要（供工具结果回放）。

    summary 建议形如 "click(640,400)" / "type_text(12字)"；过长自动截断。
    """
    with _lock:
        _action_hist.append({"name": name, "at": time.strftime("%H:%M:%S"),
                             "sum": summary[:_ACTION_SUMMARY_MAX]})
        snap = list(_action_hist)
    line = "  |  ".join(f"{i + 1}.{h['name']}({h['sum']})" for i, h in enumerate(snap))
    return f"动作历史({len(snap)}): {line}"


def history_reset() -> None:
    with _lock:
        _action_hist.clear()


def debounce(interval: float) -> None:
    """批量动作间防抖：距上一次动作不足 interval 秒则补齐等待。

    OpenAI computer_call 参考值 120ms；config vision.action_debounce 可调。
    """
    global _last_action_ts
    if interval <= 0:
        return
    with _lock:
        elapsed = time.time() - _last_action_ts
        if elapsed < interval:
            _last_action_ts = time.time()
            need = interval - elapsed
        else:
            _last_action_ts = time.time()
            return
    time.sleep(need)


def configure_auto_shot(enabled: bool, delay: float, save_dir: Optional[str]) -> None:
    with _lock:
        _auto["enabled"] = bool(enabled)
        _auto["delay"] = float(delay or 0.35)
        _auto["save_dir"] = save_dir


def auto_shot(body: str) -> str:
    """动作执行后自动截图回填（视觉闭环自驱动）：body 尾部追加截图标记。

    - enabled=false（config vision.auto_screenshot: false）→ 原样返回
    - 截图走真实抓屏（等 auto_shot_delay 秒让界面渲染稳定）
    - 返回文本追加 [IMAGE:path]，由 AgentLoop 请求前展开为 image_url
    """
    if not _auto["enabled"]:
        return body
    with _lock:
        delay = _auto["delay"]
        save_dir = _auto["save_dir"]
    time.sleep(delay)
    from rivulet.vision import capture
    r = json.loads(capture.screenshot(save_dir=save_dir))
    if not r.get("ok"):
        return f"{body}\n（自动截图失败: {r.get('error', '')}）"
    path = r["path"]
    return f"{body}\n[auto] 动作后截图: {path}\n[IMAGE:{path}]"
