"""SQLite WAL 事件日志：事件与本地状态更新同事务，唯一索引 event_id / (task_id, seq)。

- 投影记录已处理序号；断线按游标补齐，发现缺口请求快照；
- 队列溢出显式标记重同步（needs_resync），不静默丢弃终态；
- 日志脱敏：不记录 API 密钥、原始文件内容或敏感截图；
- 提供 Replay / Resume / Fork 三种恢复语义的元数据支持。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from rivulet.kernel.event_bus import Event

__all__ = ["Journal", "redact"]

_SENSITIVE_KEYS = ("api_key", "token", "secret", "password", "authorization", "credential")


def redact(obj: Any) -> Any:
    """递归脱敏：密钥/凭证类字段替换为 [REDACTED]。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if any(s in str(k).lower() for s in _SENSITIVE_KEYS):
                out[k] = "[REDACTED]"
            else:
                out[k] = redact(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [redact(x) for x in obj]
    return obj


class Journal:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        # 共享 bundle 管理的 Journal 禁止消费者直接 close()（C01），只能由
        # BundleLease 最后一个所有者通过 _force_close() 释放。
        self._managed = False
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                type TEXT NOT NULL,
                source TEXT NOT NULL,
                timestamp REAL NOT NULL,
                payload TEXT NOT NULL,
                schema_version INTEGER NOT NULL,
                UNIQUE(task_id, seq)
            );
            CREATE TABLE IF NOT EXISTS state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS projections (
                name TEXT NOT NULL,
                task_id TEXT NOT NULL,
                last_seq INTEGER NOT NULL,
                PRIMARY KEY (name, task_id)
            );
            CREATE TABLE IF NOT EXISTS commands (
                command_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                expected_version INTEGER NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS effects (
                command_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                spec_json TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                state TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                attempt INTEGER NOT NULL DEFAULT 0,
                version INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_effects_state ON effects(state);
            CREATE INDEX IF NOT EXISTS idx_effects_task ON effects(task_id);
        """)
        self._conn.commit()

    def append(self, ev: Event, *, state_updates: Optional[Dict[str, Any]] = None) -> bool:
        """事件与本地状态同事务写入；重复 event_id 或 (task_id, seq) 幂等返回 False。"""
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
                    (ev.event_id, ev.task_id, ev.seq, ev.type, ev.source,
                     ev.timestamp, json.dumps(redact(ev.payload), ensure_ascii=False),
                     ev.schema_version))
            except sqlite3.IntegrityError:
                return False
            for k, v in (state_updates or {}).items():
                self._conn.execute("INSERT OR REPLACE INTO state VALUES (?,?)",
                                   (k, json.dumps(redact(v), ensure_ascii=False)))
            self._conn.commit()
            return True

    def read(self, task_id: Optional[str] = None, after_seq: int = 0,
             limit: int = 1000) -> List[Event]:
        with self._lock:
            if task_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT ?",
                    (after_seq, limit)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM events WHERE task_id=? AND seq > ? ORDER BY seq LIMIT ?",
                    (task_id, after_seq, limit)).fetchall()
        return [Event(event_id=r[0], task_id=r[1], seq=r[2], type=r[3],
                      source=r[4], timestamp=r[5], payload=json.loads(r[6]),
                      schema_version=r[7]) for r in rows]

    def max_seq(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT MAX(seq) FROM events").fetchone()
        return int(row[0] or 0) if row else 0

    def read_recent(self, task_id: str, limit: int = 100) -> List[Event]:
        """Return the most recent events for one task in chronological order."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE task_id=? ORDER BY seq DESC LIMIT ?",
                (task_id, max(1, min(200, int(limit))))).fetchall()
        return [Event(event_id=r[0], task_id=r[1], seq=r[2], type=r[3],
                      source=r[4], timestamp=r[5], payload=json.loads(r[6]),
                      schema_version=r[7]) for r in reversed(rows)]

    def get_state(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_state(self, key: str, value: Any) -> None:
        """写入本地状态键（投影快照等）；不记录敏感原文。"""
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO state VALUES (?,?)",
                               (key, json.dumps(redact(value), ensure_ascii=False)))
            self._conn.commit()

    def projection_seq(self, name: str, task_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_seq FROM projections WHERE name=? AND task_id=?",
                (name, task_id)).fetchone()
        return int(row[0]) if row else 0

    def advance_projection(self, name: str, task_id: str, seq: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO projections VALUES (?,?,?)", (name, task_id, seq))
            self._conn.commit()

    def resume_cursor(self, task_id: str, client_last_seq: int) -> Tuple[List[Event], bool]:
        """按游标补齐；若游标之后存在缺口（首条 seq > client_last_seq+1）标记需快照。"""
        events = self.read(task_id, after_seq=client_last_seq)
        if not events:
            return [], False
        gap = events[0].seq > client_last_seq + 1
        return events, gap

    def record_command(self, command_id: str, task_id: str, payload_hash: str,
                       expected_version: int = 0) -> bool:
        """记录命令身份；同 ID 不同参数拒绝。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_hash FROM commands WHERE command_id=?", (command_id,)).fetchone()
            if row:
                return row[0] == payload_hash
            self._conn.execute(
                "INSERT INTO commands VALUES (?,?,?,?,?)",
                (command_id, task_id, payload_hash, expected_version, time.time()))
            self._conn.commit()
            return True

    # ── Effect 持久化状态机（A04 / A05 / R04 / R06）─────────────
    def register_effect(self, command_id: str, task_id: str, spec_json: str,
                        payload_hash: str, state: str = "PREPARED") -> bool:
        """命令身份登记与 PREPARED 状态同一事务落盘；重复 ID 返回 False。"""
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute(
                    "INSERT INTO commands (command_id, task_id, payload_hash, expected_version, created_at)"
                    " VALUES (?,?,?,?,?)", (command_id, task_id, payload_hash, 0, time.time()))
                now = time.time()
                self._conn.execute(
                    "INSERT INTO effects (command_id, task_id, spec_json, payload_hash, state,"
                    " evidence_json, created_at, updated_at, attempt, version)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (command_id, task_id, spec_json, payload_hash, state, "{}", now, now, 0, 0))
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                self._conn.rollback()
                return False

    def effect_get(self, command_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT command_id, task_id, spec_json, payload_hash, state, evidence_json,"
                " created_at, updated_at, attempt, version FROM effects WHERE command_id=?",
                (command_id,)).fetchone()
        return self._effect_row(row) if row else None

    @staticmethod
    def _effect_row(row) -> Dict[str, Any]:
        return {
            "command_id": row[0], "task_id": row[1],
            "spec_json": row[2], "payload_hash": row[3], "state": row[4],
            "evidence": json.loads(row[5] or "{}"),
            "created_at": row[6], "updated_at": row[7],
            "attempt": row[8], "version": row[9],
        }

    def effect_transition(self, command_id: str, states, dst: str,
                          evidence: Optional[Dict[str, Any]] = None, *,
                          attempt_delta: int = 0) -> Optional[Dict[str, Any]]:
        """带版本条件的原子状态转换；源状态不符返回 None（防止并发重复执行）。"""
        states = tuple(states) if isinstance(states, (list, tuple, set, frozenset)) else (states,)
        marks = ",".join("?" for _ in states)
        with self._lock:
            row = self._conn.execute(
                f"SELECT evidence_json, attempt FROM effects WHERE command_id=? AND state IN ({marks})",
                (command_id, *states)).fetchone()
            if row is None:
                return None
            ev = json.loads(row[0] or "{}")
            if evidence:
                ev.update(redact(evidence))
            self._conn.execute(
                "UPDATE effects SET state=?, evidence_json=?, updated_at=?,"
                " attempt=attempt+?, version=version+1 WHERE command_id=? AND state IN (" + marks + ")",
                (dst, json.dumps(ev, ensure_ascii=False), time.time(), attempt_delta,
                 command_id, *states))
            self._conn.commit()
            return self.effect_get(command_id)

    def effects_by_state(self, states) -> List[Dict[str, Any]]:
        states = tuple(states) if isinstance(states, (list, tuple, set, frozenset)) else (states,)
        marks = ",".join("?" for _ in states)
        with self._lock:
            rows = self._conn.execute(
                "SELECT command_id, task_id, spec_json, payload_hash, state, evidence_json,"
                " created_at, updated_at, attempt, version FROM effects WHERE state IN ("
                + marks + ") ORDER BY created_at", states).fetchall()
        return [self._effect_row(r) for r in rows]

    def recover_effects(self) -> int:
        """重启恢复：EXECUTING / VERIFYING 一律转 UNKNOWN，不推断外部失败。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE effects SET state='UNKNOWN', version=version+1, updated_at=?"
                " WHERE state IN ('EXECUTING','VERIFYING')", (time.time(),))
            self._conn.commit()
            return cur.rowcount

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def managed(self) -> bool:
        return bool(getattr(self, "_managed", False))

    def close(self) -> None:
        """关闭底层连接。

        共享 bundle 管理的 Journal 由引用计数租约持有，消费者直接 close()
        会破坏仍在运行的其他客户端（C01），因此明确拒绝；请释放 BundleLease。
        """
        if self.managed:
            raise RuntimeError(
                "共享 Journal 由 BundleLease 管理，禁止消费者直接 close()；请释放租约")
        self._force_close()

    def _force_close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.close()
            except Exception:
                pass
