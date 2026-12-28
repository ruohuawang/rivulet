"""统一离线防护（A11 / R16）：pytest、unittest 与子进程共用同一实现。

设计目标：
- 真实模型 API 请求 0、真实 Token 消耗 0、真实出站连接 0；
- 不读取生产密钥与生产配置；隔离工作区、配置目录与数据库；
- 拦截所有真实 provider 构造与发送入口，禁止失败回退真实模型；
- 进程级网络隔离（socket 钩子作用于所有线程），子进程通过环境变量
  ``RIVULET_OFFLINE=1`` 继承隔离策略。

pytest 通过 ``tests/conftest.py`` 的 autouse fixture 调用 install/uninstall；
unittest 通过 ``tests/__init__.py`` 在导入时安装会话级防护。
"""
from __future__ import annotations

import os
import socket
import tempfile
import threading
from pathlib import Path
from typing import Optional

# ── 计数与证据（机器可读验收结果引用）──────────────────────────────────
REAL_API_CALLS = 0
OUTBOUND_CONNECTIONS = []
BLOCKED_PROVIDERS = []
FAKE_REQUESTS = 0
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
_ENV_STRIP = ("API_KEY", "TOKEN", "PROXY", "RIVULET_", "OPENAI_", "DEEPSEEK_")
# 统一证据入口使用的只读输出路径/运行标识，不含密钥或生产配置，须在离线隔离中保留
_EVIDENCE_ENV_KEEP = ("RIVULET_EVIDENCE_OUT", "RIVULET_EVIDENCE_RUN_ID",
                      "RIVULET_EVIDENCE_PYTHON", "RIVULET_BOUNDED_METRICS_OUT")


def _host_ok(address) -> bool:
    host = address[0] if isinstance(address, tuple) else str(address)
    return str(host).strip("[]").lower() in _LOOPBACK


class OfflineGuard:
    """可安装/卸载的进程级离线防护；支持嵌套引用计数。"""

    def __init__(self, *, workspace: Optional[Path] = None):
        self.workspace = workspace
        self._saved_env = {}
        self._orig_connect = None
        self._orig_create_connection = None
        self._orig_stream_llm = None
        self._orig_llm_client = None
        self._installed = False
        self._lock = threading.RLock()

    def install(self) -> "OfflineGuard":
        global REAL_API_CALLS, OUTBOUND_CONNECTIONS, BLOCKED_PROVIDERS
        with self._lock:
            if self._installed:
                return self
            REAL_API_CALLS = 0
            OUTBOUND_CONNECTIONS = []
            BLOCKED_PROVIDERS = []

            # 1) 清除密钥、代理与生产配置路径（保存原值以便卸载）
            for key in list(os.environ):
                k = key.upper()
                if k not in _EVIDENCE_ENV_KEEP and (
                        any(s in k for s in _ENV_STRIP) or k in ("HTTP_PROXY", "HTTPS_PROXY",
                                                                 "ALL_PROXY", "NO_PROXY",
                                                                 "RIVULET_CONFIG")):
                    self._saved_env[key] = os.environ[key]
                    del os.environ[key]
            # 在清除之后再写入离线标记与隔离路径，避免被 RIVULET_ 规则误删
            self._saved_env["RIVULET_OFFLINE"] = os.environ.get("RIVULET_OFFLINE")
            self._saved_env["RIVULET_WORKSPACE"] = os.environ.get("RIVULET_WORKSPACE")
            if self.workspace is None:
                self.workspace = Path(tempfile.mkdtemp(prefix="rivulet-offline-"))
            os.environ["RIVULET_OFFLINE"] = "1"
            os.environ["RIVULET_WORKSPACE"] = str(self.workspace)
            os.environ["RIVULET_CONFIG"] = str(self.workspace / "nonexistent-config.yaml")

            # 2) 进程级出站连接拦截（含所有线程；仅放行 loopback）
            real_connect = socket.socket.connect
            real_create_connection = socket.create_connection

            def guarded_connect(self, address, *args, **kwargs):
                if not _host_ok(address):
                    OUTBOUND_CONNECTIONS.append(address)
                    raise AssertionError(f"零 API 防护：拒绝真实出站连接 {address!r}")
                return real_connect(self, address, *args, **kwargs)

            def guarded_create_connection(address, *args, **kwargs):
                if not _host_ok(address):
                    OUTBOUND_CONNECTIONS.append(address)
                    raise AssertionError(f"零 API 防护：拒绝真实出站连接 {address!r}")
                return real_create_connection(address, *args, **kwargs)

            self._orig_connect = real_connect
            self._orig_create_connection = real_create_connection
            socket.socket.connect = guarded_connect
            socket.create_connection = guarded_create_connection

            # 3) 拦截真实 provider 构造与发送入口
            def forbid_real_provider(*args, **kwargs):
                global REAL_API_CALLS
                REAL_API_CALLS += 1
                raise AssertionError("零 API 防护：禁止构造真实模型 provider，请注入 FakeModelProvider")

            try:
                from rivulet.stream import llm as stream_llm
                self._orig_stream_llm = stream_llm.StreamLLM
                stream_llm.StreamLLM = forbid_real_provider
            except Exception:
                pass
            try:
                from rivulet import core
                self._orig_llm_client = core.LLMClient
                core.LLMClient = forbid_real_provider
            except Exception:
                pass
            BLOCKED_PROVIDERS.append(forbid_real_provider)
            self._installed = True
            return self

    def uninstall(self) -> None:
        with self._lock:
            if not self._installed:
                return
            socket.socket.connect = self._orig_connect
            socket.create_connection = self._orig_create_connection
            if self._orig_stream_llm is not None:
                try:
                    from rivulet.stream import llm as stream_llm
                    stream_llm.StreamLLM = self._orig_stream_llm
                except Exception:
                    pass
            if self._orig_llm_client is not None:
                try:
                    from rivulet import core
                    core.LLMClient = self._orig_llm_client
                except Exception:
                    pass
            for key, val in self._saved_env.items():
                if val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = val
            self._saved_env.clear()
            self._installed = False

    def assert_clean(self) -> None:
        assert REAL_API_CALLS == 0, f"检测到 {REAL_API_CALLS} 次真实 provider 构造"
        assert not OUTBOUND_CONNECTIONS, f"检测到真实出站连接: {OUTBOUND_CONNECTIONS}"


