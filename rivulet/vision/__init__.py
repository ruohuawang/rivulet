"""rivulet[vision] — Computer Use Agent 可选模块（屏幕感知 + pyautogui 操作）。

安装: pip install rivulet[vision]
开启: config.yaml `vision.enabled: true`，或 TUI 内 `/vision on`（默认关闭）。
核心包不依赖本模块；模块间互相独立，可单独构建无 vision 的 rivulet。

模块构成:
- capture:   屏幕截图 + make_frame 模型帧生成（缩放/zoom 裁剪，坐标协议 v2 基础）
- protocol:  会话协议状态（帧→物理坐标换算 / 动作历史 / 防抖 / 自动截图）
- act:       鼠标键盘操作 + 剪贴板读写 + cursor_position（pyautogui 后端）
- window:    窗口管理（list/activate/set_frame，纯 ctypes，Windows）
- overlay:   agent 光标高亮圈（Windows 透明置顶，纯 ctypes）
- verify:    capture_state/verify_state 屏幕状态快照与像素级断言
- tools:     17 个工具定义与注册入口（感知 3/动作 7/窗口 3/剪贴板 2/验证 2）
"""
from rivulet.vision.tools import TOOL_DEFS, TOOL_NAMES, register_vision_tools, unregister_vision_tools

__version__ = "0.2.0"

# 依赖探测（安装 rivulet[vision] 后自动满足）
_REQUIRED_MODULES = ("pyautogui", "PIL", "pyperclip")


def is_available() -> tuple:
    """依赖探测: 返回 (ok: bool, missing: list[str])。"""
    import importlib
    missing = []
    for mod in _REQUIRED_MODULES:
        try:
            importlib.import_module(mod)
        except ImportError:
            missing.append(mod)
    return (not missing, missing)


def ensure_available() -> None:
    """依赖缺失时抛出带安装指引的 ImportError。"""
    ok, missing = is_available()
    if not ok:
        raise ImportError(
            f"rivulet[vision] 依赖缺失: {', '.join(missing)}，请先安装: pip install rivulet[vision]"
        )
