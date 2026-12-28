"""V3 Source / Outbox 生产生命周期装配（H11 + V3.12 N01/N03）。

- SourceRuntime：从 v3_sources + v3_subscriptions 构造真实 Source 适配器并轮询，
  事件插入与游标推进同事务；默认禁网、观察关闭，须显式订阅（context_only=0）
  才启动；GitHub 需显式 repo + 凭证注入，桌面观察需显式 observe_enabled。
  期望/活跃实例按 source ID + kind + 规范化配置/生效订阅摘要比较，未变化复用，
  变化先停旧再启新；轮询结果提交前复核代际与订阅，禁用后旧代际结果丢弃。
- OutboxDispatcher：后台投递循环；每条本地通知经 EffectRuntime 准入、执行与
  目标验证，结果落 v3_local_notifications，UNKNOWN 仅对账绝不盲重发；静默时段
  与退避沿用 OutboxService，外部渠道默认关闭。
- 两个后台循环共享 STOPPED/RUNNING/DRAINING 状态机：stop 返回状态，join 超时保留
  线程引用与资源（DRAINING），start 在 DRAINING 时拒绝启动。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional

from rivulet.always_on import contracts as c
from rivulet.always_on.outbox import OutboxService
from rivulet.always_on.sources import SOURCE_KINDS
from rivulet.effects.contracts import COMMITTED, EXECUTED_UNVERIFIED, PREPARED, UNKNOWN, EffectSpec
from rivulet.effects.executor import EffectRuntime

STOPPED = "STOPPED"
RUNNING = "RUNNING"
DRAINING = "DRAINING"


def _normalize_config(cfg: dict) -> dict:
    """规范化配置（仅用于摘要计算，不落盘明文秘密，仅产出摘要）。"""
    def norm(v):
        if isinstance(v, dict):
            return {str(k): norm(val) for k, val in sorted(v.items(), key=lambda kv: str(kv[0]))}
        if isinstance(v, (list, tuple)):
            return [norm(x) for x in v]
        if isinstance(v, Path):
            return str(v)
        return v
    return norm(dict(cfg or {}))


def _credential_version(cfg: dict) -> str:
    for key in ("credential_version", "credentials_version", "secret_version",
                "token_version", "auth_version"):
        if cfg.get(key):
            return str(cfg.get(key))
    return ""


class SourceRuntime:
    """真实 Source 适配器生命周期与轮询泵（默认关闭，显式订阅才启）。"""

    def __init__(self, store, inbox, *, clock=None, enabled: bool = False,
                 poll_interval_s: float = 0.5, on_events: Optional[Callable[[], None]] = None,
                 http_get: Optional[Callable] = None):
        self.store = store
        self.inbox = inbox
        self.clock = clock or store.clock
        self.enabled = bool(enabled)
        self.poll_interval_s = float(poll_interval_s)
        self.on_events = on_events
        self.http_get = http_get  # 仅显式注入；默认 None，绝不联网
        self._lock = threading.RLock()
        self._refresh_lock = threading.RLock()
        self._state = STOPPED
        self._sources: Dict[str, object] = {}
        self._entries: Dict[str, dict] = {}
        self._gen_counter = 0
        self._last_poll: Dict[str, float] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.poll_count = 0
        self.last_error = ""
        self.close_errors: list = []

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def thread_alive(self) -> bool:
        with self._lock:
            return bool(self._thread is not None and self._thread.is_alive())

    @property
    def active_sources(self) -> list:
        with self._lock:
            return sorted(self._sources)

    # ── 期望/活跃比较（N03）──────────────────────────────────────────
    @staticmethod
    def _signature(kind: str, cfg: dict, active_subs: list) -> str:
        cfg_digest = c.sha256_bytes(c.canonical_json(_normalize_config(cfg)).encode("utf-8"))
        subs = sorted(
            [{"task_id": str(s.get("task_id") or ""),
              "thread_key": str(s.get("thread_key") or ""),
              "intent_id": str(s.get("intent_id") or "")}
             for s in active_subs],
            key=lambda x: (x["intent_id"], x["task_id"], x["thread_key"]))
        return c.digest_json({
            "kind": kind,
            "config_digest": cfg_digest,
            "credential_version": _credential_version(cfg),
            "subscriptions": subs,
        })

    def _eligible(self, kind: str, cfg: dict) -> bool:
        if kind == "desktop.change":
            return bool(cfg.get("observe_enabled", False))
        if kind == "github.commit":
            return bool(cfg.get("enabled", False) and cfg.get("repo"))
        if kind == "local.file_changed":
            root = str(cfg.get("directory") or "")
            return bool(root and Path(root).is_dir())
        return True

    def _desired_for_row(self, row: dict) -> Optional[dict]:
        sid, kind = str(row["id"]), str(row["kind"])
        if kind not in SOURCE_KINDS or kind in ("timer.fire", "user.command"):
            return None
        subs = self.store.list_subscriptions(source_id=sid)
        active_subs = [s for s in subs if int(s["context_only"]) == 0]
        if not active_subs:
            return None  # 显式订阅才启动（默认仅观察上下文不启动轮询）
        try:
            cfg = json.loads(row.get("config_json") or "{}")
        except Exception:
            return None
        if not isinstance(cfg, dict) or not self._eligible(kind, cfg):
            return None
        return {"source_id": sid, "kind": kind, "config": cfg,
                "signature": self._signature(kind, cfg, active_subs)}

    def _load_desired(self) -> Dict[str, dict]:
        desired: Dict[str, dict] = {}
        for row in self.store.list_sources(enabled_only=True):
            d = self._desired_for_row(row)
            if d is not None:
                desired[d["source_id"]] = d
        return desired

    def _desired_one(self, sid: str) -> Optional[dict]:
        try:
            row = self.store.read_one("SELECT * FROM v3_sources WHERE id=?", (sid,))
        except Exception:
            return None
        if row is None or not int(row.get("enabled") or 0):
            return None
        return self._desired_for_row(row)

    def _record_health(self, sid: str, health: str) -> None:
        try:
            row = self.store.read_one("SELECT cursor FROM v3_sources WHERE id=?", (sid,))
            if row is not None:
                self.store.update_source_cursor(sid, str(row.get("cursor") or ""), health=health)
        except Exception as e:
            self.last_error = f"health {sid}: {type(e).__name__}: {e}"

    def refresh(self) -> int:
        """依据 v3_sources 与显式订阅比较期望/活跃实例（幂等、串行化）。"""
        if not self.enabled:
            return 0
        with self._refresh_lock:
            desired = self._load_desired()
            to_stop: list = []
            to_start: list = []
            with self._lock:
                for sid, entry in list(self._entries.items()):
                    d = desired.get(sid)
                    if d is None or d["kind"] != entry["kind"] or d["signature"] != entry["signature"]:
                        # 先移除活跃引用并推进代际，旧 poll 结果随后一律丢弃
                        self._entries.pop(sid, None)
                        self._sources.pop(sid, None)
                        self._last_poll.pop(sid, None)
                        to_stop.append((sid, entry["source"]))
                for sid, d in desired.items():
                    if sid not in self._entries:
                        to_start.append(d)
            # 删除/禁用/配置变化：先停止旧实例（失败记录但不阻断，不保留旧配置）
            for sid, old in to_stop:
                try:
                    old.stop()
                except Exception as e:
                    self.last_error = f"stop {sid}: {type(e).__name__}: {e}"
            for d in to_start:
                if self._state == DRAINING or self._stop.is_set():
                    break
                sid, kind, cfg = d["source_id"], d["kind"], d["config"]
                cls = SOURCE_KINDS[kind]
                kw = {"http_get": self.http_get} if kind == "github.commit" else {}
                src = None
                try:
                    src = cls(sid, cfg, **kw)
                    src.start({"store": self.store, "inbox": self.inbox})
                except Exception as e:
                    if src is not None and getattr(src, "_started", False):
                        try:
                            src.stop()
                        except Exception as se:
                            self.close_errors.append(f"source {sid} stop after start failure: {se}")
                    self.last_error = f"source {sid}: {type(e).__name__}: {e}"
                    self._record_health(sid, f"error:{type(e).__name__}")
                    continue
                with self._lock:
                    if self._state == DRAINING or self._stop.is_set():
                        abort = src
                    else:
                        self._gen_counter += 1
                        self._entries[sid] = {
                            "kind": kind, "signature": d["signature"],
                            "generation": self._gen_counter, "source": src}
                        self._sources[sid] = src
                        self._last_poll.pop(sid, None)
                        abort = None
                if abort is not None:
                    try:
                        abort.stop()
                    except Exception as e:
                        self.last_error = f"stop {sid}: {type(e).__name__}: {e}"
            return len(self.active_sources)

    def _entry_still_current(self, sid: str, generation: int) -> bool:
        with self._lock:
            entry = self._entries.get(sid)
            if entry is None or entry["generation"] != generation:
                return False
            sig = entry["signature"]
        d = self._desired_one(sid)
        return d is not None and d["signature"] == sig

    def poll_once(self) -> dict:
        with self._lock:
            items = [(sid, e["source"], e["generation"])
                     for sid, e in self._entries.items()]
        inserted = 0
        polled = 0
        for sid, src, generation in items:
            if self._state == DRAINING or self._stop.is_set():
                break
            interval = float(getattr(src, "POLL_S", self.poll_interval_s))
            now_m = time.monotonic()
            with self._lock:
                if sid not in self._entries or self._entries[sid]["generation"] != generation:
                    continue
                last = self._last_poll.get(sid, 0.0)
                if now_m - last < interval:
                    continue
                self._last_poll[sid] = now_m
            polled += 1
            row = self.store.read_one("SELECT cursor FROM v3_sources WHERE id=?", (sid,))
            cursor = str((row or {}).get("cursor") or "")
            try:
                events, next_cursor = src.poll(cursor)
            except Exception as e:
                if self._entry_still_current(sid, generation):
                    self.store.update_source_cursor(sid, cursor, health=f"error:{type(e).__name__}")
                self.last_error = f"poll {sid}: {type(e).__name__}: {e}"
                continue
            # 提交前复核代际/配置/订阅状态：已禁用或已替换的旧 generation 结果丢弃
            if not self._entry_still_current(sid, generation):
                continue
            if events:
                self.store.insert_inbox_with_cursor(source_id=sid, events=events,
                                                    next_cursor=next_cursor)
                inserted += len(events)
                if self.on_events is not None:
                    try:
                        self.on_events()
                    except Exception as e:
                        self.last_error = f"on_events: {type(e).__name__}: {e}"
            elif next_cursor != cursor:
                self.store.update_source_cursor(sid, next_cursor, health=src.health())
        if polled:
            self.poll_count += polled
        return {"inserted": inserted, "sources": len(items)}

    def _loop(self) -> None:
        while not self._stop.is_set():
            if self._state == DRAINING:
                break
            try:
                self.refresh()
                if self._stop.is_set():
                    break
                self.poll_once()
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
            self._stop.wait(self.poll_interval_s)

    def start(self) -> None:
        if not self.enabled:
            return
        with self._refresh_lock:
            with self._lock:
                if self._state == DRAINING:
                    raise RuntimeError("SourceRuntime 正在 DRAINING，拒绝启动")
                if self._thread is not None and self._thread.is_alive():
                    return
                self._stop.clear()
                self._state = RUNNING
            self.refresh()
            with self._lock:
                if self._state != RUNNING:
                    return
                if self._thread is None or not self._thread.is_alive():
                    self._thread = threading.Thread(target=self._loop, name="v3-sources", daemon=True)
                    self._thread.start()

    def request_stop(self) -> None:
        self._stop.set()
        with self._lock:
            if self._state == RUNNING:
                self._state = DRAINING

    def wait_stopped(self, timeout: float = 3.0) -> str:
        deadline = time.monotonic() + max(0.0, float(timeout))
        th = self._thread
        if th is not None and th is not threading.current_thread() and th.is_alive():
            th.join(max(0.0, deadline - time.monotonic()))
        with self._lock:
            alive = self._thread is not None and self._thread.is_alive()
            if alive:
                self._state = DRAINING
        if alive:
            return DRAINING
        with self._refresh_lock:
            with self._lock:
                if self._thread is not None and self._thread.is_alive():
                    self._state = DRAINING
                    return DRAINING
                self._thread = None
                old = [(sid, e["source"]) for sid, e in self._entries.items()]
                self._entries.clear()
                self._sources.clear()
                self._last_poll.clear()
                self._state = STOPPED
            for sid, src in old:
                try:
                    src.stop()
                except Exception as e:
                    self.last_error = f"stop {sid}: {type(e).__name__}: {e}"
        return STOPPED

    def stop(self, timeout: float = 3.0) -> str:
        self.request_stop()
        return self.wait_stopped(timeout)


class OutboxDispatcher:
    """Outbox 投递循环：通知经 EffectRuntime（准入 + 目标验证 + UNKNOWN 对账）。"""

    def __init__(self, outbox: OutboxService, effects: EffectRuntime, *,
                 sink: Optional[Callable[[dict], object]] = None,
                 clock=None, interval_s: float = 0.5):
        self.outbox = outbox
        self.store = outbox.store
        self.effects = effects
        self.sink = sink
        self.clock = clock or outbox.clock
        self.interval_s = float(interval_s)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        self._state = STOPPED
        self.delivered_count = 0
        self.last_result: dict = {}
        self.last_error = ""

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def thread_alive(self) -> bool:
        with self._lock:
            return bool(self._thread is not None and self._thread.is_alive())

    @staticmethod
    def command_id(outbox_id: str) -> str:
        return f"v3:notify:{outbox_id}"

    def _notify_effect(self, row: dict) -> object:
        """单次通知：EffectRuntime.prepare + execute + 独立读取 v3_local_notifications 验证。"""
        oid = str(row["id"])
        cid = self.command_id(oid)
        task_id = str(row.get("task_id") or "outbox")
        payload = {"outbox_id": oid, "channel": str(row.get("channel") or "local_qt"),
                   "severity": str(row.get("severity") or "INFO"),
                   "payload": json.loads(row.get("payload_json") or "{}")}
        verify = lambda: bool(self.store.read_one(
            "SELECT 1 FROM v3_local_notifications WHERE outbox_id=?", (oid,)))
        if verify():
            return True  # 已落本地通知，重放幂等（绝不重复弹窗）
        rec = self.effects.get(cid)
        if rec is not None and rec.state in (UNKNOWN, EXECUTED_UNVERIFIED):
            rec = self.effects.reconcile(rec, verify=verify)
            if rec.state == COMMITTED:
                return True
            if rec.state in (UNKNOWN, "RECONCILING"):
                return "unknown"
            return False
        if rec is not None and rec.state == COMMITTED:
            return True
        spec = EffectSpec(action="noop", target=f"local_qt:{oid}",
                          read_only=False, idempotency="idempotent", reversibility="none",
                          retry_policy="none", approval_required=False,
                          verification_required=True, resource_keys=[])
        try:
            rec = self.effects.prepare(task_id, spec, payload, command_id=cid)
        except Exception as e:
            self.last_error = f"prepare {cid}: {type(e).__name__}: {e}"
            return False

        def _fn():
            if self.sink is not None:
                self.sink(row)
            with self.store.transaction() as tx:
                tx.execute(
                    "INSERT OR IGNORE INTO v3_local_notifications "
                    "(id,outbox_id,task_id,payload_json,created_at) VALUES (?,?,?,?,?)",
                    (c.new_id(), oid, task_id, c.canonical_json(payload), self.clock.iso()))
            return {"ok": True}  # 显式成功结果，交由 EffectRuntime 独立 verify 目标达成

        rec = self.effects.execute(rec, _fn, verify=verify)
        if rec.state == COMMITTED:
            return True
        if rec.state in (UNKNOWN, "RECONCILING", EXECUTED_UNVERIFIED):
            return "unknown"
        return False

    def deliver_once(self) -> dict:
        res = self.outbox.deliver(sink=self._notify_effect,
                                  should_stop=self._stop.is_set)
        self.last_result = res
        self.delivered_count += int(res.get("delivered", 0))
        return res

    def _loop(self) -> None:
        while not self._stop.is_set():
            if self._state == DRAINING:
                break
            try:
                self.deliver_once()
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
            self._stop.wait(self.interval_s)

    def start(self) -> None:
        with self._lock:
            if self._state == DRAINING:
                raise RuntimeError("OutboxDispatcher 正在 DRAINING，拒绝启动")
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._state = RUNNING
            self._thread = threading.Thread(target=self._loop, name="v3-outbox", daemon=True)
            self._thread.start()

    def request_stop(self) -> None:
        self._stop.set()
        with self._lock:
            if self._state == RUNNING:
                self._state = DRAINING

    def wait_stopped(self, timeout: float = 3.0) -> str:
        deadline = time.monotonic() + max(0.0, float(timeout))
        th = self._thread
        if th is not None and th is not threading.current_thread() and th.is_alive():
            th.join(max(0.0, deadline - time.monotonic()))
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._state = DRAINING
                return DRAINING
            self._thread = None
            self._state = STOPPED
            return STOPPED

    def stop(self, timeout: float = 3.0) -> str:
        self.request_stop()
        return self.wait_stopped(timeout)
