"""V3 Workflow 定义、校验、发布、执行与恢复（第10章，V324–V326）。

WorkflowDefinition 独立于观察图；发布冻结 revision 和 digest，运行时不受草稿修改影响。
调度按拓扑序、同层按 node_id 排序，Workflow 内串行执行；边级 ACTIVE/INACTIVE/UNRESOLVED 传播，
未选节点持久化 SKIPPED；汇合等待未决边；审批记录绑定任务/版本/载荷并一次性消费；
每节点 checkpoint，重启从未完成节点恢复，稳定 command_id 由
task_id+node_id+logical_effect_index 派生。
"""
from __future__ import annotations

import json
import threading
from typing import Callable, Dict, List, Optional, Set

from rivulet.always_on import contracts as c
from rivulet.always_on.store import V3Store

EXECUTABLE_NODES = frozenset({"trigger.manual", "trigger.timer", "agent.run",
                              "tool.call", "condition", "approval", "artifact.output"})
PORT_TYPES = frozenset({"string", "number", "bool", "json", "artifact", "control"})
CONDITION_OPS = frozenset({"eq", "ne", "gt", "gte", "lt", "lte", "exists"})
MAX_NODES = 100
MAX_EDGES = 200
DEFAULT_REGISTERED_TOOLS = frozenset({"read", "write", "cmd", "http", "artifact.read"})


class WorkflowError(c.ValidationError):
    pass


def _eval_condition(op: str, left, right) -> bool:
    if op == "exists":
        return left is not None
    if op == "eq":
        return left == right
    if op == "ne":
        return left != right
    try:
        a, b = float(left), float(right)
    except (TypeError, ValueError):
        return False
    return {"gt": a > b, "gte": a >= b, "lt": a < b, "lte": a <= b}.get(op, False)


def validate_definition(defn: dict, *, registered_tools: Optional[Set[str]] = None) -> str:
    """校验单入口、DAG、端口类型兼容、无孤立执行节点、合法工具/条件；返回冻结 digest。"""
    if not isinstance(defn, dict):
        raise WorkflowError("definition must be object")
    nodes = list(defn.get("nodes") or [])
    edges = list(defn.get("edges") or [])
    if not nodes or len(nodes) > MAX_NODES:
        raise WorkflowError("节点数须在 1–100 之间")
    if len(edges) > MAX_EDGES:
        raise WorkflowError("边数不得超过 200")
    ids = [str(n.get("id") or "") for n in nodes]
    if len(set(ids)) != len(ids):
        raise WorkflowError("节点 ID 重复")
    id_set = set(ids)
    by_id = {str(n["id"]): n for n in nodes}
    tools = set(registered_tools or DEFAULT_REGISTERED_TOOLS)

    triggers = [n for n in nodes if str(n.get("type", "")).startswith("trigger.")]
    if len(triggers) != 1:
        raise WorkflowError("Workflow 必须有且仅有一个入口 trigger")

    indeg = {i: 0 for i in ids}
    adj = {i: [] for i in ids}
    port_out: Dict[str, str] = {}
    port_in: Dict[str, str] = {}
    for n in nodes:
        nt = str(n.get("type") or "")
        if nt != "note" and nt not in EXECUTABLE_NODES:
            raise WorkflowError(f"非法可执行节点类型: {nt}")
        if nt == "tool.call":
            tool = str((n.get("params") or {}).get("tool") or "")
            if tool not in tools:
                raise WorkflowError(f"非法工具: {tool}")
        if nt == "condition":
            op = str((n.get("params") or {}).get("op") or "")
            if op not in CONDITION_OPS:
                raise WorkflowError(f"非法条件操作: {op}")
        for p in (n.get("outputs") or []):
            if isinstance(p, dict) and str(p.get("type") or "") not in PORT_TYPES:
                raise WorkflowError(f"非法输出端口类型: {p.get('type')}")
        for p in (n.get("inputs") or []):
            if isinstance(p, dict) and str(p.get("type") or "") not in PORT_TYPES:
                raise WorkflowError(f"非法输入端口类型: {p.get('type')}")
    for e in edges:
        s, t = str(e.get("source") or ""), str(e.get("target") or "")
        if s not in id_set or t not in id_set:
            raise WorkflowError(f"边引用未知节点: {s}->{t}")
        if str(by_id[s].get("type")) == "note" or str(by_id[t].get("type")) == "note":
            continue
        # 端口类型兼容校验
        st = str(e.get("source_type") or "")
        tt = str(e.get("target_type") or "")
        if st and tt:
            if st not in PORT_TYPES or tt not in PORT_TYPES or st != tt:
                raise WorkflowError(f"端口类型不匹配: {st}->{tt}")
        elif st and st not in PORT_TYPES:
            raise WorkflowError(f"非法端口类型: {st}")
        elif tt and tt not in PORT_TYPES:
            raise WorkflowError(f"非法端口类型: {tt}")
        adj[s].append(t)
        indeg[t] += 1

    # 拓扑排序检测环
    queue = sorted([i for i, d in indeg.items() if d == 0])
    visited = 0
    while queue:
        n = queue.pop(0)
        visited += 1
        for m in sorted(adj[n]):
            indeg[m] -= 1
            if indeg[m] == 0:
                queue.append(m)
    if visited != len(ids):
        raise WorkflowError("Workflow 必须为 DAG，检测到环")

    # 无孤立执行节点：每个非 trigger 可执行节点须从唯一入口可达
    trigger_id = str(triggers[0]["id"])
    reach: Set[str] = {trigger_id}
    stack = [trigger_id]
    while stack:
        cur = stack.pop()
        for nxt in adj.get(cur, []):
            if nxt not in reach:
                reach.add(nxt)
                stack.append(nxt)
    for n in nodes:
        if str(n["type"]) != "note" and str(n["id"]) not in reach:
            raise WorkflowError(f"孤立执行节点: {n['id']}")
    return c.digest_json(defn)


def topological_layers(defn: dict) -> List[List[str]]:
    """按拓扑序分层，同层按 node_id 排序。"""
    nodes = list(defn.get("nodes") or [])
    edges = list(defn.get("edges") or [])
    ids = sorted(str(n["id"]) for n in nodes)
    id_set = set(ids)
    by_id = {str(n["id"]): n for n in nodes}
    indeg = {i: 0 for i in ids}
    adj = {i: [] for i in ids}
    for e in edges:
        s, t = str(e.get("source") or ""), str(e.get("target") or "")
        if s in id_set and t in id_set and by_id[s].get("type") != "note" and by_id[t].get("type") != "note":
            adj[s].append(t)
            indeg[t] += 1
    layers: List[List[str]] = []
    remaining = set(ids)
    while remaining:
        layer = sorted(i for i in remaining if indeg[i] == 0)
        if not layer:
            break
        layers.append(layer)
        remaining -= set(layer)
        for i in layer:
            for j in adj[i]:
                indeg[j] -= 1
    return layers


