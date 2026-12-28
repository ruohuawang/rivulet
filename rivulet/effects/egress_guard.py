"""D03 / E02：实际模型传输的数据外发门禁（统一 Egress Guard）。

E02 合同：
- 单一授权记录为权威状态；撤销（EgressGuard / PermissionPolicy / UI 同一撤销入口）、
  过期、取消与一次性消费在同一原子准入事务中检查。
- 请求身份绑定 task/run/request/attempt、provider、规范化 endpoint（仅规范化
  scheme/host/默认端口，保留 path 大小写与有语义的 query）、HTTP method、最终冻结
  请求字节摘要及附件范围 scope_digest。
- 状态机 AUTHORIZED / SENDING / SENT / FAILED / UNKNOWN：发送前先把 SENDING 持久化到
  SQLite 并提交，随后才调用 transport；重启后未决 SENDING 一律转 UNKNOWN，不自动重试。
- SENT 依据传输证据（收到 HTTP 响应即说明数据已离开本机；业务状态码非 2xx 仍记 SENT，
  只有明确的未发送传输证据如 ``transport-failed`` 才记 FAILED；超时/断线等不确定为 UNKNOWN）。
- 取消与发送准入的线性化点：在 guard._lock 内调用 ``cancel_token.admit()`` 原子登记在途
  发送并持久化 SENDING。已准入发送不可撤回（如实记录终态并由 admission.finish() 释放），
  未准入请求在撤销/取消后一律阻断。
- 内存历史有界（默认上限 1024 条可配置）；完整审计元数据在 SQLite 分页查询（不含原文/密钥）。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from rivulet.effects.contracts import COMMITTED, EffectSpec
from rivulet.effects.executor import EffectDenied, EffectRuntime
from rivulet.kernel.permissions import ALLOW, DENY, PermissionRequest

AUTHORIZED = "AUTHORIZED"
SENDING = "SENDING"
SENT = "SENT"
FAILED = "FAILED"
UNKNOWN = "UNKNOWN"
EGRESS_STATES = (AUTHORIZED, SENDING, SENT, FAILED, UNKNOWN)
TERMINAL_STATES = (SENT, FAILED, UNKNOWN)

DEFAULT_MAX_URL_PATH_QUERY = 8192
_DEFAULT_PORTS = {"http": 80, "https": 443}


def normalize_endpoint(endpoint: str, provider: str) -> str:
    """规范化目标身份：仅规范化 scheme / host / 默认端口。

    保留 path 大小写与完整 query（query 参数可能有语义，不能丢弃）；
    fragment（#...）不进入 HTTP 请求故剔除。非带 scheme 的非法目标返回空。
    返回 ``<url>|<provider_lower>``。
    """
    if not endpoint:
        return ""
    raw = str(endpoint).strip()
    if "://" not in raw or len(raw) > DEFAULT_MAX_URL_PATH_QUERY:
        return ""
    try:
        parts = urlsplit(raw)
    except Exception:
        return ""
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if not scheme or not host:
        return ""
    try:
        port = parts.port
    except ValueError:
        return ""
    if ":" in host and not host.startswith("["):
        host_fmt = f"[{host}]"
    else:
        host_fmt = host
    if port is not None and port != _DEFAULT_PORTS.get(scheme):
        netloc = f"{host_fmt}:{port}"
    else:
        netloc = host_fmt
    path = parts.path or ""  # 保留大小写与原始路径形态
    query = parts.query  # 保留完整 query
    url = f"{scheme}://{netloc}{path}" + (f"?{query}" if query else "")
    return f"{url}|{str(provider or '').strip().lower()}"


def canonical_json_bytes(payload: Any) -> bytes:
    """最终请求字节冻结：确定性序列化一次，摘要与发送共用同一份 bytes。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str).encode("utf-8")


