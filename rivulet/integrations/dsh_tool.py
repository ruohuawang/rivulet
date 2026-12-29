"""One desktop operation for DSH. The caller owns planning and conversation."""
from __future__ import annotations

import json
import sys

from rivulet.integrations.dsh_worker import WorkerContext, execute_action
from rivulet.stream.executor import ActionExecutor
from rivulet.stream.screen import capture_frame

_VALUE_ERROR_CODES = frozenset((
    "INVALID_PARAMETERS", "UNSUPPORTED_ACTION", "STALE_OBSERVATION",
    "BLOCKED_POLICY",
))


def _context():
    # Resolve capture_frame / ActionExecutor at call time so legacy patches work.
    return WorkerContext(
        capture=lambda: capture_frame(max_edge=1600, quality=75),
        executor_factory=lambda: ActionExecutor(),
    )


def run(request):
    result = execute_action(request, _context(),
                            enforce_lease=False, enforce_token=False)
    if result["code"] in _VALUE_ERROR_CODES:
        raise ValueError(result["error"] or "桌面动作未执行")
    if result["status"] == "FAILED":
        raise RuntimeError(result["error"] or "桌面动作失败")
    return result


def main():
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        raw = sys.stdin.read(65537)
        if len(raw) > 65536:
            raise ValueError("请求过大")
        result = run(json.loads(raw))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), flush=True)
        return 1
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0
