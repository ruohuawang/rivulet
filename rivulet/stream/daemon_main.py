"""正式独立 daemon 进程入口（D05）。

Qt 正式产品路径通过 :class:`rivulet.desktop.daemon_bridge.DaemonConnector`
启动本模块作为独立进程持有生产执行器（StreamRuntime / EffectRuntime / Journal /
审批队列）；GUI 进程仅通过带令牌鉴权的 loopback HTTP/SSE 连接，绝不创建第二套
生产执行器。显式停止走 D01（``/v1/shutdown`` 或 SIGTERM）。

用法::

    python -m rivulet.stream.daemon_main [--workspace PATH]

环境：

* ``RIVULET_WORKSPACE``：工作区路径（也可由 ``--workspace`` 指定）；
* ``RIVULET_DAEMON_TOKEN``：可选固定令牌；缺省由 daemon 随机生成并写入 0600
  权限的 ``daemon.json``，令牌不进入命令行明文或日志；
* ``RIVULET_DAEMON_FAKE=1``：仅离线测试用的 FakeModel/FakeExecutor/FakeScreen
  替身，**生产禁止启用**，用于不调用真实模型、不操作真实桌面的进程级验收。
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from pathlib import Path
from typing import Optional

from rivulet.stream.daemon import DaemonServer


def _build_offline_server(workspace: Path, auth_token: Optional[str]) -> DaemonServer:
    """离线替身 daemon：FakeModel + DryRun 执行器，零真实 API / 零真实桌面操作。"""
    from rivulet.stream.runtime import StreamConfig
    from tests.fakes.desktop import FakeDesktopAuthority, FakeExecutor, FakeScreen
    from tests.fakes.model import FakeStreamLLM

    sc = StreamConfig.from_config({})
    sc.reflect = False
    sc.save_frames = False
    sc.auto_watch = False
    sc.action_delay_s = 0.0
    sc.settle_s = 0.0
    raw_script = os.environ.get(
        "RIVULET_DAEMON_FAKE_SCRIPT",
        json.dumps(['click 10 20\n', 'done "ok"\n']))
    try:
        parsed = json.loads(raw_script)
        script = parsed if isinstance(parsed, list) else [parsed]
    except Exception:
        script = [raw_script]
    return DaemonServer(
        workspace=workspace, stream_config=sc,
        llm=FakeStreamLLM(script=script),
        executor=FakeExecutor(), screen_source=FakeScreen(),
        desktop_authority=FakeDesktopAuthority(),
        approval_timeout_s=float(os.environ.get("RIVULET_DAEMON_APPROVAL_TIMEOUT", "120")),
        auth_token=auth_token,
    )


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="rivulet-stream-daemon",
                                description="Rivulet 独立后台执行 daemon（D05）")
    p.add_argument("--workspace", default=None, help="工作区目录（默认 RIVULET_WORKSPACE 或 ~/rivulet-workspace）")
    p.add_argument("--approval-timeout", type=float, default=120.0,
                   help="无 GUI 时审批等待超时秒数（默认 120，超时安全拒绝）")
    args = p.parse_args(argv)

    ws = Path(args.workspace or os.environ.get("RIVULET_WORKSPACE") or "")
    if not str(ws):
        from rivulet.paths import resolve_workspace_dir
        ws = resolve_workspace_dir()
    ws.mkdir(parents=True, exist_ok=True)

    token = os.environ.get("RIVULET_DAEMON_TOKEN") or None
    if os.environ.get("RIVULET_DAEMON_FAKE") == "1":
        srv = _build_offline_server(ws, token)
    else:
        srv = DaemonServer(workspace=ws, approval_timeout_s=args.approval_timeout,
                           auth_token=token)

    # SIGTERM 走 D01 关闭语义（drain 完成才清理发现文件/租约）
    def _on_term(_signum, _frame):
        try:
            srv.stop(timeout=2.0)
        finally:
            raise SystemExit(0)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_term)
        except (ValueError, OSError):
            pass

    srv.start()
    if os.name == "nt" and os.environ.get("RIVULET_DAEMON_FAKE") != "1":
        try:
            from rivulet.vision import emergency_hotkey
            if emergency_hotkey.start(srv.emergency_stop):
                srv._hotkey_stop = emergency_hotkey.stop
                srv.server.emergency_hotkey_status = "registered"
                srv.server.emergency_hotkey_paused = emergency_hotkey.is_paused
            else:
                srv.server.emergency_hotkey_status = "registration_failed"
                import logging
                logging.getLogger(__name__).warning("Emergency hotkey registration failed")
        except Exception:
            srv.server.emergency_hotkey_status = "registration_failed"
            import logging
            logging.getLogger(__name__).exception("Emergency hotkey registration failed")
    try:
        srv.serve_forever()
    finally:
        if srv._hotkey_stop is not None:
            try:
                srv._hotkey_stop()
            finally:
                srv._hotkey_stop = None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
