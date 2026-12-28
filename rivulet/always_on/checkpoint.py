"""V3 Checkpoint：运行挂起与恢复检查点（第04/06章）。

检查点 + Run SUSPENDED + Task WAITING 原子提交；恢复先 reconcile Effect，
未知不盲重试，再从 checkpoint 创建新 Run。
"""
from __future__ import annotations

import json
from typing import Optional

from rivulet.always_on import contracts as c
from rivulet.always_on.store import V3Store


class CheckpointService:
    def __init__(self, store: V3Store):
        self.store = store

    def suspend(self, *, task_id: str, run_id: str, next_step: str,
                state: dict, artifact_refs: Optional[list] = None,
                waiting: str = c.TASK_WAITING_APPROVAL,
                _tx=None) -> dict:
        """检查点 + Run SUSPENDED + Task WAITING 同事务（第04章事务边界）。"""
        run = self.store.get_run(run_id)
        if run is None or run["task_id"] != task_id:
            raise c.ValidationError(f"run {run_id} 不属于 task {task_id}")
        now = self.store.clock.iso()
        cp_id = c.new_id()
        state = dict(state or {})
        state.setdefault("created_at", now)  # 审批新鲜度判定需要挂起时刻
        payload = {"task_id": task_id, "run_id": run_id,
                   "next_step": next_step, "state": state,
                   "artifact_refs": list(artifact_refs or [])}
        dg = c.digest_json(payload)
        with self.store._use_tx(_tx) as tx:
            tx.execute(
                "INSERT INTO v3_checkpoints (id,task_id,run_id,next_step,state_json,"
                "artifact_refs_json,digest,created_at,updated_at,version) "
                "VALUES (?,?,?,?,?,?,?,?,?,1)",
                (cp_id, task_id, run_id, next_step, c.canonical_json(state),
                 c.canonical_json(payload["artifact_refs"]), dg, now, now))
            tx.execute(
                "UPDATE v3_runs SET state='SUSPENDED',outcome='suspended',ended_at=?,"
                "updated_at=?,version=version+1 WHERE id=?",
                (now, now, run_id))
            tx.execute(
                "UPDATE v3_tasks SET state=?,checkpoint_id=?,updated_at=?,version=version+1 "
                "WHERE id=? AND state NOT IN ('COMPLETED','FAILED','CANCELLED')",
                (waiting, cp_id, now, task_id))
            tx.emit("task.suspended", task_id=task_id, run_id=run_id,
                    checkpoint_id=cp_id, digest=dg)
        return self.store.get_checkpoint(cp_id)

    def resume(self, *, task_id: str, provider_snapshot: Optional[dict] = None,
               _tx=None) -> dict:
        """从 checkpoint 创建新 Run；旧 Run 保持 SUSPENDED，不盲重试未知 Effect。"""
        cp = self.store.latest_checkpoint(task_id)
        if cp is None:
            raise c.ValidationError(f"task {task_id} 无检查点")
        task = self.store.get_task(task_id)
        if task is None:
            raise c.ValidationError(f"未知 task: {task_id}")
        with self.store._use_tx(_tx) as tx:
            # 关闭任何残留非终态 Run，避免唯一活跃 Run 索引阻塞恢复
            tx.execute(
                "UPDATE v3_runs SET state='SUSPENDED',ended_at=?,updated_at=?,version=version+1 "
                "WHERE task_id=? AND state IN ('CREATED','RUNNING')",
                (self.store.clock.iso(), self.store.clock.iso(), task_id))
            row = tx.one("SELECT COALESCE(MAX(ordinal),0) AS m FROM v3_runs WHERE task_id=?", (task_id,))
            ordinal = int(row["m"]) + 1
            rid = c.new_id()
            now = self.store.clock.iso()
            tx.execute(
                "INSERT INTO v3_runs (id,task_id,ordinal,trigger_id,state,"
                "provider_snapshot_json,budget_json,budget_used_json,started_at,ended_at,"
                "outcome,created_at,updated_at,version) VALUES (?,?,?,?,'CREATED',?,?,'{}','','','',?,?,1)",
                (rid, task_id, ordinal, f"resume:{cp['id']}",
                 c.canonical_json(provider_snapshot or {}),
                 c.canonical_json(c.Budget().to_dict()), now, now))
            tx.execute(
                "UPDATE v3_tasks SET state='RUNNING',updated_at=?,version=version+1 WHERE id=?",
                (now, task_id))
            tx.emit("task.resumed", task_id=task_id, run_id=rid, checkpoint_id=cp["id"])
        return self.store.get_run(rid)
