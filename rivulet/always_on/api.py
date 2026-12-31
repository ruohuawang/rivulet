"""V3 HTTP/IPC API（第08章）：/v3/* 与命令 envelope、浏览器 ticket/session 安全。

沿用 loopback 鉴权 HTTP/SSE；GET 返回分页 DTO（默认 50，最大 200）；POST 命令
统一 envelope：client_id, command_id, type, target_id, expected_version, payload。
相同 ID 同摘要返回原 receipt；不同摘要 409。无画布模块时 /v3/graphs/{id} 返回 404。

前端页面只通过 cookie 会话 + CSRF 访问；Qt/CLI 通过令牌鉴权访问。所有路径先经
StreamServer 的 Host/Origin 校验，本模块再做严格的路径白名单与授权校验。
"""
from __future__ import annotations

import json
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from rivulet.always_on import contracts as c


class V3SecurityError(RuntimeError):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _origin_host(origin: str) -> str:
    """规范化 Origin 为 scheme://host（忽略端口），用于本地 Origin 绑定。"""
    from urllib.parse import urlparse
    u = urlparse(str(origin or ""))
    return f"{u.scheme.lower()}://{u.hostname.lower()}" if u.scheme and u.hostname else ""


class BrowserSessionManager:
    """一次性 256-bit ticket → HttpOnly SameSite=Strict session cookie。

    ticket 放 URL fragment，由静态页读取后立即清除并 POST /v3/browser/session；
    服务端签发 cookie 绑定本地 Origin，闲置 30min、最长 8h；ticket 60s 有效一次。
    """

    TICKET_TTL_S = 60.0
    IDLE_S = 30 * 60
    MAX_S = 8 * 60 * 60

    def __init__(self, *, clock=None):
        self._lock = threading.RLock()
        self._tickets: Dict[str, Tuple[float, str]] = {}
        self._sessions: Dict[str, dict] = {}
        self._clock = clock or time.time

    def mint_ticket(self, *, origin: str = "http://127.0.0.1") -> str:
        ticket = secrets.token_hex(32)  # 256-bit
        with self._lock:
            self._tickets[ticket] = (self._clock() + self.TICKET_TTL_S, _origin_host(origin))
            now = self._clock()
            for k, (exp, _) in list(self._tickets.items()):
                if exp < now:
                    self._tickets.pop(k, None)
        return ticket

    def exchange(self, ticket: str, *, origin: str = "") -> str:
        """一次性消费；重放、过期、Origin 不符均拒绝。"""
        with self._lock:
            item = self._tickets.pop(str(ticket or ""), None)
            if item is None:
                raise V3SecurityError(401, "ticket invalid or replayed")
            exp, bound_origin = item
            if self._clock() > exp:
                raise V3SecurityError(401, "ticket expired")
            req_origin = _origin_host(origin)
            if req_origin and bound_origin and req_origin != bound_origin:
                raise V3SecurityError(403, "origin mismatch")
            sid = secrets.token_hex(32)
            now = self._clock()
            self._sessions[sid] = {"created": now, "last": now,
                                   "origin": req_origin or bound_origin}
            return sid

    def validate(self, session_id: str, *, origin: str = "") -> bool:
        with self._lock:
            s = self._sessions.get(str(session_id or ""))
            if s is None:
                return False
            now = self._clock()
            if now - s["last"] > self.IDLE_S or now - s["created"] > self.MAX_S:
                self._sessions.pop(str(session_id), None)
                return False
            req_origin = _origin_host(origin)
            if req_origin and s["origin"] and req_origin != s["origin"]:
                return False
            s["last"] = now
            return True

    def revoke(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(str(session_id), None)


def _cookie_value(headers: dict, name: str) -> str:
    raw = str(headers.get("cookie") or headers.get("Cookie") or "")
    for part in raw.split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return ""


def _safe_id(value: str) -> str:
    """路径段 ID 白名单校验：禁止路径遍历、分隔符、空白控制字符。"""
    v = str(value or "")
    if not v or len(v) > 128 or ".." in v or "/" in v or "\\" in v or "\x00" in v:
        raise V3SecurityError(400, "invalid id")
    return v


class V3API:
    """V3 API 处理核心；由 StreamServer 转发 /v3/* 请求。"""

    STATIC_WHITELIST = ("/v3/canvas/",)

    def __init__(self, *, store, scheduler=None, admission=None, memory=None,
                 outbox=None, checkpoints=None, timers=None, workflow=None,
                 canvas=None, graph=None, surface=None, approvals=None, inbox=None,
                 clock=None, source_runtime=None, outbox_dispatcher=None):
        self.store = store
        self.scheduler = scheduler
        self.admission = admission
        self.memory = memory
        self.outbox = outbox
        self.checkpoints = checkpoints
        self.timers = timers
        self.workflow = workflow
        self.canvas = canvas
        self.graph = graph
        self.surface = surface
        self.approvals = approvals
        self.inbox = inbox
        self.source_runtime = source_runtime
        self.outbox_dispatcher = outbox_dispatcher
        self.clock = clock or store.clock
        self.sessions = BrowserSessionManager(clock=(lambda: self.clock.epoch()))
        self.csrf_header = "X-Rivulet-CSRF"
        self.registered_actions = frozenset((
            "task.create", "task.pause", "task.resume", "task.cancel",
            "intent.revoke", "timer.create", "approval.resolve", "command.accept",
            "workflow.run", "workflow.start", "workflow.approve",
            "source.subscribe", "source.disable"))
        self._surfaces: Dict[str, dict] = {}
        self._cmd_locks: Dict[tuple, threading.Lock] = {}
        self._cmd_locks_guard = threading.Lock()
        self.last_post_commit_error = ""

    # 纯本地原子命令：领域写入 + 事件 + receipt 在同一 Store 事务提交（H07）
    LOCAL_ATOMIC_TYPES = frozenset((
        "task.create", "task.pause", "task.cancel", "task.resume",
        "intent.revoke", "timer.create", "command.accept",
        "workflow.save_draft", "workflow.publish", "workflow.start",
        "workflow.approve", "source.subscribe", "source.disable"))
    # 跨外部操作（工具/模型执行或外部审批队列）：持久命令状态 + 分阶段 receipt
    EXTERNAL_COMMAND_TYPES = frozenset(("workflow.run", "approval.resolve"))

    def _command_lock(self, key: tuple) -> threading.Lock:
        with self._cmd_locks_guard:
            return self._cmd_locks.setdefault(key, threading.Lock())

    @staticmethod
    def _cookie_header(sid: str) -> str:
        return ("rivulet_session=" + sid +
                "; HttpOnly; SameSite=Strict; Path=/; Max-Age=28800")

    @staticmethod
    def csp_header() -> str:
        return ("default-src 'self'; object-src 'none'; frame-ancestors 'none'; "
                "style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self' data:")

    def _paginate(self, items: list, query: dict) -> dict:
        try:
            limit = max(1, min(200, int(query.get("limit", ["50"])[0])))
            offset = max(0, int(query.get("offset", ["0"])[0]))
        except (ValueError, IndexError, TypeError):
            limit, offset = 50, 0
        return {"items": items[offset:offset + limit], "limit": limit,
                "offset": offset, "total": len(items)}

    def _events(self, query: dict) -> dict:
        """快照带 watermark；分页读取至 watermark，无丢失/重复/倒序。"""
        try:
            after = max(0, int(query.get("after_seq", ["0"])[0]))
            limit = max(1, min(200, int(query.get("limit", ["50"])[0])))
        except (ValueError, IndexError, TypeError):
            after, limit = 0, 50
        j = getattr(self.store, "journal", None)
        if j is None:
            return {"items": [], "watermark": 0, "after_seq": after, "has_more": False}
        # 先取高水位作为快照边界，读分页只覆盖 (after, watermark]，后续新增事件
        # 由客户端用下一页 after_seq 读取，保证各页不重复、不倒序。
        watermark = int(j.max_seq())
        rows = j.read(after_seq=after, limit=limit)
        items = [e.to_dict() for e in rows if int(e.seq) <= watermark]
        last = int(items[-1]["seq"]) if items else after
        return {"items": items, "watermark": watermark, "after_seq": after,
                "has_more": last < watermark}

    def handle(self, method: str, path: str, query: Optional[dict] = None,
               body: Optional[dict] = None, headers: Optional[dict] = None,
               *, token_ok: bool = False) -> Tuple[int, dict, dict]:
        """返回 (http_status, json_obj, extra_headers)。"""
        query = query or {}
        body = body or {}
        # HTTP 头大小写不敏感（urllib 会将自定义头规范为 X-rivulet-csrf）
        headers = {str(k).lower(): v for k, v in (headers or {}).items()}
        extra: Dict[str, str] = {}
        origin = str(headers.get("origin") or "")

        # 路径白名单：先拒绝任何遍历或编码绕过
        if (not path.startswith("/v3/") or ".." in path or "\\" in path
                or "\x00" in path or "%2e" in path.lower() or "%5c" in path.lower()):
            raise V3SecurityError(400, "invalid path")

        # 浏览器会话：一次性 ticket 换取 HttpOnly session cookie
        if method == "POST" and path == "/v3/browser/session":
            sid = self.sessions.exchange(str(body.get("ticket") or ""), origin=origin)
            extra["Set-Cookie"] = self._cookie_header(sid)
            return 200, {"ok": True, "csrf_header": self.csrf_header}, extra

        # 浏览器启动票据：仅令牌鉴权（Qt 独占），一次性 256-bit，放 URL fragment
        if method == "GET" and path == "/v3/browser/ticket":
            if not token_ok:
                raise V3SecurityError(401, "unauthorized")
            return 200, {"ticket": self.sessions.mint_ticket(origin="http://127.0.0.1"),
                         "ttl_s": self.sessions.TICKET_TTL_S}, extra

        # 会话授权或令牌授权（token_ok 由外层 _authorized 校验）
        sid = _cookie_value(headers, "rivulet_session")
        if sid:
            if not self.sessions.validate(sid, origin=origin):
                raise V3SecurityError(401, "session expired or origin mismatch")
            if method != "GET" and not headers.get(self.csrf_header.lower()):
                raise V3SecurityError(403, "missing CSRF header")
        elif not token_ok:
            # 无会话且无有效令牌：一律拒绝（GET 亦不可匿名读取）
            raise V3SecurityError(401, "unauthorized")

        if method == "GET":
            code, obj = self._get(path, query)
            return code, obj, extra
        if method == "POST":
            code, obj = self._post(path, body)
            return code, obj, extra
        raise V3SecurityError(405, "method not allowed")

    def _get(self, path: str, query: dict) -> Tuple[int, dict]:
        if path == "/v3/status":
            return 200, {"ok": True, "version": "3.3",
                         "tx_count": self.store.tx_count,
                         "daily_usage": self.store.daily_usage()}
        if path == "/v3/events":
            return 200, self._events(query)
        if path == "/v3/tasks":
            return 200, self._paginate(self.store.list_tasks(limit=200), query)
        if path.startswith("/v3/tasks/") and path.endswith("/runs"):
            tid = _safe_id(path.split("/")[3])
            return 200, self._paginate(self.store.list_runs(tid, limit=200), query)
        if path.startswith("/v3/tasks/") and path.endswith("/events"):
            tid = _safe_id(path.split("/")[3])
            journal = getattr(self.store, "journal", None)
            events = journal.read_recent(tid, limit=100) if journal is not None else []
            return 200, {"items": [event.to_dict() for event in events]}
        if path == "/v3/intents":
            return 200, self._paginate(self.store.list_intents(), query)
        if path == "/v3/timers":
            return 200, self._paginate(self.store.list_timers(), query)
        if path == "/v3/workflows":
            rows = self.store.read("SELECT * FROM v3_workflows ORDER BY id, revision")
            return 200, self._paginate(rows, query)
        if path.startswith("/v3/workflows/") and path.endswith("/summary"):
            parts = path.split("/")
            wid, rev = _safe_id(parts[3]), int(parts[4])
            if self.workflow is None:
                raise V3SecurityError(503, "workflow service unavailable")
            return 200, self.workflow.summary(workflow_id=wid, revision=rev)
        if path.startswith("/v3/workflows/") and path.endswith("/steps"):
            tid = _safe_id(path.split("/")[3])
            if self.workflow is None:
                raise V3SecurityError(503, "workflow service unavailable")
            return 200, self._paginate(self.workflow.steps(tid), query)
        if path == "/v3/approvals":
            rows = []
            for r in (self.approvals.list_pending() if self.approvals is not None else []):
                d = dict(r)
                d.setdefault("request_id", d.get("id") or "")
                d.setdefault("kind", "permission")
                rows.append(d)
            if self.workflow is not None:
                for r in self.workflow.list_approvals(status="PENDING"):
                    rows.append(dict(r, request_id=r["id"], approval_id=r["id"],
                                     kind="workflow", state=r["status"]))
            return 200, self._paginate(rows, query)
        if path == "/v3/inbox":
            rows = self.store.read("SELECT * FROM v3_inbox ORDER BY priority, created_at")
            return 200, self._paginate(rows, query)
        if path == "/v3/sources":
            rows = self.store.read("SELECT * FROM v3_sources ORDER BY id")
            active = (self.source_runtime.active_sources
                      if self.source_runtime is not None else [])
            for r in rows:
                r["active"] = int(r["enabled"] == 1 and r["id"] in active)
            return 200, self._paginate(rows, query)
        if path == "/v3/subscriptions":
            return 200, self._paginate(self.store.list_subscriptions(), query)
        if path == "/v3/notifications":
            rows = self.store.read(
                "SELECT * FROM v3_local_notifications ORDER BY created_at DESC LIMIT 500")
            return 200, self._paginate(rows, query)
        if path == "/v3/memory":
            q = query.get("q", [""])[0]
            if self.memory is not None and q:
                return 200, self.memory.recall(
                    query=q, task_id=query.get("task_id", [""])[0],
                    scope=query.get("scope", [""])[0])
            return 200, {"items": [], "grants_permission": False}
        if path.startswith("/v3/graphs/"):
            gid = _safe_id(path.split("/")[3])
            if self.graph is None:
                raise V3SecurityError(404, "graph service unavailable")
            return 200, self.graph.snapshot(gid)
        if path.startswith("/v3/surfaces/"):
            sid = _safe_id(path.split("/")[3])
            doc = self._surfaces.get(sid)
            if doc is None:
                raise V3SecurityError(404, "surface not found")
            return 200, doc
        if path == "/v3/canvas/manifest":
            if self.canvas is None:
                raise V3SecurityError(404, "canvas module not installed")
            return 200, self.canvas.manifest()
        raise V3SecurityError(404, "unknown endpoint")

    def _post(self, path: str, body: dict) -> Tuple[int, dict]:
        if path == "/v3/commands":
            return 200, self.execute_command(body)
        if path.startswith("/v3/graphs/") and path.endswith("/patch"):
            gid = _safe_id(path.split("/")[3])
            if self.graph is None:
                raise V3SecurityError(503, "graph service unavailable")
            from rivulet.always_on.graph import GraphError, RevisionConflict
            try:
                return 200, self.graph.apply_patch(gid, body)
            except RevisionConflict as e:
                raise V3SecurityError(409, str(e)) from e
            except GraphError as e:
                raise V3SecurityError(422, str(e)) from e
        if path == "/v3/workflows":
            # H07：所有修改路由统一走 execute_command 幂等入口；H04：不一致 409
            if self.workflow is None:
                raise V3SecurityError(503, "workflow service unavailable")
            action = str(body.get("action") or "save_draft")
            wid = str(body.get("workflow_id") or "")
            ctype = "workflow." + action
            if ctype not in ("workflow.save_draft", "workflow.publish",
                             "workflow.start", "workflow.run"):
                raise V3SecurityError(400, "unknown workflow action")
            if ctype == "workflow.save_draft":
                payload = {"workflow_id": wid, "name": str(body.get("name") or ""),
                           "definition": body.get("definition") or {},
                           "revision": int(body.get("revision") or 1)}
            elif ctype == "workflow.publish":
                payload = {"workflow_id": wid, "revision": int(body.get("revision") or 1)}
            elif ctype == "workflow.start":
                payload = {"workflow_id": wid, "revision": int(body.get("revision") or 1),
                           "goal": str(body.get("goal") or "")}
                if "inputs" in body:
                    payload["inputs"] = body.get("inputs")
                if body.get("mandate") is not None:
                    payload["mandate"] = body.get("mandate")
            else:
                payload = {"task_id": str(body.get("task_id") or "")}
                if wid:
                    payload["workflow_id"] = wid
                if body.get("revision") is not None:
                    payload["revision"] = int(body.get("revision"))
                if "inputs" in body:
                    payload["inputs"] = body.get("inputs")
            envelope = {
                "client_id": str(body.get("client_id") or "workflow-http"),
                "command_id": str(body.get("command_id") or c.new_id()),
                "type": ctype,
                "target_id": str(payload.get("task_id") or wid),
                "expected_version": body.get("expected_version"),
                "payload": payload,
            }
            return 200, self.execute_command(envelope)
        if path == "/v3/surfaces":
            from rivulet.always_on.surface import (SurfaceError, UnknownComponent,
                                                   validate_surface)
            try:
                doc = validate_surface(body, registered_actions=self.registered_actions)
            except UnknownComponent as e:
                return 200, {"accepted": False, "placeholder": e.args[0],
                             "reason": "unknown component"}
            except SurfaceError as e:
                raise V3SecurityError(422, str(e)) from e
            sid = str(doc.get("surface_id") or c.new_id())
            doc["surface_id"] = sid
            self._surfaces[sid] = doc
            return 200, {"accepted": True, "surface_id": sid}
        raise V3SecurityError(404, "unknown endpoint")

    def _lookup_workflow_approval(self, target_id: str, payload: dict, _tx=None) -> Optional[dict]:
        if self.workflow is None:
            return None
        with self.store._use_tx(_tx):
            row = self.store.read_one("SELECT * FROM v3_approvals WHERE id=?", (target_id,))
            if row is not None:
                return row
            nid = str(payload.get("node_id") or "")
            if nid:
                return self.store.read_one(
                    "SELECT * FROM v3_approvals WHERE task_id=? AND node_id=?", (target_id, nid))
        return None

    def execute_command(self, envelope: dict) -> dict:
        """统一命令 envelope + 原子幂等 receipt（H07）。

        本地原子命令：receipt 复查、领域变更、事件、receipt 写入全在同一 Store 事务内；
        提交前异常整体回滚（不留领域行/事件/receipt），提交后重放直接返回已存 receipt。
        跨外部命令：持久 v3_command_jobs + IN_PROGRESS/COMPLETED 两阶段状态，进程内按命令
        锁串行化并发；崩溃重放通过 workflow 步骤检查点与稳定 command_id 恢复不重复副作用。
        """
        client_id = str(envelope.get("client_id") or "")
        command_id = str(envelope.get("command_id") or "")
        ctype = str(envelope.get("type") or "")
        target_id = str(envelope.get("target_id") or "")
        expected_version = envelope.get("expected_version")
        payload = envelope.get("payload") or {}
        if not client_id or not command_id or not ctype:
            raise V3SecurityError(400, "missing envelope fields")
        digest = c.digest_json({"type": ctype, "target_id": target_id,
                                "expected_version": expected_version, "payload": payload})

        # approval.resolve 若命中 Workflow 审批记录，转为本地原子命令（纯 DB 事务）
        is_wf_approval = False
        if ctype == "approval.resolve":
            is_wf_approval = self._lookup_workflow_approval(target_id, payload) is not None
            if is_wf_approval:
                ctype = "workflow.approve"

        lock = self._command_lock((client_id, command_id))
        with lock:
            try:
                if ctype in self.LOCAL_ATOMIC_TYPES or (ctype == "workflow.approve"):
                    return self._execute_atomic_command(
                        client_id, command_id, ctype, target_id, expected_version, payload, digest)
                if ctype in self.EXTERNAL_COMMAND_TYPES:
                    return self._execute_external_command(
                        client_id, command_id, ctype, target_id, expected_version, payload, digest)
                raise V3SecurityError(400, f"unknown command type: {ctype}")
            except V3SecurityError:
                raise
            except c.ConflictError as e:
                raise V3SecurityError(409, str(e)) from e
            except c.ValidationError as e:
                raise V3SecurityError(422, str(e)) from e
            except RuntimeError as e:
                raise V3SecurityError(409, str(e)) from e

    def _execute_atomic_command(self, client_id: str, command_id: str, ctype: str,
                                target_id: str, expected_version: Any,
                                payload: dict, digest: str) -> dict:
        after_commit: List = []
        with self.store.transaction() as tx:
            # 在 BEGIN IMMEDIATE 内复查 receipt：并发进程/线程只有一个执行领域副作用
            cur = tx.one(
                "SELECT * FROM v3_command_receipts WHERE client_id=? AND command_id=?",
                (client_id, command_id))
            if cur is not None:
                if cur["payload_hash"] != digest:
                    raise V3SecurityError(409, "command_id payload hash conflict")
                return json.loads(cur["response_json"])
            response = self._apply_local_domain(
                ctype, target_id, expected_version, payload, tx, after_commit)
            self.store.put_receipt(client_id=client_id, command_id=command_id,
                                   payload_hash=digest, response=response,
                                   state="COMPLETED", _tx=tx)
        # 提交完成之后才执行内存副作用（令牌信号/线程派发）；若此处崩溃，receipt 已持久化，
        # 重放命中上面的 COMPLETED receipt 分支，不会重复写领域变更。
        self._run_after_commit(after_commit)
        return response

    def _run_after_commit(self, after_commit: List) -> None:
        for fn in after_commit:
            try:
                fn()
            except Exception as e:
                # 命令已提交，持久队列/协调器会兜底；不把已提交命令误报为失败
                self.last_post_commit_error = f"{type(e).__name__}: {e}"

    def _apply_local_domain(self, ctype: str, target_id: str, expected_version: Any,
                            payload: dict, tx, after_commit: List) -> dict:
        if ctype == "task.create":
            goal = str(payload.get("goal") or "")
            prio = int(payload.get("priority", c.PRIORITY_USER))
            if self.scheduler is not None:
                mand = c.Mandate.from_dict(payload.get("mandate")) if payload.get("mandate") else None
                task = self.scheduler.submit_task(goal=goal, mandate=mand, priority=prio, _tx=tx)
                tid = task["id"]
                after_commit.append(lambda: self.scheduler._dispatch(tid))
            else:
                task = self.store.create_task(goal=goal, priority=prio, _tx=tx)
            return {"ok": True, "task_id": task["id"], "version": task["version"],
                    "state": task["state"]}
        if ctype == "task.pause":
            tid = _safe_id(target_id)
            if self.scheduler is not None:
                with self.scheduler._cond:
                    ctrl = self.scheduler._controls.get(tid)
                task = self.scheduler.pause_task(tid, expected_version=expected_version, _tx=tx)
                if ctrl is not None:
                    after_commit.append(lambda: ctrl.request_pause())
            else:
                task = self.store.update_task(tid, expected_version=expected_version,
                                              state=c.TASK_PAUSED, _tx=tx)
            return {"ok": True, "task_id": tid, "version": task["version"], "state": task["state"]}
        if ctype == "task.resume":
            tid = _safe_id(target_id)
            if self.scheduler is not None:
                task = self.scheduler.resume_task(tid, expected_version=expected_version, _tx=tx)
                rrow = tx.one("SELECT id FROM v3_runs WHERE task_id=? ORDER BY ordinal DESC LIMIT 1", (tid,))
                run_id = (rrow or {}).get("id") or ""
                after_commit.append(lambda: self.scheduler._dispatch(tid, run_id=run_id))
                return {"ok": True, "run_id": run_id, "task_id": tid, "state": task["state"]}
            if self.checkpoints is not None:
                run = self.checkpoints.resume(task_id=tid, _tx=tx)
                return {"ok": True, "run_id": run["id"]}
            raise V3SecurityError(503, "checkpoint service unavailable")
        if ctype == "task.cancel":
            tid = _safe_id(target_id)
            if self.scheduler is not None:
                with self.scheduler._cond:
                    ctrl = self.scheduler._controls.get(tid)
                task = self.scheduler.cancel_task(tid, expected_version=expected_version, _tx=tx)
                if ctrl is not None:
                    after_commit.append(lambda: ctrl.request_cancel())
            else:
                task = self.store.update_task(tid, expected_version=expected_version,
                                              state=c.TASK_CANCELLED, _tx=tx)
            return {"ok": True, "task_id": tid, "version": task["version"], "state": task["state"]}
        if ctype == "intent.revoke":
            self.store.revoke_intent(_safe_id(target_id), _tx=tx)
            paused = (self.admission.apply_intent_revocation(target_id, _tx=tx)
                      if self.admission is not None else [])
            if self.scheduler is not None and paused:
                def _sig_pause(pids=list(paused)):
                    with self.scheduler._cond:
                        ctrls = [self.scheduler._controls.get(p) for p in pids]
                    for cc in ctrls:
                        if cc is not None:
                            cc.request_pause()
                after_commit.append(_sig_pause)
            return {"ok": True, "intent_id": target_id, "paused_tasks": paused}
        if ctype == "timer.create":
            if self.timers is None:
                raise V3SecurityError(503, "timer service unavailable")
            t = self.timers.create(schedule=payload.get("schedule") or {},
                                   intent_id=str(payload.get("intent_id") or ""),
                                   misfire=str(payload.get("misfire", "COALESCE")), _tx=tx)
            after_commit.append(lambda: self.scheduler.notify() if self.scheduler is not None else None)
            return {"ok": True, "timer_id": t["id"], "next_due_at": t["next_due_at"]}
        if ctype == "command.accept":
            event = {"source_id": str(payload.get("source_id") or ""),
                     "external_id": str(payload.get("external_id") or ""),
                     "priority": c.PRIORITY_USER,
                     "payload": {"text": str(payload.get("text") or ""),
                                 "intent_id": str(payload.get("intent_id") or ""),
                                 "accept": True}}
            if self.admission is None:
                raise V3SecurityError(503, "admission unavailable")
            rules = [{"source_id": event["source_id"], "action": "ACCEPT"}]
            dec = self.admission.evaluate(event=event, intent_id=str(payload.get("intent_id") or ""),
                                          rules=rules, _tx=tx)
            return {"ok": True, "decision": dec}
        if ctype == "workflow.save_draft":
            if self.workflow is None:
                raise V3SecurityError(503, "workflow service unavailable")
            res = self.workflow.save_draft(
                workflow_id=str(payload.get("workflow_id") or ""),
                name=str(payload.get("name") or ""),
                definition=payload.get("definition") or {},
                revision=int(payload.get("revision") or 1), _tx=tx)
            return {"ok": True, "result": res}
        if ctype == "workflow.publish":
            if self.workflow is None:
                raise V3SecurityError(503, "workflow service unavailable")
            res = self.workflow.publish(workflow_id=str(payload.get("workflow_id") or ""),
                                        revision=int(payload.get("revision") or 1), _tx=tx)
            return {"ok": True, "result": res}
        if ctype == "workflow.start":
            if self.workflow is None:
                raise V3SecurityError(503, "workflow service unavailable")
            mand = (c.Mandate.from_dict(payload["mandate"])
                    if payload.get("mandate") else None)
            res = self.workflow.start(workflow_id=str(payload.get("workflow_id") or ""),
                                      revision=int(payload.get("revision") or 1),
                                      goal=str(payload.get("goal") or ""),
                                      inputs=payload.get("inputs"), mandate=mand, _tx=tx)
            return {"ok": True, "result": res}
        if ctype == "workflow.approve":
            if self.workflow is None:
                raise V3SecurityError(503, "workflow service unavailable")
            tid_target = str(target_id or "")
            row = self._lookup_workflow_approval(tid_target, payload, _tx=tx)
            if row is None:
                raise V3SecurityError(404, "workflow approval not found")
            decision = str(payload.get("decision") or "deny")
            self.workflow.resolve_approval(task_id=row["task_id"], node_id=row["node_id"],
                                           decision=decision, expected_version=expected_version,
                                           _tx=tx)
            wt_id = row["task_id"]

            def _resume_wf(tid=wt_id):
                if self.scheduler is None or decision.lower() in ("reject", "deny"):
                    return
                t = self.store.get_task(tid)
                if t is not None and t["state"] not in c.TASK_TERMINAL:
                    self.scheduler.resume_task(tid)

            after_commit.append(_resume_wf)
            updated = self.store.read_one("SELECT * FROM v3_approvals WHERE id=?", (row["id"],))
            return {"ok": True, "request_id": row["id"], "task_id": wt_id,
                    "approval": updated}
        if ctype == "source.subscribe":
            from rivulet.always_on.sources import SOURCE_KINDS
            kind = str(payload.get("kind") or "local.file_changed")
            if kind not in SOURCE_KINDS:
                raise V3SecurityError(422, f"未知 source kind: {kind}")
            sid = str(payload.get("source_id") or f"{kind}:{c.new_id()[:8]}")
            cfg = dict(payload.get("config") or {})
            activate = bool(payload.get("activate", True))
            if kind == "github.commit":
                if not (cfg.get("enabled") and cfg.get("repo")):
                    raise V3SecurityError(422, "github 来源需显式启用并配置 repo（默认禁网）")
            if kind == "desktop.change" and activate and not cfg.get("observe_enabled", False):
                raise V3SecurityError(422, "桌面观察默认关闭，需显式 observe_enabled=true")
            if kind == "local.file_changed":
                root = str(cfg.get("directory") or "")
                if not root or not Path(root).is_dir():
                    raise V3SecurityError(422, "本地文件来源需指定已存在目录")
            self.store.upsert_source(
                source_id=sid, kind=kind, enabled=bool(payload.get("enabled", True)),
                config=cfg, _tx=tx)
            self.store.add_subscription(
                task_id=str(payload.get("task_id") or ""), source_id=sid,
                thread_key=str(payload.get("thread_key") or ""),
                context_only=(not activate),
                intent_id=str(payload.get("intent_id") or ""), _tx=tx)
            tx.emit("source.subscribed", source_id=sid, kind=kind, active=activate)
            after_commit.append(lambda: self.source_runtime.refresh()
                                if self.source_runtime is not None else None)
            return {"ok": True, "source_id": sid, "kind": kind, "active": activate,
                    "runtime_enabled": bool(getattr(self.source_runtime, "enabled", False))}
        if ctype == "source.disable":
            sid = _safe_id(target_id)
            row = self.store.read_one("SELECT * FROM v3_sources WHERE id=?", (sid,))
            if row is None:
                raise V3SecurityError(404, "未知 source")
            self.store.upsert_source(
                source_id=sid, kind=row["kind"], enabled=False,
                config=json.loads(row["config_json"] or "{}"), _tx=tx)
            tx.emit("source.disabled", source_id=sid)
            after_commit.append(lambda: self.source_runtime.refresh()
                                if self.source_runtime is not None else None)
            return {"ok": True, "source_id": sid, "enabled": False}
        raise V3SecurityError(400, f"unknown command type: {ctype}")

    def _execute_external_command(self, client_id: str, command_id: str, ctype: str,
                                  target_id: str, expected_version: Any,
                                  payload: dict, digest: str) -> dict:
        """跨外部命令：持久命令状态机 + 终态 receipt（崩溃后按检查点/幂等键恢复）。"""
        with self.store.transaction() as tx:
            cur = tx.one(
                "SELECT * FROM v3_command_receipts WHERE client_id=? AND command_id=?",
                (client_id, command_id))
            if cur is not None:
                if cur["payload_hash"] != digest:
                    raise V3SecurityError(409, "command_id payload hash conflict")
                if cur.get("state") == "COMPLETED":
                    return json.loads(cur["response_json"])
            now = self.store.clock.iso()
            tx.execute(
                "INSERT INTO v3_command_jobs (client_id,command_id,ctype,state,external_done,"
                "created_at,updated_at) VALUES (?,?,?,'RUNNING',0,?,?) "
                "ON CONFLICT(client_id,command_id) DO UPDATE SET state='RUNNING',updated_at=excluded.updated_at",
                (client_id, command_id, ctype, now, now))
            self.store.put_receipt(client_id=client_id, command_id=command_id,
                                   payload_hash=digest, response={"ok": False, "in_progress": True},
                                   state="IN_PROGRESS", _tx=tx)
        try:
            if ctype == "workflow.run":
                if self.workflow is None:
                    raise V3SecurityError(503, "workflow service unavailable")
                tid = _safe_id(str(payload.get("task_id") or target_id or ""))
                wf_args = {}
                if payload.get("workflow_id"):
                    wf_args["workflow_id"] = payload.get("workflow_id")
                if payload.get("revision") is not None:
                    wf_args["revision"] = int(payload["revision"])
                if "inputs" in payload:
                    wf_args["inputs"] = payload.get("inputs")
                if self.scheduler is not None and getattr(self.scheduler, "workflow", None) is not None:
                    res = self.scheduler.run_workflow_sync(tid, workflow_args=wf_args)
                else:
                    with self._command_lock(("wf-task", tid)):
                        res = self.workflow.run(task_id=tid, **wf_args)
                response = {"ok": True, "result": res}
            elif ctype == "approval.resolve":
                if self.approvals is None:
                    raise V3SecurityError(503, "approval queue unavailable")
                rid = _safe_id(target_id)
                decision = str(payload.get("decision") or "deny")
                if decision not in ("allow_once", "allow", "deny"):
                    raise V3SecurityError(422, "invalid decision")
                ok = self.approvals.resolve(rid, decision)
                response = {"ok": bool(ok), "request_id": rid}
            else:
                raise V3SecurityError(400, f"unknown external command: {ctype}")
        except Exception:
            # 外部执行失败/校验 409：清理本次命令占位（领域副作用由 workflow 步骤/Effect 幂等保证）
            with self.store.transaction() as tx:
                tx.execute("DELETE FROM v3_command_jobs WHERE client_id=? AND command_id=?",
                           (client_id, command_id))
                tx.execute("DELETE FROM v3_command_receipts WHERE client_id=? AND command_id=?",
                           (client_id, command_id))
            raise
        with self.store.transaction() as tx:
            self.store.put_receipt(client_id=client_id, command_id=command_id,
                                   payload_hash=digest, response=response, state="COMPLETED", _tx=tx)
            tx.execute(
                "UPDATE v3_command_jobs SET state='DONE',external_done=1,updated_at=? "
                "WHERE client_id=? AND command_id=?",
                (self.store.clock.iso(), client_id, command_id))
        return response