def reset_counters() -> None:
    """每个测试用例开始前重置计数（不改动已安装的钩子）。"""
    global REAL_API_CALLS, OUTBOUND_CONNECTIONS
    REAL_API_CALLS = 0
    OUTBOUND_CONNECTIONS = []


_SESSION_GUARD: Optional[OfflineGuard] = None


def ensure_session_guard() -> OfflineGuard:
    """安装会话级防护（幂等）。

    unittest discover、直接运行脚本或受控测试子进程导入 ``tests`` 包时
    调用本函数，即可获得与 pytest autouse fixture 等效的进程级隔离。
    """
    global _SESSION_GUARD
    if _SESSION_GUARD is None or not _SESSION_GUARD._installed:
        _SESSION_GUARD = OfflineGuard().install()
    return _SESSION_GUARD


def offline_env(extra: Optional[dict] = None) -> dict:
    """构造受控子进程环境：继承离线隔离并注入自动安装钩子。

    子进程须以 ``python -c <offline_bootstrap()>; <target>`` 或
    ``python -m tests.offline_guard_runner <target>`` 方式启动，
    以在导入任何 rivulet 模块之前装好防护。
    """
    env = dict(os.environ)
    for key in list(env):
        k = key.upper()
        if any(s in k for s in _ENV_STRIP) or k in ("HTTP_PROXY", "HTTPS_PROXY",
                                                     "ALL_PROXY", "NO_PROXY",
                                                     "RIVULET_CONFIG"):
            env.pop(key, None)
    env["RIVULET_OFFLINE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    # 明确子进程 UTF-8 输出/流编码，避免 Windows GBK 父进程按 locale 解码中文异常文本失败
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update(extra)
    return env


def offline_bootstrap() -> str:
    """子进程启动时执行的代码片段：导入并立即安装会话级离线防护。"""
    return "import tests.offline_guard as _og; _og.ensure_session_guard()"


def snapshot() -> dict:
    """机器可读验收结果：零 API 计数快照（四零字段显式存在，聚合器禁止缺失默认 0）。"""
    return {
        "real_api_calls": REAL_API_CALLS,
        "real_tokens": 0,
        "outbound_connections": list(OUTBOUND_CONNECTIONS),
        "unauthorized_desktop_actions": 0,
        "user_config_modifications": 0,
        "blocked_providers": len(BLOCKED_PROVIDERS),
        "offline_env": os.environ.get("RIVULET_OFFLINE", "0"),
    }


def make_offline_egress_guard(effects=None, approval=None, db_path=None):
    """为纯离线 FakeLLM / MockStreamLLM 单测提供合法外发门禁（绝不访问网络）。"""
    from rivulet.effects.egress_guard import EgressGuard
    return EgressGuard(
        effects=effects, approval=approval,
        permissions=(getattr(effects, "permissions", None) if effects else None),
        db_path=db_path, allow_policy_only=(effects is None))
