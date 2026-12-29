import os
import subprocess
import time
from pathlib import Path
from tests.offline_guard import offline_env
from rivulet.stream.daemon import DaemonClient, daemon_info_path

_REPO = Path(__file__).resolve().parents[2]

def _offline_env(extra=None) -> dict:
    env = offline_env(extra)
    pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(_REPO) + (os.pathsep + pp if pp else "")
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _wait_daemon(workspace: Path, proc=None, timeout: float = 20.0) -> DaemonClient:
    from rivulet.stream.daemon import DaemonClient
    path = daemon_info_path(workspace)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists():
            try:
                client = DaemonClient.discover(workspace, timeout_s=0.1)
                client.status()
                return client
            except Exception:
                pass
        if proc is not None and proc.poll() is not None:
            raise AssertionError(f"GUI/daemon 提前退出: {proc.stderr.read().decode('utf-8', errors='replace')}")
        time.sleep(0.05)
    raise AssertionError("等待 daemon 发现文件超时")


def _stop(proc):
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    for pipe in (proc.stdout, proc.stderr, proc.stdin):
        try:
            if pipe is not None and not pipe.closed:
                pipe.close()
        except Exception:
            pass

