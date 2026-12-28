"""pytest 离线防护适配（A11 / R16）。

真正的进程级防护实现在 ``tests/offline_guard.py``，pytest、unittest 与
受控子进程共用同一实现。本文件只负责：
- 确保会话级防护已安装（unittest / 直接 pytest 均生效）；
- 每个测试用例隔离工作区、重置计数，并在结束时断言零真实调用。

默认验收预算：真实模型 API 请求 0 次、真实 API Token 0、真实出站连接 0。
本文件不修改用户已接入的 API 配置，只影响测试进程环境变量。
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests import offline_guard


def _stop_tracked_processes(procs: list) -> None:
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
    for proc in procs:
        for pipe_name in ("stdout", "stderr", "stdin"):
            pipe = getattr(proc, pipe_name, None)
            try:
                if pipe is not None and not pipe.closed:
                    pipe.close()
            except Exception:
                pass


@pytest.fixture(autouse=True)
def zero_api_guard(monkeypatch, tmp_path):
    """每个测试隔离工作区、LOCALAPPDATA（桌面会话锁与发现文件）并释放残留子进程与租约。

    不修改生产锁语义：同一测试内跨进程互斥仍共享本测试独立的 LOCALAPPDATA，
    不同测试之间及与用户真实 LOCALAPPDATA 之间互不抢锁。HOME/APPDATA 保留。
    """
    guard = offline_guard.ensure_session_guard()
    monkeypatch.setenv("RIVULET_CONFIG", str(tmp_path / "nonexistent-config.yaml"))
    offline_guard.reset_counters()
    monkeypatch.setenv("RIVULET_WORKSPACE", str(tmp_path / "workspace"))
    local_appdata = tmp_path / "localappdata"
    local_appdata.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))

    original_popen = subprocess.Popen
    tracked: list[subprocess.Popen] = []

    class _TrackedPopen(original_popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            tracked.append(self)

    monkeypatch.setattr(subprocess, "Popen", _TrackedPopen)

    from rivulet.effects import bootstrap

    preexisting_bundles = set(bootstrap._EFFECT_BUNDLES.keys())
    try:
        yield
    finally:
        _stop_tracked_processes(tracked)
        for key in list(bootstrap._EFFECT_BUNDLES.keys()):
            if key not in preexisting_bundles:
                ws_str, sep, journal_name = key.rpartition("|")
                try:
                    bootstrap.release_effects(
                        Path(ws_str), journal_name=journal_name if sep else "effects.db")
                except Exception:
                    pass
        _stop_tracked_processes(tracked)
    guard.assert_clean()


@pytest.fixture
def fake_model():
    from tests.fakes.model import FakeModelProvider
    return FakeModelProvider
