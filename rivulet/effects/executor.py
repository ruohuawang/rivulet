"""Effect Runtime（V2.1 A01–A05 + V2.2 B01–B03）：统一门禁、持久化状态机、逻辑身份与取消边界。

- 未知 action 默认拒绝，执行前重新校验（A02 / R05）；
- 权限 check 纯查询，reserve/consume 在获取资源锁之后、外部调用之前原子执行（A03 / R02）；
- EffectRecord 状态全程持久化，崩溃后 EXECUTING/VERIFYING → UNKNOWN，不盲目重试（A04 / R06）；
- 逻辑身份与 payload_hash 分离，frame_id 仅作前置条件与参数，不作重试身份（B02）；
- 任务作用域 CancelToken 贯穿锁等待、审批等待与调用准入点，取消确认后底层调用 0（B03）；
- ToolResult 显式映射执行结果，失败/拒绝/不确定绝不落盘 COMMITTED（B01）。
"""
from __future__ import annotations

import hashlib
import json
import threading
from typing import Callable, Optional

from rivulet.effects.cancel import CancelToken, EffectCancelled
from rivulet.effects.contracts import (
    ALL_KNOWN_ACTIONS, CANCELLED, COMMITTED, DENIED, EXECUTING,
    EXECUTED_UNVERIFIED, FAILED, PREPARED, RECONCILING, UNKNOWN, VERIFYING,
    EffectRecord, EffectSpec,
)
from rivulet.effects.resource_lock import ResourceLock
from rivulet.effects.results import (
    FAILED as RESULT_FAILED, PARTIAL, REJECTED, SUCCESS, UNKNOWN as RESULT_UNKNOWN,
    ToolResult, tool_result_from, tri_value,
)
from rivulet.kernel.journal import Journal
from rivulet.kernel.permissions import (
    ALLOW, PermissionPolicy, PermissionRequest,
)


class EffectDenied(RuntimeError):
    pass


