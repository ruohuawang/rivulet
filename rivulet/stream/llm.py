"""Stream CUA 的 LLM 封装 — 复用 core.LLMClient（OpenAI 兼容 / 内网流式网关）。

- StreamLLM：真实视觉模型。stream() 以纯文本流式输出动作 DSL（不带 tools），
  reflect() 用非流式请求做慢思考 JSON 判定。
- build_stream_llm_config()：从 config.yaml 解析当前激活模型为 LLMConfig
  （支持 default / inner 两个模型区，与 CLI 模式共用同一套配置）。
- MockStreamLLM：离线演示 / 自测用，不访问网络，按脚本分块吐 token。
"""
from __future__ import annotations

import json
import time
from typing import Callable, List, Optional

from rivulet.conf import (
    load_cfg, _cfg_mode, _model_target_alias, resolve_model_config,
)
from rivulet.core import LLMClient, LLMConfig, LLMResponse

__all__ = ["StreamLLM", "MockStreamLLM", "build_stream_llm_config"]


def build_stream_llm_config(cfg: Optional[dict] = None) -> tuple[LLMConfig, str]:
    """从配置解析 Stream CUA 使用的视觉模型 → (LLMConfig, 可读标签)。"""
    cfg = cfg if cfg is not None else load_cfg()
    mode = _cfg_mode(cfg)
    mode, alias = _model_target_alias(cfg, mode)
    return resolve_model_config(cfg, mode, alias), f"{mode}/{alias}"


class StreamLLM:
    """真实模型：流式动作生成 + 非流式反思。"""

    def __init__(self, cfg: Optional[dict] = None, *, llm_config: Optional[LLMConfig] = None,
                 client: Optional[LLMClient] = None, egress_guard=None):
        self._egress_transport_managed = True
        if client is not None:
            self.client = client
            self.model_label = "custom"
        elif llm_config is not None:
            self.client = LLMClient(llm_config, egress_guard=egress_guard)
            self.model_label = llm_config.model
        else:
            llm_config, self.model_label = build_stream_llm_config(cfg)
            self.client = LLMClient(llm_config, egress_guard=egress_guard)

    def stream(self, messages: list, on_token: Optional[Callable[[str], None]] = None,
               interrupt_event=None, max_tokens: Optional[int] = None) -> LLMResponse:
        """流式生成动作 DSL。on_token 在流式线程内同步回调（每收到一个 content 增量）。"""
        return self.client.chat_stream(messages, tools=None, on_token=on_token,
                                       max_tokens=max_tokens, interrupt_event=interrupt_event)

    def reflect(self, messages: list, max_tokens: Optional[int] = None) -> LLMResponse:
        """慢思考：非流式 JSON 判定。"""
        return self.client.chat(messages, tools=None, max_tokens=max_tokens)


class MockStreamLLM:
    """离线演示/自测模型：按脚本把文本切成小块流式吐出，reflect 恒判完成。"""

    DEFAULT_SCRIPT = [
        'click 320 240\n',
        'type "hello rivulet"\nkey enter\n',
        'say "演示：已完成点击、输入与回车"\ndone "演示任务完成"\n',
    ]

    def __init__(self, script: Optional[List[str]] = None, chunk_size: int = 4,
                 chunk_delay: float = 0.002, reflect_reply: Optional[dict] = None):
        self.script = list(script) if script is not None else list(self.DEFAULT_SCRIPT)
        self.chunk_size = max(1, int(chunk_size))
        self.chunk_delay = chunk_delay
        self.calls = 0
        self.reflect_calls = 0
        self.model_label = "mock/stream"
        self.reflect_reply = reflect_reply

    def stream(self, messages: list, on_token: Optional[Callable[[str], None]] = None,
               interrupt_event=None, max_tokens: Optional[int] = None) -> LLMResponse:
        content = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        emitted = []
        for i in range(0, len(content), self.chunk_size):
            if interrupt_event is not None and interrupt_event.is_set():
                return LLMResponse(content="".join(emitted), stop_reason="interrupted")
            chunk = content[i:i + self.chunk_size]
            emitted.append(chunk)
            if on_token:
                on_token(chunk)
            if self.chunk_delay:
                time.sleep(self.chunk_delay)
        return LLMResponse(content="".join(emitted), stop_reason="stop",
                           usage={"prompt_tokens": 0, "completion_tokens": len(content)})

    def reflect(self, messages: list, max_tokens: Optional[int] = None) -> LLMResponse:
        self.reflect_calls += 1
        reply = self.reflect_reply or {
            "task_completed": True, "should_continue": False,
            "summary": "演示任务完成（mock 验证通过）", "next_instruction": "",
        }
        return LLMResponse(content=json.dumps(reply, ensure_ascii=False), stop_reason="stop")
