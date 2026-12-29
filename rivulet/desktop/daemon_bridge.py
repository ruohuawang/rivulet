"""D05：正式 Qt 入口 ↔ 独立 daemon 进程桥接。

设计要点：

* GUI 进程**不创建** StreamRuntime / EffectRuntime / Journal，不持有生产执行器；
  所有生产执行、审批队列、附件读取均在独立 daemon 进程内完成（``daemon_main``）。
* 复用 :class:`rivulet.stream.daemon.DaemonClient` 与令牌鉴权 loopback HTTP/SSE。
* 连接已有 daemon 或安全启动一个；连接失败（含错误令牌）明确抛出，禁止静默回退
  为无门禁本地运行时。
* GUI 退出仅解除订阅（:meth:`DaemonRuntimeProxy.close`），不停止 daemon；
  显式停止后台服务走 D01（``DaemonClient.shutdown`` → ``/v1/shutdown``）。
* 重连按持久事件游标 ``since`` 续传，客户端按 ``seq`` 去重，杜绝重复事件。
* 令牌只从 0600 权限的 ``daemon.json`` 本地读取，不进入日志或命令行明文。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import OrderedDict, deque
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from rivulet.effects.workspace_lock import WorkspaceFileLock, workspace_lease_path
from rivulet.paths import resolve_workspace_dir


class DesktopGrantView:
    """Read/revoke view for the workbench, backed by the daemon."""

    def __init__(self, local, client):
        self.local, self.client = local, client

    def list_grants(self, **kwargs):
        from types import SimpleNamespace
        items = list(self.local.list_grants(**kwargs)) if self.local else []
        try:
            remote = self.client.desktop_grants()
        except Exception:
            remote = []
        for row in remote:
            scope = SimpleNamespace(app_identity=row.get("app_identity", ""),
                                    resources=("当前 Windows 桌面，包含跨窗口操作",),
                                    actions=("普通导航", "普通文本编辑", "滚动", "移动"),
                                    goal_category="桌面")
            items.append(SimpleNamespace(**row, scope=scope))
        return items

    def revoke(self, grant_id, reason=""):
        if str(grant_id).startswith("desktop-"):
            return self.client.revoke_desktop_grant(grant_id)
        return bool(self.local and self.local.revoke(grant_id, reason=reason))
from rivulet.stream.daemon import DaemonClient, daemon_info_path
from rivulet.stream.daemon_discovery import (
    is_loopback_host, pid_alive, process_start_identity,
)


class DaemonAuthError(RuntimeError):
    """发现文件存在但令牌无效：明确拒绝，禁止静默回退或另起执行器。"""


class DaemonConnectionError(RuntimeError):
    """无法连接或启动 daemon。"""


class DaemonStartError(DaemonConnectionError):
    """启动 daemon 失败。"""


class DaemonProtocolError(DaemonConnectionError):
    """已连接的后台缺少桌面客户端需要的协议。"""


def require_desktop_cua_protocol(status: dict) -> None:
    """拒绝连接缺少任务级桌面授权的旧后台。"""
    from rivulet.stream.protocol import DESKTOP_CUA_PROTOCOL
    if status.get("desktop_cua_protocol") != DESKTOP_CUA_PROTOCOL:
        raise DaemonProtocolError(
            "后台版本不支持当前桌面任务授权。请先结束运行中的任务，退出 Rivulet，"
            "执行 python -m rivulet desktop --daemon-shutdown，再启动 python -m rivulet desktop。")


def _default_spawner(workspace: Path, env: Dict[str, str]) -> subprocess.Popen:
    """以独立进程启动正式 daemon 入口；令牌经 daemon.json 传递，不进命令行。"""
    creationflags = 0
    start_new_session = False
    if os.name == "nt":
        # 脱离 GUI 控制台，GUI 退出不影响 daemon 生命周期
        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        start_new_session = True
    if env.get("RIVULET_OFFLINE") == "1":
        # 离线测试：子进程在导入任何 rivulet 模块之前装好统一零 API 防护。
        # 注意：OfflineGuard.install() 会清除 RIVULET_* 环境变量，因此 daemon 替身
        # 开关必须在 bootstrap 之后重新注入（且仅用于离线子进程）。
        from tests.offline_guard import offline_bootstrap
        restore = []
        for key in ("RIVULET_DAEMON_FAKE", "RIVULET_DAEMON_FAKE_SCRIPT",
                    "RIVULET_DAEMON_TOKEN", "RIVULET_DAEMON_APPROVAL_TIMEOUT"):
            if key in env:
                restore.append("os.environ[" + repr(key) + "]=" + repr(env[key]))
        code = (offline_bootstrap() + "\nimport os\n" + "\n".join(restore) +
                "\nfrom rivulet.stream.daemon_main import main\n" +
                "raise SystemExit(main(['--workspace', r'" + str(workspace) + "']))")
        cmd = [sys.executable, "-c", code]
    elif getattr(sys, "frozen", False):
        cmd = [sys.executable, "--daemon-internal", "--workspace", str(workspace)]
    else:
        cmd = [sys.executable, "-m", "rivulet.stream.daemon_main",
               "--workspace", str(workspace)]
    return subprocess.Popen(
        cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, creationflags=creationflags,
        start_new_session=start_new_session,
        close_fds=True,
    )


class DaemonConnector:
    """连接已有 daemon 或安全启动一个（重复启动由跨进程租约保证唯一执行权）。"""

    def __init__(self, workspace: Optional[str | Path] = None, *,
                 spawner: Optional[Callable[[Path, Dict[str, str]], subprocess.Popen]] = None,
                 auth_token: Optional[str] = None, timeout_s: float = 15.0,
                 env: Optional[Dict[str, str]] = None):
        self.workspace = Path(workspace) if workspace is not None else resolve_workspace_dir()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.spawner = spawner or _default_spawner
        self.auth_token = auth_token
        self.timeout_s = float(timeout_s)
        self.env = env
        self.spawned_proc: Optional[subprocess.Popen] = None
        self._spawned_start_identity: str = ""
        self._replacement_attempted = False

    def _read_info_raw(self) -> Optional[dict]:
        path = daemon_info_path(self.workspace)
        if not path.exists():
            return None
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
            return info if isinstance(info, dict) else None
        except Exception:
            return None

    def _client_from_info(self) -> Optional[DaemonClient]:
        info = self._read_info_raw()
        if info is None:
            return None
        host = str(info.get("host") or "127.0.0.1")
        if not is_loopback_host(host):
            # E05：伪造非 loopback 目标禁止携带令牌连接，也不得触发接管
            raise DaemonAuthError(f"发现文件指向非 loopback 目标，拒绝接管: {host}")
        try:
            return DaemonClient(info)
        except ValueError as e:
            raise DaemonAuthError(str(e)) from e

    @staticmethod
    def _owner_state(info: Optional[dict]) -> Tuple[str, str]:
        """E05：判定发现文件所有者状态（live/stale/unknown），含 PID 复用检测。"""
        if not info:
            return "unknown", "no-info"
        pid = int(info.get("pid") or 0)
        ident = str(info.get("start_identity") or "")
        if pid <= 0:
            return "stale", "invalid-pid"
        cur_ident = process_start_identity(pid)
        if ident and cur_ident and cur_ident != ident:
            return "stale", "pid-reuse"
        alive = pid_alive(pid)
        if alive:
            return "live", "owner-alive"
        return "stale", "owner-exited"

    def _recover_stale_info(self, stale_info: dict) -> bool:
        """E05：确认旧所有者失效且获得跨进程租约后，原子移除陈旧发现文件。

        租约竞争返回 False（不触碰发现文件，由租约持有者负责原子替换）。
        """
        lease = WorkspaceFileLock(workspace_lease_path(self.workspace))
        if not lease.try_acquire():
            return False
        try:
            current = self._read_info_raw()
            if current is None or current is not stale_info:
                changed = (current is None or
                           current.get("token") != stale_info.get("token") or
                           current.get("pid") != stale_info.get("pid") or
                           current.get("started_at") != stale_info.get("started_at"))
                if changed:
                    return False  # 另一进程已替换发现文件，交给调用方重新验证
            state, _ = self._owner_state(current)
            if state != "stale":
                return False
            path = daemon_info_path(self.workspace)
            # 原子移走陈旧发现文件：仅租约持有者执行；随后由本进程安全启动新 daemon
            backup = path.with_suffix(".stale.json")
            try:
                os.replace(path, backup)
            except OSError:
                return False
            return True
        finally:
            lease.release()

    def _validate(self, client: DaemonClient) -> None:
        """验证令牌与存活；错误令牌必须显式拒绝，不回退为本地执行器。"""
        try:
            client.status()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise DaemonAuthError("daemon 凭证无效或被拒绝，禁止回退为无门禁本地运行时") from e
            raise DaemonConnectionError(f"daemon 状态检查失败: HTTP {e.code}") from e
        except Exception as e:
            raise DaemonConnectionError(f"daemon 不可达: {type(e).__name__}: {e}") from e

    def _verified_or_reconnect(self, client: DaemonClient) -> DaemonClient:
        """Reuse only the matching program version; replace idle capable daemons safely."""
        from rivulet import __version__
        status = client.status()
        actual = status.get("rivulet_version")
        if actual == __version__:
            return client
        guidance = ("请先在旧版中结束任务并停止后台服务，再重新打开当前版本 Rivulet。"
                    "也可使用旧版的 desktop --daemon-shutdown 显式停止后台。")
        if self._replacement_attempted:
            raise DaemonProtocolError(f"启动后仍连接到后台 {actual or '未知版本'}，"
                                      f"当前程序为 {__version__}。{guidance}")
        if (status.get("busy") is not False or status.get("queue") != 0
                or status.get("current") or status.get("state") != "idle"):
            raise DaemonProtocolError(f"后台版本 {actual or '未知'} 与当前版本 {__version__} 不一致，"
                                      f"后台仍有任务或状态未确认。{guidance}")
        self._replacement_attempted = True
        try:
            if status.get("idle_shutdown_protocol") == 1:
                result = client.shutdown_if_idle()
            else:
                if actual not in {"1.0.1", "1.0.2", "1.0.3"}:
                    raise DaemonProtocolError(f"旧后台版本 {actual or '未知'} 不支持自动切换。{guidance}")
                # Legacy daemons have no atomic idle-shutdown endpoint. Check
                # both execution systems and enabled intents before requesting
                # their normal shutdown. Unknown or paginated state fails closed.
                self._check_legacy_idle(client, status, guidance)
                code, result = client.shutdown_result(timeout=10.0)
                if code != 200 or not result.get("completed", result.get("ok", False)):
                    raise DaemonProtocolError("旧后台尚未完成关闭，请稍后重新打开 Rivulet。")
                result = {"accepted": True}
        except DaemonProtocolError:
            raise
        except Exception as exc:
            raise DaemonProtocolError(f"无法安全切换旧后台：{exc}。{guidance}") from exc
        if not result.get("accepted"):
            raise DaemonProtocolError(f"后台仍有任务，已保留旧后台。{guidance}")
        deadline = time.monotonic() + self.timeout_s
        while time.monotonic() < deadline:
            info = self._read_info_raw()
            if info is None or (info.get("pid"), info.get("token")) != (status.get("daemon_pid"), client.token):
                return self.connect()
            time.sleep(0.05)
        raise DaemonConnectionError("旧后台正在安全关闭，请稍后重新打开 Rivulet。")

    def _check_legacy_idle(self, client: DaemonClient, status: dict, guidance: str) -> None:
        """Best-effort check for old daemons without atomic idle shutdown.

        A legacy server cannot reserve idle state. Never proceed when V3 state
        is unavailable, incomplete, or has work that could start on its own.
        """
        terminal = {"COMPLETED", "FAILED", "CANCELLED", "CANCELED"}
        tasks = client.v3_get("tasks", query={"limit": 200})
        intents = client.v3_get("intents", query={"limit": 200})
        for page in (tasks, intents):
            items = page.get("items")
            if not isinstance(items, list) or page.get("total") != len(items):
                raise DaemonProtocolError(f"无法确认旧后台的全部任务状态。{guidance}")
        if (any(str(t.get("state", "")).upper() not in terminal for t in tasks["items"])
                or any(t.get("enabled") not in (False, 0) for t in intents["items"])):
            raise DaemonProtocolError(f"旧后台仍有任务或启用的自动意图，已保留后台。{guidance}")
        fresh = client.status()
        identity = self._read_info_raw() or {}
        if (fresh.get("rivulet_version") != status.get("rivulet_version")
                or fresh.get("daemon_pid") != status.get("daemon_pid")
                or identity.get("pid") != status.get("daemon_pid")
                or identity.get("token") != client.token
                or fresh.get("state") != "idle" or fresh.get("busy") is not False
                or fresh.get("queue") != 0 or fresh.get("current")):
            raise DaemonProtocolError(f"旧后台状态已变化，已保留后台。{guidance}")

    def connect(self) -> DaemonClient:
        deadline = time.time() + self.timeout_s
        existing = self._client_from_info()
        if existing is not None:
            try:
                self._validate(existing)
                return self._verified_or_reconnect(existing)
            except DaemonAuthError:
                raise  # 认证失败/伪造目标：禁止回退与接管
            except DaemonProtocolError:
                raise
            except DaemonConnectionError:
                info = self._read_info_raw()
                state, detail = self._owner_state(info)
                if state == "stale":
                    # 旧所有者已退出或 PID 复用：须在跨进程租约下原子替换
                    if not self._recover_stale_info(info or {}):
                        # 租约竞争或状态变化：发现文件可能已被胜出者替换或清除
                        if not daemon_info_path(self.workspace).exists():
                            pass  # 发现文件已清除，走下方安全启动路径
                        else:
                            winner = self._client_from_info()
                            if winner is not None:
                                self._validate(winner)
                                return self._verified_or_reconnect(winner)
                            raise DaemonConnectionError(
                                f"陈旧发现文件恢复未完成（租约竞争或状态变化: {detail}）")
                else:
                    # 活进程暂不可达或不可判定：等待恢复，禁止另起执行器
                    while time.time() < deadline:
                        time.sleep(0.05)
                        try:
                            self._validate(existing)
                            return self._verified_or_reconnect(existing)
                        except DaemonAuthError:
                            raise
                        except DaemonProtocolError:
                            raise
                        except DaemonConnectionError:
                            continue
                    raise DaemonConnectionError(
                        f"活 daemon 暂不可达，禁止不安全接管（{detail}）")

        env = dict(os.environ if self.env is None else self.env)
        env["RIVULET_WORKSPACE"] = str(self.workspace)
        if self.auth_token:
            env["RIVULET_DAEMON_TOKEN"] = self.auth_token
        proc = self.spawner(self.workspace, env)
        self.spawned_proc = proc
        self._spawned_start_identity = process_start_identity(proc.pid)
        info_path = daemon_info_path(self.workspace)
        while time.time() < deadline:
            if info_path.exists():
                client = self._client_from_info()
                if client is not None:
                    try:
                        self._validate(client)
                        info = self._read_info_raw() or {}
                        # 若发现文件指向本进程所启动的 daemon，核验启动身份防 PID 复用
                        if (proc.poll() is not None and info.get("pid") == proc.pid
                                and proc.pid is not None):
                            old_ident = getattr(self, "_spawned_start_identity", "")
                            cur_ident = process_start_identity(proc.pid)
                            if old_ident and cur_ident and old_ident != cur_ident:
                                raise DaemonConnectionError("新启动 daemon PID 复用，拒绝连接")
                        return self._verified_or_reconnect(client)
                    except DaemonAuthError:
                        raise
                    except DaemonProtocolError:
                        raise
                    except DaemonConnectionError:
                        if info_path.exists():
                            info = self._read_info_raw()
                            if self._owner_state(info)[0] == "stale":
                                self._recover_stale_info(info or {})
                                raise DaemonStartError("发现文件陈旧，需重新连接")
                        pass  # 发现文件刚写入、服务尚未就绪，继续等待
            if proc.poll() is not None:
                # 独立进程可能因跨进程租约竞争失败退出；等待真正持有租约的 daemon 写发现文件
                sub = time.time() + min(2.0, max(0.0, deadline - time.time()))
                while time.time() < sub and not info_path.exists():
                    time.sleep(0.02)
                if info_path.exists():
                    client = self._client_from_info()
                    if client is not None:
                        self._validate(client)
                        return self._verified_or_reconnect(client)
                raise DaemonStartError(
                    f"daemon 进程提前退出（exit={proc.returncode}），无可用执行权")
            time.sleep(0.03)
        raise DaemonStartError("等待 daemon 发现文件超时")

    @staticmethod
    def shutdown(client: DaemonClient, timeout: float = 2.0) -> dict:
        """显式停止后台服务（D01 超时语义：202/DRAINING 不得报告正常退出）。"""
        try:
            status, body = client.shutdown_result(timeout=timeout)
        except Exception as e:
            return {"completed": False, "state": "DRAINING",
                    "reason": f"{type(e).__name__}: {e}"}
        body = dict(body)
        body.setdefault("http_status", status)
        body.setdefault("completed", status == 200 and bool(body.get("ok")))
        return body


class DaemonRuntimeProxy:
    """StreamRuntime 形状的 GUI 侧只读/控制代理，实际执行完全在 daemon 进程。

    * ``_journal`` 恒为 ``None``：使 DesktopController 走历史事件回放 + 增量订阅路径；
    * ``close()`` 只停止 SSE 订阅线程，**不停止 daemon**；
    * ``shutdown()`` 才触发 D01 显式关闭。
    """

    _journal = None
    effects = None
    snapshots = None
    artifact_store = None

    def __init__(self, client: DaemonClient, *, cursor_file: Optional[Path] = None):
        self.client = client
        self._cursor_file = cursor_file
        self._lock = threading.RLock()
        self._last_seq = 0
        self._subs: Dict[Callable[[dict], None], Callable[[], None]] = {}
        self._delivered: "OrderedDict[tuple[Callable, int], None]" = OrderedDict()
        self._delivered_cap = 4096
        self._stream_errors: deque = deque(maxlen=32)
        self._sse_threads: List[threading.Thread] = []
        self._closed = False
        self._load_cursor()

    # ── 持久事件游标 ─────────────────────────────────────────────
    def _load_cursor(self) -> None:
        if self._cursor_file is None or not self._cursor_file.exists():
            return
        try:
            self._last_seq = max(0, int(json.loads(
                self._cursor_file.read_text(encoding="utf-8")).get("last_seq", 0)))
        except Exception:
            self._last_seq = 0

    def _save_cursor(self, seq: int) -> None:
        if seq <= self._last_seq:
            return
        self._last_seq = int(seq)
        if self._cursor_file is None:
            return
        try:
            self._cursor_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cursor_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"last_seq": int(seq)}), encoding="utf-8")
            os.replace(tmp, self._cursor_file)
        except OSError:
            pass

    # ── 控制接口 ────────────────────────────────────────────────
    def next_task_id(self) -> str:
        return uuid.uuid4().hex[:8]

    def submit(self, task, source: str = "desktop", *, task_id: Optional[str] = None) -> str:
        return self.client.submit(task, source=source, task_id=task_id)

    def cancel(self, reason: str = "desktop_stop") -> None:
        try:
            self.client.cancel()
        except Exception:
            pass

    def cancel_task(self, task_id: str) -> bool:
        return bool(self.client._req("POST", "/v1/task/cancel", {"task_id": task_id}).get("ok"))

    def task_status(self, task_id: str) -> dict | None:
        from urllib.parse import urlencode
        return self.client._req("GET", "/v1/task/status?" + urlencode({"task_id": task_id})).get("task")

    def status(self) -> dict:
        return self.client.status()

    def update_config(self, patch: dict) -> dict:
        if patch:
            return self.client._req("POST", "/v1/config", patch).get("config") or {}
        return self.client._req("GET", "/v1/config")

    def recent_events(self, limit: int = 100) -> List[dict]:
        events = list(self.client.recent_events(limit).get("events") or [])
        if events:
            self._save_cursor(max(int(e.get("seq", 0)) for e in events))
        return events

    # ── E06：事件投影与游标原子提交 ───────────────────────────────
    def _record_stream_error(self, seq: int, exc: BaseException, phase: str = "project") -> None:
        detail = {"phase": phase, "seq": seq,
                  "error": f"{type(exc).__name__}: {exc}", "ts": time.time()}
        with self._lock:
            self._stream_errors.append(detail)

    def _project(self, seq: int, ev: dict, callback: Callable[[dict], None],
                 mark_replay_from: Optional[int]) -> bool:
        """投影成功后才提交游标；失败记录诊断且不推进游标（供重同步恢复）。"""
        with self._lock:
            # Each subscription has its own SSE cursor. Delivering an event to the
            # workbench must not consume it for a chat task waiting on the same event.
            key = (callback, seq)
            if key in self._delivered:
                return True  # 已投影去重，杜绝重复终态
        out = dict(ev)
        if mark_replay_from is not None and seq <= mark_replay_from:
            out["replay"] = True
        else:
            out.setdefault("replay", False)
        try:
            callback(out)
        except Exception as e:
            self._record_stream_error(seq, e, "project")
            return False
        with self._lock:
            self._delivered[key] = None
            self._delivered.move_to_end(key)
            while len(self._delivered) > self._delivered_cap:
                self._delivered.popitem(last=False)
            self._save_cursor(seq)
        return True

    # ── SSE 订阅（断线按 seq 续传、去重、投影成功后提交游标）──────────
    def _stream(self, after_seq: int, callback: Callable[[dict], None],
                mark_replay_from: Optional[int]) -> Callable[[], None]:
        stop = threading.Event()
        holder: Dict[str, object] = {"sock": None}

        def _run():
            cursor = max(0, int(after_seq))
            first = True
            while not stop.is_set():
                # SSE 服务按游标从 Journal 补齐；只推进已成功投影的序号。
                replay = not first or mark_replay_from is not None
                first = False
                url = (f"{self.client.base}/v1/events?since={cursor}"
                       + ("&replay=1" if replay else ""))
                try:
                    req = urllib.request.Request(
                        url, headers={"X-Rivulet-Token": self.client.token})
                    with urllib.request.urlopen(req, timeout=30.0) as resp:
                        if stop.is_set():
                            break  # 连接完成前已退订：with 自动关闭
                        # 仅暴露底层 socket 供 _unsub 跨线程 shutdown，避免跨线程调用
                        # http.client.HTTPResponse.close() 与读取线程争锁死锁
                        try:
                            sock = resp.fp.raw._sock
                        except Exception:
                            sock = None
                        holder["sock"] = sock
                        if stop.is_set() and sock is not None:
                            try:
                                sock.shutdown(socket.SHUT_RDWR)
                            except OSError:
                                pass
                            break
                        for raw in resp:
                            if stop.is_set():
                                break
                            line = raw.decode("utf-8", errors="replace").strip()
                            if not line or line.startswith(":"):
                                continue
                            if not line.startswith("data:"):
                                continue
                            try:
                                ev = json.loads(line[5:].strip())
                            except Exception:
                                continue
                            seq = int(ev.get("seq", 0))
                            if seq > cursor:
                                if not self._project(seq, ev, callback, mark_replay_from):
                                    break  # 回调异常：断开并从权威日志重同步
                                cursor = seq
                except Exception as e:
                    if not stop.is_set():
                        self._record_stream_error(cursor, e, "sse")
                finally:
                    holder["sock"] = None
                if stop.is_set():
                    break
                # 有界退避重连；游标停在最后成功投影的 seq
                stop.wait(0.25)

        t = threading.Thread(target=_run, name="rivulet-gui-daemon-sse", daemon=True)
        with self._lock:
            self._sse_threads.append(t)
        t.start()

        def _unsub():
            stop.set()
            sock = holder.get("sock")
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        return _unsub

    def subscribe(self, callback: Callable[[dict], None]) -> Callable[[], None]:
        """从当前持久游标续传（GUI 重连无重复事件）。"""
        with self._lock:
            if self._closed:
                return lambda: None
            start = self._last_seq
            unsub = self._stream(start, callback, mark_replay_from=None)
            self._subs[callback] = unsub
        return lambda: self._unsubscribe(callback)

    def subscribe_from(self, after_seq: int, callback: Callable[[dict], None],
                       *, page_size: int = 1000) -> Callable[[], None]:
        """按 seq 回放后接增量；回放事件标记 ``replay=True``。"""
        with self._lock:
            if self._closed:
                return lambda: None
            start = max(0, int(after_seq))
            high_water = self._last_seq
            unsub = self._stream(start, callback, mark_replay_from=high_water)
            self._subs[callback] = unsub
        return lambda: self._unsubscribe(callback)

    def _unsubscribe(self, callback: Callable[[dict], None]) -> None:
        with self._lock:
            unsub = self._subs.pop(callback, None)
            for key in [key for key in self._delivered if key[0] == callback]:
                self._delivered.pop(key, None)
        if unsub is not None:
            unsub()

    def close(self) -> None:
        """GUI 退出：仅解除订阅并有界 join，不停止 daemon（D05-A / E06）。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subs = list(self._subs.values())
            self._subs.clear()
            threads = list(self._sse_threads)
            self._sse_threads.clear()
        for unsub in subs:
            unsub()
        for t in threads:
            t.join(timeout=2.0)

    def shutdown(self, timeout: float = 2.0) -> dict:
        """显式停止后台 daemon（走 D01）。"""
        self.close()
        return DaemonConnector.shutdown(self.client, timeout=timeout)
