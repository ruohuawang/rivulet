"""rivulet.stream — Stream CUA 模式（实时屏幕流 + 流式动作 DSL + 快慢双循环）。

G1.1-R：循环导入在 ``rivulet/effects/guard.py`` 处结构性断开（延迟导入
``ActionCommand`` / ``GUI_ACTIONS``），本包保持原有 eager 导出语义，
确保 ``import rivulet.effects.guard`` 单模块导入与既有导入顺序均正常。
"""
from rivulet.stream.actions import ActionCommand, CoordMapper, LineActionParser, parse_action_line
from rivulet.stream.executor import ActionExecutor, DryRunExecutor
from rivulet.stream.llm import MockStreamLLM, StreamLLM, build_stream_llm_config
from rivulet.stream.runtime import StreamConfig, StreamRuntime, parse_reflect_json
from rivulet.stream.screen import ScreenFrame, capture_frame, frame_from_image, visual_diff_ratio

__all__ = [
    "ActionCommand", "CoordMapper", "LineActionParser", "parse_action_line",
    "ActionExecutor", "DryRunExecutor",
    "MockStreamLLM", "StreamLLM", "build_stream_llm_config",
    "StreamConfig", "StreamRuntime", "parse_reflect_json",
    "ScreenFrame", "capture_frame", "frame_from_image", "visual_diff_ratio",
]
