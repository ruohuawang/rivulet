"""本地独立 daemon（C07）：独立进程持有 runtime / 审批队列 / 附件 / Journal。

- GUI 通过带令牌鉴权的 loopback HTTP IPC 连接（StreamServer），关闭只断开连接；
- 无 GUI 时审批进入队列等待，超时默认安全拒绝；重新连接可见待审批；
- 仅显式停止（``POST /v1/shutdown`` 或 ``DaemonServer.stop()``）才停止运行时；
- 发现信息写入 ``<workspace>/daemon.json``（pid/host/port/token），进程退出清理。

不实现 V3 Timer / Standing Intent。
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from rivulet.effects.approval import ApprovalBroker
from rivulet.effects.artifact_tool import ControlledArtifactReader
from rivulet.effects.bootstrap import build_guarded_stream_runtime
from rivulet.kernel.permissions import PermissionRequest
from rivulet.paths import resolve_workspace_dir
from rivulet.stream.daemon_discovery import (
    is_loopback_host, process_start_identity, restrict_discovery_file,
)
from rivulet.stream.server import StreamServer


def daemon_info_path(workspace: Optional[str | Path] = None) -> Path:
    ws = Path(workspace) if workspace is not None else resolve_workspace_dir()
    return ws / "daemon.json"


class ApprovalQueue:
    """daemon 侧审批队列：无 GUI 时等待，重新连接可见待审批，超时默认拒绝。"""

    def __init__(self, *, timeout_s: float = 30.0, entry_ttl_s: Optional[float] = None):
        self.timeout_s = max(0.1, float(timeout_s))
        self.entry_ttl_s = float(entry_ttl_s if entry_ttl_s is not None else self.timeout_s + 5.0)
        self._lock = threading.Lock()
        self._pending: Dict[str, dict] = {}
        self._closed = False

    def request(self, req: PermissionRequest, cancel_token=None) -> str:
        rid = req.request_id or uuid.uuid4().hex
        ev = threading.Event()
        info = {
            "request_id": rid, "action": req.action, "target": req.target,
            "risk": req.risk, "data_scope": req.data_scope,
            "task_id": req.task_id, "summary": req.summary,
            "task_scope": req.task_scope,
            "created_at": time.time(),
        }
        with self._lock:
            if self._closed:
                return "deny"
            self._pending[rid] = {"info": info, "event": ev, "decision": None}
        deadline = time.monotonic() + self.timeout_s
        while not ev.is_set():
            if self._closed:
                break
            if cancel_token is not None and cancel_token.cancelled:
                self.resolve(rid, "deny")
                break
            left = deadline - time.monotonic()
            if left <= 0:
                break
            ev.wait(min(0.05, left))
        with self._lock:
            entry = self._pending.pop(rid, None)
            decision = (entry or {}).get("decision")
        return decision if decision in ("allow_once", "allow", "allow_task") else "deny"

    def list_pending(self) -> list:
        now = time.time()
        with self._lock:
            expired = [rid for rid, e in self._pending.items()
                       if now - e["info"]["created_at"] > self.entry_ttl_s]
            for rid in expired:
                self._pending.pop(rid, None)
            return [dict(e["info"]) for e in self._pending.values()]

    def resolve(self, request_id: str, decision: str) -> bool:
        if decision not in ("allow_once", "allow", "allow_task", "deny"):
            decision = "deny"
        with self._lock:
            entry = self._pending.get(request_id)
            if entry is None:
                return False
            if decision == "allow_task" and not entry["info"].get("task_scope"):
                return False
            if (entry["info"].get("action") == "gui_input"
                    and decision not in ("allow_task", "deny")):
                return False
            if entry["event"].is_set():
                return False
            entry["decision"] = decision
            entry["event"].set()
            return True

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for e in self._pending.values():
                if not e["event"].is_set():
                    e["decision"] = "deny"
                    e["event"].set()


class DaemonServer:
    """独立进程 daemon：持有 runtime 与审批队列，通过鉴权 HTTP 暴露给 GUI。"""

    def __init__(self, workspace: Optional[str | Path] = None, *,
                 llm=None, executor=None, screen_source=None, stream_config=None,
                 approval_timeout_s: float = 180.0, host: str = "127.0.0.1",
                 auth_token: Optional[str] = None, v3_enabled: bool = True,
                 enable_sources: bool = False, desktop_authority=None):
        self.workspace = Path(workspace) if workspace is not None else resolve_workspace_dir()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.approval_queue = ApprovalQueue(timeout_s=approval_timeout_s)
        self.broker = ApprovalBroker(callback=self.approval_queue.request,
                                     timeout_s=approval_timeout_s + 5.0)
        self.runtime = build_guarded_stream_runtime(
            stream_config=stream_config, llm=llm, executor=executor,
            screen_source=screen_source, auto_watch=False,
            approval=self.broker, workspace=self.workspace,
        )
        self.runtime.workspace = self.workspace
        guarded = getattr(self.runtime, "executor", None)
        from rivulet.effects.desktop_authority import DesktopAuthority
        self.desktop_authority = (desktop_authority or getattr(guarded, "desktop_authority", None)
                                  or DesktopAuthority())
        if hasattr(guarded, "desktop_authority"):
            from rivulet.cua_preferences import read_cua_preferences
            guarded.cua_preferences = lambda: read_cua_preferences(self.workspace)
        from rivulet.cua_preferences import read_cua_preferences
        self.runtime.cua_preferences = lambda: read_cua_preferences(self.workspace)
        if hasattr(guarded, "desktop_authority"):
            guarded.desktop_authority = self.desktop_authority
        from rivulet.desktop.attachments import ArtifactStore
        store = ArtifactStore(self.workspace / "desktop" / "artifacts")
        self.artifact_store = store
        self.runtime.artifact_reader = ControlledArtifactReader(
            store, self.runtime.effects, self.broker)
        self.runtime.artifact_store = store
        self._tasks: Dict[str, dict] = {}
        self._tasks_lock = threading.Lock()
        self.runtime.subscribe(self._on_event)
        self.token = str(auth_token or uuid.uuid4().hex)
        # V3.8：装配 always-on 服务与真实 RunExecutor（共享 runtime 的模型门禁/EffectRuntime/权限/审批）
        self.v3 = None
        self._v3_stopped = False
        if v3_enabled:
            from rivulet.always_on.service import AlwaysOnService
            eff = getattr(self.runtime, "effects", None)
            self.v3 = AlwaysOnService(
                self.workspace, approvals=self.approval_queue,
                model=getattr(self.runtime, "llm", None),
                effects=eff, permissions=getattr(eff, "permissions", None),
                egress_guard=getattr(self.runtime, "egress_guard", None),
                approval_broker=self.broker, enable_sources=bool(enable_sources))
        self.server = StreamServer(
            self.runtime, host=host, port=0, auto_port=True,
            auth_token=self.token, approvals=self.approval_queue,
            desktop_authority=self.desktop_authority,
            tasks_provider=self.tasks, shutdown_callback=self.stop,
            idle_shutdown_callback=self.shutdown_if_idle,
            v3_api=(self.v3.api if self.v3 is not None else None),
        )
        self._stop_event = threading.Event()
        self._stop_lock = threading.Lock()
        self._stop_done = threading.Event()
        self._started = False
        self._hotkey_stop = None

    def _on_event(self, ev: dict) -> None:
        typ = ev.get("type")
        data = ev.get("data") or {}
        tid = str(data.get("task_id") or "")
        if not tid:
            return
        with self._tasks_lock:
            rec = self._tasks.setdefault(tid, {"task_id": tid, "status": "running",
                                               "title": data.get("task", "")})
            if typ in ("task.queued", "task.started"):
                rec["status"] = "running"
                if data.get("task"):
                    rec["title"] = data.get("task")
            elif typ in ("task.done", "task.error", "task.unverified", "task.stopped"):
                status = "done"
                if typ == "task.done":
                    s = str(data.get("status") or "done")
                    # 运行时完成态可能是 completed；对外统一为 done（与投影一致）
                    status = "done" if s == "completed" else s
                elif typ == "task.stopped":
                    status = "stopped"
                elif typ == "task.error":
                    status = "error"
                elif typ == "task.unverified":
                    status = "unverified"
                rec["status"] = status
                rec["summary"] = data.get("summary", "")
                rec["stop_reason"] = data.get("stop_reason", "")

    def tasks(self) -> list:
        with self._tasks_lock:
            return [dict(v) for v in self._tasks.values()]

    def shutdown_if_idle(self) -> dict:
        """Reserve both execution paths before stopping. Never cancel active work."""
        if not self.runtime.reserve_idle_shutdown():
            return {"accepted": False, "completed": False, "reason": "Stream task is active or queued"}
        if self.v3 is not None:
            try:
                reserved = self.v3.scheduler.reserve_idle_shutdown()
            except Exception:
                self.runtime.release_idle_shutdown()
                raise
            if not reserved:
                self.runtime.release_idle_shutdown()
                return {"accepted": False, "completed": False, "reason": "V3 task is active or queued"}
        result = self.stop()
        return {"accepted": True, **result.asdict()}

    def emergency_stop(self) -> None:
        """Cancel the desktop stream and request checkpoints for active V3 runs."""
        self.runtime.cancel("emergency_stop")
        if self.v3 is not None:
            scheduler = self.v3.scheduler
            with scheduler._cond:
                controls = list(scheduler._controls.values())
            for control in controls:
                try:
                    control.request_pause()
                except Exception:
                    pass

    def start(self) -> "DaemonServer":
        """H01：Daemon 启动事务 — runtime → V3 → HTTP server → 最后发布 ready 发现文件。

        任一步失败按逆序回滚已启动组件（HTTP → V3 → V2 runtime），不遗留半启动服务，
        也不提前写出 daemon.json（ready 发现文件仅当全部服务就绪后才发布）。
        """
        if self._started:
            return self
        done: list = []
        path = daemon_info_path(self.workspace)
        try:
            self.runtime.start()
            done.append("runtime")
            if self.v3 is not None:
                self.v3.start()
                done.append("v3")
            self.server.start_background()
            done.append("server")
            info = {
                "pid": os.getpid(), "host": self.server.host, "port": int(self.server.port),
                "token": self.token, "workspace": str(self.workspace),
                "started_at": time.time(), "v3_ready": self.v3 is not None,
                "start_identity": process_start_identity(os.getpid()),
            }
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
            # 先收紧临时文件 ACL 再原子替换发布：消除「文件可见但权限未收紧」窗口，
            # 也避免客户端看到文件后立刻检查 ACL 而读到未限制的继承权限。
            restrict_discovery_file(tmp)
            os.replace(tmp, path)
            done.append("discovery")
        except Exception as exc:
            # 逆序回滚：绝不留下未完整启动的 daemon 或假 ready 文件
            try:
                path.unlink()
            except OSError:
                pass
            try:
                path.with_suffix(".tmp").unlink()
            except OSError:
                pass
            if "server" in done:
                try:
                    self.server.shutdown()
                except Exception:
                    pass
            v3_draining = False
            v3_drain_error = ""
            if self.v3 is not None:
                if getattr(self.v3, "_resources_closed", False):
                    self._v3_stopped = True
                elif getattr(self.v3, "draining", False):
                    v3_draining = True
                    self._v3_stopped = False
                else:
                    try:
                        rollback_timeout = min(
                            5.0, max(0.0, float(getattr(self.v3, "rollback_timeout_s", 1.0))))
                        ok = self.v3.stop(timeout=rollback_timeout)
                        if ok and getattr(self.v3, "_resources_closed", False):
                            self._v3_stopped = True
                        else:
                            v3_draining = True
                            self._v3_stopped = False
                            v3_drain_error = str(getattr(self.v3, "last_error", "") or "")
                    except Exception as ve:
                        v3_draining = True
                        self._v3_stopped = False
                        v3_drain_error = f"{type(ve).__name__}: {ve}"
            if "runtime" in done and not v3_draining:
                try:
                    self.runtime.close(timeout=5.0)
                except Exception:
                    pass
            self._started = False
            if v3_draining:
                detail = v3_drain_error or "V3 still draining"
                raise RuntimeError(
                    f"Daemon 启动回滚未完成（DRAINING），保留资源且不发布 ready: {detail}") from exc
            raise
        self._started = True
        return self

    def stop(self, timeout: float = 2.0):
        """D01 + H01/H09：先停止 V3 准入并等待 V3 worker，再关闭共享 V2 executor/DBs。

        未完成 drain 返回 DRAINING，绝不提前释放发现文件/租约或关闭 Store/Journal；
        所有步骤幂等，可重复调用直至全部 worker 退出后完成清理。
        """
        from rivulet.stream.runtime import LIFECYCLE_STOPPED, ShutdownResult
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._stop_lock:
            if self._stop_done.is_set():
                return ShutdownResult(True, LIFECYCLE_STOPPED)
            self._stop_event.set()
            # 1) V3 先停止新准入并等待 worker（在关闭共享 V2 executor 与 DB 之前）
            if self.v3 is not None and not self._v3_stopped:
                try:
                    v3_ok = self.v3.stop(timeout=max(0.0, deadline - time.monotonic()))
                except Exception as e:
                    return ShutdownResult(False, "DRAINING", reason=f"V3 stop error: {e}")
                if not v3_ok:
                    return ShutdownResult(False, "DRAINING", reason="V3 workers still draining")
                self._v3_stopped = True
            # 2) V3 worker 已全部退出后，才关闭共享 V2 runtime / executor / 租约
            try:
                res = self.runtime.close(timeout=max(0.05, deadline - time.monotonic()))
            except Exception as e:
                res = ShutdownResult(False, "DRAINING", reason=f"{type(e).__name__}: {e}")
            if not res.completed:
                return res
            # 3) 外部服务与发现文件最后清理
            try:
                self.server.shutdown()
            except Exception:
                pass
            try:
                self.broker.close()
            except Exception:
                pass
            self.approval_queue.close()
            if self._hotkey_stop is not None:
                try:
                    self._hotkey_stop()
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception("Failed to unregister emergency hotkey")
                finally:
                    self._hotkey_stop = None
            try:
                daemon_info_path(self.workspace).unlink()
            except OSError:
                pass
            self._started = False
            self._stop_done.set()
            return res

    def serve_forever(self) -> None:
        self.start()
        try:
            self._stop_event.wait()
        finally:
            # 若由 /v1/shutdown 触发，等待其 stop() 完成再退出，避免进程提前结束打断 HTTP 响应
            self._stop_done.wait(timeout=5.0)
            self.stop()
            # 给正在写 /v1/shutdown 响应的 HTTP handler 线程留出刷盘/关连接窗口，
            # 防止主进程提前退出触发 TCP RST（ConnectionResetError）
            time.sleep(0.3)


class DaemonClient:
    """GUI/CLI 侧的 daemon 客户端（令牌鉴权 loopback HTTP）。"""

    def __init__(self, info: dict):
        host = str(info.get("host") or "127.0.0.1")
        if not is_loopback_host(host):
            raise ValueError(f"daemon 客户端仅允许连接可信 loopback，拒绝目标: {host}")
        port = int(info.get("port"))
        if not (1 <= port <= 65535):
            raise ValueError(f"daemon 端口非法: {port}")
        self.host = host
        self.port = port
        self.token = str(info.get("token") or "")
        self.start_identity = str(info.get("start_identity") or "")
        self.base = f"http://{self.host}:{self.port}"

    @classmethod
    def discover(cls, workspace: Optional[str | Path] = None,
                 timeout_s: float = 10.0) -> "DaemonClient":
        path = daemon_info_path(workspace)
        deadline = time.time() + timeout_s
        while not path.exists() and time.time() < deadline:
            time.sleep(0.05)
        info = json.loads(path.read_text(encoding="utf-8"))
        return cls(info)

    def _req(self, method: str, path: str, body: Optional[dict] = None,
             timeout: float = 10.0) -> dict:
        # E05：令牌绝不发往非回环目标（纵深防御，防止发现文件被篡改重定向）
        if not is_loopback_host(self.host):
            raise ValueError(f"拒绝向非 loopback 目标发送 daemon 令牌: {self.host}")
        data = None
        headers = {"X-Rivulet-Token": self.token}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # 保留 HTTPError 类型与状态码，供连接层识别 401/403。
            # 服务端的 JSON 错误提供可操作的原因，避免 UI 只显示 Bad Request。
            try:
                raw = exc.read(8192).decode("utf-8", errors="replace")
                detail = json.loads(raw).get("error", "")
            except (ValueError, AttributeError, OSError):
                detail = ""
            if detail:
                exc.msg = f"{exc.reason} — {str(detail)[:500]}"
            raise

    def status(self) -> dict:
        return self._req("GET", "/v1/status")

    def shutdown_if_idle(self) -> dict:
        try:
            return self._req("POST", "/v1/shutdown-if-idle", {}, timeout=15.0)
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                return {"accepted": False, "completed": False}
            raise

    @property
    def daemon_pid(self) -> Optional[int]:
        try:
            v = self.status().get("daemon_pid")
            return int(v) if v is not None else None
        except Exception:
            return None

    def recent_events(self, limit: int = 1000) -> dict:
        """持久事件回放（GUI 重连恢复任务/历史/事件游标）。"""
        return self._req("GET", f"/v1/events/recent?limit={int(limit)}")

    def tasks(self) -> list:
        return list(self._req("GET", "/v1/tasks").get("tasks") or [])

    def approvals(self) -> list:
        return list(self._req("GET", "/v1/approvals").get("approvals") or [])

    def resolve(self, request_id: str, decision: str = "deny") -> bool:
        return bool(self._req("POST", "/v1/approvals",
                              {"request_id": request_id, "decision": decision}).get("ok"))

    def desktop_grants(self) -> list:
        return list(self._req("GET", "/v1/desktop-grants").get("grants") or [])

    def revoke_desktop_grant(self, grant_id: str) -> bool:
        return bool(self._req("POST", "/v1/desktop-grants",
                              {"grant_id": grant_id}).get("ok"))

    def submit(self, task, source: str = "gui", *, task_id: Optional[str] = None,
               mode: Optional[str] = None, attachments: Optional[list] = None) -> str:
        body = {"task": task if isinstance(task, str) else "", "source": source}
        if not isinstance(task, str) and hasattr(task, "text"):
            body["task"] = str(getattr(task, "text", "") or "")
            body["mode"] = str(getattr(task, "mode", "auto") or "auto")
            body["task_id"] = str(getattr(task, "task_id", "") or task_id or "")
            # E06：IPC 仅携带必要引用与校验元数据，绝不发送/信任客户端 storage_ref
            body["attachments"] = [
                {"artifact_id": a.artifact_id, "task_id": a.task_id,
                 "display_name": a.display_name, "sha256": a.sha256,
                 "size": a.size, "media_type": a.media_type}
                for a in (getattr(task, "attachments", ()) or ())
            ]
        else:
            if task_id:
                body["task_id"] = task_id
            if mode:
                body["mode"] = mode
            if attachments:
                body["attachments"] = attachments
        return str(self._req("POST", "/v1/task", body).get("task_id") or "")

    def cancel(self) -> None:
        self._req("POST", "/v1/stop", {})

    def revoke_permission(self, *, approval_id: str = "", task_id: str = "",
                          action: str = "", target: str = "") -> dict:
        """E02：通过认证 IPC 撤销授权，与服务端 EgressGuard/Policy 同步。"""
        return self._req("POST", "/v1/permissions/revoke", {
            "approval_id": approval_id, "task_id": task_id,
            "action": action, "target": target,
        })

    def shutdown(self) -> None:
        try:
            self._req("POST", "/v1/shutdown", {})
        except Exception:
            pass

    def shutdown_result(self, *, timeout: float = 2.0) -> tuple:
        """返回 (http_status, body)，保留 D01 的 200/202 与 DRAINING 语义。"""
        data = b"{}"
        headers = {"X-Rivulet-Token": self.token, "Content-Type": "application/json"}
        req = urllib.request.Request(self.base + "/v1/shutdown", data=data,
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=max(10.0, timeout + 5.0)) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            try:
                return e.code, json.loads(body)
            except Exception:
                return e.code, {"error": body}

    # ── V3.3 HTTP/IPC（/v3/*）─────────────────────────────────
    def v3_get(self, path: str, *, query: Optional[dict] = None) -> dict:
        qs = urllib.parse.urlencode(query or {})
        return self._req("GET", "/v3/" + str(path).lstrip("/") + (("?" + qs) if qs else ""))

    def v3_command(self, envelope: dict) -> dict:
        return self._req("POST", "/v3/commands", envelope)

    def v3_ticket(self) -> str:
        """获取一次性 256-bit 浏览器启动票据（仅令牌鉴权）。"""
        return str(self.v3_get("browser/ticket").get("ticket") or "")

    def wait_task(self, task_id: str, timeout: float = 15.0) -> Optional[dict]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            for t in self.tasks():
                if t.get("task_id") == task_id and t.get("status") in (
                        "done", "stopped", "error", "unverified", "completed"):
                    return t
            time.sleep(0.05)
        return None
