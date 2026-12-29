"""鼠标键盘操作 — 后端统一 pyautogui（决策 2）。

坐标语义：屏幕绝对坐标（pyautogui 约定），与截图像素一一对应。
所有函数返回 JSON 字符串，失败带 error 字段（模型可自纠）。

G1.1-R：新增真实浏览器任务入口识别（``detect_browser_task_goal`` /
``describe_browser_scope``）与旧像素路径的能力限制说明；原有像素函数保持不变。
"""
import json
import re
import time
import threading

_key_lock = threading.RLock()
_held_keys = []
_key_epoch = 0


def release_held_keys():
    """Release only keys held by this process and invalidate pending chords."""
    global _key_epoch
    with _key_lock:
        _key_epoch += 1
        _release_keys_locked()


def _release_keys_locked():
    with _key_lock:
        if not _held_keys:
            return
        pyautogui = _import_pyautogui()
        for key in reversed(_held_keys):
            try:
                # Cleanup must work even when pyautogui's corner fail-safe fires.
                release = getattr(getattr(pyautogui, "platformModule", None), "_keyUp", None)
                if release is not None:
                    release(key)
                else:
                    pyautogui.keyUp(key, _pause=False)
            except Exception:
                pass
        _held_keys.clear()


def _safe(fn, *args, **kwargs) -> str:
    """执行 pyautogui 操作，统一异常兜底。"""
    try:
        fn(*args, **kwargs)
        return json.dumps({"ok": True}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"{e}"}, ensure_ascii=False)


def _import_pyautogui():
    try:
        import pyautogui
        return pyautogui
    except ImportError as e:
        raise ImportError(f"rivulet[vision] 未安装: {e}")


def click(x=None, y=None, button="left", clicks=1, interval=0.1) -> str:
    """鼠标点击（绝对坐标；x/y 缺省为当前位置）。button: left/right/middle。"""
    pyautogui = _import_pyautogui()
    return _safe(pyautogui.click, x, y, button=button, clicks=clicks, interval=interval)


def move(x, y, duration=0.2) -> str:
    """移动鼠标到绝对坐标。"""
    pyautogui = _import_pyautogui()
    return _safe(pyautogui.moveTo, x, y, duration=duration)


def drag(x, y, duration=0.3, button="left") -> str:
    """从当前位置拖拽到目标坐标。"""
    pyautogui = _import_pyautogui()
    return _safe(pyautogui.dragTo, x, y, duration=duration, button=button)


def type_text(text, interval=0.05) -> str:
    """键盘输入文本。

    pyautogui.write 仅支持 ASCII；中文/非 ASCII 自动走剪贴板 + Ctrl+V
    （pyperclip 后端，pyautogui 自带依赖）。
    """
    pyautogui = _import_pyautogui()
    try:
        if text.isascii():
            pyautogui.write(text, interval=interval)
        else:
            _clipboard_backend().copy(text)
            result = json.loads(press_key("ctrl+v"))
            if not result.get("ok"):
                return json.dumps(result, ensure_ascii=False)
        return json.dumps({"ok": True, "chars": len(text)}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"type_text 失败: {e}"}, ensure_ascii=False)


def press_key(keys, presses=1, interval=0.05) -> str:
    """按键/组合键。

    - keys 含 "+" 时按组合键处理: "ctrl+c"、"win+r"、"alt+tab"
    - 单个键名按 pyautogui 键名: enter/tab/win/esc/backspace/space/up...
    """
    pyautogui = _import_pyautogui()
    try:
        from rivulet.vision.key_policy import normalize_combo
        keys = normalize_combo(keys)
        parts = keys.split("+")
        with _key_lock:
            epoch = _key_epoch
        for _ in range(presses if len(parts) == 1 else 1):
            try:
                for key in parts:
                    with _key_lock:
                        if epoch != _key_epoch:
                            raise RuntimeError("紧急停止，按键已取消")
                        backend_key = "+" if key == "plus" else key
                        pyautogui.keyDown(backend_key, _pause=False)
                        _held_keys.append(backend_key)
            finally:
                _release_keys_locked()
            if interval and len(parts) == 1:
                time.sleep(interval)
        return json.dumps({"ok": True}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"press_key 失败: {e}"}, ensure_ascii=False)