def content_digest(payload: Any) -> str:
    if isinstance(payload, (bytes, bytearray)):
        return hashlib.sha256(bytes(payload)).hexdigest()
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def scope_digest_of(attachments: Tuple[dict, ...] | List[dict]) -> str:
    """附件范围身份摘要：范围标识、哈希、选择器预算等元数据，不含原文。"""
    if not attachments:
        return "none"
    norm = sorted(
        (
            str(a.get("artifact_id", "")),
            str(a.get("sha256", "")),
            str(a.get("scope_digest", a.get("range_key", ""))),
        )
        for a in attachments
    )
    return hashlib.sha256(
        json.dumps(norm, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


@dataclass
class EgressGrant:
    """一次实际发送的外发授权凭据（元数据，无原文）。"""
    request_id: str
    task_id: str
    endpoint: str
    provider: str
    attachments: Tuple[dict, ...]   # sha256 / artifact_id / range_key / content_digest / source_label
    payload_digest: str
    once: bool
    expires_at: float
    state: str = AUTHORIZED
    consumed: bool = False
    revoked: bool = False
    method: str = "POST"
    run_id: str = ""
    attempt: int = 0
    scope_digest: str = "none"
    approval_ids: Tuple[str, ...] = ()
    policy_keys: Tuple[Tuple[str, str], ...] = ()
    policy_version: int = 0


@dataclass
class EgressRecord:
    """发送状态记录（仅元数据，用于断言与审计）。"""
    request_id: str
    task_id: str
    state: str
    endpoint: str
    provider: str
    payload_digest: str
    attachments: Tuple[dict, ...] = ()
    evidence: str = ""
    ts: float = field(default_factory=time.time)
    run_id: str = ""
    attempt: int = 0
    method: str = "POST"
    scope_digest: str = "none"
    seq: int = 0


class EgressDenied(RuntimeError):
    """发送准入未通过（撤销/过期/取消/无授权/目标或内容变更）。"""


class FakeTransport:
    """捕获最终序列化请求用于断言；绝不调用真实 SDK 或网络。"""

    def __init__(self, *, fail: bool = False, uncertain: bool = False):
        self.requests: List[dict] = []
        self.fail = bool(fail)
        self.uncertain = bool(uncertain)

    def send(self, *, task_id, request_id, endpoint, provider, payload,
             attachments, cancel_token=None, **kw) -> dict:
        serialized = (payload.decode("utf-8") if isinstance(payload, (bytes, bytearray))
                      else json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))
        self.requests.append({
            "task_id": task_id, "request_id": request_id,
            "endpoint": endpoint, "provider": provider,
            "payload": payload, "serialized": serialized,
            "attachments": list(attachments),
            "digest": hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
        })
        if self.uncertain:
            return {"ok": None, "evidence": "transport-uncertain"}
        if self.fail:
            return {"ok": False, "evidence": "transport-failed"}
        return {"ok": True, "evidence": "transport-ok"}


class EgressStore:
    """复用 SQLite（Journal 同库或独立文件）持久化外发审计元数据（E02.4 / E04）。

    - 只保存 digest/身份/状态/时间等元数据，绝不写入 payload 原文、Authorization 或密钥；
    - SENDING 在 transport 调用前同步落盘；进程启动时未决 SENDING 转 UNKNOWN；
    - 终态清理策略绝不删除 SENDING / AUTHORIZED 活动记录。
    """

    def __init__(self, db_path: Optional[str | Path] = None, *, journal=None):
        # 复用 Journal 连接与锁（零新增文件句柄，避免 Windows 占用与跨连接锁竞争）；
        # 无 Journal 时独立审计库文件（由 guard.close() 关闭）。
        self._journal = journal
        self._owns_conn = journal is None
        self._closed = False
        if journal is not None:
            self.path = Path(journal.path)
            self._conn = journal._conn
            self._lock = journal._lock
        else:
            self.path = Path(db_path)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._lock = threading.RLock()
            self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=5000")
            if self._owns_conn:
                # E04：独立审计库用 WAL + NORMAL，降低 10000 次请求的提交开销；
                # 每次 commit() 同步落 WAL 供重启恢复，且真实产生 WAL 文件可采样。
                try:
                    self._conn.execute("PRAGMA journal_mode=WAL")
                    self._conn.execute("PRAGMA synchronous=NORMAL")
                except sqlite3.OperationalError:
                    pass
            self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS egress_sends (
                request_id TEXT PRIMARY KEY,
                seq INTEGER NOT NULL,
                task_id TEXT NOT NULL,
                run_id TEXT NOT NULL DEFAULT '',
                attempt INTEGER NOT NULL DEFAULT 0,
                provider TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                method TEXT NOT NULL DEFAULT 'POST',
                payload_digest TEXT NOT NULL,
                scope_digest TEXT NOT NULL DEFAULT 'none',
                state TEXT NOT NULL,
                evidence TEXT NOT NULL DEFAULT '',
                updated_ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_egress_sends_seq ON egress_sends(seq);
            CREATE INDEX IF NOT EXISTS idx_egress_sends_state ON egress_sends(state);
            CREATE TABLE IF NOT EXISTS egress_kv (
                k TEXT PRIMARY KEY,
                v INTEGER NOT NULL
            );
            """)
            self._conn.commit()
        self.recover_sending()

    def _is_closed(self) -> bool:
        if self._closed:
            return True
        j = self._journal
        return bool(j is not None and getattr(j, "closed", False))

    def _next_seq(self) -> int:
        row = self._conn.execute(
            "SELECT v FROM egress_kv WHERE k='seq'").fetchone()
        nxt = int(row[0] if row else 0) + 1
        self._conn.execute(
            "INSERT OR REPLACE INTO egress_kv (k, v) VALUES ('seq', ?)", (nxt,))
        return nxt

    def recover_sending(self) -> int:
        """进程重启恢复：未决 SENDING 转为 UNKNOWN，禁止盲目重发。"""
        with self._lock:
            if self._is_closed():
                return 0
            cur = self._conn.execute(
                "UPDATE egress_sends SET state=?, evidence='restart-unresolved-sending',"
                " updated_ts=? WHERE state=?",
                (UNKNOWN, time.time(), SENDING))
            self._conn.commit()
            return int(cur.rowcount or 0)

    def upsert_state(self, *, request_id: str, task_id: str, run_id: str,
                     attempt: int, provider: str, endpoint: str, method: str,
                     payload_digest: str, scope_digest: str, state: str,
                     evidence: str = "") -> int:
        with self._lock:
            if self._is_closed():
                raise RuntimeError("EgressStore 已关闭")
            row = self._conn.execute(
                "SELECT seq FROM egress_sends WHERE request_id=?",
                (request_id,)).fetchone()
            seq = int(row[0]) if row else self._next_seq()
            self._conn.execute(
                "INSERT OR REPLACE INTO egress_sends"
                " (request_id, seq, task_id, run_id, attempt, provider, endpoint,"
                "  method, payload_digest, scope_digest, state, evidence, updated_ts)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (request_id, seq, task_id, run_id, int(attempt), provider, endpoint,
                 method, payload_digest, scope_digest, state, evidence, time.time()))
            self._conn.commit()
            return seq

    def query(self, *, cursor: int = 0, limit: int = 100,
              task_id: Optional[str] = None,
              states: Optional[Tuple[str, ...]] = None) -> dict:
        """分页查询（按 seq 升序，after ``cursor``）；返回 items 与 next_cursor。"""
        limit = max(1, min(1000, int(limit)))
        clauses, params = ["seq > ?"], [max(0, int(cursor))]
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(str(task_id))
        if states:
            placeholders = ",".join("?" for _ in states)
            clauses.append(f"state IN ({placeholders})")
            params.extend(states)
        sql = (f"SELECT request_id, seq, task_id, run_id, attempt, provider, endpoint,"
               f" method, payload_digest, scope_digest, state, evidence, updated_ts"
               f" FROM egress_sends WHERE {' AND '.join(clauses)}"
               f" ORDER BY seq ASC LIMIT ?")
        params.append(limit + 1)
        with self._lock:
            if self._is_closed():
                return {"items": [], "next_cursor": int(cursor), "has_more": False}
            rows = self._conn.execute(sql, params).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = [self._row_dict(r) for r in rows]
        next_cursor = items[-1]["seq"] if items else int(cursor)
        return {"items": items, "next_cursor": next_cursor, "has_more": has_more}

    @staticmethod
    def _row_dict(r) -> dict:
        return {
            "request_id": r[0], "seq": int(r[1]), "task_id": r[2], "run_id": r[3],
            "attempt": int(r[4]), "provider": r[5], "endpoint": r[6], "method": r[7],
            "payload_digest": r[8], "scope_digest": r[9], "state": r[10],
            "evidence": r[11], "ts": r[12],
        }

    def state_of(self, request_id: str) -> Optional[str]:
        """按主键查询持久状态（用于阻止已消费/已终结 request_id 被新授权覆盖）。"""
        with self._lock:
            if self._is_closed():
                return None
            row = self._conn.execute(
                "SELECT state FROM egress_sends WHERE request_id=?", (str(request_id),)
            ).fetchone()
        return str(row[0]) if row else None

    def unresolved_sending(self) -> List[dict]:
        with self._lock:
            if self._is_closed():
                return []
            rows = self._conn.execute(
                "SELECT request_id, seq, task_id, run_id, attempt, provider, endpoint,"
                " method, payload_digest, scope_digest, state, evidence, updated_ts"
                " FROM egress_sends WHERE state=? ORDER BY seq ASC", (SENDING,)).fetchall()
        return [self._row_dict(r) for r in rows]

    def count(self, state: Optional[str] = None) -> int:
        with self._lock:
            if self._is_closed():
                return 0
            if state:
                r = self._conn.execute(
                    "SELECT COUNT(*) FROM egress_sends WHERE state=?", (state,)).fetchone()
            else:
                r = self._conn.execute("SELECT COUNT(*) FROM egress_sends").fetchone()
        return int(r[0] if r else 0)

    def prune_terminal(self, *, keep_last: int = 1000,
                       before_ts: Optional[float] = None) -> int:
        """按保留策略清理终态审计行；永不删除 AUTHORIZED/SENDING 活动记录。"""
        keep_last = max(0, int(keep_last))
        with self._lock:
            if self._is_closed():
                return 0
            max_row = self._conn.execute(
                "SELECT MAX(seq) FROM egress_sends").fetchone()
            max_seq = int(max_row[0] or 0) if max_row else 0
            min_keep_seq = max(0, max_seq - keep_last)
            sql = ("DELETE FROM egress_sends WHERE state IN (?,?,?)"
                   " AND seq < ?")
            params = [SENT, FAILED, UNKNOWN, min_keep_seq]
            if before_ts is not None:
                sql += " AND updated_ts < ?"
                params.append(float(before_ts))
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return int(cur.rowcount or 0)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._owns_conn:
                try:
                    self._conn.close()
                except Exception:
                    pass


class EgressGuard:
    """统一外发门禁：所有生产模型入口共用，发送前原子准入。"""

    def __init__(self, *, effects: Optional[EffectRuntime] = None,
                 approval: object = None, now: Callable[[], float] = time.time,
                 permissions=None, journal=None, db_path: Optional[str | Path] = None,
                 history_limit: int = 1024, allow_policy_only: bool = False,
                 retention_keep_last: int = 1000, max_task_keys: int = 4096):
        self.effects = effects
        self.allow_policy_only = bool(allow_policy_only)
        self.approval = approval
        self._now = now
        self.permissions = permissions or (
            getattr(effects, "permissions", None) if effects is not None else None)
        self._lock = threading.RLock()
        # L01/G01：统一授权版本；任何撤销都单调递增，准入在同一锁内核对版本。
        self._policy_version = 0
        self._grants: Dict[str, EgressGrant] = {}
        self._history_limit = max(16, int(history_limit))
        self._retention_keep_last = max(0, int(retention_keep_last))
        self._max_task_keys = max(16, int(max_task_keys))
        self._records: deque = deque(maxlen=self._history_limit)
        self._revoked_tasks: set = set()
        self._revoked_order: deque = deque()
        self._restricted_tasks: Dict[str, dict] = {}
        self._sources: Dict[str, List[dict]] = {}
        self._approved: Dict[str, EgressGrant] = {}
        self._terminal_count = 0
        self._prune_interval = 256
        # 持久化审计库：优先复用 Journal 的 SQLite 文件，或显式 db_path
        self.store: Optional[EgressStore] = None
        eff_journal = journal or (
            getattr(effects, "journal", None) if effects is not None else None)
        if db_path is not None:
            self.store = EgressStore(db_path=db_path)
        elif eff_journal is not None and getattr(eff_journal, "path", None) is not None:
            self.store = EgressStore(journal=eff_journal)

        self._policy_unsub = None
        if self.permissions is not None and hasattr(self.permissions, "on_revoke"):
            self._policy_unsub = self.permissions.on_revoke(self._on_policy_revoke)

    # ── E04：内存与持久状态有界化 ─────────────────────────────────
    def _bound_task_maps_locked(self) -> None:
        """调用方须持有 self._lock；按插入顺序淘汰最旧的每任务索引。"""
        cap = self._max_task_keys
        for mp in (self._restricted_tasks, self._sources):
            while len(mp) > cap:
                mp.pop(next(iter(mp)), None)
        while len(self._revoked_order) > cap:
            old = self._revoked_order.popleft()
            self._revoked_tasks.discard(old)

    def _maybe_prune_store(self) -> None:
        """按终止记录节奏执行 SQLite 保留策略；永不清理活动 SENDING/AUTHORIZED。"""
        self._terminal_count += 1
        if self.store is None or self._terminal_count % self._prune_interval:
            return
        try:
            self.store.prune_terminal(keep_last=self._retention_keep_last)
        except Exception:
            pass  # 清理失败不影响主准入路径，下一次节奏重试

    # ── 来源追踪 ────────────────────────────────────────────────
    def mark_restricted(self, task_id: str, *, reason: str = "无法可靠追踪附件来源") -> None:
        with self._lock:
            tid = str(task_id)
            self._restricted_tasks.pop(tid, None)
            self._restricted_tasks[tid] = {"reason": reason, "ts": self._now()}
            self._bound_task_maps_locked()

    def is_restricted(self, task_id: str) -> bool:
        with self._lock:
            return str(task_id) in self._restricted_tasks

    def register_source(self, task_id: str, *, artifact_id: str, sha256: str,
                        scope_digest: str, content_digest: str,
                        range_key: str, source_label: str = "") -> None:
        if not source_label or not scope_digest:
            self.mark_restricted(task_id)
        with self._lock:
            lst = self._sources.setdefault(str(task_id), [])
            lst.append({
                "artifact_id": str(artifact_id), "sha256": str(sha256),
                "scope_digest": str(scope_digest),
                "content_digest": str(content_digest),
                "range_key": str(range_key),
                "source_label": str(source_label),
            })
            # E04：单任务来源登记有界，避免长任务无限增长
            if len(lst) > 512:
                del lst[:-512]
            self._bound_task_maps_locked()

    def sources_for(self, task_id: str) -> List[dict]:
        with self._lock:
            return [dict(s) for s in self._sources.get(str(task_id), [])]

    def clear_task(self, task_id: str) -> None:
        """任务终态清理来源登记、撤销标记与未消费凭据（活动 SENDING 记录不误删）。"""
        tid = str(task_id)
        with self._lock:
            self._sources.pop(tid, None)
            self._restricted_tasks.pop(tid, None)
            self._revoked_tasks.discard(tid)
            for rid, grant in list(self._grants.items()):
                if grant.task_id == tid and grant.state in (AUTHORIZED,) and not grant.consumed:
                    self._grants.pop(rid, None)
                    self._approved.pop(rid, None)
            # 已终态内存凭据同步回收
            for rid, grant in list(self._grants.items()):
                if grant.task_id == tid and grant.state in TERMINAL_STATES:
                    self._grants.pop(rid, None)
            try:
                self._revoked_order.remove(tid)
            except ValueError:
                pass

    def close(self) -> None:
        if self._policy_unsub is not None:
            try:
                self._policy_unsub()
            except Exception:
                pass
            self._policy_unsub = None
        if self.store is not None:
            self.store.close()

    # ── 撤销（EgressGuard / PermissionPolicy / UI 同一撤销语义）────────────
    def _on_policy_revoke(self, kind: str, value: str) -> None:
        with self._lock:
            self._policy_version += 1
            if kind == "clear":
                for g in self._grants.values():
                    if g.state not in TERMINAL_STATES:
                        g.revoked = True
                self._approved.clear()
                return
            for g in self._grants.values():
                if g.state in TERMINAL_STATES:
                    continue
                if kind == "approval_id" and value in g.approval_ids:
                    g.revoked = True
                elif kind == "action":
                    aid, _, tgt = value.partition("\x00")
                    if (aid, tgt) in g.policy_keys:
                        g.revoked = True

    def revoke(self, *, task_id: Optional[str] = None,
               request_id: Optional[str] = None,
               approval_id: Optional[str] = None) -> int:
        """撤销授权；已准入且不可撤回的发送如实记录，不承诺撤回已发送数据。"""
        n = 0
        aids_to_policy = set()
        with self._lock:
            self._policy_version += 1
            if task_id is not None:
                tid = str(task_id)
                if tid not in self._revoked_tasks:
                    self._revoked_tasks.add(tid)
                    self._revoked_order.append(tid)
                    self._bound_task_maps_locked()
            for rid, grant in list(self._grants.items()):
                if task_id is not None and grant.task_id != str(task_id):
                    continue
                if request_id is not None and rid != str(request_id):
                    continue
                if approval_id is not None and approval_id not in grant.approval_ids:
                    continue
                if not grant.revoked and grant.state not in TERMINAL_STATES:
                    grant.revoked = True
                    n += 1
                    aids_to_policy.update(grant.approval_ids)
                if request_id is not None:
                    self._approved.pop(rid, None)
        # 同步到 PermissionPolicy 撤销入口，保证两侧一致
        if self.permissions is not None and (approval_id or aids_to_policy):
            for aid in (aids_to_policy | ({approval_id} if approval_id else set())):
                try:
                    self.permissions.revoke(aid)
                except Exception:
                    pass
        return n

    # ── 授权（独立于实际发送）────────────────────────────────────
    def authorize(self, *, task_id: str, request_id: str, endpoint: str,
                  provider: str, payload: Any,
                  attachments: Optional[List[dict]] = None,
                  once: bool = True, ttl_s: float = 60.0,
                  cancel_token=None, method: str = "POST",
                  run_id: str = "", attempt: int = 0,
                  raw_bytes: Optional[bytes] = None) -> EgressGrant:
        """对一次具体请求授权；返回 AUTHORIZED 凭据，不产生网络副作用。

        - 含附件来源或任务受限：必须走 ``artifact_egress`` 效果门禁与审批；
        - 普通无附件模型对话：绑定具体任务/目标/内容摘要的会话级策略授权，
          记录 AUTHORIZED 审计元数据，仍须经过发送准入的原子撤销/过期/取消检查。
        """
        atts = tuple(dict(a) for a in (attachments or ()))
        method_u = str(method or "POST").upper()
        ep = normalize_endpoint(endpoint, provider)
        if not ep:
            raise EgressDenied("未知目标 endpoint/provider，拒绝外发")
        dg = content_digest(raw_bytes if raw_bytes is not None else payload)
        sc_dg = scope_digest_of(atts)
        req_id = str(request_id or uuid.uuid4().hex)
        with self._lock:
            if str(task_id) in self._revoked_tasks:
                raise EgressDenied("任务外发授权已撤销")
            if cancel_token is not None and cancel_token.cancelled:
                raise EgressDenied("任务已取消")
            # L02/G02：已消费、SENDING、SENT、UNKNOWN 的请求身份不可被新授权覆盖
            old = self._grants.get(req_id)
            if old is not None and (old.consumed or old.state in TERMINAL_STATES):
                raise EgressDenied("request_id 已消费或已终结，禁止覆盖授权")
            if self.store is not None and old is None:
                persisted = self.store.state_of(req_id)
                if persisted in (SENDING, SENT, UNKNOWN, FAILED):
                    raise EgressDenied("request_id 已存在持久状态，禁止覆盖授权")
        if self.effects is None and (
                atts or self.is_restricted(task_id) or not self.allow_policy_only):
            raise EgressDenied("缺少效果门禁，fail closed")

        approval_ids: List[str] = []
        policy_keys: List[Tuple[str, str]] = []

        if self.is_restricted(task_id) and not atts:
            atts = ({"artifact_id": "restricted-context", "sha256": "",
                     "scope_digest": "restricted", "range_key": "task",
                     "content_digest": dg, "source_label": ""},)
            sc_dg = scope_digest_of(atts)

        for att in atts:
            scope_key = att.get("scope_digest", att.get("sha256", ""))
            target = (f"restricted:{task_id}->{provider}"
                      if att.get("artifact_id") == "restricted-context"
                      else f"{att.get('artifact_id', '')}->{provider}@{scope_key}")
            policy_keys.append(("artifact_egress", target))
            spec = EffectSpec(action="artifact_egress", target=target,
                              read_only=False, approval_required=True,
                              verification_required=False)
            p = {
                "task_id": str(task_id), "request_id": req_id,
                "endpoint": ep, "provider": provider,
                "artifact_id": att.get("artifact_id", ""),
                "sha256": att.get("sha256", ""),
                "range_key": att.get("range_key", ""),
                "scope_digest": scope_key,
                "content_digest": att.get("content_digest", ""),
                "source_label": att.get("source_label", ""),
                "payload_digest": dg,
            }
            ph = self.effects._payload_hash(spec, p)
            preq = PermissionRequest(
                action=spec.action, target=target, task_id=str(task_id),
                command_id=f"egress:{req_id}:{scope_key}", payload_hash=ph,
                data_scope=scope_key,
            )
            dec = self.effects.permissions.check(preq)
            approval_id = ""
            if dec.effect == DENY:
                raise EgressDenied(f"外发授权已撤销: {dec.reason or target}")
            if dec.effect != ALLOW:
                if self.approval is None:
                    raise EgressDenied("需审批但无审批通道")
                choice = self.approval.request(preq, cancel_token=cancel_token)
                if choice != "allow_once":
                    raise EgressDenied(getattr(self.approval, "last_reason", "")
                                       or "外发审批拒绝或超时")
                approval_id = self.effects.permissions.approve(preq, once=True, ttl_s=ttl_s)
            else:
                approval_id = getattr(dec, "approval_id", "") or ""
            if approval_id:
                approval_ids.append(approval_id)
            try:
                rec = self.effects.prepare(str(task_id), spec, payload=p,
                                           command_id=f"egress:{req_id}:{scope_key}",
                                           approval_id=approval_id)
            except EffectDenied as e:
                raise EgressDenied(str(e)) from e
            if rec.state != COMMITTED:
                fn = lambda: {"ok": True}
                rec = self.effects.execute(rec, fn, verify=None,
                                           owner=f"egress:{req_id}:{scope_key}",
                                           cancel_token=cancel_token)
                if rec.state != COMMITTED:
                    raise EgressDenied(f"外发授权未通过门禁: {rec.state}")

        grant = EgressGrant(
            request_id=req_id, task_id=str(task_id), endpoint=ep,
            provider=str(provider), attachments=atts, payload_digest=dg,
            once=bool(once), expires_at=self._now() + max(0.0, float(ttl_s)),
            method=method_u, run_id=str(run_id or ""), attempt=int(attempt),
            scope_digest=sc_dg,
            approval_ids=tuple(a for a in approval_ids if a),
            policy_keys=tuple(policy_keys),
            policy_version=self._policy_version,
        )
        with self._lock:
            # 第二次检查：审批/Effect 准备期间可能已发生撤销
            if (str(task_id) in self._revoked_tasks
                    or self._policy_version != grant.policy_version):
                raise EgressDenied("授权期间策略已撤销，禁止登记授权")
            self._grants[req_id] = grant
            self._approved[req_id] = grant
            self._append_record(EgressRecord(
                req_id, str(task_id), AUTHORIZED, ep, str(provider), dg, atts,
                method=method_u, run_id=grant.run_id, attempt=int(attempt),
                scope_digest=sc_dg))
        if self.store is not None:
            self.store.upsert_state(
                request_id=req_id, task_id=str(task_id), run_id=grant.run_id,
                attempt=grant.attempt, provider=str(provider), endpoint=ep,
                method=method_u, payload_digest=dg, scope_digest=sc_dg,
                state=AUTHORIZED, evidence="authorized")
        return grant

    def _append_record(self, rec: EgressRecord) -> None:
        # 调用方须持有 self._lock；同 request_id 旧记录保留或替换由历史查询决定
        self._records.append(rec)

    # ── 发送准入（原子检查撤销/过期/取消/消费 + 持久化 SENDING）────────────
    def _admit(self, request_id: str, *, task_id: str, endpoint: str,
               provider: str, payload_digest: str, cancel_token,
               method: str = "POST", scope_digest: Optional[str] = None,
               raw_bytes: Optional[bytes] = None) -> EgressGrant:
        ep = normalize_endpoint(endpoint, provider)
        method_u = str(method or "POST").upper()
        if raw_bytes is not None:
            payload_digest = content_digest(raw_bytes)
        # L01/G01：撤销/过期/取消/一次性消费/发送准入共用 guard._lock 单一线性化边界。
        # PermissionPolicy._notify_revoke 在 policy 锁外触发，故 guard→policy 锁顺序无环。
        perms = self.permissions
        with self._lock:
            if str(task_id) in self._revoked_tasks:
                raise EgressDenied("任务外发授权已撤销")
            grant = self._approved.get(request_id) or self._grants.get(request_id)
            if grant is None:
                raise EgressDenied("无有效外发授权，拒绝发送")
            if grant.revoked or grant.consumed or grant.state != AUTHORIZED:
                raise EgressDenied("外发授权已撤销、过期或已消费")
            if grant.policy_version != self._policy_version:
                grant.revoked = True
                raise EgressDenied("授权版本已变更，拒绝发送")
            if perms is not None:
                for aid in grant.approval_ids:
                    try:
                        revoked = perms.is_revoked(approval_id=aid)
                    except Exception as e:
                        raise EgressDenied(
                            f"策略查询失败，fail closed: {type(e).__name__}") from e
                    if revoked:
                        grant.revoked = True
                        raise EgressDenied("PermissionPolicy 授权已撤销")
                for act, tgt in grant.policy_keys:
                    try:
                        revoked = perms.is_revoked(action=act, target=tgt)
                    except Exception as e:
                        raise EgressDenied(
                            f"策略查询失败，fail closed: {type(e).__name__}") from e
                    if revoked:
                        grant.revoked = True
                        raise EgressDenied("PermissionPolicy 操作授权已撤销")
            if (grant.endpoint != ep or grant.task_id != str(task_id)
                    or str(grant.provider) != str(provider)):
                raise EgressDenied("目标/provider/任务变更，旧授权无效")
            if grant.method != method_u:
                raise EgressDenied("HTTP method 变更，旧授权无效")
            if scope_digest is not None and grant.scope_digest != scope_digest:
                raise EgressDenied("附件范围变更，旧授权无效")
            if grant.payload_digest != payload_digest:
                raise EgressDenied("最终发送内容与授权摘要不一致")
            if self._now() > grant.expires_at:
                grant.state = FAILED
                self._append_record(EgressRecord(
                    request_id, str(task_id), FAILED, ep, str(provider),
                    payload_digest, grant.attachments, "授权过期",
                    method=method_u, run_id=grant.run_id, attempt=grant.attempt,
                    scope_digest=grant.scope_digest))
                self._persist(grant, FAILED, "授权过期")
                raise EgressDenied("外发授权已过期")
            # E02.5 取消线性化点：在 guard._lock 内原子 admit() 取消令牌；
            # 此后 cancel() 只能等待本已准入发送结束，不能撤回本次发送。
            admission = None
            if cancel_token is not None:
                try:
                    admission = cancel_token.admit()
                except Exception as e:
                    raise EgressDenied(f"任务已取消，禁止准入: {e}") from e
            try:
                # E02.4：发送前持久化 SENDING 并提交；失败则 fail-closed 不发送
                if self.store is not None:
                    seq = self.store.upsert_state(
                        request_id=request_id, task_id=str(task_id),
                        run_id=grant.run_id, attempt=grant.attempt,
                        provider=str(provider), endpoint=ep, method=method_u,
                        payload_digest=payload_digest, scope_digest=grant.scope_digest,
                        state=SENDING, evidence="persisted-before-send")
            except Exception as e:
                if admission is not None:
                    admission.finish()
                raise EgressDenied(f"SENDING 状态持久化失败，拒绝发送: {e}") from e

            grant.consumed = True
            grant.state = SENDING
            if grant.once:
                self._approved.pop(request_id, None)
            self._append_record(EgressRecord(
                request_id, str(task_id), SENDING, ep, str(provider),
                payload_digest, grant.attachments, "persisted-before-send",
                method=method_u, run_id=grant.run_id, attempt=grant.attempt,
                scope_digest=grant.scope_digest, seq=locals().get("seq", 0)))
            setattr(grant, "_cancel_admission", admission)
            return grant

    def _persist(self, grant: EgressGrant, state: str, evidence: str) -> None:
        if self.store is None:
            return
        try:
            self.store.upsert_state(
                request_id=grant.request_id, task_id=grant.task_id,
                run_id=grant.run_id, attempt=grant.attempt,
                provider=grant.provider, endpoint=grant.endpoint,
                method=grant.method, payload_digest=grant.payload_digest,
                scope_digest=grant.scope_digest, state=state, evidence=evidence)
        except Exception:
            pass

    def _finish_cancel_admission(self, grant: EgressGrant) -> None:
        adm = getattr(grant, "_cancel_admission", None)
        if adm is not None:
            try:
                adm.finish()
            except Exception:
                pass
            setattr(grant, "_cancel_admission", None)

    def guard(self, *, task_id: str, request_id: str, endpoint: str,
              provider: str, payload: Any, transport: Any,
              attachments: Optional[List[dict]] = None,
              authorized_request_id: Optional[str] = None,
              once: bool = True, ttl_s: float = 60.0,
              cancel_token=None, auto_authorize: bool = False,
              method: str = "POST", run_id: str = "", attempt: int = 0,
              raw_bytes: Optional[bytes] = None) -> dict:
        """统一外发门禁包装：原子准入 → 单次 transport 调用 → 依据传输证据记录终态。"""
        rid = str(request_id or uuid.uuid4().hex)
        auth_rid = str(authorized_request_id or rid)
        ep = normalize_endpoint(endpoint, provider)
        dg = content_digest(raw_bytes if raw_bytes is not None else payload)
        sc_dg = scope_digest_of(tuple(dict(a) for a in (attachments or ())))
        # L02/G02：预授权模式（auto_authorize=False）缺失 grant 直接拒绝，禁止静默扩权
        if auto_authorize:
            self.authorize(task_id=task_id, request_id=auth_rid,
                           endpoint=endpoint, provider=provider,
                           payload=payload, attachments=attachments,
                           once=once, ttl_s=ttl_s, cancel_token=cancel_token,
                           method=method, run_id=run_id, attempt=attempt,
                           raw_bytes=raw_bytes)
        grant = self._admit(auth_rid, task_id=task_id, endpoint=endpoint,
                            provider=provider, payload_digest=dg,
                            cancel_token=cancel_token, method=method,
                            scope_digest=sc_dg, raw_bytes=raw_bytes)
        try:
            out = transport.send(
                task_id=str(task_id), request_id=rid, endpoint=endpoint,
                provider=provider, payload=raw_bytes if raw_bytes is not None else payload,
                attachments=list(grant.attachments), cancel_token=cancel_token,
                method=method)
        except Exception as e:
            self._record_terminal(rid, grant, UNKNOWN, f"{type(e).__name__}: {e}")
            raise
        # 依据传输证据判定状态：transport-failed = 明确未发送；收到 HTTP 响应 = SENT
        state, ev = self._state_from_transport_result(out)
        self._record_terminal(rid, grant, state, ev)
        return {"state": state, "request_id": rid, "evidence": ev}

    @staticmethod
    def _state_from_transport_result(out: Any) -> Tuple[str, str]:
        if isinstance(out, dict):
            ev = str(out.get("evidence", "") or "")
            if ev == "transport-failed" or out.get("not_sent") is True:
                return FAILED, ev or "transport-failed"
            if ev.startswith("http-") or ev == "transport-ok":
                return SENT, ev
            if out.get("ok") is True:
                return SENT, ev or "transport-ok"
            return UNKNOWN, ev or "transport-uncertain"
        if out is True:
            return SENT, "transport-ok"
        return UNKNOWN, "transport-uncertain"

    def _record_terminal(self, rid: str, grant: EgressGrant,
                         state: str, evidence: str) -> None:
        with self._lock:
            grant.state = state
            self._append_record(EgressRecord(
                rid, grant.task_id, state, grant.endpoint, grant.provider,
                grant.payload_digest, grant.attachments, evidence,
                method=grant.method, run_id=grant.run_id, attempt=grant.attempt,
                scope_digest=grant.scope_digest))
            # E04：非 once 或已终态的内存凭据不在 _approved/_grants 永久驻留；
            # 已终态凭据若保留用于诊断，由容量上限统一淘汰。
            self._approved.pop(grant.request_id, None)
            if state in TERMINAL_STATES and len(self._grants) > self._history_limit:
                self._trim_grants_locked()
        self._persist(grant, state, evidence)
        self._finish_cancel_admission(grant)
        if state in TERMINAL_STATES:
            self._maybe_prune_store()

    def _trim_grants_locked(self) -> None:
        """只淘汰终态凭据，绝不淘汰活动 SENDING 凭据。"""
        for k, g in list(self._grants.items()):
            if len(self._grants) <= self._history_limit // 2:
                break
            if g.state in TERMINAL_STATES:
                self._grants.pop(k, None)

    def guard_call(self, *, task_id: str, request_id: str, endpoint: str,
                   provider: str, payload: Any, send_fn: Callable[[], Any],
                   attachments: Optional[List[dict]] = None,
                   authorized_request_id: Optional[str] = None,
                   once: bool = True, ttl_s: float = 60.0,
                   cancel_token=None, auto_authorize: bool = False,
                   ok_predicate: Optional[Callable[[Any], Optional[bool]]] = None,
                   method: str = "POST", run_id: str = "", attempt: int = 0,
                   raw_bytes: Optional[bytes] = None) -> Tuple[Any, dict]:
        """包装上层模型调用（Stream 快循环 / 反思 / 重试等）。"""
        rid = str(request_id or uuid.uuid4().hex)
        auth_rid = str(authorized_request_id or rid)
        ep = normalize_endpoint(endpoint, provider)
        dg = content_digest(raw_bytes if raw_bytes is not None else payload)
        sc_dg = scope_digest_of(tuple(dict(a) for a in (attachments or ())))
        if auto_authorize:
            self.authorize(task_id=task_id, request_id=auth_rid,
                           endpoint=endpoint, provider=provider,
                           payload=payload, attachments=attachments,
                           once=once, ttl_s=ttl_s, cancel_token=cancel_token,
                           method=method, run_id=run_id, attempt=attempt,
                           raw_bytes=raw_bytes)
        grant = self._admit(auth_rid, task_id=task_id, endpoint=endpoint,
                            provider=provider, payload_digest=dg,
                            cancel_token=cancel_token, method=method,
                            scope_digest=sc_dg, raw_bytes=raw_bytes)
        try:
            resp = send_fn()
        except Exception as e:
            self._record_terminal(rid, grant, UNKNOWN, f"{type(e).__name__}: {e}")
            raise
        ok = (ok_predicate(resp) if ok_predicate is not None
              else (None if (isinstance(resp, dict) and resp.get("uncertain"))
                    else (False if getattr(resp, "failed", False) else True)))
        state = SENT if ok is True else (FAILED if ok is False else UNKNOWN)
        self._record_terminal(rid, grant, state,
                              "transport-ok" if ok is True else
                              str(getattr(resp, "error", "") or state))
        return resp, {"state": state, "request_id": rid, "endpoint": ep,
                      "provider": provider, "payload_digest": dg}

    def records(self, *, task_id: Optional[str] = None,
                cursor: int = 0, limit: Optional[int] = None,
                persisted: bool = False) -> List[dict]:
        """内存有界记录；``persisted=True`` 时走 SQLite 分页查询（支持 cursor）。"""
        if persisted and self.store is not None:
            page = self.store.query(cursor=cursor, limit=limit or 100, task_id=task_id)
            return page["items"]
        with self._lock:
            out = [{"request_id": r.request_id, "task_id": r.task_id,
                    "state": r.state, "endpoint": r.endpoint,
                    "provider": r.provider, "payload_digest": r.payload_digest,
                    "attachments": [dict(a) for a in r.attachments],
                    "evidence": r.evidence, "ts": r.ts, "seq": r.seq,
                    "run_id": r.run_id, "attempt": r.attempt,
                    "method": r.method, "scope_digest": r.scope_digest}
                   for r in self._records
                   if (task_id is None or r.task_id == str(task_id))
                   and (not cursor or r.seq > cursor)]
            return out if limit is None else out[:max(0, int(limit))]

    def history_page(self, *, cursor: int = 0, limit: int = 100,
                     task_id: Optional[str] = None) -> dict:
        """SQLite 分页历史（E04）：即使内存缓存淘汰仍可完整查询。"""
        if self.store is None:
            items = self.records(task_id=task_id, cursor=cursor, limit=limit + 1)
            has_more = len(items) > limit
            items = items[:limit]
            return {"items": items,
                    "next_cursor": items[-1]["seq"] if items else cursor,
                    "has_more": has_more}
        return self.store.query(cursor=cursor, limit=limit, task_id=task_id)

    def stats(self) -> dict:
        with self._lock:
            active = sum(1 for g in self._grants.values() if g.state not in TERMINAL_STATES)
            return {
                "grants_in_memory": len(self._grants),
                "active_grants": active,
                "approved_pending": len(self._approved),
                "records_in_memory": len(self._records),
                "history_limit": self._history_limit,
                "retention_keep_last": self._retention_keep_last,
                "max_task_keys": self._max_task_keys,
                "revoked_tasks": len(self._revoked_tasks),
                "restricted_tasks": len(self._restricted_tasks),
                "source_tasks": len(self._sources),
                "persisted_rows": self.store.count() if self.store is not None else 0,
            }
