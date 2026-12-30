"""Stream CUA 终端客户端 — 在本机直接运行运行时并把事件流渲染到终端。

用法::

    python -m rivulet stream "打开记事本，输入 hello world"
    python -m rivulet stream --serve --port 8790        # 仅启动 HTTP/SSE 服务 + 看板
    python -m rivulet stream --mock "演示任务"           # 离线 Mock 模型 + DryRun，验证全链路
    python -m rivulet stream --dry-run "..."            # 真实模型但动作只记录不执行
    python -m rivulet stream                            # 进入 cua> 交互循环
"""
from __future__ import annotations

import argparse
import sys
import threading
import time
from typing import Optional

from rivulet.conf import load_cfg
from rivulet.stream.runtime import StreamConfig, StreamRuntime
from rivulet.stream.server import StreamServer

__all__ = ["run_console", "build_runtime", "EventPrinter"]


class _C:
    RESET = "\033[0m"
    DIM = "\033[2m"
    BOLD = "\033[1m"
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    MAGENTA = "\033[95m"
    BLUE = "\033[94m"


class EventPrinter:
    """把运行时事件渲染为终端文本（token 流原样拼接，动作/结果分行着色）。"""

    def __init__(self, color: Optional[bool] = None, verbose: bool = False):
        if color is None:
            color = sys.stdout.isatty() and not __import__("os").environ.get("NO_COLOR")
        self.color = bool(color)
        self.verbose = verbose
        self._mid_line = False

    def _c(self, code: str, text: str) -> str:
        return f"{code}{text}{_C.RESET}" if self.color else text

    def _break(self) -> None:
        if self._mid_line:
            sys.stdout.write("\n")
            self._mid_line = False

    def __call__(self, ev: dict) -> None:
        t, d = ev.get("type", ""), ev.get("data", {}) or {}
        if t == "token":
            # 默认不回显原始动作 token（动作已由 action 事件逐行展示）；-v 时原样输出流
            if self.verbose:
                sys.stdout.write(self._c(_C.DIM, d.get("delta", "")))
                sys.stdout.flush()
                self._mid_line = True
            return
        if t == "state":
            if self.verbose:
                self._break()
                sys.stdout.write(self._c(_C.DIM, f"· state: {d.get('state')} {d.get('label', '')} {d.get('action', '')}".rstrip()) + "\n")
            return
        if t == "frame":
            if self.verbose:
                self._break()
                sys.stdout.write(self._c(_C.DIM, f"🖼 frame#{d.get('seq')} {d.get('width')}x{d.get('height')} "
                                                 f"phys {d.get('phys_width')}x{d.get('phys_height')} diff={d.get('diff', 0):.3f}") + "\n")
            return
        if t in ("watch.frame", "watch.change", "watch.error"):
            if self.verbose:
                self._break()
                sys.stdout.write(self._c(_C.DIM, f"👁 {t} {d}") + "\n")
            return
        self._break()
        if t == "task.queued":
            sys.stdout.write(self._c(_C.BLUE, f"📥 任务入队 [{d.get('task_id')}] {d.get('task')}") + "\n")
        elif t == "task.started":
            sys.stdout.write(self._c(_C.BOLD + _C.BLUE, f"🚀 开始任务 [{d.get('task_id')}] {d.get('task')}") + "\n")
        elif t == "action":
            sys.stdout.write(self._c(_C.YELLOW, f"▶ {d.get('raw', '')}") + "\n")
        elif t == "action.result":
            ok = d.get("ok")
            mark = "✓" if ok else "✗"
            col = _C.GREEN if ok else _C.RED
            detail = d.get("detail", "")
            sys.stdout.write(self._c(col, f"  ↳ {mark} {d.get('action', '')} {detail}".rstrip()) + "\n")
        elif t == "say":
            sys.stdout.write(self._c(_C.CYAN, f"💬 {d.get('text', '')}") + "\n")
        elif t == "reflect":
            dec = d.get("decision", {}) or {}
            sys.stdout.write(self._c(_C.MAGENTA,
                f"🧠 慢思考: completed={dec.get('task_completed')} continue={dec.get('should_continue')} "
                f"— {dec.get('summary', '')}") + "\n")
        elif t == "parse.error":
            sys.stdout.write(self._c(_C.YELLOW, f"⚠ 动作行解析失败: {d.get('error')} :: {d.get('line')}") + "\n")
        elif t == "cycle.detected":
            sys.stdout.write(self._c(_C.YELLOW, f"🔁 检测到动作循环（周期 {d.get('period')}）") + "\n")
        elif t == "task.done":
            status = d.get("status")
            col = _C.GREEN if status == "completed" else (_C.RED if status in ("error",) else _C.YELLOW)
            sys.stdout.write(self._c(col + _C.BOLD,
                f"🏁 任务结束 [{status}] {d.get('summary', '')}  "
                f"(steps={d.get('steps')}, {d.get('elapsed')}s)") + "\n")
        elif t == "task.error":
            sys.stdout.write(self._c(_C.RED, f"❌ 错误: {d.get('error')}") + "\n")
        elif t == "task.dropped":
            sys.stdout.write(self._c(_C.YELLOW, f"🗑 已丢弃排队任务 [{d.get('task_id')}] {d.get('task')}") + "\n")
        elif t == "stop.requested":
            if d.get("reason") != "shutdown":
                sys.stdout.write(self._c(_C.YELLOW, "⏹ 已请求停止") + "\n")
        sys.stdout.flush()