def scroll(clicks, x=None, y=None) -> str:
    """滚轮滚动（正数向上，负数向下）；x/y 可选先移动鼠标到目标位置。"""
    pyautogui = _import_pyautogui()
    try:
        if x is not None and y is not None:
            pyautogui.moveTo(x, y)
        pyautogui.scroll(int(clicks))
        return json.dumps({"ok": True}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"scroll 失败: {e}"}, ensure_ascii=False)


def wait(seconds) -> str:
    """等待 seconds 秒（操作后界面稳定，再截图验证）。钳制 0~60s：模型误传巨值
    （如 3600）时单次 sleep 会长时间卡死对话，且串行执行中 /break 无法打断。"""
    try:
        s = min(60.0, max(0.0, float(seconds)))
    except (TypeError, ValueError):
        return json.dumps({"error": f"seconds 非法: {seconds}"}, ensure_ascii=False)
    time.sleep(s)
    return json.dumps({"ok": True, "waited": s}, ensure_ascii=False)


def cursor_position() -> str:
    """查询当前鼠标指针的屏幕坐标。"""
    pyautogui = _import_pyautogui()
    try:
        x, y = pyautogui.position()
        return json.dumps({"ok": True, "x": int(x), "y": int(y)}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"cursor_position 失败: {e}"}, ensure_ascii=False)


def _clipboard_backend():
    """剪贴板后端：优先 pyperclip（pyautogui 自带依赖）。"""
    try:
        import pyperclip
        return pyperclip
    except ImportError as e:
        raise ImportError(f"剪贴板依赖 pyperclip 缺失: {e}")


def clipboard_read(max_len=50000) -> str:
    """读取系统剪贴板文本（超长截断）。"""
    try:
        cb = _clipboard_backend()
        text = cb.paste() or ""
        if len(text) > max_len:
            text = text[:max_len] + f"\n...<truncated {len(text) - max_len} chars>"
        return json.dumps({"ok": True, "chars": len(text), "text": text}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"clipboard_read 失败: {e}"}, ensure_ascii=False)


def clipboard_write(text) -> str:
    """写入系统剪贴板（可用于复制一段内容再粘贴到别处，免疫 IME）。"""
    try:
        cb = _clipboard_backend()
        cb.copy(str(text))
        return json.dumps({"ok": True, "chars": len(str(text))}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"clipboard_write 失败: {e}"}, ensure_ascii=False)


# ── G1.1-R：真实浏览器任务入口识别与任务级授权文案 ─────────────────────
_BROWSER_GOAL_RE = re.compile(
    r"浏览器|网页|网站|网址|链接|站点|登录页|表单|搜索页|打开\s*http|"
    r"firefox|chrome|chromium|edge|browser|webpage|website|web\s*page|url|"
    r"https?://", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>\"'）)\]，,；;]+", re.IGNORECASE)
_FRAME_TOKEN_RE = re.compile(r"frame:\d+:[A-Za-z0-9_.-]+")
_DEFAULT_BROWSER_ACTIONS = ("navigate", "read", "scroll", "click", "fill")
_PIXEL_CAPABILITY_LIMIT = (
    "能力限制：桌面像素路径无法读取真实网页 origin 与控件语义，"
    "仅能沿既有受控流程逐次审批执行，不提供站点级任务授权；"
    "如需一次任务授权，请显式启动受控可见浏览器会话（ControlledBrowserSession）。"
)


def _human_goal_text(goal: str) -> str:
    """把目标文本转成人类可读描述；绝不把 frame 字符串当作应用名。"""
    text = str(goal or "").strip()
    text = _FRAME_TOKEN_RE.sub("当前屏幕", text)
    return text[:500]


def _normalize_origins(origins) -> tuple[str, ...]:
    from rivulet.kernel.task_grants import normalize_origin
    out = []
    for raw in (origins or ()):
        try:
            out.append(normalize_origin(str(raw)))
        except ValueError:
            continue
    return tuple(dict.fromkeys(out))


