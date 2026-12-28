"""真实 CLI 审批回调（B04）：交互模式逐次『允许一次/拒绝』，非交互默认拒绝。

- 交互模式复用 ``rivulet.core.ask_user_handler``（TUI 走 ``tui_ask_cb`` 弹窗，
  plain 走 stdin 文本提示），避免与 Textual 备用屏幕争用 stdin；
- 非交互（无 TTY / 管道 / 守护进程）默认拒绝并返回可诊断原因，绝不因恢复
  可用性关闭门禁；
- 可注入 ``interactive`` / ``prompt`` / ``out`` 供测试确定性模拟允许/拒绝/超时。
"""
from __future__ import annotations

import json
import sys
from typing import Callable, Optional

from rivulet.kernel.permissions import PermissionRequest

ALLOW_ONCE = "allow_once"
DENY = "deny"


def _stdin_is_interactive() -> bool:
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:
        return False


def cli_approval_callback(*, interactive: Optional[bool] = None,
                          prompt: Optional[Callable[[str, list], object]] = None,
                          out=None) -> Callable[[PermissionRequest], str]:
    """构建 CLI 审批回调（供 ApprovalBroker(callback=...) 使用）。

    ``prompt`` 签名为 ``(question, options) -> answer``（默认 core.ask_user_handler
    返回 ``{"answer": ...}`` JSON 字符串）。注入自定义 prompt 可返回纯字符串
    或 JSON 字符串。
    """
    def _callback(req: PermissionRequest) -> str:
        is_interactive = _stdin_is_interactive() if interactive is None else bool(interactive)
        write = out or (lambda s: sys.stderr.write(s))
        if not is_interactive:
            write(f"[门禁] 非交互环境默认拒绝高风险操作: {req.summary}\n")
            return "deny:非交互环境默认拒绝"
        question = f"审批请求: {req.summary}\n是否允许本次执行？"
        options = [
            {"label": "允许一次", "description": "仅允许本次操作"},
            {"label": "拒绝", "description": "取消本次操作"},
        ]
        try:
            if prompt is None:
                from rivulet.core import ask_user_handler
                reply = ask_user_handler({"question": question, "options": options})
            else:
                reply = prompt(question, options)
            if isinstance(reply, str):
                try:
                    answer = json.loads(reply).get("answer", "")
                except Exception:
                    answer = reply
            else:
                answer = str(reply or "")
        except (EOFError, KeyboardInterrupt, OSError):
            return DENY
        except Exception:
            return DENY
        return ALLOW_ONCE if str(answer).strip() in ("允许一次", "允许", ALLOW_ONCE, "allow", "y", "A") else DENY

    return _callback