class WorkflowService:
    """冻结定义驱动的 Workflow 执行与恢复（H04/H05/H06）。"""

    _UNBOUND_INPUTS = c.digest_json({"__v3_unbound_inputs__": True})

    def __init__(self, store: V3Store, *, registered_tools: Optional[Set[str]] = None,
                 executor: Optional[Callable[[dict], dict]] = None,
                 approval_timeout_s: float = 600.0, reconciler=None,
                 admission=None):
        self.store = store
        self.registered_tools = registered_tools
        self.executor = executor
        self.approval_timeout_s = float(approval_timeout_s)
        self.reconciler = reconciler
        self.admission = admission
        self._run_locks_guard = threading.Lock()
        self._run_locks: Dict[str, threading.RLock] = {}

    def save_draft(self, *, workflow_id: str, name: str, definition: dict,
                   revision: int = 1, _tx=None) -> dict:
        """保存草稿；不改变已发布 revision 的冻结内容（V326）。"""
        digest = validate_definition(definition, registered_tools=self.registered_tools)
        now = self.store.clock.iso()
        with self.store._use_tx(_tx) as tx:
            row = tx.one("SELECT state FROM v3_workflows WHERE id=? AND revision=?",
                         (workflow_id, revision))
            if row is not None and row["state"] == "PUBLISHED":
                raise WorkflowError("已发布 revision 冻结，不可修改；请递增 revision 新建草稿")
            tx.execute(
                "INSERT OR REPLACE INTO v3_workflows (id,revision,name,definition_json,digest,"
                "state,created_at,updated_at,version) VALUES (?,?,?,?,?,'DRAFT',?,?,1)",
                (workflow_id, revision, name, json.dumps(definition, ensure_ascii=False,
                                                         sort_keys=True), digest, now, now))
        return self.read(workflow_id, revision)

    def publish(self, *, workflow_id: str, revision: int, _tx=None) -> dict:
        row = self.store.read_one(
            "SELECT * FROM v3_workflows WHERE id=? AND revision=?", (workflow_id, revision))
        if row is None:
            raise WorkflowError("未知 workflow revision")
        digest = validate_definition(json.loads(row["definition_json"]),
                                     registered_tools=self.registered_tools)
        with self.store._use_tx(_tx) as tx:
            cur = tx.one("SELECT digest,state FROM v3_workflows WHERE id=? AND revision=?",
                         (workflow_id, revision))
            if cur is not None and cur["state"] == "PUBLISHED" and cur["digest"] != digest:
                raise WorkflowError("已发布 revision 内容摘要冲突，禁止重发布覆盖")
            tx.execute(
                "UPDATE v3_workflows SET digest=?,state='PUBLISHED',updated_at=?,"
                "version=version+1 WHERE id=? AND revision=?",
                (digest, self.store.clock.iso(), workflow_id, revision))
            tx.emit("workflow.published", workflow_id=workflow_id,
                    revision=revision, digest=digest)
        return self.read(workflow_id, revision)

    def read(self, workflow_id: str, revision: int) -> dict:
        return self.store.read_one(
            "SELECT * FROM v3_workflows WHERE id=? AND revision=?", (workflow_id, revision))

    def summary(self, *, workflow_id: str, revision: int) -> dict:
        """发布前权限与预算摘要（第10章）。"""
        row = self.read(workflow_id, revision)
        if row is None:
            raise WorkflowError("未知 workflow revision")
        defn = json.loads(row["definition_json"])
        tools = sorted({str((n.get("params") or {}).get("tool") or "")
                        for n in defn.get("nodes") or []
                        if n.get("type") == "tool.call"})
        return {"workflow_id": workflow_id, "revision": revision,
                "digest": row["digest"], "tools": tools,
                "budget": defn.get("budget") or {}, "requires_approval": any(
                    n.get("type") == "approval" for n in defn.get("nodes") or [])}

    # ── H04：冻结身份创建（task + steps + edges + 绑定同事务）──────────
    def start(self, *, workflow_id: str, revision: int, goal: str = "",
              inputs: Optional[dict] = None, mandate: Optional[c.Mandate] = None,
              task_id: str = "", _tx=None) -> dict:
        """按冻结 revision 创建 Workflow Task 并持久化 task→workflow/revision/digest/input_digest/mandate。"""
        row = self.read(workflow_id, revision)
        if row is None or row["state"] != "PUBLISHED":
            raise WorkflowError("只能运行已发布 revision")
        defn = json.loads(row["definition_json"])
        digest = validate_definition(defn, registered_tools=self.registered_tools)
        if digest != row["digest"]:
            raise WorkflowError("发布定义 digest 不符")
        now = self.store.clock.iso()
        with self.store._use_tx(_tx) as tx:
            mand = mandate or c.Mandate()
            snap = self.store.upsert_auth_snapshot(
                c.new_id(), intent_id="", intent_revision=0, policy_version=mand.policy_version,
                mandate=mand, scope={}, budget=defn.get("budget") or {}, _tx=tx)
            task = self.store.create_task(
                goal=goal or f"workflow:{workflow_id}", mandate=mand,
                mandate_id=snap["id"], task_id=task_id or "", _tx=tx)
            tid = task["id"]
            input_digest = (self._UNBOUND_INPUTS if inputs is None
                            else c.digest_json(inputs))
            tx.execute(
                "INSERT INTO v3_workflow_tasks (task_id,workflow_id,revision,digest,"
                "input_digest,inputs_json,mandate_id,mandate_json,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (tid, workflow_id, int(revision), digest, input_digest,
                 c.canonical_json(inputs or {}), snap["id"], c.canonical_json(mand.to_dict()), now))
            for layer in topological_layers(defn):
                for nid in layer:
                    tx.execute(
                        "INSERT INTO v3_workflow_steps "
                        "(task_id,node_id,attempt,state,output_ref,command_id,created_at,updated_at,version)"
                        " VALUES (?,?,0,'PENDING','','',?,?,1)",
                        (tid, nid, now, now))
            for idx, e in enumerate(self._exec_edges(defn)):
                branch = str(e.get("branch") or "")
                ekey = self._edge_key(idx, e)
                tx.execute(
                    "INSERT INTO v3_workflow_edges (task_id,edge_key,source,target,branch,"
                    "state,created_at,updated_at) VALUES (?,?,?,?,?,'UNRESOLVED',?,?)",
                    (tid, ekey, str(e.get("source")), str(e.get("target")), branch, now, now))
            tx.emit("workflow.started", workflow_id=workflow_id, revision=int(revision),
                    digest=digest, task_id=tid)
        task = self.store.get_task(task_id or task["id"])
        task["workflow"] = {"workflow_id": workflow_id, "revision": int(revision), "digest": digest}
        return task

    @staticmethod
    def _edge_key(index: int, e: dict) -> str:
        return f"{index}:{e.get('source')}->{e.get('target')}:{str(e.get('branch') or '')}"

    def _exec_edges(self, defn: dict) -> List[dict]:
        by_id = {str(n["id"]): n for n in defn.get("nodes") or []}
        out = []
        for e in defn.get("edges") or []:
            s, t = str(e.get("source") or ""), str(e.get("target") or "")
            if s in by_id and t in by_id and by_id[s].get("type") != "note" and by_id[t].get("type") != "note":
                out.append(e)
        return out

    @staticmethod
    def stable_command_id(task_id: str, node_id: str, logical_effect_index: int) -> str:
        """稳定 command_id 派生：task_id+node_id+logical_effect_index。"""
        return f"{task_id}:{node_id}:{int(logical_effect_index)}"

    def steps(self, task_id: str) -> List[dict]:
        return self.store.read(
            "SELECT * FROM v3_workflow_steps WHERE task_id=? ORDER BY rowid", (task_id,))

    def binding(self, task_id: str) -> Optional[dict]:
        return self.store.read_one("SELECT * FROM v3_workflow_tasks WHERE task_id=?", (task_id,))

    def _run_lock(self, task_id: str) -> threading.RLock:
        with self._run_locks_guard:
            return self._run_locks.setdefault(task_id, threading.RLock())

    def precheck_run(self, task_id: str, *, workflow_id: Optional[str] = None,
                     revision: Optional[int] = None, inputs: Optional[dict] = None) -> dict:
        """运行前校验冻结绑定/版本/输入一致性；只读，不产生任何状态变更。"""
        b = self.binding(task_id)
        if b is None:
            raise WorkflowError(f"task {task_id} 未绑定冻结 Workflow（须先 workflow.start）")
        if workflow_id is not None and str(workflow_id) != "" and str(workflow_id) != b["workflow_id"]:
            raise c.ConflictError(f"workflow_id 与冻结绑定不一致: {workflow_id} != {b['workflow_id']}")
        if revision is not None and int(revision) != int(b["revision"]):
            raise c.ConflictError(f"revision 与冻结绑定不一致: {revision} != {b['revision']}")
        if (b["input_digest"] != self._UNBOUND_INPUTS and inputs is not None
                and c.digest_json(inputs) != b["input_digest"]):
            raise c.ConflictError("inputs 与 Task 首次绑定的 input_digest 不一致（409）")
        frozen = self.read(b["workflow_id"], int(b["revision"]))
        if frozen is None or frozen["state"] != "PUBLISHED":
            raise WorkflowError("冻结 workflow revision 不存在或未发布")
        defn = json.loads(frozen["definition_json"])
        digest = validate_definition(defn, registered_tools=self.registered_tools)
        if digest != b["digest"] or frozen["digest"] != b["digest"]:
            raise WorkflowError("Workflow 冻结定义 digest 校验失败")
        return b

    @staticmethod
    def _control_cancelled(control, cancel_token) -> bool:
        ct = cancel_token or getattr(control, "cancel_token", None)
        return bool(ct is not None and getattr(ct, "cancelled", False))

    def _is_cancelled_now(self, task_id: str, control=None, cancel_token=None) -> bool:
        if self._control_cancelled(control, cancel_token):
            return True
        t = self.store.get_task(task_id)
        return bool(t is not None and t["state"] == c.TASK_CANCELLED)

    @staticmethod
    def _is_paused_now(control) -> bool:
        return bool(control is not None and getattr(control, "pause_requested", False))

    def _mark_task_paused(self, task_id: str) -> None:
        with self.store.transaction() as tx:
            cur = tx.one("SELECT state FROM v3_tasks WHERE id=?", (task_id,))
            if cur is not None and cur["state"] not in c.TASK_TERMINAL and cur["state"] != c.TASK_PAUSED:
                self.store.update_task(task_id, state=c.TASK_PAUSED,
                                       completion={"reason": "paused"}, _tx=tx)
                tx.emit("task.state.changed", task_id=task_id, state=c.TASK_PAUSED)

    def _finish_cancelled(self, task_id: str, run_id: str = "") -> dict:
        now = self.store.clock.iso()
        with self.store.transaction() as tx:
            cur = tx.one("SELECT state FROM v3_tasks WHERE id=?", (task_id,))
            if cur is not None and cur["state"] not in c.TASK_TERMINAL:
                self.store.update_task(task_id, state=c.TASK_CANCELLED,
                                       completion={"reason": "cancelled"}, _tx=tx)
                tx.emit("task.cancelled", task_id=task_id)
            latest = tx.one("SELECT id FROM v3_runs WHERE task_id=? ORDER BY ordinal DESC LIMIT 1",
                            (task_id,))
            latest_id = (latest or {}).get("id") or ""
            tx.execute(
                "UPDATE v3_runs SET state='CANCELLED',outcome='cancelled',ended_at=?,"
                "updated_at=?,version=version+1 WHERE task_id=? AND (state IN ('CREATED','RUNNING') "
                "OR (state='SUSPENDED' AND id=?))",
                (now, now, task_id, latest_id))
        t = self.store.get_task(task_id)
        return {"status": "CANCELLED", "task_state": t["state"] if t else c.TASK_CANCELLED}

    def _mark_node_cancelled(self, task_id: str, nid: str, cmd_id: str, out: dict) -> None:
        now = self.store.clock.iso()
        with self.store.transaction() as tx:
            self._mark_step(task_id, nid, "CANCELLED", out, cmd_id, _tx=tx)
            tx.execute(
                "UPDATE v3_workflow_effects SET state='CANCELLED',result_json=?,updated_at=? "
                "WHERE command_id=?",
                (c.canonical_json(out)[:8000], now, cmd_id))
            cur = tx.one("SELECT state FROM v3_tasks WHERE id=?", (task_id,))
            if cur is not None and cur["state"] not in c.TASK_TERMINAL:
                self.store.update_task(task_id, state=c.TASK_CANCELLED,
                                       completion={"reason": "cancelled", "node_id": nid}, _tx=tx)
                tx.emit("task.cancelled", task_id=task_id)
            latest = tx.one("SELECT id FROM v3_runs WHERE task_id=? ORDER BY ordinal DESC LIMIT 1",
                            (task_id,))
            latest_id = (latest or {}).get("id") or ""
            tx.execute(
                "UPDATE v3_runs SET state='CANCELLED',outcome='cancelled',ended_at=?,"
                "updated_at=?,version=version+1 WHERE task_id=? AND (state IN ('CREATED','RUNNING') "
                "OR (state='SUSPENDED' AND id=?))",
                (now, now, task_id, latest_id))

    def _node_authorized(self, task_id: str, nid: str) -> Optional[dict]:
        """节点开始前查看当前授权；拒绝时标记该步骤/任务 FAILED 且不创建 Effect。"""
        if self.admission is None:
            return None
        fresh = self.store.get_task(task_id) or {}
        ok, reason = self.admission.check_task_authorization(fresh)
        if ok:
            return None
        with self.store.transaction() as tx:
            self._mark_step(task_id, nid, "FAILED",
                            {"error": reason, "authorization_denied": True}, _tx=tx)
            cur = tx.one("SELECT state FROM v3_tasks WHERE id=?", (task_id,))
            if cur is not None and cur["state"] not in c.TASK_TERMINAL:
                self.store.update_task(
                    task_id, state=c.TASK_FAILED,
                    completion={"error": reason, "authorization_denied": True, "node_id": nid}, _tx=tx)
        return {"status": "FAILED", "node_id": nid, "error": reason,
                "authorization_denied": True, "task_state": c.TASK_FAILED}

    # ── 步骤输出封套 + 摘要校验（H06）─────────────────────────────────
    @staticmethod
    def _envelope(output: dict) -> str:
        out = dict(output or {})
        return c.canonical_json({"__v3_out__": 1, "output": out, "digest": c.digest_json(out)})

    def _verified_output(self, step_row: dict) -> dict:
        raw = step_row.get("output_ref") or ""
        try:
            data = json.loads(raw) if raw else {}
        except Exception as e:
            raise WorkflowError(f"checkpoint 输出非合法 JSON: {step_row['node_id']}") from e
        if not isinstance(data, dict):
            raise WorkflowError(f"checkpoint 输出非对象: {step_row['node_id']}")
        if data.get("__v3_out__") == 1:
            out = data.get("output")
            if not isinstance(out, dict) or c.digest_json(out) != data.get("digest"):
                raise WorkflowError(f"checkpoint 输出摘要校验失败: {step_row['node_id']}")
            return out
        # 兼容历史裸 JSON（仍要求对象）
        return data

    def _mark_step(self, task_id: str, node_id: str, state: str,
                   output: dict, command_id: str = "", _tx=None) -> None:
        now = self.store.clock.iso()
        with self.store._use_tx(_tx) as tx:
            if not command_id:
                prev = tx.one("SELECT command_id FROM v3_workflow_steps WHERE task_id=? AND node_id=? AND attempt=0",
                              (task_id, node_id))
                command_id = (prev or {}).get("command_id") or ""
            tx.execute(
                "INSERT OR REPLACE INTO v3_workflow_steps "
                "(task_id,node_id,attempt,state,output_ref,command_id,created_at,updated_at,version)"
                " VALUES (?,?,0,?,?,?,?,?,1)",
                (task_id, node_id, state, self._envelope(output), command_id, now, now))
            tx.emit("workflow.step", task_id=task_id, node_id=node_id, state=state)

    @staticmethod
    def _node_value(nt: str, out_dict: dict):
        if nt == "condition":
            return {"matched": bool(out_dict.get("matched"))}
        if "output" in out_dict and isinstance(out_dict.get("output"), dict):
            return out_dict["output"]
        if "output" in out_dict:
            return out_dict.get("output") or {}
        return out_dict

    # ── 审批持久化与一次性消费（H06）──────────────────────────────────
    def resolve_approval(self, *, task_id: str, node_id: str, decision: str,
                         expected_version: Optional[int] = None, _tx=None) -> dict:
        d = str(decision or "").strip().lower()
        if d in ("approve", "allow", "allow_once"):
            status, norm = "APPROVED", "approve"
        elif d in ("reject", "deny"):
            status, norm = "REJECTED", "reject"
        else:
            raise WorkflowError(f"非法审批决定: {decision}")
        now = self.store.clock.iso()
        with self.store._use_tx(_tx) as tx:
            cur = tx.one("SELECT * FROM v3_approvals WHERE task_id=? AND node_id=?", (task_id, node_id))
            if cur is None:
                raise WorkflowError("审批记录不存在")
            if cur["status"] in ("APPROVED", "REJECTED"):
                if cur["decision"] == norm:
                    return cur  # 同决定重放幂等返回
                raise c.ConflictError("审批已决议，不可重复改为相反决定")
            if expected_version is not None:
                c.check_version(expected_version, int(cur["version"]))
            if cur["expires_at"] and cur["expires_at"] < now:
                tx.execute("UPDATE v3_approvals SET status='EXPIRED',updated_at=?,version=version+1 WHERE id=?",
                           (now, cur["id"]))
                raise c.ConflictError("审批已过期")
            tx.execute(
                "UPDATE v3_approvals SET status=?,decision=?,updated_at=?,version=version+1 WHERE id=?",
                (status, norm, now, cur["id"]))
            tx.emit("workflow.approval.resolved", task_id=task_id, node_id=node_id,
                    approval_id=cur["id"], decision=norm)
        return self.store.read_one("SELECT * FROM v3_approvals WHERE id=?", (cur["id"],))

    def _suspend_for_approval(self, task_id: str, node_id: str, output: dict,
                              approval_row: dict) -> None:
        """步骤 WAITING_APPROVAL + 检查点 + 活跃 Run SUSPENDED + Task WAITING_APPROVAL 原子提交。"""
        now = self.store.clock.iso()
        with self.store.transaction() as tx:
            tx.execute(
                "UPDATE v3_runs SET state='SUSPENDED',outcome='approval_wait',ended_at=?,"
                "updated_at=?,version=version+1 WHERE task_id=? AND state IN ('CREATED','RUNNING')",
                (now, now, task_id))
            run_row = tx.one("SELECT id FROM v3_runs WHERE task_id=? ORDER BY ordinal DESC LIMIT 1",
                             (task_id,))
            run_id = (run_row or {}).get("id") or "workflow-local"
            state = {"node_id": node_id, "approval_id": approval_row["id"],
                     "payload_digest": approval_row["payload_digest"], "created_at": now}
            self._mark_step(task_id, node_id, "WAITING_APPROVAL", output, _tx=tx)
            tx.execute(
                "INSERT INTO v3_checkpoints (id,task_id,run_id,next_step,state_json,"
                "artifact_refs_json,digest,created_at,updated_at,version) "
                "VALUES (?,?,?,?,?,'[]',?,?,?,1)",
                (c.new_id(), task_id, run_id, f"approval:{node_id}", c.canonical_json(state),
                 c.digest_json(state), now, now))
            tx.execute(
                "UPDATE v3_tasks SET state='WAITING_APPROVAL',updated_at=?,version=version+1 "
                "WHERE id=? AND state NOT IN ('COMPLETED','FAILED','CANCELLED')",
                (now, task_id))
            tx.emit("task.suspended", task_id=task_id, run_id=run_id, node_id=node_id,
                    reason="workflow_approval")

    def list_approvals(self, *, task_id: str = "", status: str = "") -> List[dict]:
        clauses, params = [], []
        if task_id:
            clauses.append("task_id=?")
            params.append(task_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return self.store.read("SELECT * FROM v3_approvals" + where + " ORDER BY created_at", params)

    # ── H05 边级状态传播 + H06 执行恢复 ───────────────────────────────
    def run(self, *, task_id: str, workflow_id: Optional[str] = None,
            revision: Optional[int] = None, inputs: Optional[dict] = None,
            approval_callback=None, control=None, cancel_token=None,
            run_id: str = "", budget=None, task: Optional[dict] = None) -> dict:
        """受控执行入口：同 Task 串行，复用 Scheduler 传入的可信控制/预算/任务上下文。"""
        with self._run_lock(task_id):
            return self._run_locked(
                task_id, workflow_id=workflow_id, revision=revision, inputs=inputs,
                approval_callback=approval_callback, control=control,
                cancel_token=cancel_token, run_id=run_id, budget=budget, task=task)

    def _run_locked(self, task_id: str, *, workflow_id: Optional[str] = None,
                    revision: Optional[int] = None, inputs: Optional[dict] = None,
                    approval_callback=None, control=None, cancel_token=None,
                    run_id: str = "", budget=None, task: Optional[dict] = None) -> dict:
        """拓扑边传播执行；只接受冻结定义与冻结 inputs；审批一次性消费；UNKNOWN 先对账。"""
        ct = cancel_token or getattr(control, "cancel_token", None)

        def is_cancelled() -> bool:
            return self._is_cancelled_now(task_id, control=control, cancel_token=ct)

        def is_paused() -> bool:
            return self._is_paused_now(control)

        b = self.binding(task_id)
        if b is None:
            raise WorkflowError(f"task {task_id} 未绑定冻结 Workflow（须先 workflow.start）")
        if workflow_id is not None and str(workflow_id) != "" and str(workflow_id) != b["workflow_id"]:
            raise c.ConflictError(f"workflow_id 与冻结绑定不一致: {workflow_id} != {b['workflow_id']}")
        if revision is not None and int(revision) != int(b["revision"]):
            raise c.ConflictError(f"revision 与冻结绑定不一致: {revision} != {b['revision']}")
        if is_cancelled():
            return self._finish_cancelled(task_id, run_id)
        # 输入绑定：start 未提供 inputs 时首次 run 绑定，此后不可变更（变更 409）
        if b["input_digest"] == self._UNBOUND_INPUTS:
            new_inputs = dict(inputs or {})
            dg = c.digest_json(new_inputs)
            with self.store.transaction() as tx:
                cur = tx.one("SELECT input_digest FROM v3_workflow_tasks WHERE task_id=?", (task_id,))
                if cur and cur["input_digest"] == self._UNBOUND_INPUTS:
                    tx.execute("UPDATE v3_workflow_tasks SET input_digest=?,inputs_json=? WHERE task_id=?",
                               (dg, c.canonical_json(new_inputs), task_id))
            b = self.binding(task_id)
        elif inputs is not None and c.digest_json(inputs) != b["input_digest"]:
            raise c.ConflictError("inputs 与 Task 首次绑定的 input_digest 不一致（409）")

        frozen = self.read(b["workflow_id"], int(b["revision"]))
        if frozen is None or frozen["state"] != "PUBLISHED":
            raise WorkflowError("冻结 workflow revision 不存在或未发布")
        defn = json.loads(frozen["definition_json"])
        digest = validate_definition(defn, registered_tools=self.registered_tools)
        if digest != b["digest"] or frozen["digest"] != b["digest"]:
            raise WorkflowError("Workflow 冻结定义 digest 校验失败")

        by_id = {str(n["id"]): n for n in defn.get("nodes") or []}
        exec_nodes = [nid for nid in by_id if by_id[nid].get("type") != "note"]
        edges = self._exec_edges(defn)
        layers = topological_layers(defn)
        ordered = [nid for layer in layers for nid in layer if by_id[nid].get("type") != "note"]
        incoming = {nid: [] for nid in exec_nodes}
        for idx, e in enumerate(edges):
            key = self._edge_key(idx, e)
            s, t = str(e.get("source")), str(e.get("target"))
            if t in incoming:
                incoming[t].append((key, s, str(e.get("branch") or "")))
        base_inputs = json.loads(b["inputs_json"] or "{}")

        stop_result: Optional[dict] = None  # 节点暂停/UNKNOWN 后先完成 SKIPPED 级联再返回
        max_passes = max(32, len(ordered) * 8 + 16)
        for _pass in range(max_passes):
            steps_map = {s["node_id"]: s for s in self.steps(task_id)}
            # 1) 从 SUCCEEDED 步骤恢复 done 与 values 并校验摘要；条件损坏绝不默认 true
            done: Dict[str, dict] = {}
            skipped: Set[str] = set()
            values: Dict[str, dict] = dict(base_inputs)
            for nid in ordered:
                srow = steps_map.get(nid)
                if srow is None:
                    continue
                if srow["state"] == "SUCCEEDED":
                    out = self._verified_output(srow)
                    nt = str(by_id[nid].get("type") or "")
                    if nt == "condition" and not isinstance(out.get("matched"), bool):
                        raise WorkflowError(f"条件节点 {nid} 持久化决策损坏（matched 非布尔），禁止默认 true")
                    done[nid] = out
                    values[nid] = self._node_value(nt, out)
                elif srow["state"] == "SKIPPED":
                    skipped.add(nid)
                elif srow["state"] == "FAILED":
                    t = self.store.get_task(task_id)
                    return {"status": "FAILED", "node_id": nid,
                            "error": (self._verified_output(srow) or {}).get("error", "step failed"),
                            "task_state": t["state"] if t else c.TASK_FAILED}

            # 2) 计算全量边状态（ACTIVE / INACTIVE / UNRESOLVED）并持久化变更
            edge_state: Dict[str, str] = {}
            for idx, e in enumerate(edges):
                key = self._edge_key(idx, e)
                src = str(e.get("source") or "")
                srow = steps_map.get(src)
                s_state = (srow or {}).get("state") or "PENDING"
                if src not in done:
                    # 源节点未 SUCCEEDED（含 SKIPPED/PENDING/WAITING/UNKNOWN）→ 不出 ACTIVE 边
                    est = "INACTIVE" if (s_state in ("SKIPPED", "FAILED")) else "UNRESOLVED"
                elif str(by_id[src].get("type") or "") == "condition":
                    matched = done[src].get("matched")
                    if not isinstance(matched, bool):
                        raise WorkflowError(f"条件节点 {src} 决策缺失，禁止默认 true")
                    want = "true" if matched else "false"
                    est = "ACTIVE" if str(e.get("branch") or "true") == want else "INACTIVE"
                else:
                    est = "ACTIVE"
                edge_state[key] = est
            with self.store.transaction() as tx:
                for idx, e in enumerate(edges):
                    key = self._edge_key(idx, e)
                    tx.execute(
                        "UPDATE v3_workflow_edges SET state=?,updated_at=? WHERE task_id=? AND edge_key=?",
                        (edge_state[key], self.store.clock.iso(), task_id, key))

            # 控制信号检查：已确认步骤/边状态先落库，再决定取消/暂停；取消绝不被 COMPLETED 覆盖
            if is_cancelled():
                return self._finish_cancelled(task_id, run_id)
            if stop_result is None and is_paused():
                self._mark_task_paused(task_id)
                stop_result = {"status": "PAUSED", "executed": sorted(done),
                               "skipped": sorted(skipped), "task_state": c.TASK_PAUSED}

            # 3) 按拓扑顺序处理第一个可推进节点（处理后重算边状态以级联传播）
            acted = False
            all_done_or_skipped = True
            for nid in ordered:
                if nid in done or nid in skipped:
                    continue
                all_done_or_skipped = False
                nt = str(by_id[nid].get("type") or "")
                node = by_id[nid]
                params = node.get("params") or {}
                srow = steps_map.get(nid)
                cur_step = (srow or {}).get("state") or "PENDING"

                # 节点可执行性判定
                ins = incoming.get(nid) or []
                if not ins:
                    elig = "ready"
                else:
                    ests = [edge_state[k] for k, _s, _b in ins]
                    if all(x == "INACTIVE" for x in ests):
                        elig = "skip"
                    elif "ACTIVE" in ests and "UNRESOLVED" not in ests:
                        # 所有 ACTIVE 前驱均已 SUCCEEDED（ACTIVE 边本身即由 SUCCEEDED 源导出）
                        elig = "ready"
                    else:
                        elig = "wait"
                if elig == "skip":
                    self._mark_step(task_id, nid, "SKIPPED", {"reason": "all_incoming_edges_inactive"})
                    acted = True
                    break
                if stop_result is not None:
                    # 暂停/UNKNOWN 已决定返回，仅继续做确定性 SKIPPED 传播，不再启动新节点
                    continue
                if elig == "wait":
                    continue

                # 已就绪执行（ready）：节点开始前检查取消/暂停/当前授权
                if is_cancelled():
                    return self._finish_cancelled(task_id, run_id)
                if is_paused():
                    self._mark_task_paused(task_id)
                    stop_result = {"status": "PAUSED", "executed": sorted(done),
                                   "skipped": sorted(skipped), "task_state": c.TASK_PAUSED}
                    acted = True
                    break
                denied = self._node_authorized(task_id, nid)
                if denied is not None:
                    return denied
                if nt == "note" or nt.startswith("trigger."):
                    self._mark_step(task_id, nid, "SUCCEEDED", {})
                    acted = True
                    break
                if nt == "condition":
                    op = str(params.get("op") or "exists")
                    src_port = str(params.get("source_port") or "")
                    left = values.get(src_port) if src_port else values.get(params.get("variable", ""))
                    ok = bool(_eval_condition(op, left, params.get("value")))
                    self._mark_step(task_id, nid, "SUCCEEDED", {"matched": ok, "op": op})
                    acted = True
                    break
                if nt == "approval":
                    res = self._handle_approval(task_id, nid, b, params, values, approval_callback)
                    if res is not None:
                        stop_result = res
                    acted = True  # 已在本次 _handle_approval 内完成消费或跳过/挂起
                    break
                # 可执行节点（tool.call / agent.run / artifact.output）：固定 effect_index
                effect_index = int(params.get("effect_index") or 0)
                cmd_id = self.stable_command_id(task_id, nid, effect_index)
                eff_row = self.store.read_one("SELECT * FROM v3_workflow_effects WHERE command_id=?", (cmd_id,))
                if cur_step == "UNKNOWN" or (eff_row is not None and eff_row["state"] in ("UNKNOWN", "EXECUTED_UNVERIFIED", "EXECUTING")):
                    out_u = self._reconcile_unknown(task_id, nid, nt, params, values, cmd_id, effect_index, b)
                    if out_u.get("resolved") is True:
                        with self.store.transaction() as tx:
                            self._mark_step(task_id, nid, "SUCCEEDED", out_u["output"], cmd_id, _tx=tx)
                            tx.execute(
                                "INSERT INTO v3_workflow_effects (command_id,task_id,node_id,effect_index,state,"
                                "payload_digest,result_json,created_at,updated_at,version) VALUES (?,?,?,?,?,?,?,?,?,1) "
                                "ON CONFLICT(command_id) DO UPDATE SET state=excluded.state,result_json=excluded.result_json,"
                                "updated_at=excluded.updated_at,version=v3_workflow_effects.version+1",
                                (cmd_id, task_id, nid, effect_index, "COMMITTED", out_u.get("payload_digest", ""),
                                 c.canonical_json(out_u["output"]), self.store.clock.iso(), self.store.clock.iso()))
                        acted = True
                        break
                    if out_u.get("resolved") is False and out_u.get("state") not in ("UNKNOWN", "RECONCILING"):
                        with self.store.transaction() as tx:
                            self._mark_step(task_id, nid, "FAILED", out_u, cmd_id, _tx=tx)
                            tx.execute("UPDATE v3_workflow_effects SET state='FAILED',updated_at=? WHERE command_id=?",
                                       (self.store.clock.iso(), cmd_id))
                            self.store.update_task(task_id, state=c.TASK_FAILED, completion=out_u, _tx=tx)
                        return {"status": "FAILED", "node_id": nid, "error": out_u.get("error", "reconcile failed")}
                    # 仍未确认：保持 PAUSED（若已取消则终态保持 CANCELLED），绝不盲重试
                    if is_cancelled():
                        return self._finish_cancelled(task_id, run_id)
                    with self.store.transaction() as tx:
                        cur_t = tx.one("SELECT state FROM v3_tasks WHERE id=?", (task_id,))
                        if cur_t is not None and cur_t["state"] not in c.TASK_TERMINAL:
                            self.store.update_task(task_id, state=c.TASK_PAUSED,
                                                   completion={"unknown_node": nid, "command_id": cmd_id}, _tx=tx)
                    stop_result = {"status": "UNKNOWN", "node_id": nid, "reconcile": True}
                    acted = True
                    break

                payload = {"task_id": task_id, "node_id": nid, "type": nt,
                           "params": params, "inputs": values, "command_id": cmd_id,
                           "effect_index": effect_index,
                           "workflow_id": b["workflow_id"], "revision": int(b["revision"]),
                           "run_id": str(run_id or ""), "control": control,
                           "cancel_token": ct, "budget": budget}
                pdg = c.digest_json({"type": nt, "node_id": nid, "params": params, "effect_index": effect_index})
                now = self.store.clock.iso()
                self.store.read_one("SELECT 1 FROM v3_workflow_effects WHERE command_id=?", (cmd_id,))
                with self.store.transaction() as tx:
                    tx.execute(
                        "INSERT INTO v3_workflow_effects (command_id,task_id,node_id,effect_index,state,"
                        "payload_digest,result_json,created_at,updated_at,version) VALUES (?,?,?,?, 'EXECUTING',?,?,?,?,1) "
                        "ON CONFLICT(command_id) DO UPDATE SET state='EXECUTING',updated_at=excluded.updated_at",
                        (cmd_id, task_id, nid, effect_index, pdg, "{}", now, now))
                if self.executor is None:
                    out = {"ok": False, "state": "FAILED", "error": "workflow executor unavailable"}
                else:
                    try:
                        out = self.executor(payload)
                    except Exception as e:
                        out = {"ok": False, "state": "FAILED", "error": f"{type(e).__name__}: {e}"}
                    if not isinstance(out, dict):
                        out = {"ok": False, "state": "UNKNOWN", "error": "executor non-dict result"}
                node_state = str(out.get("state") or "")
                if node_state == "CANCELLED":
                    self._mark_node_cancelled(task_id, nid, cmd_id, out)
                    return {"status": "CANCELLED", "node_id": nid, "task_state": c.TASK_CANCELLED}
                if node_state == "PAUSED":
                    with self.store.transaction() as tx:
                        tx.execute("UPDATE v3_workflow_effects SET state='PENDING',result_json=?,updated_at=? WHERE command_id=?",
                                   (c.canonical_json(out)[:8000], self.store.clock.iso(), cmd_id))
                    self._mark_task_paused(task_id)
                    stop_result = {"status": "PAUSED", "node_id": nid, "task_state": c.TASK_PAUSED}
                    acted = True
                    break
                if node_state == "UNKNOWN":
                    with self.store.transaction() as tx:
                        self._mark_step(task_id, nid, "UNKNOWN", out, cmd_id, _tx=tx)
                        tx.execute("UPDATE v3_workflow_effects SET state='UNKNOWN',result_json=?,updated_at=? WHERE command_id=?",
                                   (c.canonical_json(out)[:8000], self.store.clock.iso(), cmd_id))
                        cur_t = tx.one("SELECT state FROM v3_tasks WHERE id=?", (task_id,))
                        if cur_t is not None and cur_t["state"] not in c.TASK_TERMINAL:
                            self.store.update_task(task_id, state=c.TASK_PAUSED, _tx=tx)
                    if is_cancelled() or (self.store.get_task(task_id) or {}).get("state") == c.TASK_CANCELLED:
                        return self._finish_cancelled(task_id, run_id)
                    stop_result = {"status": "UNKNOWN", "node_id": nid, "reconcile": True}
                    acted = True
                    break
                if not out.get("ok", False):
                    if is_cancelled():
                        self._mark_node_cancelled(task_id, nid, cmd_id, out)
                        return {"status": "CANCELLED", "node_id": nid, "task_state": c.TASK_CANCELLED}
                    with self.store.transaction() as tx:
                        self._mark_step(task_id, nid, "FAILED", out, cmd_id, _tx=tx)
                        tx.execute("UPDATE v3_workflow_effects SET state='FAILED',result_json=?,updated_at=? WHERE command_id=?",
                                   (c.canonical_json(out)[:8000], self.store.clock.iso(), cmd_id))
                        cur_t = tx.one("SELECT state FROM v3_tasks WHERE id=?", (task_id,))
                        if cur_t is not None and cur_t["state"] not in c.TASK_TERMINAL:
                            self.store.update_task(task_id, state=c.TASK_FAILED, completion=out, _tx=tx)
                    return {"status": "FAILED", "node_id": nid, "error": out.get("error", "")}
                with self.store.transaction() as tx:
                    self._mark_step(task_id, nid, "SUCCEEDED", out, cmd_id, _tx=tx)
                    tx.execute("UPDATE v3_workflow_effects SET state='COMMITTED',result_json=?,updated_at=? WHERE command_id=?",
                               (c.canonical_json(out)[:8000], self.store.clock.iso(), cmd_id))
                acted = True
                break

            if stop_result is not None and not acted:
                return stop_result
            if is_cancelled():
                return self._finish_cancelled(task_id, run_id)
            if all_done_or_skipped and stop_result is None:
                with self.store.transaction() as tx:
                    cur = tx.one("SELECT state,version FROM v3_tasks WHERE id=?", (task_id,))
                    if cur is not None and cur["state"] not in c.TASK_TERMINAL:
                        now_done = self.store.clock.iso()
                        self.store.update_task(
                            task_id, state=c.TASK_COMPLETED,
                            completion={"executed": sorted(done), "skipped": sorted(skipped)}, _tx=tx)
                        target_run = run_id
                        if not target_run or target_run == "workflow-local":
                            latest = tx.one(
                                "SELECT id FROM v3_runs WHERE task_id=? ORDER BY ordinal DESC LIMIT 1",
                                (task_id,))
                            target_run = (latest or {}).get("id") or ""
                        if target_run:
                            tx.execute(
                                "UPDATE v3_runs SET state='SUCCEEDED',outcome=?,ended_at=?,"
                                "updated_at=?,version=version+1 WHERE id=? AND state IN ('CREATED','RUNNING')",
                                ("workflow completed", now_done, now_done, target_run))
                        tx.emit("workflow.completed", task_id=task_id,
                                workflow_id=b["workflow_id"], revision=int(b["revision"]))
                return {"status": "COMPLETED", "executed": sorted(done), "skipped": sorted(skipped)}
            if not acted:
                t = self.store.get_task(task_id)
                return {"status": "WAITING", "executed": sorted(done), "skipped": sorted(skipped),
                        "task_state": t["state"] if t else ""}
        t = self.store.get_task(task_id)
        return {"status": "WAITING", "task_state": t["state"] if t else "", "reason": "max_passes"}

    def _handle_approval(self, task_id: str, nid: str, b: dict, params: dict,
                         values: dict, approval_callback) -> Optional[dict]:
        """返回非 None 表示本次 run 结束；返回 None 表示审批已消费/跳过可继续执行。"""
        payload_binding = {"task_id": task_id, "node_id": nid, "workflow_id": b["workflow_id"],
                           "revision": int(b["revision"]), "params": params,
                           "inputs_digest": c.digest_json(values)}
        pdg = c.digest_json(payload_binding)
        row = self.store.read_one("SELECT * FROM v3_approvals WHERE task_id=? AND node_id=?",
                                  (task_id, nid))
        now = self.store.clock.iso()
        if row is None:
            aid = c.new_id()
            exp = c.iso_from_epoch(self.store.clock.epoch() + float(params.get("timeout_s") or self.approval_timeout_s))
            with self.store.transaction() as tx:
                tx.execute(
                    "INSERT INTO v3_approvals (id,task_id,node_id,workflow_id,revision,payload_digest,"
                    "status,expires_at,consumed,decision,created_at,updated_at,version) "
                    "VALUES (?,?,?,?,?,?,'PENDING',?,0,'',?,?,1)",
                    (aid, task_id, nid, b["workflow_id"], int(b["revision"]), pdg, exp, now, now))
            row = self.store.read_one("SELECT * FROM v3_approvals WHERE id=?", (aid,))

        if row["status"] == "PENDING" and approval_callback is not None:
            decision = approval_callback({"task_id": task_id, "node_id": nid,
                                          "approval_id": row["id"], "payload_digest": pdg})
            if decision is True:
                row = self.resolve_approval(task_id=task_id, node_id=nid, decision="approve")
            elif decision is False:
                row = self.resolve_approval(task_id=task_id, node_id=nid, decision="reject")
            elif isinstance(decision, str) and decision:
                row = self.resolve_approval(task_id=task_id, node_id=nid, decision=decision)

        # 有效期复核必须在 PENDING 挂起之前（过期 PENDING/APPROVED 均不可继续等待或执行）
        if row["expires_at"] and row["expires_at"] < now and row["status"] in ("PENDING", "APPROVED"):
            with self.store.transaction() as tx:
                tx.execute("UPDATE v3_approvals SET status='EXPIRED',updated_at=? WHERE id=?",
                           (now, row["id"]))
                self._mark_step(task_id, nid, "FAILED", {"error": "approval_expired"}, _tx=tx)
                self.store.update_task(task_id, state=c.TASK_FAILED,
                                       completion={"error": "approval_expired", "node_id": nid}, _tx=tx)
            return {"status": "FAILED", "node_id": nid, "reason": "approval_expired",
                    "error": "approval_expired"}

        if row["status"] == "PENDING":
            self._suspend_for_approval(
                task_id, nid, {"approval_id": row["id"], "payload_digest": pdg}, row)
            return {"status": "WAITING_APPROVAL", "node_id": nid,
                    "approval_id": row["id"], "approvals_required": [nid]}

        if row["payload_digest"] != pdg:
            raise WorkflowError("审批 payload_digest 与当前节点绑定不一致，拒绝恢复执行")

        if row["status"] == "APPROVED":
            if int(row["consumed"]):
                # 已被消费但步骤尚未 SUCCEEDED：若已有 checkpoint 输出则按输出恢复，否则拒绝重放
                raise WorkflowError("审批已被消费且状态不一致，拒绝重复消费/重放")
            with self.store.transaction() as tx:
                cur = tx.execute(
                    "UPDATE v3_approvals SET consumed=1,updated_at=?,version=version+1 "
                    "WHERE id=? AND status='APPROVED' AND consumed=0", (now, row["id"]))
                if cur.rowcount != 1:
                    raise c.ConflictError("审批并发消费冲突")
                self._mark_step(task_id, nid, "SUCCEEDED",
                                {"approved": True, "approval_id": row["id"], "decision": "approve"}, _tx=tx)
                tx.emit("workflow.approval.consumed", task_id=task_id, node_id=nid, approval_id=row["id"])
            return None  # 继续推进后续节点

        if row["status"] == "REJECTED":
            on_reject = str(params.get("on_reject") or "terminate")
            with self.store.transaction() as tx:
                cur = tx.execute(
                    "UPDATE v3_approvals SET consumed=1,updated_at=?,version=version+1 "
                    "WHERE id=? AND status='REJECTED' AND consumed=0", (now, row["id"]))
                if cur.rowcount != 1:
                    raise c.ConflictError("拒绝审批已被消费（不可重放）")
                if on_reject == "skip":
                    self._mark_step(task_id, nid, "SKIPPED",
                                    {"rejected": True, "rule": "skip"}, _tx=tx)
                    tx.emit("workflow.approval.consumed", task_id=task_id, node_id=nid, result="skipped")
                else:
                    self._mark_step(task_id, nid, "FAILED",
                                    {"rejected": True, "error": "approval_rejected"}, _tx=tx)
                    self.store.update_task(task_id, state=c.TASK_FAILED,
                                           completion={"error": "approval_rejected", "node_id": nid}, _tx=tx)
                    tx.emit("workflow.approval.consumed", task_id=task_id, node_id=nid, result="failed")
            if on_reject == "skip":
                return None
            return {"status": "FAILED", "node_id": nid, "reason": "approval_rejected",
                    "error": "approval_rejected"}

        # EXPIRED 等其他终态审批
        with self.store.transaction() as tx:
            self._mark_step(task_id, nid, "FAILED", {"error": f"approval_{row['status'].lower()}"}, _tx=tx)
            self.store.update_task(task_id, state=c.TASK_FAILED,
                                   completion={"error": f"approval_{row['status'].lower()}"}, _tx=tx)
        return {"status": "FAILED", "node_id": nid, "reason": f"approval_{row['status'].lower()}"}

    def _reconcile_unknown(self, task_id: str, nid: str, nt: str, params: dict,
                           values: dict, cmd_id: str, effect_index: int, b: dict) -> dict:
        """UNKNOWN 只经 reconciler / EffectRuntime reconcile，绝不调用 executor 重试。"""
        probe = {"task_id": task_id, "node_id": nid, "type": nt, "params": params,
                 "command_id": cmd_id, "effect_index": effect_index,
                 "payload_digest": c.digest_json({"type": nt, "node_id": nid, "params": params, "effect_index": effect_index})}
        res = None
        if self.reconciler is not None:
            try:
                res = self.reconciler(probe)
            except Exception as e:
                res = {"ok": False, "state": "UNKNOWN", "error": str(e)}
        elif hasattr(self.executor, "reconcile_node"):
            try:
                res = self.executor.reconcile_node(probe)
            except Exception as e:
                res = {"ok": False, "state": "UNKNOWN", "error": str(e)}
        if not isinstance(res, dict):
            return {"resolved": None, "state": "UNKNOWN"}
        st = str(res.get("state") or "")
        if res.get("ok") is True or st == "COMMITTED":
            return {"resolved": True, "state": "COMMITTED",
                    "output": {"output": res.get("output") or {}, "reconciled": True},
                    "payload_digest": probe["payload_digest"]}
        if st in ("FAILED", "DENIED") or res.get("ok") is False and st not in ("UNKNOWN", "RECONCILING", ""):
            return {"resolved": False, "state": st or "FAILED",
                    "error": res.get("error") or "reconcile 确认未达成，不自动重试"}
        return {"resolved": None, "state": "UNKNOWN"}