def detect_browser_task_goal(goal: str, *, allowed_origins=()) -> dict:
    """识别是否应进入真实受控浏览器路径（仅识别，不启动、不伪造可信上下文）。

    返回的 ``origins`` 仅来自目标中显式出现的 URL 或调用方传入的 ``allowed_origins``；
    未显式给出 origin 时为空，须由真实 ``page.url`` 在会话中补充。
    """
    text = _human_goal_text(goal)
    urls = _URL_RE.findall(text)
    origins = _normalize_origins(list(urls) + list(allowed_origins or ()))
    is_browser = bool(_BROWSER_GOAL_RE.search(text) or urls or origins)
    actions = _DEFAULT_BROWSER_ACTIONS
    reason = ""
    if is_browser:
        reason = "目标包含浏览器/网页语义或显式 origin，进入受控可见浏览器路径"
    else:
        reason = "普通桌面任务，沿用既有像素路径与逐次审批"
    return {
        "is_browser_task": is_browser,
        "human_goal": text,
        "origins": origins,
        "actions": actions,
        "engine": "firefox",  # Firefox 优先；无法驱动时须用户显式选择 chromium
        "reason": reason,
        "capability_limitation": "" if is_browser else _PIXEL_CAPABILITY_LIMIT,
    }


def describe_browser_scope(goal: str, origins=(), actions=(), *,
                           app_identity: str = "", ttl_s: float = 600,
                           task_id: str = "", run_id: str = "") -> dict:
    """生成任务级授权弹窗所需的人类可读范围描述（不含 frame 字符串作为应用名）。"""
    from rivulet.kernel.task_grants import DEFAULT_GRANT_TTL_S
    human_goal = _human_goal_text(goal)
    norm_origins = _normalize_origins(origins)
    clean_actions = tuple(sorted(
        str(a).strip().lower() for a in (actions or _DEFAULT_BROWSER_ACTIONS)
        if str(a).strip().lower() in set(_DEFAULT_BROWSER_ACTIONS)
    ))
    # app_identity 只能来自真实浏览器可执行文件；frame:93:key 等一律不得出现
    raw_app = str(app_identity or "").strip()
    if _FRAME_TOKEN_RE.search(raw_app) or raw_app.startswith("frame:"):
        raw_app = ""
    shown_app = raw_app or "受控可见浏览器（启动后确认 firefox.exe / chrome.exe）"
    ttl = float(ttl_s or DEFAULT_GRANT_TTL_S)
    lines = [
        f"任务目标：{human_goal or '（未填写）'}",
        f"真实应用：{shown_app}",
        f"授权站点：{', '.join(norm_origins) or '（待真实 page.url 确认）'}",
        f"允许动作：{', '.join(clean_actions)}",
        f"有效期：{int(ttl)} 秒（可随时撤销）",
        "密码 / 支付 / 提交 / 上传 / 下载 / 弹窗 / 跨域 / 重定向需独立确认。",
    ]
    return {
        "title": "任务级浏览器授权",
        "human_goal": human_goal,
        "app_identity": shown_app,
        "origins": norm_origins,
        "actions": clean_actions,
        "ttl_s": ttl,
        "task_id": str(task_id or ""),
        "run_id": str(run_id or ""),
        "revoke_hint": "可随时撤销；撤销后所有后续动作立即失效，且拒绝后不重复弹窗。",
        "sensitive_notice": "敏感提交、密码、支付、上传/下载、文件选择、新标签、跨域与重定向一律独立确认或阻断。",
        "dialog_text": "\n".join(lines),
        "capability_limitation": "",
    }


def describe_pixel_capability_limit(goal: str = "") -> dict:
    """旧像素路径的单次审批 + 明确能力限制说明。"""
    return {
        "is_browser_task": False,
        "human_goal": _human_goal_text(goal),
        "approval_mode": "single_action",
        "capability_limitation": _PIXEL_CAPABILITY_LIMIT,
    }
