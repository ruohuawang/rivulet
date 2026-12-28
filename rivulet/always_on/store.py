"""V3Store：always-on 唯一 SQLite 写者事务协调器（第04章）。

- 逻辑表统一 v3_ 前缀，不影响 V2 既有表；开启外键、WAL、busy_timeout=5000ms。
- 所有写入经同一 ``transaction()`` 协调器：BEGIN IMMEDIATE + CAS version；
  冲突抛 :class:`ConflictError`（409）；提交后发布 Journal 事件（若注入）。
- 事务内禁止调用模型、网络、GUI 或等待外部锁：上下文仅暴露窄 DB 接口。
- 新模块绝不直接访问 Journal 私有连接；崩溃后以数据库为准。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from rivulet.always_on import contracts as c

TABLES_SQL = """
CREATE TABLE IF NOT EXISTS v3_intents (
    id TEXT PRIMARY KEY, revision INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
    mode TEXT NOT NULL DEFAULT 'suggest', scope_json TEXT NOT NULL DEFAULT '{}',
    budget_json TEXT NOT NULL DEFAULT '{}', expires_at TEXT NOT NULL DEFAULT '',
    policy_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS v3_sources (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
    config_json TEXT NOT NULL DEFAULT '{}', cursor TEXT NOT NULL DEFAULT '',
    health TEXT NOT NULL DEFAULT 'ok', created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS v3_inbox (
    id TEXT PRIMARY KEY, source_id TEXT NOT NULL, external_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'event', payload_ref TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}', priority INTEGER NOT NULL DEFAULT 2,
    occurred_at TEXT NOT NULL DEFAULT '', available_at TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'PENDING',
    lease_owner TEXT NOT NULL DEFAULT '', lease_until TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
    UNIQUE(source_id, external_id)
);
CREATE INDEX IF NOT EXISTS idx_v3_inbox_state ON v3_inbox(state, priority, available_at);
CREATE TABLE IF NOT EXISTS v3_tasks (
    id TEXT PRIMARY KEY, intent_id TEXT, mandate_json TEXT NOT NULL DEFAULT '{}',
    goal TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'QUEUED',
    priority INTEGER NOT NULL DEFAULT 2, completion_json TEXT NOT NULL DEFAULT '{}',
    budget_used_json TEXT NOT NULL DEFAULT '{}', checkpoint_id TEXT NOT NULL DEFAULT '',
    thread_key TEXT NOT NULL DEFAULT '', parent_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY(intent_id) REFERENCES v3_intents(id)
);
CREATE INDEX IF NOT EXISTS idx_v3_tasks_state ON v3_tasks(state, priority);
CREATE TABLE IF NOT EXISTS v3_runs (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
    trigger_id TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'CREATED',
    provider_snapshot_json TEXT NOT NULL DEFAULT '{}', budget_json TEXT NOT NULL DEFAULT '{}',
    budget_used_json TEXT NOT NULL DEFAULT '{}', started_at TEXT NOT NULL DEFAULT '',
    ended_at TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
    UNIQUE(task_id, ordinal), FOREIGN KEY(task_id) REFERENCES v3_tasks(id)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_v3_runs_one_active
    ON v3_runs(task_id) WHERE state IN ('CREATED','RUNNING');
CREATE TABLE IF NOT EXISTS v3_checkpoints (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, run_id TEXT NOT NULL DEFAULT '',
    next_step TEXT NOT NULL DEFAULT '', state_json TEXT NOT NULL DEFAULT '{}',
    artifact_refs_json TEXT NOT NULL DEFAULT '[]', digest TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS v3_timers (
    id TEXT PRIMARY KEY, intent_id TEXT NOT NULL DEFAULT '', task_id TEXT,
    schedule_json TEXT NOT NULL DEFAULT '{}', next_due_at TEXT NOT NULL DEFAULT '',
    misfire TEXT NOT NULL DEFAULT 'COALESCE', enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS v3_timer_fires (
    timer_id TEXT NOT NULL, scheduled_at TEXT NOT NULL, inbox_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, PRIMARY KEY(timer_id, scheduled_at)
);
CREATE TABLE IF NOT EXISTS v3_decisions (
    id TEXT PRIMARY KEY, trigger_id TEXT NOT NULL, intent_id TEXT NOT NULL,
    policy_version INTEGER NOT NULL DEFAULT 1, outcome TEXT NOT NULL DEFAULT '',
    reason_code TEXT NOT NULL DEFAULT '', evidence_refs TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL, UNIQUE(trigger_id, intent_id, policy_version)
);
CREATE TABLE IF NOT EXISTS v3_subscriptions (
    task_id TEXT NOT NULL, source_id TEXT NOT NULL, thread_key TEXT NOT NULL DEFAULT '',
    context_only INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
    PRIMARY KEY(task_id, source_id, thread_key)
);
CREATE TABLE IF NOT EXISTS v3_memory (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL DEFAULT '', owner_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'EVIDENCE', content TEXT NOT NULL DEFAULT '',
    content_ref TEXT NOT NULL DEFAULT '', provenance_json TEXT NOT NULL DEFAULT '{}',
    trust TEXT NOT NULL DEFAULT 'untrusted', expires_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_v3_memory_scope ON v3_memory(scope, kind, expires_at);
CREATE TABLE IF NOT EXISTS v3_outbox (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, dedup_key TEXT NOT NULL UNIQUE,
    channel TEXT NOT NULL DEFAULT 'local_qt', severity TEXT NOT NULL DEFAULT 'INFO',
    payload_ref TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'PENDING', attempts INTEGER NOT NULL DEFAULT 0,
    next_due_at TEXT NOT NULL DEFAULT '', lease_until TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_v3_outbox_state ON v3_outbox(state, next_due_at);
CREATE TABLE IF NOT EXISTS v3_workflows (
    id TEXT NOT NULL, revision INTEGER NOT NULL, name TEXT NOT NULL DEFAULT '',
    definition_json TEXT NOT NULL DEFAULT '{}', digest TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'DRAFT', created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(id, revision)
);
CREATE TABLE IF NOT EXISTS v3_workflow_steps (
    task_id TEXT NOT NULL, node_id TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'PENDING', output_ref TEXT NOT NULL DEFAULT '',
    command_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(task_id, node_id, attempt)
);
CREATE TABLE IF NOT EXISTS v3_command_receipts (
    client_id TEXT NOT NULL, command_id TEXT NOT NULL, payload_hash TEXT NOT NULL,
    response_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
    PRIMARY KEY(client_id, command_id)
);
CREATE TABLE IF NOT EXISTS v3_auth_snapshots (
    id TEXT PRIMARY KEY, intent_id TEXT NOT NULL DEFAULT '',
    intent_revision INTEGER NOT NULL DEFAULT 0,
    policy_version INTEGER NOT NULL DEFAULT 1,
    mandate_json TEXT NOT NULL DEFAULT '{}', scope_json TEXT NOT NULL DEFAULT '{}',
    budget_json TEXT NOT NULL DEFAULT '{}', expires_at TEXT NOT NULL DEFAULT '',
    digest TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS v3_task_queue (
    task_id TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'QUEUED',
    lease_owner TEXT NOT NULL DEFAULT '', lease_until TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 2, not_before TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_v3_task_queue_state ON v3_task_queue(state, priority, created_at);
CREATE TABLE IF NOT EXISTS v3_tool_calls (
    command_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, run_id TEXT NOT NULL DEFAULT '',
    node_id TEXT NOT NULL DEFAULT '', tool TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '', args_digest TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'PREPARED', result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_v3_tool_calls_task ON v3_tool_calls(task_id, run_id);
CREATE TABLE IF NOT EXISTS v3_artifacts (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, run_id TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL DEFAULT '', sha256 TEXT NOT NULL DEFAULT '',
    bytes INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
    UNIQUE(task_id, path, sha256)
);
CREATE TABLE IF NOT EXISTS v3_local_notifications (
    id TEXT PRIMARY KEY, outbox_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS v3_workflow_tasks (
    task_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, revision INTEGER NOT NULL,
    digest TEXT NOT NULL, input_digest TEXT NOT NULL DEFAULT '',
    inputs_json TEXT NOT NULL DEFAULT '{}', mandate_id TEXT NOT NULL DEFAULT '',
    mandate_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES v3_tasks(id),
    FOREIGN KEY(workflow_id, revision) REFERENCES v3_workflows(id, revision)
);
CREATE TABLE IF NOT EXISTS v3_workflow_edges (
    task_id TEXT NOT NULL, edge_key TEXT NOT NULL, source TEXT NOT NULL,
    target TEXT NOT NULL, branch TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'UNRESOLVED',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(task_id, edge_key)
);
CREATE TABLE IF NOT EXISTS v3_workflow_effects (
    command_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, node_id TEXT NOT NULL,
    effect_index INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'PREPARED',
    payload_digest TEXT NOT NULL DEFAULT '', result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
    UNIQUE(task_id, node_id, effect_index)
);
CREATE TABLE IF NOT EXISTS v3_approvals (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, node_id TEXT NOT NULL,
    workflow_id TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 0,
    payload_digest TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'PENDING',
    expires_at TEXT NOT NULL DEFAULT '', consumed INTEGER NOT NULL DEFAULT 0,
    decision TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
    UNIQUE(task_id, node_id)
);
CREATE TABLE IF NOT EXISTS v3_command_jobs (
    client_id TEXT NOT NULL, command_id TEXT NOT NULL, ctype TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'PENDING', external_done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(client_id, command_id)
);
CREATE TABLE IF NOT EXISTS v3_task_grants (
    grant_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, run_id TEXT NOT NULL DEFAULT '',
    user_approval_id TEXT NOT NULL DEFAULT '', scope_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT '', expires_at TEXT NOT NULL DEFAULT '',
    revoked_at TEXT NOT NULL DEFAULT '', policy_version TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ACTIVE', updated_at TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1
);
"""


class TxContext:
    """事务内窄接口：仅允许数据库读写，不暴露 connection/模型/网络。"""

    def __init__(self, conn: sqlite3.Connection, lock, events_out: list):
        self._conn = conn
        self._lock = lock
        self._events_out = events_out

    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        return self._conn.execute(sql, tuple(params))

    def execute_returning_id(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        return self._conn.execute(sql, tuple(params))

    def emit(self, event_type: str, **payload: Any) -> None:
        """登记提交后事件；绝不在事务内发布。"""
        self._events_out.append((event_type, dict(payload)))

    def one(self, sql: str, params: Iterable[Any] = ()) -> Optional[dict]:
        cur = self._conn.execute(sql, tuple(params))
        row = cur.fetchone()
        return dict(row) if row else None

    def many(self, sql: str, params: Iterable[Any] = ()) -> List[dict]:
        cur = self._conn.execute(sql, tuple(params))
        return [dict(r) for r in cur.fetchall()]


class V3Store:
    """V3 单一事务协调器（每个 workspace 一个实例/写者）。"""

    def __init__(self, path: str | Path, *, clock: Optional[c.Clock] = None,
                 journal=None, on_event: Optional[Callable[[str, dict], None]] = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock or c.Clock()
        self.journal = journal
        self.on_event = on_event
        self._lock = threading.RLock()
        self._in_tx = threading.local()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass
            self._conn.executescript(TABLES_SQL)
            self._migrate_columns()
        self.tx_count = 0

    def _migrate_columns(self) -> None:
        """幂等列迁移（不破坏既有表数据；仅增量新增可空/默认列）。"""
        wanted = {
            "v3_tasks": {
                "origin_inbox_id": "TEXT NOT NULL DEFAULT ''",
                "mandate_id": "TEXT NOT NULL DEFAULT ''",
            },
            "v3_command_receipts": {
                "state": "TEXT NOT NULL DEFAULT 'COMPLETED'",
            },
            "v3_subscriptions": {
                "intent_id": "TEXT NOT NULL DEFAULT ''",
            },
            # G1.1 C：任务级授权表（幂等增量迁移，不动既有数据）
            "v3_task_grants": {
                "run_id": "TEXT NOT NULL DEFAULT ''",
                "user_approval_id": "TEXT NOT NULL DEFAULT ''",
                "scope_json": "TEXT NOT NULL DEFAULT '{}'",
                "expires_at": "TEXT NOT NULL DEFAULT ''",
                "revoked_at": "TEXT NOT NULL DEFAULT ''",
                "policy_version": "TEXT NOT NULL DEFAULT ''",
                "status": "TEXT NOT NULL DEFAULT 'ACTIVE'",
                "updated_at": "TEXT NOT NULL DEFAULT ''",
                "version": "INTEGER NOT NULL DEFAULT 1",
            },
        }
        for table, cols in wanted.items():
            existing = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in cols.items():
                if name not in existing:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_v3_tasks_inbox "
            "ON v3_tasks(origin_inbox_id) WHERE origin_inbox_id != ''")
        # G1.1 C：任务级授权索引（必须在列迁移之后创建，兼容旧库缺列）
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_v3_task_grants_task "
            "ON v3_task_grants(task_id, run_id, status)")

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    @contextmanager
    def transaction(self):
        """唯一写入边界：BEGIN IMMEDIATE，提交后发布事件；异常回滚。"""
        with self._lock:
            if getattr(self._in_tx, "active", False):
                raise RuntimeError("禁止嵌套事务")
            self._in_tx.active = True
            events_out: list = []
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                tx = TxContext(self._conn, self._lock, events_out)
                yield tx
                self._conn.execute("COMMIT")
                self.tx_count += 1
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                self._in_tx.active = False
        # 事务外发布事件（崩溃后以数据库为准）
        for etype, payload in events_out:
            self._publish(etype, payload)

    @contextmanager
    def _use_tx(self, tx: Optional["TxContext"] = None):
        """内部组合入口：传入外层 tx 时加入外层事务，否则开启独立事务。"""
        if tx is not None:
            yield tx
        else:
            with self.transaction() as inner:
                yield inner

    def _publish(self, etype: str, payload: dict) -> None:
        if self.on_event is not None:
            try:
                self.on_event(etype, payload)
            except Exception:
                pass
        if self.journal is not None:
            try:
                from rivulet.kernel.event_bus import make_event
                seq = int(self.journal.max_seq()) + 1
                self.journal.append(make_event(
                    str(payload.get("task_id") or "always-on"), seq, etype,
                    payload, source="always_on"))
            except Exception:
                pass

    def read(self, sql: str, params: Iterable[Any] = ()) -> List[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, tuple(params)).fetchall()]

    def read_one(self, sql: str, params: Iterable[Any] = ()) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(sql, tuple(params)).fetchone()
        return dict(row) if row else None

    # ── intents ───────────────────────────────────────────────────────
    def upsert_intent(self, *, intent_id: str = "", revision: int = 1, enabled: bool = True,
                      mode: str = "suggest", scope: Optional[dict] = None,
                      budget: Optional[dict] = None, expires_at: str = "",
                      policy_version: int = 1, expected_version: Optional[int] = None,
                      _tx: Optional[TxContext] = None) -> dict:
        iid = intent_id or c.new_id()
        now = self.clock.iso()
        with self._use_tx(_tx) as tx:
            cur = tx.one("SELECT * FROM v3_intents WHERE id=?", (iid,))
            if cur:
                if expected_version is not None:
                    c.check_version(expected_version, cur["version"])
                tx.execute(
                    "UPDATE v3_intents SET revision=?,enabled=?,mode=?,scope_json=?,"
                    "budget_json=?,expires_at=?,policy_version=?,updated_at=?,version=version+1 WHERE id=?",
                    (revision, int(enabled), mode, c.canonical_json(scope or {}),
                     c.canonical_json(budget or {}), expires_at, policy_version, now, iid))
            else:
                tx.execute(
                    "INSERT INTO v3_intents (id,revision,enabled,mode,scope_json,budget_json,"
                    "expires_at,policy_version,created_at,updated_at,version) VALUES (?,?,?,?,?,?,?,?,?,?,1)",
                    (iid, revision, int(enabled), mode, c.canonical_json(scope or {}),
                     c.canonical_json(budget or {}), expires_at, policy_version, now, now))
            tx.emit("intent.updated", intent_id=iid)
        return self.get_intent(iid)

    def get_intent(self, intent_id: str) -> Optional[dict]:
        return self.read_one("SELECT * FROM v3_intents WHERE id=?", (intent_id,))

    def list_intents(self, *, enabled_only: bool = False) -> List[dict]:
        sql = "SELECT * FROM v3_intents" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY created_at"
        return self.read(sql)

    def revoke_intent(self, intent_id: str, *, _tx: Optional[TxContext] = None) -> dict:
        cur = self.get_intent(intent_id)
        if cur is None:
            raise c.ValidationError(f"未知 intent: {intent_id}")
        return self.upsert_intent(intent_id=intent_id, revision=int(cur["revision"]) + 1,
                                  enabled=False, mode=cur["mode"],
                                  scope=json.loads(cur["scope_json"]),
                                  budget=json.loads(cur["budget_json"]),
                                  expires_at=cur["expires_at"],
                                  policy_version=int(cur["policy_version"]) + 1,
                                  expected_version=int(cur["version"]), _tx=_tx)

    # ── sources ──────────────────────────────────────────────────────
    def upsert_source(self, *, source_id: str, kind: str, enabled: bool = True,
                      config: Optional[dict] = None, cursor: str = "",
                      health: str = "ok", _tx: Optional[TxContext] = None) -> dict:
        now = self.clock.iso()
        with self._use_tx(_tx) as tx:
            cur = tx.one("SELECT version FROM v3_sources WHERE id=?", (source_id,))
            if cur:
                tx.execute(
                    "UPDATE v3_sources SET kind=?,enabled=?,config_json=?,cursor=?,health=?,"
                    "updated_at=?,version=version+1 WHERE id=?",
                    (kind, int(enabled), c.canonical_json(config or {}), cursor, health, now, source_id))
            else:
                tx.execute(
                    "INSERT INTO v3_sources (id,kind,enabled,config_json,cursor,health,"
                    "created_at,updated_at,version) VALUES (?,?,?,?,?,?,?,?,1)",
                    (source_id, kind, int(enabled), c.canonical_json(config or {}),
                     cursor, health, now, now))
        return self.read_one("SELECT * FROM v3_sources WHERE id=?", (source_id,))

    def update_source_cursor(self, source_id: str, cursor: str, *, health: str = "ok",
                             _tx: Optional[TxContext] = None) -> None:
        with self._use_tx(_tx) as tx:
            tx.execute(
                "UPDATE v3_sources SET cursor=?,health=?,updated_at=?,version=version+1 WHERE id=?",
                (cursor, health, self.clock.iso(), source_id))

    def insert_inbox_with_cursor(self, *, source_id: str, events: List[dict],
                                 next_cursor: str) -> int:
        """Source 事件批量插入 + 游标推进同事务（第05章：游标和事件插入同一事务）。"""
        now = self.clock.iso()
        inserted = 0
        with self.transaction() as tx:
            for ev in events:
                try:
                    cur = tx.execute(
                        "INSERT INTO v3_inbox (id,source_id,external_id,kind,payload_ref,"
                        "payload_json,priority,occurred_at,available_at,expires_at,state,"
                        "created_at,updated_at,version) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,'PENDING',?,?,1)",
                        (c.new_id(), source_id, str(ev.get("external_id") or ""),
                         str(ev.get("kind") or "event"), "",
                         c.canonical_json(ev.get("payload") or {}),
                         int(ev.get("priority", c.PRIORITY_OBSERVATION)),
                         str(ev.get("occurred_at") or now),
                         str(ev.get("available_at") or now),
                         str(ev.get("expires_at") or ""), now, now))
                    inserted += cur.rowcount
                except sqlite3.IntegrityError:
                    continue
                if ev.get("expires_at"):
                    pass
            tx.execute(
                "UPDATE v3_sources SET cursor=?,health='ok',updated_at=?,version=version+1 "
                "WHERE id=?", (next_cursor, now, source_id))
            tx.emit("source.polled", source_id=source_id, inserted=inserted)
        return inserted

    def list_sources(self, *, enabled_only: bool = True) -> List[dict]:
        sql = "SELECT * FROM v3_sources" + (" WHERE enabled=1" if enabled_only else "")
        return self.read(sql)

    # ── inbox ────────────────────────────────────────────────────────
    def insert_inbox(self, *, source_id: str, external_id: str, kind: str = "event",
                     payload: Optional[dict] = None, payload_ref: str = "",
                     priority: int = c.PRIORITY_OBSERVATION,
                     available_at: str = "", expires_at: str = "",
                     occurred_at: str = "", _tx: Optional[TxContext] = None) -> Optional[dict]:
        """UNIQUE(source_id, external_id) 去重；重复返回 None。"""
        meta = c.canonical_json(payload or {})
        if len(meta.encode("utf-8")) > 65536:
            raise c.ValidationError("单事件元数据超过 64KiB，须使用 ArtifactRef")
        now = self.clock.iso()
        iid = c.new_id()
        with self._use_tx(_tx) as tx:
            try:
                tx.execute(
                    "INSERT INTO v3_inbox (id,source_id,external_id,kind,payload_ref,payload_json,"
                    "priority,occurred_at,available_at,expires_at,state,created_at,updated_at,version)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,'PENDING',?,?,1)",
                    (iid, source_id, external_id, kind, payload_ref, meta, priority,
                     occurred_at or now, available_at or now, expires_at, now, now))
            except sqlite3.IntegrityError:
                return None
            tx.emit("inbox.received", inbox_id=iid, source_id=source_id,
                    external_id=external_id, priority=priority)
        return self.read_one("SELECT * FROM v3_inbox WHERE id=?", (iid,))

    def inbox_count(self) -> int:
        return int((self.read_one("SELECT COUNT(*) AS n FROM v3_inbox") or {}).get("n", 0))

    def claim_inbox(self, *, owner: str, now_epoch: Optional[float] = None,
                    limit: int = 32) -> List[dict]:
        """BEGIN IMMEDIATE + CAS 领取；按优先级与公平轮转选择。"""
        now = now_epoch if now_epoch is not None else self.clock.epoch()
        lease_until = c.iso_from_epoch(now + 60.0)
        now_iso = c.iso_from_epoch(now)
        claimed: List[dict] = []
        with self.transaction() as tx:
            # 先回收过期租约与到期事件
            tx.execute(
                "UPDATE v3_inbox SET state='PENDING',lease_owner='',lease_until='',"
                "updated_at=?,version=version+1 WHERE state='CLAIMED' AND lease_until!='' AND lease_until<?",
                (now_iso, now_iso))
            tx.execute(
                "UPDATE v3_inbox SET state='EXPIRED',updated_at=?,version=version+1 "
                "WHERE state='PENDING' AND expires_at!='' AND expires_at<?",
                (now_iso, now_iso))
            rows = tx.many(
                "SELECT * FROM v3_inbox WHERE state='PENDING' AND available_at<=? "
                "ORDER BY priority ASC, created_at ASC LIMIT ?", (now_iso, limit))
            for row in rows:
                cur = tx.execute(
                    "UPDATE v3_inbox SET state='CLAIMED',lease_owner=?,lease_until=?,"
                    "attempts=attempts+1,updated_at=?,version=version+1 "
                    "WHERE id=? AND state='PENDING' AND version=?",
                    (owner, lease_until, now_iso, row["id"], row["version"]))
                if cur.rowcount == 1:
                    claimed.append(dict(row, state="CLAIMED", lease_owner=owner,
                                        lease_until=lease_until,
                                        attempts=int(row["attempts"]) + 1,
                                        version=int(row["version"]) + 1))
        return claimed

    def ack_inbox(self, inbox_id: str, *, owner: str, _tx: Optional[TxContext] = None) -> None:
        with self._use_tx(_tx) as tx:
            cur = tx.execute(
                "UPDATE v3_inbox SET state='ACKED',lease_owner='',lease_until='',"
                "updated_at=?,version=version+1 WHERE id=? AND state='CLAIMED' AND lease_owner=?",
                (self.clock.iso(), inbox_id, owner))
            if cur.rowcount != 1:
                raise c.ConflictError(f"inbox {inbox_id} 租约不属于当前领取者或状态非 CLAIMED")

    def fail_inbox(self, inbox_id: str, *, owner: str, now_epoch: Optional[float] = None) -> str:
        """异常回 PENDING；超过 3 次 DEAD。返回最终状态。"""
        row = self.read_one("SELECT attempts FROM v3_inbox WHERE id=?", (inbox_id,))
        attempts = int((row or {}).get("attempts", 1))
        state = "DEAD" if attempts >= 3 else "PENDING"
        now = c.iso_from_epoch(now_epoch if now_epoch is not None else self.clock.epoch())
        with self.transaction() as tx:
            tx.execute(
                "UPDATE v3_inbox SET state=?,lease_owner='',lease_until='',"
                "updated_at=?,version=version+1 WHERE id=? AND lease_owner=?",
                (state, now, inbox_id, owner))
        return state

    def renew_inbox_lease(self, inbox_id: str, *, owner: str, lease_s: float = 60.0) -> None:
        until = c.iso_from_epoch(self.clock.epoch() + lease_s)
        with self.transaction() as tx:
            tx.execute(
                "UPDATE v3_inbox SET lease_until=?,updated_at=?,version=version+1 "
                "WHERE id=? AND state='CLAIMED' AND lease_owner=?",
                (until, self.clock.iso(), inbox_id, owner))

    # ── tasks ────────────────────────────────────────────────────────
    def create_task(self, *, goal: str, mandate: Optional[c.Mandate] = None,
                    intent_id: Optional[str] = None, priority: int = c.PRIORITY_OBSERVATION,
                    thread_key: str = "", parent_id: str = "", task_id: str = "",
                    origin_inbox_id: str = "", mandate_id: str = "",
                    state: str = c.TASK_QUEUED,
                    _tx: Optional[TxContext] = None) -> dict:
        tid = task_id or c.new_id()
        now = self.clock.iso()
        mand = mandate or c.Mandate()
        if state not in c.TASK_STATES:
            raise c.ValidationError(f"非法 task 状态: {state}")
        with self._use_tx(_tx) as tx:
            tx.execute(
                "INSERT INTO v3_tasks (id,intent_id,mandate_json,goal,state,priority,"
                "completion_json,budget_used_json,checkpoint_id,thread_key,parent_id,"
                "origin_inbox_id,mandate_id,created_at,updated_at,version)"
                " VALUES (?,?,?,?,?,?,'{}','{}','',?,?,?,?,?,?,1)",
                (tid, intent_id, c.canonical_json(mand.to_dict()), goal, state, priority,
                 thread_key, parent_id, origin_inbox_id or "", mandate_id or "",
                 now, now))
            tx.emit("task.created", task_id=tid, goal=goal, priority=priority)
            task = self.get_task(tid)
        return task

    def get_task(self, task_id: str) -> Optional[dict]:
        return self.read_one("SELECT * FROM v3_tasks WHERE id=?", (task_id,))

    def list_tasks(self, *, states: Optional[Iterable[str]] = None,
                   limit: int = 50, offset: int = 0) -> List[dict]:
        limit = max(1, min(200, int(limit)))
        if states:
            ph = ",".join("?" for _ in states)
            return self.read(
                f"SELECT * FROM v3_tasks WHERE state IN ({ph}) ORDER BY created_at LIMIT ? OFFSET ?",
                (*states, limit, max(0, int(offset))))
        return self.read("SELECT * FROM v3_tasks ORDER BY created_at LIMIT ? OFFSET ?",
                         (limit, max(0, int(offset))))

    def update_task(self, task_id: str, *, expected_version: Optional[int] = None,
                    state: Optional[str] = None, completion: Optional[dict] = None,
                    budget_used: Optional[dict] = None, checkpoint_id: Optional[str] = None,
                    priority: Optional[int] = None,
                    _tx: Optional[TxContext] = None) -> dict:
        with self._use_tx(_tx) as tx:
            cur = tx.one("SELECT * FROM v3_tasks WHERE id=?", (task_id,))
            if cur is None:
                raise c.ValidationError(f"未知 task: {task_id}")
            if expected_version is not None:
                c.check_version(expected_version, cur["version"])
            if cur["state"] in c.TASK_TERMINAL and state is not None and state != cur["state"]:
                raise c.ConflictError("终态不可逆；重新打开须创建新 Task 并记录 parent")
            if state is not None and state not in c.TASK_STATES:
                raise c.ValidationError(f"非法 task 状态: {state}")
            tx.execute(
                "UPDATE v3_tasks SET state=?,completion_json=?,budget_used_json=?,"
                "checkpoint_id=?,priority=?,updated_at=?,version=version+1 WHERE id=?",
                (state or cur["state"],
                 c.canonical_json(completion) if completion is not None else cur["completion_json"],
                 c.canonical_json(budget_used) if budget_used is not None else cur["budget_used_json"],
                 checkpoint_id if checkpoint_id is not None else cur["checkpoint_id"],
                 priority if priority is not None else cur["priority"],
                 self.clock.iso(), task_id))
            if state and state != cur["state"]:
                tx.emit(f"task.state.{state.lower()}", task_id=task_id, previous=cur["state"])
        return self.get_task(task_id)

    # ── runs ─────────────────────────────────────────────────────────
    def create_run(self, *, task_id: str, provider_snapshot: Optional[dict] = None,
                   budget: Optional[dict] = None, trigger_id: str = "",
                   _tx: Optional[TxContext] = None) -> dict:
        now = self.clock.iso()
        rid = c.new_id()
        with self._use_tx(_tx) as tx:
            row = tx.one("SELECT COALESCE(MAX(ordinal),0) AS m FROM v3_runs WHERE task_id=?", (task_id,))
            ordinal = int(row["m"]) + 1
            try:
                tx.execute(
                    "INSERT INTO v3_runs (id,task_id,ordinal,trigger_id,state,"
                    "provider_snapshot_json,budget_json,budget_used_json,started_at,ended_at,"
                    "outcome,created_at,updated_at,version) "
                    "VALUES (?,?,?,?,'CREATED',?,?,'{}','','','',?,?,1)",
                    (rid, task_id, ordinal, trigger_id,
                     c.canonical_json(provider_snapshot or {}),
                     c.canonical_json(budget or c.Budget().to_dict()), now, now))
            except sqlite3.IntegrityError as e:
                raise c.ConflictError(f"task {task_id} 已存在活跃 Run: {e}") from e
            tx.execute(
                "UPDATE v3_tasks SET state='RUNNING',updated_at=?,version=version+1 "
                "WHERE id=? AND state NOT IN ('COMPLETED','FAILED','CANCELLED')",
                (now, task_id))
            tx.emit("run.created", task_id=task_id, run_id=rid, ordinal=ordinal)
        return self.get_run(rid)

    def get_run(self, run_id: str) -> Optional[dict]:
        return self.read_one("SELECT * FROM v3_runs WHERE id=?", (run_id,))

    def list_runs(self, task_id: str, *, limit: int = 50) -> List[dict]:
        return self.read("SELECT * FROM v3_runs WHERE task_id=? ORDER BY ordinal LIMIT ?",
                         (task_id, max(1, min(200, limit))))

    def update_run(self, run_id: str, *, expected_version: Optional[int] = None,
                   state: Optional[str] = None, outcome: str = "",
                   budget_used: Optional[dict] = None,
                   ended_at: Optional[str] = None,
                   _tx: Optional[TxContext] = None) -> dict:
        with self._use_tx(_tx) as tx:
            cur = tx.one("SELECT * FROM v3_runs WHERE id=?", (run_id,))
            if cur is None:
                raise c.ValidationError(f"未知 run: {run_id}")
            if expected_version is not None:
                c.check_version(expected_version, cur["version"])
            if cur["state"] in c.RUN_TERMINAL:
                raise c.ConflictError("Run 终态不可逆；恢复须创建新 Run")
            if state is not None and state not in c.RUN_STATES:
                raise c.ValidationError(f"非法 run 状态: {state}")
            now = self.clock.iso()
            tx.execute(
                "UPDATE v3_runs SET state=?,outcome=?,budget_used_json=?,started_at=?,"
                "ended_at=?,updated_at=?,version=version+1 WHERE id=?",
                (state or cur["state"], outcome or cur["outcome"],
                 c.canonical_json(budget_used) if budget_used is not None else cur["budget_used_json"],
                 cur["started_at"] or now, ended_at or (now if state in c.RUN_TERMINAL else ""),
                 now, run_id))
            if state and state != cur["state"]:
                tx.emit(f"run.state.{state.lower()}", task_id=cur["task_id"],
                        run_id=run_id, state=state)
        return self.get_run(run_id)

    def interrupt_running_runs(self, *, _tx: Optional[TxContext] = None) -> List[dict]:
        """重启恢复：旧 RUNNING Run 标记 INTERRUPTED（先检查 Effect 再建新 Run）。"""
        with self._use_tx(_tx) as tx:
            rows = tx.many("SELECT * FROM v3_runs WHERE state IN ('CREATED','RUNNING')")
            now = self.clock.iso()
            for r in rows:
                tx.execute(
                    "UPDATE v3_runs SET state='INTERRUPTED',outcome='restart',ended_at=?,"
                    "updated_at=?,version=version+1 WHERE id=?", (now, now, r["id"]))
                tx.emit("run.interrupted", task_id=r["task_id"], run_id=r["id"])
        return rows

    # ── checkpoints ──────────────────────────────────────────────────
    def save_checkpoint(self, *, task_id: str, run_id: str, next_step: str,
                        state: dict, artifact_refs: Optional[list] = None,
                        _tx: Optional[TxContext] = None) -> dict:
        cid = c.new_id()
        now = self.clock.iso()
        payload = {"task_id": task_id, "run_id": run_id, "next_step": next_step,
                   "state": state, "artifact_refs": list(artifact_refs or [])}
        dg = c.digest_json(payload)
        with self._use_tx(_tx) as tx:
            tx.execute(
                "INSERT INTO v3_checkpoints (id,task_id,run_id,next_step,state_json,"
                "artifact_refs_json,digest,created_at,updated_at,version) "
                "VALUES (?,?,?,?,?,?,?,?,?,1)",
                (cid, task_id, run_id, next_step, c.canonical_json(state),
                 c.canonical_json(payload["artifact_refs"]), dg, now, now))
            tx.emit("checkpoint.saved", task_id=task_id, run_id=run_id,
                    checkpoint_id=cid, digest=dg)
        return self.get_checkpoint(cid)

    def get_checkpoint(self, checkpoint_id: str) -> Optional[dict]:
        return self.read_one("SELECT * FROM v3_checkpoints WHERE id=?", (checkpoint_id,))

    def latest_checkpoint(self, task_id: str) -> Optional[dict]:
        return self.read_one(
            "SELECT * FROM v3_checkpoints WHERE task_id=? ORDER BY created_at DESC LIMIT 1",
            (task_id,))

    # ── timers ───────────────────────────────────────────────────────
    def upsert_timer(self, *, timer_id: str = "", intent_id: str = "", task_id: Optional[str] = None,
                     schedule: dict, next_due_at: str, misfire: str = "COALESCE",
                     enabled: bool = True, expected_version: Optional[int] = None,
                     _tx: Optional[TxContext] = None) -> dict:
        tid = timer_id or c.new_id()
        now = self.clock.iso()
        with self._use_tx(_tx) as tx:
            cur = tx.one("SELECT version FROM v3_timers WHERE id=?", (tid,))
            if cur:
                if expected_version is not None:
                    c.check_version(expected_version, cur["version"])
                tx.execute(
                    "UPDATE v3_timers SET schedule_json=?,next_due_at=?,misfire=?,enabled=?,"
                    "updated_at=?,version=version+1 WHERE id=?",
                    (c.canonical_json(schedule), next_due_at, misfire, int(enabled), now, tid))
            else:
                tx.execute(
                    "INSERT INTO v3_timers (id,intent_id,task_id,schedule_json,next_due_at,"
                    "misfire,enabled,created_at,updated_at,version) VALUES (?,?,?,?,?,?,?,?,?,1)",
                    (tid, intent_id, task_id, c.canonical_json(schedule), next_due_at,
                     misfire, int(enabled), now, now))
        return self.read_one("SELECT * FROM v3_timers WHERE id=?", (tid,))

    def get_timer(self, timer_id: str) -> Optional[dict]:
        return self.read_one("SELECT * FROM v3_timers WHERE id=?", (timer_id,))

    def list_timers(self) -> List[dict]:
        return self.read("SELECT * FROM v3_timers WHERE enabled=1 ORDER BY next_due_at")

    def add_timer_fire(self, *, timer_id: str, scheduled_at: str, inbox_id: str) -> bool:
        with self.transaction() as tx:
            cur = tx.execute(
                "INSERT OR IGNORE INTO v3_timer_fires (timer_id,scheduled_at,inbox_id,created_at)"
                " VALUES (?,?,?,?)", (timer_id, scheduled_at, inbox_id, self.clock.iso()))
            return cur.rowcount == 1

    def fire_timer_atomic(self, *, timer_id: str, scheduled_at: str,
                          source_id: str, external_id: str, payload: dict,
                          next_due_at: str, schedule: dict, misfire: str,
                          enabled: bool, expected_version: int) -> Optional[dict]:
        """触发记录 + Inbox 插入 + next_due_at 更新同事务（第05章）。"""
        now = self.clock.iso()
        iid = c.new_id()
        with self.transaction() as tx:
            cur = tx.one("SELECT version FROM v3_timers WHERE id=?", (timer_id,))
            if cur is None:
                return None
            c.check_version(expected_version, cur["version"])
            fire = tx.execute(
                "INSERT OR IGNORE INTO v3_timer_fires (timer_id,scheduled_at,inbox_id,created_at)"
                " VALUES (?,?,?,?)", (timer_id, scheduled_at, iid, now))
            if fire.rowcount != 1:
                return None
            try:
                tx.execute(
                    "INSERT INTO v3_inbox (id,source_id,external_id,kind,payload_ref,payload_json,"
                    "priority,occurred_at,available_at,expires_at,state,created_at,updated_at,version)"
                    " VALUES (?,?,?,'timer.fire','',?,?,?,?,?,'PENDING',?,?,1)",
                    (iid, source_id, external_id, c.canonical_json(payload),
                     c.PRIORITY_AUTHORIZED, scheduled_at, scheduled_at, "", now, now))
            except sqlite3.IntegrityError:
                return None
            tx.execute(
                "UPDATE v3_timers SET schedule_json=?,next_due_at=?,enabled=?,"
                "updated_at=?,version=version+1 WHERE id=? AND version=?",
                (c.canonical_json(schedule), next_due_at, int(enabled), now,
                 timer_id, expected_version))
            tx.emit("timer.fired", timer_id=timer_id, scheduled_at=scheduled_at,
                    inbox_id=iid)
        return self.read_one("SELECT * FROM v3_inbox WHERE id=?", (iid,))

    def has_timer_fire(self, timer_id: str, scheduled_at: str) -> bool:
        return self.read_one(
            "SELECT 1 FROM v3_timer_fires WHERE timer_id=? AND scheduled_at=?",
            (timer_id, scheduled_at)) is not None

    # ── decisions ────────────────────────────────────────────────────
    def add_decision(self, *, trigger_id: str, intent_id: str, policy_version: int,
                     outcome: str, reason_code: str = "",
                     evidence_refs: Optional[list] = None,
                     _tx: Optional[TxContext] = None) -> bool:
        with self._use_tx(_tx) as tx:
            cur = tx.execute(
                "INSERT OR IGNORE INTO v3_decisions (id,trigger_id,intent_id,policy_version,"
                "outcome,reason_code,evidence_refs,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (c.new_id(), trigger_id, intent_id, policy_version, outcome, reason_code,
                 c.canonical_json(evidence_refs or []), self.clock.iso()))
            return cur.rowcount == 1

    def get_decision(self, trigger_id: str, intent_id: str, policy_version: int) -> Optional[dict]:
        return self.read_one(
            "SELECT * FROM v3_decisions WHERE trigger_id=? AND intent_id=? AND policy_version=?",
            (trigger_id, intent_id, policy_version))

    # ── subscriptions ────────────────────────────────────────────────
    def add_subscription(self, *, task_id: str, source_id: str,
                         thread_key: str = "", context_only: bool = True,
                         intent_id: str = "", _tx: Optional[TxContext] = None) -> None:
        with self._use_tx(_tx) as tx:
            tx.execute(
                "INSERT OR REPLACE INTO v3_subscriptions (task_id,source_id,thread_key,"
                "context_only,intent_id,created_at) VALUES (?,?,?,?,?,?)",
                (task_id, source_id, thread_key, int(context_only),
                 str(intent_id or ""), self.clock.iso()))

    def list_subscriptions(self, *, source_id: str = "", thread_key: str = "") -> List[dict]:
        clauses, params = [], []
        if source_id:
            clauses.append("source_id=?")
            params.append(source_id)
        if thread_key:
            clauses.append("thread_key=?")
            params.append(thread_key)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return self.read("SELECT * FROM v3_subscriptions" + where, params)

    # ── memory ───────────────────────────────────────────────────────
    def upsert_memory(self, *, memory_id: str = "", scope: str, owner_id: str = "",
                      kind: str = "EVIDENCE", content: str = "", content_ref: str = "",
                      provenance: Optional[dict] = None, trust: str = "untrusted",
                      expires_at: str = "") -> dict:
        mid = memory_id or c.new_id()
        now = self.clock.iso()
        with self.transaction() as tx:
            cur = tx.one("SELECT version FROM v3_memory WHERE id=?", (mid,))
            if cur:
                tx.execute(
                    "UPDATE v3_memory SET scope=?,owner_id=?,kind=?,content=?,content_ref=?,"
                    "provenance_json=?,trust=?,expires_at=?,updated_at=?,version=version+1 WHERE id=?",
                    (scope, owner_id, kind, content, content_ref,
                     c.canonical_json(provenance or {}), trust, expires_at, now, mid))
            else:
                tx.execute(
                    "INSERT INTO v3_memory (id,scope,owner_id,kind,content,content_ref,"
                    "provenance_json,trust,expires_at,created_at,updated_at,version) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
                    (mid, scope, owner_id, kind, content, content_ref,
                     c.canonical_json(provenance or {}), trust, expires_at, now, now))
        return self.read_one("SELECT * FROM v3_memory WHERE id=?", (mid,))

    def delete_memory(self, memory_id: str, *, scope: str = "") -> bool:
        with self.transaction() as tx:
            if scope:
                cur = tx.execute("DELETE FROM v3_memory WHERE id=? AND scope=?", (memory_id, scope))
            else:
                cur = tx.execute("DELETE FROM v3_memory WHERE id=?", (memory_id,))
            return cur.rowcount == 1

    def search_memory(self, *, scope: str = "", kind: str = "",
                      owner_id: str = "", query: str = "",
                      limit: int = 12, now_iso: Optional[str] = None) -> List[dict]:
        now = now_iso or self.clock.iso()
        clauses = ["(expires_at='' OR expires_at>?)"]
        params: List[Any] = [now]
        if scope:
            clauses.append("scope=?")
            params.append(scope)
        if kind:
            clauses.append("kind=?")
            params.append(kind)
        if owner_id:
            clauses.append("owner_id=?")
            params.append(owner_id)
        sql = "SELECT * FROM v3_memory WHERE " + " AND ".join(clauses) + " ORDER BY created_at DESC"
        rows = self.read(sql, params)
        if query:
            terms = [t.lower() for t in query.replace("，", " ").replace(",", " ").split() if t]
            rows = [r for r in rows if not terms or any(t in r["content"].lower() for t in terms)]
        return rows[:max(1, min(12, int(limit)))]

    # ── outbox ───────────────────────────────────────────────────────
    def enqueue_outbox(self, *, task_id: str, dedup_key: str,
                       channel: str = "local_qt", severity: str = "INFO",
                       payload: Optional[dict] = None, next_due_at: str = "",
                       _tx: Optional[TxContext] = None) -> Optional[dict]:
        oid = c.new_id()
        now = self.clock.iso()
        with self._use_tx(_tx) as tx:
            cur = tx.execute(
                "INSERT OR IGNORE INTO v3_outbox (id,task_id,dedup_key,channel,severity,"
                "payload_ref,payload_json,state,attempts,next_due_at,lease_until,"
                "created_at,updated_at,version) VALUES (?,?,?,?,?,'',?,'PENDING',0,?,'',?,?,1)",
                (oid, task_id, dedup_key, channel, severity,
                 c.canonical_json(payload or {}), next_due_at or now, now, now))
            if cur.rowcount != 1:
                return None
            tx.emit("outbox.enqueued", task_id=task_id, dedup_key=dedup_key, severity=severity)
        return self.read_one("SELECT * FROM v3_outbox WHERE dedup_key=?", (dedup_key,))

    def get_outbox_state(self, outbox_id: str) -> str:
        row = self.read_one("SELECT state FROM v3_outbox WHERE id=?", (outbox_id,))
        return str(row["state"]) if row else ""

    def list_outbox(self, *, states: Optional[Iterable[str]] = None, limit: int = 100) -> List[dict]:
        if states:
            ph = ",".join("?" for _ in states)
            return self.read(f"SELECT * FROM v3_outbox WHERE state IN ({ph}) "
                             "ORDER BY created_at LIMIT ?", (*states, limit))
        return self.read("SELECT * FROM v3_outbox ORDER BY created_at LIMIT ?", (limit,))

    def update_outbox(self, outbox_id: str, *, expected_version: Optional[int] = None,
                      state: Optional[str] = None, attempts: Optional[int] = None,
                      next_due_at: Optional[str] = None,
                      _tx: Optional[TxContext] = None) -> dict:
        with self._use_tx(_tx) as tx:
            cur = tx.one("SELECT * FROM v3_outbox WHERE id=?", (outbox_id,))
            if cur is None:
                raise c.ValidationError(f"未知 outbox: {outbox_id}")
            if expected_version is not None:
                c.check_version(expected_version, cur["version"])
            tx.execute(
                "UPDATE v3_outbox SET state=?,attempts=?,next_due_at=?,updated_at=?,"
                "version=version+1 WHERE id=?",
                (state or cur["state"], attempts if attempts is not None else cur["attempts"],
                 next_due_at if next_due_at is not None else cur["next_due_at"],
                 self.clock.iso(), outbox_id))
        return self.read_one("SELECT * FROM v3_outbox WHERE id=?", (outbox_id,))

    # ── command receipts ─────────────────────────────────────────────
    def get_receipt(self, client_id: str, command_id: str) -> Optional[dict]:
        return self.read_one(
            "SELECT * FROM v3_command_receipts WHERE client_id=? AND command_id=?",
            (client_id, command_id))

    def put_receipt(self, *, client_id: str, command_id: str,
                    payload_hash: str, response: dict, state: str = "COMPLETED",
                    _tx: Optional[TxContext] = None) -> dict:
        with self._use_tx(_tx) as tx:
            cur = tx.one("SELECT * FROM v3_command_receipts WHERE client_id=? AND command_id=?",
                         (client_id, command_id))
            if cur:
                if cur["payload_hash"] != payload_hash:
                    raise c.ConflictError("相同 command_id 不同摘要（409）")
                tx.execute(
                    "UPDATE v3_command_receipts SET response_json=?,state=? "
                    "WHERE client_id=? AND command_id=?",
                    (c.canonical_json(response), state, client_id, command_id))
                return self.get_receipt(client_id, command_id)
            tx.execute(
                "INSERT INTO v3_command_receipts (client_id,command_id,payload_hash,"
                "response_json,state,created_at) VALUES (?,?,?,?,?,?)",
                (client_id, command_id, payload_hash, c.canonical_json(response), state,
                 self.clock.iso()))
        return self.get_receipt(client_id, command_id)

    # ── 持久待运行队列（V3.8 H08/H09 / V3.9 H10）────────────────────
    def enqueue_task_queue(self, task_id: str, *, priority: int = 0,
                           not_before: str = "", run_id: str = "",
                           _tx: Optional[TxContext] = None) -> None:
        now = self.clock.iso()
        with self._use_tx(_tx) as tx:
            cur = tx.execute(
                "INSERT OR IGNORE INTO v3_task_queue "
                "(task_id,state,lease_owner,lease_until,priority,not_before,run_id,"
                "created_at,updated_at,version) VALUES (?, 'QUEUED','','',?,?,?,?,?,1)",
                (task_id, int(priority), not_before or now, run_id or "", now, now))
            if cur.rowcount == 0:
                tx.execute(
                    "UPDATE v3_task_queue SET state='QUEUED',lease_owner='',lease_until='',"
                    "not_before=?,priority=?,updated_at=?,version=version+1 "
                    "WHERE task_id=? AND state IN ('DONE','CANCELLED')",
                    (not_before or now, int(priority), now, task_id))

    def claim_task_queue(self, task_id: str, *, owner: str, lease_s: float = 120.0,
                         _tx: Optional[TxContext] = None) -> bool:
        now = self.clock.iso()
        until = c.iso_from_epoch(self.clock.epoch() + float(lease_s))
        with self._use_tx(_tx) as tx:
            cur = tx.execute(
                "UPDATE v3_task_queue SET state='CLAIMED',lease_owner=?,lease_until=?,"
                "updated_at=?,version=version+1 WHERE task_id=? AND state='QUEUED' "
                "AND (not_before='' OR not_before<=?)",
                (owner, until, now, task_id, now))
            return cur.rowcount == 1

    def update_task_queue(self, task_id: str, *, state: str, run_id: Optional[str] = None,
                          _tx: Optional[TxContext] = None) -> None:
        with self._use_tx(_tx) as tx:
            cur = tx.one("SELECT run_id FROM v3_task_queue WHERE task_id=?", (task_id,))
            rid = run_id if run_id is not None else (cur["run_id"] if cur else "")
            if cur is None:
                tx.execute(
                    "INSERT INTO v3_task_queue (task_id,state,run_id,priority,created_at,"
                    "updated_at,version) VALUES (?,?,?,0,?,?,1)",
                    (task_id, state, rid, self.clock.iso(), self.clock.iso()))
            else:
                tx.execute(
                    "UPDATE v3_task_queue SET state=?,lease_owner='',lease_until='',"
                    "run_id=?,updated_at=?,version=version+1 WHERE task_id=?",
                    (state, rid, self.clock.iso(), task_id))

    def list_task_queue(self, *, states: tuple = ("QUEUED",)) -> List[dict]:
        ph = ",".join("?" for _ in states)
        return self.read(
            f"SELECT q.*, t.state AS task_state FROM v3_task_queue q "
            f"JOIN v3_tasks t ON t.id=q.task_id WHERE q.state IN ({ph}) "
            f"ORDER BY q.priority ASC, q.created_at ASC", tuple(states))

    def upsert_auth_snapshot(self, snap_id: str, *, intent_id: str, intent_revision: int,
                             policy_version: int, mandate: c.Mandate,
                             scope: Optional[dict] = None, budget: Optional[dict] = None,
                             expires_at: str = "",
                             _tx: Optional[TxContext] = None) -> dict:
        now = self.clock.iso()
        mj = c.canonical_json(mandate.to_dict())
        dg = c.digest_json({"mandate": mandate.to_dict(), "intent_revision": intent_revision})
        with self._use_tx(_tx) as tx:
            tx.execute(
                "INSERT OR IGNORE INTO v3_auth_snapshots "
                "(id,intent_id,intent_revision,policy_version,mandate_json,scope_json,"
                "budget_json,expires_at,digest,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (snap_id, intent_id or "", int(intent_revision or 0), int(policy_version or 1),
                 mj, c.canonical_json(scope or {}), c.canonical_json(budget or {}),
                 expires_at or mandate.expires_at, dg, now))
        return self.read_one("SELECT * FROM v3_auth_snapshots WHERE id=?", (snap_id,))

    def record_tool_call(self, *, command_id: str, task_id: str, run_id: str, node_id: str,
                         tool: str, target: str, args_digest: str, state: str,
                         result: dict, _tx: Optional[TxContext] = None) -> None:
        now = self.clock.iso()
        with self._use_tx(_tx) as tx:
            tx.execute(
                "INSERT INTO v3_tool_calls (command_id,task_id,run_id,node_id,tool,target,"
                "args_digest,state,result_json,created_at,updated_at,version) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,1) "
                "ON CONFLICT(command_id) DO UPDATE SET state=excluded.state,"
                "result_json=excluded.result_json,updated_at=excluded.updated_at,"
                "version=v3_tool_calls.version+1",
                (command_id, task_id, run_id or "", node_id or "", tool, target or "",
                 args_digest, state, c.canonical_json(result)[:16000], now, now))

    def record_artifact(self, *, task_id: str, run_id: str, path: str, sha256: str,
                        size: int, _tx: Optional[TxContext] = None) -> dict:
        with self._use_tx(_tx) as tx:
            tx.execute(
                "INSERT OR IGNORE INTO v3_artifacts (id,task_id,run_id,path,sha256,bytes,created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (c.new_id(), task_id, run_id or "", path, sha256, int(size), self.clock.iso()))
        return self.read_one(
            "SELECT * FROM v3_artifacts WHERE task_id=? AND path=? AND sha256=?",
            (task_id, path, sha256))

    # ── 每日用量（预算跨重启不重置）──────────────────────────────────
    def daily_usage(self, *, day: str = "") -> dict:
        day = day or self.clock.iso()[:10]
        runs = self.read("SELECT COUNT(*) AS n FROM v3_runs WHERE created_at>=?", (day,))
        # 模型调用/tokens 由 Run budget_used_json 累加
        used_runs = self.read("SELECT budget_used_json FROM v3_runs WHERE created_at>=?", (day,))
        calls = 0
        tokens = 0
        for r in used_runs:
            try:
                u = json.loads(r["budget_used_json"] or "{}")
                calls += int(u.get("model_calls", 0))
                tokens += int(u.get("tokens", 0))
            except Exception:
                pass
        return {"day": day, "runs": int(runs[0]["n"]), "model_calls": calls, "tokens": tokens}

    # ── 任务级授权（G1.1 C）────────────────────────────────────────
    # 语义：**只做审计**。授权的可执行性由进程内注册表决定，
    # 进程重启后绝不从这里恢复任何可执行授权（见 rivulet.kernel.task_grants）。
    def save_task_grant(self, *, grant_id: str, task_id: str, run_id: str = "",
                        user_approval_id: str = "", scope: Optional[dict] = None,
                        created_at: str = "", expires_at: str = "",
                        revoked_at: str = "", policy_version: str = "",
                        status: str = "ACTIVE", _tx: Optional[TxContext] = None) -> dict:
        """写入/更新任务级授权（同 grant_id 幂等更新）；事务化。"""
        now = self.clock.iso()
        meta = c.canonical_json(scope or {})
        st = str(status or "ACTIVE").upper()
        with self._use_tx(_tx) as tx:
            cur = tx.one("SELECT grant_id FROM v3_task_grants WHERE grant_id=?", (grant_id,))
            if cur:
                tx.execute(
                    "UPDATE v3_task_grants SET task_id=?,run_id=?,user_approval_id=?,"
                    "scope_json=?,created_at=?,expires_at=?,revoked_at=?,policy_version=?,"
                    "status=?,updated_at=?,version=version+1 WHERE grant_id=?",
                    (task_id, run_id or "", user_approval_id or "", meta,
                     created_at or now, expires_at, revoked_at, policy_version,
                     st, now, grant_id))
            else:
                tx.execute(
                    "INSERT INTO v3_task_grants (grant_id,task_id,run_id,user_approval_id,"
                    "scope_json,created_at,expires_at,revoked_at,policy_version,status,"
                    "updated_at,version) VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
                    (grant_id, task_id, run_id or "", user_approval_id or "", meta,
                     created_at or now, expires_at, revoked_at, policy_version, st, now))
            tx.emit("task_grant.saved", task_id=task_id, grant_id=grant_id, status=st)
        return self.get_task_grant(grant_id)

    def get_task_grant(self, grant_id: str) -> Optional[dict]:
        return self.read_one("SELECT * FROM v3_task_grants WHERE grant_id=?", (grant_id,))

    def list_task_grants(self, *, task_id: str = "", run_id: str = "",
                         status: str = "", limit: int = 100) -> List[dict]:
        clauses: List[str] = []
        params: List[Any] = []
        if task_id:
            clauses.append("task_id=?")
            params.append(task_id)
        if run_id:
            clauses.append("run_id=?")
            params.append(run_id)
        if status:
            clauses.append("status=?")
            params.append(str(status).upper())
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = ("SELECT * FROM v3_task_grants" + where
               + " ORDER BY created_at LIMIT ?")
        return self.read(sql, (*params, max(1, min(500, int(limit)))))

    def revoke_task_grant(self, grant_id: str, *, revoked_at: str = "",
                          _tx: Optional[TxContext] = None) -> bool:
        """撤销任务级授权（幂等）。"""
        now = self.clock.iso()
        with self._use_tx(_tx) as tx:
            cur = tx.execute(
                "UPDATE v3_task_grants SET status='REVOKED',revoked_at=?,updated_at=?,"
                "version=version+1 WHERE grant_id=? AND status<>'REVOKED'",
                (revoked_at or now, now, grant_id))
            if cur.rowcount == 1:
                tx.emit("task_grant.revoked", grant_id=grant_id)
            return cur.rowcount == 1

    def expire_task_grants(self, *, now_iso: str = "",
                           _tx: Optional[TxContext] = None) -> int:
        """把到期授权标记为 EXPIRED（审计用；不恢复任何可执行授权）。"""
        now = now_iso or self.clock.iso()
        with self._use_tx(_tx) as tx:
            cur = tx.execute(
                "UPDATE v3_task_grants SET status='EXPIRED',updated_at=?,version=version+1 "
                "WHERE status='ACTIVE' AND expires_at!='' AND expires_at<=?",
                (now, now))
            return cur.rowcount