def build_runtime(cfg: Optional[dict] = None, args: Optional[argparse.Namespace] = None,
                  approval=None) -> StreamRuntime:
    """按配置 + 命令行覆盖项构建带统一 EffectRuntime 门禁的 StreamRuntime。"""
    cfg = cfg if cfg is not None else load_cfg()
    sc = StreamConfig.from_config(cfg)
    if args is not None:
        if getattr(args, "mock", False):
            sc.mock = True
            sc.dry_run = True
        if getattr(args, "dry_run", False):
            sc.dry_run = True
        if getattr(args, "max_steps", None):
            sc.max_steps = int(args.max_steps)
            sc.fast_burst_steps = min(sc.fast_burst_steps, sc.max_steps)
        if getattr(args, "max_edge", None):
            sc.max_edge = int(args.max_edge)
        if getattr(args, "background_window", None) is not None:
            if args.background_window <= 0:
                raise ValueError("后台窗口句柄必须为正数")
            sc.background_hwnd = int(args.background_window)
        if getattr(args, "no_reflect", False):
            sc.reflect = False
        if getattr(args, "no_watch", False):
            sc.auto_watch = False
        if getattr(args, "no_save", False):
            sc.save_frames = False
    from rivulet.effects.approval import ApprovalBroker
    from rivulet.effects.bootstrap import build_guarded_stream_runtime
    if approval is None:
        # dry-run/mock 无真实外部效应，允许演示；真实 CLI 无审批 UI，默认拒绝高风险动作。
        if sc.mock or sc.dry_run:
            approval = ApprovalBroker(callback=lambda _req: "allow_once")
        elif sc.background_hwnd:
            approval = ApprovalBroker(callback=_approve_background_window)
        else:
            approval = ApprovalBroker(callback=None)
    return build_guarded_stream_runtime(cfg=cfg, stream_config=sc, approval=approval)


def _approve_background_window(request):
    """Request task-scoped consent from an interactive Windows console."""
    if sys.platform != "win32" or not sys.stdin.isatty():
        return "deny"
    import msvcrt
    scope = getattr(request, "task_scope", {}) or {}
    print(f"允许本任务操作窗口 {scope.get('app_identity', '')} "
          f"(HWND {scope.get('target_hwnd', '')}, PID {scope.get('process_id', '')})？[y/N] ",
          end="", flush=True)
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if msvcrt.kbhit():
            key = msvcrt.getwch()
            print()
            return "allow_task" if key.lower() == "y" else "deny"
        time.sleep(0.05)
    print()
    return "deny"


def run_console(args: argparse.Namespace) -> int:
    """rivulet stream 子命令入口：单任务 / 服务 / 交互循环。返回进程退出码。"""
    if getattr(args, "list_windows", False):
        from rivulet.vision.background import BackgroundDesktop
        for window in BackgroundDesktop().list_windows():
            print(f"{window['hwnd']:#x}  PID {window['pid']}  {window['title']}")
        return 0
    cfg = load_cfg()
    runtime = build_runtime(cfg, args)
    printer = EventPrinter(color=None, verbose=bool(getattr(args, "verbose", False)))
    runtime.subscribe(printer)

    server: Optional[StreamServer] = None
    serve = bool(getattr(args, "serve", False))
    task = getattr(args, "task", None)

    if serve or task is None:
        srv_cfg = ((cfg.get("stream", {}) or {}).get("server", {}) or {})
        host = getattr(args, "host", None) or srv_cfg.get("host", "127.0.0.1")
        cli_port = getattr(args, "port", None)
        if cli_port is not None:
            port, auto_port = cli_port, False       # 显式 --port：严格使用指定端口
        else:
            port = srv_cfg.get("port", 8790)
            auto_port = bool(srv_cfg.get("auto_port", True))
        auth_token = srv_cfg.get("auth_token") or None
        server = StreamServer(runtime, host=host, port=port, auto_port=auto_port,
                              auth_token=auth_token)
        try:
            server.start_background()
        except OSError as e:
            print(f"[stream] 无法监听 {host}:{port} — {e}", file=sys.stderr)
            return 1
        print(f"[stream] HTTP/SSE 服务已启动: {server.base_url}  （Ctrl+C 退出）")
        print(f"[stream] 鉴权令牌（仅本机使用、勿外泄）: {server.auth_token}")
        print(f"[stream] 内置看板: {server.base_url}/  （页面已自动携带令牌）")

    runtime.start()
    exit_code = 0
    try:
        if task:
            tid = runtime.submit(task, source="cli")
            runtime.wait_for(tid)
            res = runtime.status().get("last_result") or {}
            exit_code = 0 if res.get("status") == "completed" else (1 if res.get("status") == "error" else 2)
        elif serve and getattr(args, "no_repl", False):
            while True:
                time.sleep(1.0)
        else:
            # 交互循环：cua> 输入任务；:stop :status :watch <目标> :quit
            while True:
                try:
                    line = input("cua> ").strip()
                except (EOFError, KeyboardInterrupt):
                    print()
                    break
                if not line:
                    continue
                if line in (":quit", ":exit", ":q"):
                    break
                if line == ":stop":
                    runtime.cancel("cli_stop")
                    continue
                if line == ":status":
                    st = runtime.status()
                    print(f"state={st['state']} busy={st['busy']} queue={st['queue']} model={st['model']}")
                    continue
                if line.startswith(":watch"):
                    goal = line[len(":watch"):].strip()
                    runtime.set_watch_goal(goal)
                    runtime.cfg.proactive_watch = bool(goal)
                    print(f"观察目标: {goal or '（已清除）'}  proactive_watch={runtime.cfg.proactive_watch}")
                    continue
                tid = runtime.submit(line, source="cli")
                runtime.wait_for(tid)
    finally:
        runtime.close()
        if server is not None:
            server.shutdown()
    return exit_code
