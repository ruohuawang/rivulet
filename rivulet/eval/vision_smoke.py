"""vision 模块离线冒烟测试 — 不依赖真实 LLM，验证感知/标记/展开/协议/注册全链路。

用法: python rivulet/eval/vision_smoke.py
退出码: 0=全部通过, 1=存在失败项
注意: 无交互桌面（远程/服务会话）下真实截图不可用，自动改用合成图验证管线。
协议 v2 的坐标换算/历史/防抖为纯逻辑，任何环境均可验证。
"""
import base64
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

PASS, FAIL = 0, 0

EXPECTED_TOOLS = [
    # 感知
    "screenshot", "view", "cursor_position",
    # 动作
    "click", "move", "drag", "type_text", "press_key", "scroll", "wait",
    # 窗口
    "list_windows", "activate_window", "set_window_frame",
    # 剪贴板
    "clipboard_read", "clipboard_write",
    # 验证
    "capture_state", "verify_state",
]


def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name} {detail}")


def main():
    print("== rivulet[vision] 冒烟测试 ==")

    # 1. 依赖探测 + 工具清单
    from rivulet.vision import is_available, TOOL_NAMES
    ok, missing = is_available()
    check("依赖探测 (pyautogui/PIL/pyperclip)", ok, f"缺失: {missing}")
    if not ok:
        print("  → 请先安装: pip install rivulet[vision]")
        sys.exit(1)
    check("工具清单 17 个", len(TOOL_NAMES) == 17, f"实际 {len(TOOL_NAMES)}: {TOOL_NAMES}")
    for req in EXPECTED_TOOLS:
        check(f"必备工具 {req}", req in TOOL_NAMES)

    # 2. 协议 v2 纯逻辑：帧→物理换算 / 历史 / 防抖
    from rivulet.vision import protocol
    protocol.reset_view_context()
    check("无 view 上下文坐标直通", protocol.to_phys(100, 200) == (100.0, 200.0))
    protocol.set_view_context([0, 0, 2560, 1600], 1280, 800)   # 全屏缩小 1/2 帧
    x, y = protocol.to_phys(640, 400)
    check("帧坐标→物理换算 (1/2 缩放)", (round(x), round(y)) == (1280, 800),
          f"got ({x}, {y})")
    protocol.set_view_context([100, 50, 900, 650], 1280, 800)  # zoom 区域 800x600
    x, y = protocol.to_phys(640, 400)
    check("zoom 区域换算偏移", (round(x), round(y)) == (500, 350),
          f"got ({x}, {y})")
    protocol.set_view_context([0, 0, 100, 100], 1280, 800)
    check("越界坐标钳制", tuple(round(v) for v in protocol.to_phys(5000, 5000)) == (99, 99))
    protocol.reset_view_context()
    h1 = protocol.record_action("click", "640,400")
    check("动作历史首条", h1.startswith("动作历史(1): 1.click"), h1)
    h2 = protocol.record_action("type_text", "中文示例文本(6字)")
    check("动作历史追加回放", "1.click" in h2 and "2.type_text" in h2, h2)
    protocol.history_reset()
    h3 = protocol.record_action("click", "1,2")
    check("history_reset 生效", h3 == "动作历史(1): 1.click(1,2)", h3)
    t0 = time.time()
    protocol.debounce(0)
    check("防抖 0s 不等待", (time.time() - t0) < 0.1)
    protocol.configure_auto_shot(False, 0.35, None)
    check("auto_shot 关闭原样返回", protocol.auto_shot("body") == "body")

    # 2.5 verify 像素 diff 算法（合成图离线验证，无桌面依赖）
    from PIL import Image as _PI
    from rivulet.vision.verify import _diff_ratio
    wa = _PI.new("RGB", (400, 300), (255, 255, 255))
    check("diff 相同图 = 0", _diff_ratio(wa, wa.copy()) == 0.0,
          f"{_diff_ratio(wa, wa.copy())}")
    wb = _PI.new("RGB", (400, 300), (0, 0, 0))
    check("diff 全黑 vs 全白 ≈ 1", _diff_ratio(wa, wb) > 0.99, f"{_diff_ratio(wa, wb)}")
    wc = wa.copy()
    for x in range(200, 400):  # 右半屏涂黑 → 应约 0.5
        for y in range(300):
            wc.putpixel((x, y), (0, 0, 0))
    check("diff 半屏涂黑 ≈ 0.5", abs(_diff_ratio(wa, wc) - 0.5) < 0.06,
          f"{_diff_ratio(wa, wc)}")
    wd = _PI.new("RGB", (400, 300), (245, 245, 245))  # 整体亮度微变（差 10 < 12）
    check("diff 亮度微变 = 0（抗噪阈值）", _diff_ratio(wa, wd) == 0.0,
          f"{_diff_ratio(wa, wd)}")

    # 3. 截图落盘（文件名时间戳）；无桌面环境改用合成图
    from rivulet.vision.capture import screenshot, timestamp_name
    from rivulet.core import WORKSPACE_ROOT
    ts = timestamp_name()
    check("时间戳文件名格式", re.fullmatch(r"\d{8}_\d{6}_\d{3}", ts) is not None, ts)
    r = json.loads(screenshot())
    shot_path = ""
    if r.get("ok"):
        p = Path(r["path"])
        check("截图落盘存在", p.is_file() and p.suffix == ".png", str(p))
        check("截图文件名时间戳", re.fullmatch(r"\d{8}_\d{6}_\d{3}\.png", p.name) is not None, p.name)
        check("截图尺寸", r.get("width", 0) > 0 and r.get("height", 0) > 0,
              f"{r.get('width')}x{r.get('height')}")
        shot_path = str(p)
    else:
        print(f"  ! 真实截图不可用（环境无交互桌面）: {r.get('error', '')}")
        print("  ! 改用合成图继续验证 view/展开/协议链路")
        from PIL import Image
        fallback = WORKSPACE_ROOT / "screenshots" / "smoke_fallback.png"
        Image.new("RGB", (320, 200), (30, 120, 200)).save(fallback, format="PNG")
        shot_path = str(fallback)

    # 4. view 标记 → core 展开 → data URI（协议合法性 + 幂等 + 缓存）
    from rivulet.core import expand_image_markers
    marker = f"已读取图片: {shot_path}\n[IMAGE:{shot_path}]"
    msgs = [
        {"role": "user", "content": "请查看屏幕并点击开始按钮"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function",
                                                             "function": {"name": "view", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": marker},
    ]
    expanded = expand_image_markers(msgs)
    for m in expanded:
        if m.get("role") == "tool":
            check(f"tool 消息 content 为字符串 ({m['tool_call_id']})", isinstance(m["content"], str))
    img_user = [m for m in expanded if m.get("role") == "user"
                and isinstance(m.get("content"), list)
                and any(p.get("type") == "image_url" for p in m["content"])]
    check("展开出含 image_url 的 user 消息", len(img_user) == 1)
    if img_user:
        part = next(p for p in img_user[0]["content"] if p["type"] == "image_url")
        uri = part["image_url"]["url"]
        check("data URI 前缀", uri.startswith("data:image/jpeg;base64,"))
        try:
            raw = base64.b64decode(uri.split(",", 1)[1])
            check("JPEG 可解码", raw[:2] == b"\xff\xd8", f"{len(raw)} bytes")
        except Exception as e:
            check("JPEG 可解码", False, str(e))
    check("原消息未被修改（纯文本持久化）",
          all(isinstance(m.get("content"), str) for m in msgs))
    t0 = time.time()
    expand_image_markers(msgs)
    check("图片 LRU 缓存生效", (time.time() - t0) < 0.5)

    # 5. 窗口枚举（Windows 桌面）
    from rivulet.vision.window import list_windows
    if sys.platform.startswith("win"):
        wr = json.loads(list_windows())
        check("list_windows 可用", wr.get("ok", False), wr.get("error", ""))
        if wr.get("ok"):
            check("窗口列表非空", wr.get("count", 0) > 0, f"count={wr.get('count')}")
    else:
        print("  - 非 Windows，跳过窗口枚举")

    # 6. 工具注册链路（cli.build_agent 的等价离线验证）
    from rivulet.core import LLMConfig, Agent
    from rivulet.vision import register_vision_tools, unregister_vision_tools
    agent = Agent(llm_config=LLMConfig(model="smoke-test"))
    names = register_vision_tools(agent, {"vision": {"enabled": True}})
    check("注册 17 个工具", len(names) == 17, f"实际 {len(names)}")
    check("Agent.tools 含 view", agent.tools.has("view"))
    check("Agent.tools 含 click", agent.tools.has("click"))
    check("Agent.tools 含 verify_state", agent.tools.has("verify_state"))
    check("动作类注册串行集合", {"click", "type_text", "press_key"} <= agent.serial_tool_names,
          f"serial={sorted(agent.serial_tool_names)}")
    check("查询类不在串行集合", not ({"screenshot", "list_windows"} & agent.serial_tool_names))
    vres = agent.tools.dispatch("view", {"path": shot_path})
    check("view 工具返回标记", "[IMAGE:" in vres, vres[:80])
    check("view 返回坐标系描述", "帧" in vres and "物理区域" in vres, vres[:120])
    exp = expand_image_markers([{"role": "user", "content": "看图"},
                                {"role": "tool", "tool_call_id": "x", "content": vres}])
    has_img = any(isinstance(m.get("content"), list) and any(
        p.get("type") == "image_url" for p in m["content"]) for m in exp)
    check("注册后 view 闭环可展开", has_img)
    # 安全相关错误路径（无需真实桌面）
    vbad = json.loads(agent.tools.dispatch("capture_state", {"name": "非法 name!"}))
    check("capture_state 非法名报错", "error" in vbad, vbad.get("error", ""))
    vmiss = json.loads(agent.tools.dispatch("verify_state", {"name": "no_such_snap"}))
    check("verify_state 缺快照报错", "error" in vmiss, vmiss.get("error", ""))
    unregister_vision_tools(agent)
    check("unregister 后工具移除", not agent.tools.has("screenshot"))
    check("unregister 清理串行集合", "click" not in agent.serial_tool_names)

    print(f"\n结果: {PASS} 通过, {FAIL} 失败")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