class EffectRuntime:
    def __init__(self, journal: Journal, permissions: PermissionPolicy,
                 locks: Optional[ResourceLock] = None, *, recover: bool = True):
        self.journal = journal
        self.permissions = permissions
        # 共享资源锁：同一 Journal/工作区的所有入口复用同一把锁，避免并发桌面控制失控（B07）
        self.locks = locks or ResourceLock()
        self._lock = threading.RLock()
        self._records: dict = {}
        self._recovery_done = False
        if recover:
            self.recover()

    def recover(self) -> int:
        """仅由独占运行时租约的启动者调用；把 EXECUTING/VERIFYING 转 UNKNOWN（B07）。"""
        n = self.journal.recover_effects()
        self._recovery_done = True
        return n

    def _payload_hash(self, spec: EffectSpec, payload: dict) -> str:
        raw = json.dumps({"spec": spec.__dict__, "payload": payload},
                         ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _stable_command_id(task_id: str, logical_step_id: str = "",
                           effect_index: int = 0, action: str = "") -> str:
        """确定性逻辑身份：task_id + logical_step_id + effect_index + action。

        与 payload_hash 分离；frame_id 只是前置条件/参数，不进入身份（B02）。
        """
        raw = f"{task_id}|{logical_step_id}|{effect_index}|{action}"
        return "cmd-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]

    def _request(self, spec: EffectSpec, task_id: str, command_id: str,
                 payload_hash: str, approval_id: str = "") -> PermissionRequest:
        return PermissionRequest(
            action=spec.action, target=spec.target, task_id=task_id,
            command_id=command_id, payload_hash=payload_hash,
            approval_id=approval_id,
        )

    def _record_from_row(self, row: dict) -> EffectRecord:
        spec = EffectSpec(**json.loads(row["spec_json"]))
        rec = EffectRecord(
            command_id=row["command_id"], task_id=row["task_id"], spec=spec,
            state=row["state"], payload_hash=row["payload_hash"],
            version=row["version"], attempt=row["attempt"],
            evidence=json.dumps(row["evidence"], ensure_ascii=False),
        )
        with self._lock:
            self._records[rec.command_id] = rec
        return rec

    def _sync(self, rec: EffectRecord) -> EffectRecord:
        row = self.journal.effect_get(rec.command_id)
        if row is not None:
            rec.state = row["state"]
            rec.version = row["version"]
            rec.attempt = row["attempt"]
            rec.evidence = json.dumps(row["evidence"], ensure_ascii=False)
        return rec

    def _transition(self, rec: EffectRecord, src, dst: str,
                    evidence: Optional[dict] = None, *, attempt_delta: int = 0) -> EffectRecord:
        row = self.journal.effect_transition(rec.command_id, src, dst, evidence,
                                             attempt_delta=attempt_delta)
        if row is not None:
            rec.state = row["state"]
            rec.version = row["version"]
            rec.attempt = row["attempt"]
            rec.evidence = json.dumps(row["evidence"], ensure_ascii=False)
        return rec

    def prepare(self, task_id: str, spec: EffectSpec, payload: Optional[dict] = None,
                command_id: Optional[str] = None, *, approval_id: str = "",
                logical_step_id: str = "", effect_index: int = 0) -> EffectRecord:
        """幂等准备：未知 action 默认拒绝；同 ID 不同参数拒绝；纯查询权限；落盘 PREPARED。"""
        payload = dict(payload or {})
        ph = self._payload_hash(spec, payload)
        cid = command_id or self._stable_command_id(
            task_id, logical_step_id, effect_index, spec.action)
        if spec.action not in ALL_KNOWN_ACTIONS:
            raise EffectDenied(f"未知操作默认拒绝: {spec.action}")
        with self._lock:
            existing = self.journal.effect_get(cid)
            if existing is not None:
                # 通过公开事务 API 校验参数冲突，禁止直接访问 journal._conn（B02）
                if existing["payload_hash"] != ph:
                    raise EffectDenied(f"命令身份参数冲突: {cid}")
                return self._record_from_row(existing)
            dec = self.permissions.check(self._request(spec, task_id, cid, ph, approval_id))
            if dec.effect != ALLOW:
                raise EffectDenied(f"权限未通过: {dec.reason} ({dec.effect})")
            if approval_id and dec.approval_id and dec.approval_id != approval_id:
                raise EffectDenied("授权身份不匹配")
            spec_json = json.dumps(spec.__dict__, ensure_ascii=False, sort_keys=True)
            if not self.journal.register_effect(cid, task_id, spec_json, ph):
                row = self.journal.effect_get(cid)
                if row is not None:
                    if row["payload_hash"] != ph:
                        raise EffectDenied(f"命令身份参数冲突: {cid}")
                    return self._record_from_row(row)
                raise EffectDenied(f"命令登记失败: {cid}")
            rec = EffectRecord(command_id=cid, task_id=task_id, spec=spec,
                               state=PREPARED, payload_hash=ph, version=0)
            self._records[cid] = rec
            return rec

    def execute(self, rec: EffectRecord, fn: Callable[[], object],
                verify: Optional[Callable[[], bool]] = None,
                owner: Optional[str] = None, *,
                cancel_token: Optional[CancelToken] = None) -> EffectRecord:
        """执行并验证外部效应；ToolResult 显式映射状态，失败/拒绝/不确定绝不标 COMMITTED。"""
        spec = rec.spec
        owner = owner or rec.command_id
        if spec.action not in ALL_KNOWN_ACTIONS:
            return self._transition(rec, (PREPARED, EXECUTING), DENIED,
                                    {"reason": "未知操作默认拒绝"})
        # 线性化边界 1：声明 EXECUTING 前取消检查
        if cancel_token is not None and cancel_token.cancelled:
            return self._transition(rec, PREPARED, CANCELLED, {"reason": "执行前已取消"})
        if self.journal.effect_transition(rec.command_id, (PREPARED,), EXECUTING,
                                          attempt_delta=1) is None:
            return self._sync(rec)
        reservation = None
        try:
            ctx = (self.locks.guard(spec.resource_keys, owner, cancel_token=cancel_token)
                   if spec.resource_keys else _NullContext())
            with ctx:
                # 线性化边界 2：锁等待后、权限与消费前复核取消
                if cancel_token is not None:
                    cancel_token.check()
                req = self._request(spec, rec.task_id, rec.command_id, rec.payload_hash)
                dec = self.permissions.check(req)
                if dec.effect != ALLOW:
                    return self._transition(rec, EXECUTING, DENIED,
                                            {"reason": dec.reason or "执行前权限失效"})
                reservation = self.permissions.reserve(req)
                if reservation is None:
                    return self._transition(rec, EXECUTING, DENIED,
                                            {"reason": "授权已撤销、过期或被并发保留"})
                # 线性化边界 3：原子准入（C02）——同一把锁下判定取消并登记在途动作，
                # 消除「最终检查」与「外部调用」之间的 TOCTOU 窗口；取消后新准入为 0。
                admission = None
                if cancel_token is not None:
                    try:
                        admission = cancel_token.admit()
                    except EffectCancelled:
                        self.permissions.release_reservation(reservation)
                        reservation = None
                        return self._transition(rec, EXECUTING, CANCELLED,
                                                {"reason": "准入前已取消"})
                # 授权消费与准入协调：未消费成功则退出准入并拒绝，未准入的 reservation 已释放
                if not self.permissions.consume(reservation):
                    if admission is not None:
                        admission.finish()
                    reservation = None
                    return self._transition(rec, EXECUTING, DENIED,
                                            {"reason": "授权已撤销、过期或被并发消费"})
                reservation = None
                # 线性化边界 4：已准入的动作受取消确认保护（confirm_cancel 等待退出），
                # 在途结果如实记录；不可中断操作不得宣称已撤销。
                try:
                    result = fn()
                finally:
                    if admission is not None:
                        admission.finish()
                tr = tool_result_from(result)
                if tr.status != SUCCESS:
                    if tr.status == REJECTED:
                        return self._transition(rec, EXECUTING, DENIED,
                                                {"reason": tr.evidence or "底层拒绝执行",
                                                 "execution": tr.status})
                    if tr.status == RESULT_FAILED:
                        return self._transition(rec, EXECUTING, FAILED,
                                                {"reason": tr.evidence or "底层执行失败",
                                                 "execution": tr.status})
                    if tr.status == PARTIAL:
                        # 部分成功：执行已发生但目标未验证，进入 EXECUTED_UNVERIFIED
                        return self._transition(rec, EXECUTING, EXECUTED_UNVERIFIED,
                                                {"reason": tr.evidence or "部分成功，目标未验证",
                                                 "execution": tr.status,
                                                 "goal": "UNVERIFIED"})
                    return self._transition(rec, EXECUTING, UNKNOWN,
                                            {"reason": tr.evidence or "结果未知，不盲目重试",
                                             "execution": tr.status})

                # 区分「执行成功」与「目标达成」：执行成功 ≠ 目标达成（C04）
                if verify is not None:
                    self._transition(rec, EXECUTING, VERIFYING)
                    try:
                        v = verify()
                    except Exception as e:
                        return self._transition(rec, VERIFYING, UNKNOWN,
                                                {"error": f"{type(e).__name__}: {e}",
                                                 "reason": "验证失败，无法判断目标是否达成",
                                                 "execution": SUCCESS, "goal": "UNKNOWN"})
                    tv = tri_value(v)
                    if tv is True:
                        return self._transition(rec, VERIFYING, COMMITTED,
                                                {"reason": "已验证目标达成",
                                                 "execution": SUCCESS, "goal": "ACHIEVED"})
                    if tv is False:
                        return self._transition(rec, VERIFYING, FAILED,
                                                {"reason": "明确未达成目标",
                                                 "execution": SUCCESS, "goal": "NOT_ACHIEVED"})
                    return self._transition(rec, VERIFYING, UNKNOWN,
                                            {"reason": "验证结果无法判断目标是否达成",
                                             "execution": SUCCESS, "goal": "UNKNOWN"})
                if spec.verification_required:
                    # 验证要求但缺少 verifier：不冒充 COMMITTED，进入 EXECUTED_UNVERIFIED
                    return self._transition(rec, EXECUTING, EXECUTED_UNVERIFIED,
                                            {"reason": "执行成功但缺少验证器，目标未验证",
                                             "execution": SUCCESS, "goal": "UNVERIFIED"})
                return self._transition(rec, EXECUTING, COMMITTED,
                                        {"reason": tr.evidence or "执行成功（未验证目标达成）",
                                         "execution": SUCCESS, "goal": "UNVERIFIED"})
        except EffectCancelled as e:
            if reservation is not None:
                self.permissions.release_reservation(reservation)
            return self._transition(rec, EXECUTING, CANCELLED, {"reason": str(e)})
        except Exception as e:
            if reservation is not None:
                self.permissions.release_reservation(reservation)
            return self._transition(rec, (EXECUTING, VERIFYING), UNKNOWN,
                                    {"error": f"{type(e).__name__}: {e}",
                                     "reason": "执行异常，未确认结果"})

    def reconcile(self, rec: EffectRecord, verify: Callable[[], object]) -> EffectRecord:
        """对 UNKNOWN / EXECUTED_UNVERIFIED 效应重新观察核实，绝不重复执行（C04）。

        三值结果：True=已达成 → COMMITTED；False=明确未达成 → FAILED；
        None/异常=无法判断 → UNKNOWN（观察失败不得当作未执行）。
        仅一个并发领取者能从 UNKNOWN / EXECUTED_UNVERIFIED 原子转入 RECONCILING。
        """
        if self.journal.effect_transition(rec.command_id,
                                          (UNKNOWN, EXECUTED_UNVERIFIED),
                                          RECONCILING) is None:
            return self._sync(rec)
        try:
            tv = tri_value(verify())
        except Exception as e:
            return self._transition(rec, RECONCILING, UNKNOWN,
                                    {"error": f"{type(e).__name__}: {e}",
                                     "reason": "重新观察失败，无法判断"})
        if tv is True:
            return self._transition(rec, RECONCILING, COMMITTED,
                                    {"reason": "重新观察已核实目标达成", "goal": "ACHIEVED"})
        if tv is False:
            return self._transition(rec, RECONCILING, FAILED,
                                    {"reason": "重新观察确认未达成", "goal": "NOT_ACHIEVED"})
        return self._transition(rec, RECONCILING, UNKNOWN,
                                {"reason": "重新观察无法判断", "goal": "UNKNOWN"})

    def cancel(self, command_id: str, reason: str = "cancelled") -> Optional[EffectRecord]:
        rec = self.get(command_id)
        if rec is None or rec.state != PREPARED:
            return rec
        return self._transition(rec, PREPARED, CANCELLED, {"reason": reason})

    def deny(self, command_id: str, reason: str = "denied") -> Optional[EffectRecord]:
        rec = self.get(command_id)
        if rec is None or rec.state != PREPARED:
            return rec
        return self._transition(rec, PREPARED, DENIED, {"reason": reason})

    def get(self, command_id: str) -> Optional[EffectRecord]:
        with self._lock:
            rec = self._records.get(command_id)
            if rec is not None:
                return self._sync(rec)
        row = self.journal.effect_get(command_id)
        return self._record_from_row(row) if row is not None else None


class _NullContext:
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
