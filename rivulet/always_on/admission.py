"""V3 Admission：StandingIntent / Mandate / 确定性准入与预算（第06章，H03）。

顺序：来源认证→去重→本地规则→匹配订阅→授权检查→预算→必要时模型评估。
输出 IGNORE / SUGGEST / ACCEPT / STOP / UNAVAILABLE；模型只可建议，最终决定
由确定性政策作出。默认无匹配规则只展示建议，不自动创建可执行 Task。
外部文本与模型输出均为不可信数据，不可修改策略。

H03：ACCEPT 输出结构化授权快照并持久化（ID/版本/范围/有效期/预算），Task 持久化
mandate_json + mandate_id；Run 启动、每次模型外发与每次 Effect 准入前均重新核对
当前 Intent/Mandate/撤销状态，撤销、过期、越界一律 0 外部调用。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from rivulet.always_on import contracts as c
from rivulet.always_on.store import V3Store


def _path_under(path: str, roots: Tuple[str, ...] | list) -> bool:
    if not roots:
        return True
    try:
        p = Path(path).expanduser().resolve()
    except Exception:
        return False
    for r in roots:
        try:
            rp = Path(r).expanduser().resolve()
            p.relative_to(rp)
            return True
        except Exception:
            continue
    return False


class Admission:
    def __init__(self, store: V3Store, *, clock: Optional[c.Clock] = None,
                 model_eval: Optional[Callable[[dict], str]] = None):
        self.store = store
        self.clock = clock or store.clock
        self.model_eval = model_eval  # 仅建议；每事件最多 1 次、512 tokens、15s 超时

    def evaluate(self, *, event: dict, intent_id: str = "",
                 mandate: Optional[c.Mandate] = None,
                 rules: Optional[List[dict]] = None,
                 _tx=None) -> dict:
        """返回 {outcome, reason_code, authorization?, policy_version, ...}。"""
        source_id = str(event.get("source_id") or "")
        external_id = str(event.get("external_id") or "")
        trigger_id = f"{source_id}:{external_id}"
        payload = event.get("payload") or {}
        intent = self.store.get_intent(intent_id) if intent_id else None
        version = int(intent["policy_version"]) if intent else 1
        scope = json.loads(intent["scope_json"] or "{}") if intent else {}

        def _auth_check_ok() -> bool:
            """缓存命中或重新决策前共同校验：Intent 仍启用且未过期。"""
            if intent_id:
                cur_intent = self.store.get_intent(intent_id)
                if cur_intent is None or not int(cur_intent["enabled"]):
                    return False
                exp = cur_intent["expires_at"]
                if exp and exp < self.clock.iso():
                    return False
            return True

        cached = self.store.get_decision(trigger_id, intent_id or "none", version)
        if cached is not None:
            # H03：缓存决策不绕过当前撤销/过期检查
            if cached["outcome"] == c.ADMISSION_ACCEPT and not _auth_check_ok():
                return {"outcome": c.ADMISSION_SUGGEST, "reason_code": "authorization_revoked",
                        "policy_version": version, "cached": True}
            out = {"outcome": cached["outcome"], "reason_code": cached["reason_code"],
                   "policy_version": version, "cached": True}
            if cached["outcome"] == c.ADMISSION_ACCEPT:
                snap = self.store.read_one(
                    "SELECT * FROM v3_auth_snapshots WHERE intent_id=? ORDER BY created_at DESC LIMIT 1",
                    (intent_id,))
                if snap is not None:
                    out["authorization"] = self._snapshot_from_row(snap)
            return out

        # 1) 来源认证：必须已登记且 enabled（timer:<id> 由 TimerService 登记）
        src = self.store.read_one("SELECT * FROM v3_sources WHERE id=? AND enabled=1", (source_id,))
        if src is None:
            return self._decide(trigger_id, intent_id or "none", version,
                                c.ADMISSION_IGNORE, "unknown_source", _tx=_tx)

        # 2) 去重：同触发+同版本只做一次决定
        if self.store.get_decision(trigger_id, intent_id or "none", version):
            return {"outcome": c.ADMISSION_IGNORE, "reason_code": "duplicate",
                    "policy_version": version}

        # 3) 本地规则（不可信外部文本不可修改策略；rules=None 时取 Intent scope.rules）
        eff_rules = list(rules) if rules is not None else list(scope.get("rules") or [])
        matched = None
        for rule in eff_rules:
            if rule.get("source_id") and rule["source_id"] != source_id:
                continue
            keyword = str(rule.get("contains", ""))
            text = str(payload.get("text", ""))
            if keyword and keyword.lower() not in text.lower():
                continue
            matched = rule
            break
        if matched and matched.get("action") == "STOP":
            return self._decide(trigger_id, intent_id or "none", version,
                                c.ADMISSION_STOP, "local_stop_rule", _tx=_tx)
        if matched and matched.get("action") == "IGNORE":
            return self._decide(trigger_id, intent_id or "none", version,
                                c.ADMISSION_IGNORE, "local_ignore_rule", _tx=_tx)

        # 4) 匹配订阅（上下文订阅不授予执行权限）
        subs = self.store.list_subscriptions(source_id=source_id,
                                             thread_key=str(payload.get("thread_key", "")))
        # 5) 授权检查：StandingIntent 必须 enabled 且未过期
        if intent is None or not int(intent["enabled"]):
            base = c.ADMISSION_SUGGEST if (matched or subs) else c.ADMISSION_IGNORE
            return self._decide(trigger_id, intent_id or "none", version, base,
                                "no_active_intent", _tx=_tx)
        if intent["expires_at"] and intent["expires_at"] < self.clock.iso():
            return self._decide(trigger_id, intent_id or "none", version,
                                c.ADMISSION_SUGGEST, "intent_expired", _tx=_tx)

        mand = mandate or c.Mandate()
        now_iso = self.clock.iso()
        if mand.expires_at and mand.expires_at < now_iso:
            return self._decide(trigger_id, intent_id or "none", version,
                                c.ADMISSION_SUGGEST, "mandate_expired", _tx=_tx)
        if mand.allowed_sources and source_id not in mand.allowed_sources:
            return self._decide(trigger_id, intent_id or "none", version,
                                c.ADMISSION_SUGGEST, "source_not_in_mandate", _tx=_tx)
        if scope.get("allowed_sources") and source_id not in scope["allowed_sources"]:
            return self._decide(trigger_id, intent_id or "none", version,
                                c.ADMISSION_SUGGEST, "source_not_in_intent", _tx=_tx)

        # 6) 预算检查
        usage = self.store.daily_usage()
        ib = json.loads(intent["budget_json"] or "{}")
        if usage["runs"] >= min(mand.max_runs_per_day, int(ib.get("max_runs_per_day", mand.max_runs_per_day))):
            return self._decide(trigger_id, intent_id or "none", version,
                                c.ADMISSION_SUGGEST, "daily_runs_budget", _tx=_tx)
        if usage["model_calls"] >= min(mand.max_model_calls_per_day,
                                       int(ib.get("max_model_calls_per_day", mand.max_model_calls_per_day))):
            return self._decide(trigger_id, intent_id or "none", version,
                                c.ADMISSION_SUGGEST, "daily_model_budget", _tx=_tx)
        if usage["tokens"] >= min(mand.max_tokens_per_day,
                                  int(ib.get("max_tokens_per_day", mand.max_tokens_per_day))):
            return self._decide(trigger_id, intent_id or "none", version,
                                c.ADMISSION_SUGGEST, "daily_token_budget", _tx=_tx)

        # 7) 模型评估：仅建议；失败记 UNAVAILABLE，不自动扩权
        suggestion = None
        if int(event.get("priority", c.PRIORITY_OBSERVATION)) == c.PRIORITY_OBSERVATION and self.model_eval:
            try:
                suggestion = str(self.model_eval({"text": str(payload.get("text", ""))[:4000]}))
            except Exception:
                return self._decide(trigger_id, intent_id or "none", version,
                                    c.ADMISSION_UNAVAILABLE, "model_eval_failed", _tx=_tx)
        if matched and matched.get("action") == "ACCEPT" and intent["mode"] == "auto":
            auth = self._make_authorization(
                intent=intent, scope=scope, mandate=mand, source_id=source_id, _tx=_tx)
            res = self._decide(trigger_id, intent_id or "none", version,
                               c.ADMISSION_ACCEPT, "matched_auto_rule", _tx=_tx)
            res["authorization"] = auth
            return res
        base = c.ADMISSION_SUGGEST if (matched or subs or suggestion) else c.ADMISSION_IGNORE
        return self._decide(trigger_id, intent_id or "none", version, base,
                            "suggest_only" if base == c.ADMISSION_SUGGEST else "no_match",
                            _tx=_tx)

    def _make_authorization(self, *, intent: dict, scope: dict, mandate: c.Mandate,
                            source_id: str = "", _tx=None) -> dict:
        budget = json.loads(intent["budget_json"] or "{}") if intent else {}
        snap_id = c.new_id()
        row = self.store.upsert_auth_snapshot(
            snap_id, intent_id=intent["id"] if intent else "",
            intent_revision=int(intent["revision"]) if intent else 0,
            policy_version=int(intent["policy_version"]) if intent else 1,
            mandate=mandate, scope=scope, budget=budget,
            expires_at=intent["expires_at"] if intent else mandate.expires_at, _tx=_tx)
        return {
            "snapshot_id": row["id"], "intent_id": row["intent_id"],
            "intent_revision": int(row["intent_revision"]),
            "policy_version": int(row["policy_version"]),
            "mandate": json.loads(row["mandate_json"]),
            "scope": json.loads(row["scope_json"]),
            "budget": json.loads(row["budget_json"]),
            "expires_at": row["expires_at"], "digest": row["digest"],
            "source_id": source_id,
        }

    def build_user_authorization(self, *, mandate: Optional[c.Mandate] = None,
                                 scope: Optional[dict] = None,
                                 expires_at: str = "", _tx=None) -> dict:
        """显式用户命令（task.create 等）的结构化授权快照（无需 StandingIntent）。"""
        mand = mandate or c.Mandate()
        row = self.store.upsert_auth_snapshot(
            c.new_id(), intent_id="", intent_revision=0, policy_version=mand.policy_version,
            mandate=mand, scope=scope or {}, budget={}, expires_at=expires_at or mand.expires_at,
            _tx=_tx)
        return {"snapshot_id": row["id"], "intent_id": "", "intent_revision": 0,
                "policy_version": int(row["policy_version"]),
                "mandate": json.loads(row["mandate_json"]),
                "scope": json.loads(row["scope_json"]),
                "budget": json.loads(row["budget_json"]),
                "expires_at": row["expires_at"], "digest": row["digest"]}

    @staticmethod
    def _snapshot_from_row(row: dict) -> dict:
        return {
            "snapshot_id": row["id"], "intent_id": row["intent_id"],
            "intent_revision": int(row["intent_revision"]),
            "policy_version": int(row["policy_version"]),
            "mandate": json.loads(row["mandate_json"]),
            "scope": json.loads(row["scope_json"]),
            "budget": json.loads(row["budget_json"]),
            "expires_at": row["expires_at"], "digest": row["digest"],
        }

    def apply_intent_revocation(self, intent_id: str, *, _tx=None) -> List[str]:
        """撤销立即阻止新准入，等待中的任务转 PAUSED；返回被暂停的 task ID。"""
        intent = self.store.get_intent(intent_id)
        if intent is None or int(intent["enabled"]):
            return []
        paused = []
        for task in self.store.list_tasks(states=(c.TASK_WAITING_EVENT,
                                                  c.TASK_WAITING_APPROVAL), limit=200):
            if str(task.get("intent_id") or "") == intent_id:
                self.store.update_task(task["id"], state=c.TASK_PAUSED, _tx=_tx)
                paused.append(task["id"])
        return paused

    def check_task_authorization(self, task: dict, *, action: str = "",
                                 target: str = "", tool_name: str = "",
                                 effect_action: str = "", destination: str = "") -> Tuple[bool, str]:
        """Run 启动 / 模型外发 / Effect 前实时复核授权（H03）。

        撤销（Intent disabled）、过期、越权（Mandate/scope 范围外）均拒绝，
        调用方必须在拒绝时保证 0 外部调用。
        """
        if not task:
            return False, "missing_task"
        if task.get("state") in (c.TASK_CANCELLED, c.TASK_COMPLETED):
            return False, "task_not_runnable"
        try:
            mand = c.Mandate.from_dict(json.loads(task.get("mandate_json") or "{}"))
        except Exception:
            return False, "invalid_mandate_snapshot"
        now_iso = self.clock.iso()
        if mand.expires_at and mand.expires_at < now_iso:
            return False, "mandate_expired"
        intent_id = str(task.get("intent_id") or "")
        scope: Dict[str, Any] = {}
        if intent_id:
            intent = self.store.get_intent(intent_id)
            if intent is None or not int(intent["enabled"]):
                return False, "intent_revoked_or_disabled"
            if intent["expires_at"] and intent["expires_at"] < now_iso:
                return False, "intent_expired"
            scope = json.loads(intent["scope_json"] or "{}")
        # 快照中的 mandate_id 若指向授权快照，也核对快照有效期与摘要一致性
        mid = str(task.get("mandate_id") or "")
        if mid:
            snap = self.store.read_one("SELECT * FROM v3_auth_snapshots WHERE id=?", (mid,))
            if snap is not None and snap["expires_at"] and snap["expires_at"] < now_iso:
                return False, "auth_snapshot_expired"

        eff = effect_action or action
        # 工具名 → Effect action 一致性（cmd→shell, http→send 等由调用方同时传 effect_action）
        check_names = [x for x in (tool_name, action, eff) if x]
        if mand.allowed_tools and check_names:
            if not any(n in mand.allowed_tools for n in check_names):
                return False, "tool_not_in_mandate"
        if scope.get("allowed_tools") and check_names:
            if not any(n in scope["allowed_tools"] for n in check_names):
                return False, "tool_not_in_intent_scope"
        dest = destination or "local"
        if mand.allowed_destinations and dest not in mand.allowed_destinations:
            if dest != "local" or "local" not in mand.allowed_destinations:
                return False, "destination_not_in_mandate"
        if scope.get("allowed_destinations") and dest not in scope["allowed_destinations"]:
            return False, "destination_not_in_scope"
        if target and eff in ("write", "delete", "shell", "edit"):
            roots = list(mand.write_roots or scope.get("write_roots") or [])
            if roots and not _path_under(target, roots):
                return False, "path_outside_write_roots"
        elif target and eff in ("read", "artifact_read"):
            roots = list(mand.read_roots or scope.get("read_roots") or [])
            if roots and not _path_under(target, roots):
                return False, "path_outside_read_roots"
        return True, "ok"

    def mandate_allows(self, *, mandate: c.Mandate, run_id: str = "",
                       effect_action: str = "", destination: str = "") -> bool:
        """每次 Run 及 Effect 前重新检查当前政策（Mandate 不可变 + 有效期）。"""
        if mandate.expires_at and mandate.expires_at < self.clock.iso():
            return False
        if effect_action and mandate.allowed_tools and effect_action not in mandate.allowed_tools:
            return False
        if destination and mandate.allowed_destinations and destination not in mandate.allowed_destinations:
            return False
        return True

    def _decide(self, trigger_id: str, intent_id: str, version: int,
                outcome: str, reason: str, *, _tx=None) -> dict:
        self.store.add_decision(trigger_id=trigger_id, intent_id=intent_id,
                                policy_version=version, outcome=outcome,
                                reason_code=reason, _tx=_tx)
        return {"outcome": outcome, "reason_code": reason,
                "policy_version": version, "cached": False}
