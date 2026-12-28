"""CLI 模式的纯文本无头实现（不依赖 Textual）— 适合管道/脚本/无终端环境。

- `rivulet cli --plain "任务"`：流式 token 写 stdout，工具调用摘要写 stderr，干净可管道
- `rivulet cli --plain`：rivulet> 交互循环（/quit /reset /help）
"""
from __future__ import annotations

import json
import sys

from rivulet.conf import load_cfg
from rivulet.factory import build_agent

__all__ = ["run_plain"]


def run_plain(query: str = "", max_turns: int | None = None) -> int:
    cfg = load_cfg()
    if not cfg:
        print("错误: 未找到 config.yaml", file=sys.stderr)
        return 1
    agent = build_agent(cfg, quiet=True, max_turns=max_turns)

    state = {"mid": False}

    def on_token(t: str) -> None:
        sys.stdout.write(t)
        sys.stdout.flush()
        state["mid"] = True

    def on_tool(name, args, result) -> None:
        # 工具摘要只写 stderr，stdout 保持纯 token 流（可管道）
        args_s = json.dumps(args, ensure_ascii=False)[:160]
        sys.stderr.write(f"[tool] {name}({args_s}) -> {str(result)[:120]!r}\n")
        sys.stderr.flush()

    agent.on_token = on_token
    agent.loop.on_token = on_token
    agent.tools.on_tool_call = on_tool

    def _one(text: str) -> int:
        state["mid"] = False
        res = agent.run(text, stream=True)
        if state["mid"]:
            sys.stdout.write("\n")
            sys.stdout.flush()
        if getattr(res, "failed", False):
            print(f"[error] {res.error}", file=sys.stderr)
            return 1
        return 0

    try:
        if query:
            return _one(query)
        print(f"rivulet CLI · plain 模式 · 模型 {agent.current_model_label} · /quit 退出 · /reset 重置",
              file=sys.stderr)
        while True:
            try:
                line = input("rivulet> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not line:
                continue
            if line in ("/quit", "/exit", "/q"):
                break
            if line == "/reset":
                agent.reset()
                print("已重置", file=sys.stderr)
                continue
            if line == "/help":
                print("  /reset 重置会话  /quit 退出；其余输入直接交给 Agent", file=sys.stderr)
                continue
            try:
                _one(line)
            except KeyboardInterrupt:
                agent.request_interrupt()
                print("\n[interrupted]", file=sys.stderr)
        return 0
    finally:
        try:
            agent.shutdown()
        except Exception:
            pass
