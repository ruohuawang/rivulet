"""V3 Graph Protocol（第09章）：观察图 Journal 投影、GraphSnapshot/GraphPatch。

- 观察图由 Journal 投影，节点 ID 由实体 ID 确定；用户只能改变布局、筛选、查看详情，
  执行命令走 API，观察图不得直接修改执行状态。
- GraphPatch 带 base_revision；版本不匹配必须重新取快照（冲突拒绝，禁止乱序应用）。
- 单图上限 500 节点 / 1000 边，单 patch 256KiB；超限折叠历史 Run，详情分页。
"""
from __future__ import annotations

import json
import threading
from typing import Any, Dict, List, Optional

from rivulet.always_on import contracts as c

GRAPH_VERSION = "rivulet.graph.v1"
MAX_NODES = 500
MAX_EDGES = 1000
MAX_PATCH_BYTES = 256 * 1024

NODE_TYPES = frozenset(("trigger", "task", "run", "tool", "approval",
                        "artifact", "condition", "timer", "note"))
NODE_STATUS = frozenset(("idle", "queued", "running", "waiting", "success",
                         "failed", "cancelled", "unknown"))
EDGE_KINDS = frozenset(("dependency", "causal", "data", "control"))
PATCH_OPS = frozenset(("upsert_node", "remove_node", "upsert_edge",
                       "remove_edge", "set_viewport"))
# 观察图仅允许布局/筛选类变更，不得写 status/执行字段
LAYOUT_NODE_FIELDS = frozenset(("id", "position", "type", "label"))


class GraphError(c.ValidationError):
    """图协议非法或冲突（409 冲突由调用方映射）。"""


class RevisionConflict(GraphError):
    def __init__(self, expected: int, actual: int):
        super().__init__(f"revision conflict: base={expected} current={actual}")
        self.expected = expected
        self.actual = actual


def _status_from_task(state: str) -> str:
    m = {
        "CREATED": "idle", "QUEUED": "queued", "RUNNING": "running",
        "WAITING_APPROVAL": "waiting", "WAITING_EVENT": "waiting",
        "PAUSED": "waiting", "SUSPENDED": "waiting",
        "COMPLETED": "success", "FAILED": "failed", "CANCELLED": "cancelled",
        "UNVERIFIED": "unknown",
    }
    return m.get(str(state).upper(), "unknown")


class GraphService:
    """观察图投影 + 用户布局 patch（单 workspace 单一实例）。"""

    def __init__(self, store, *, journal=None):
        self.store = store
        self.journal = journal if journal is not None else getattr(store, "journal", None)
        self._lock = threading.RLock()
        # 图级 revision 与用户布局（仅 position/viewport），执行状态始终来自 Journal
        self._revisions: Dict[str, int] = {}
        self._layouts: Dict[str, Dict[str, dict]] = {}
        self._viewports: Dict[str, dict] = {}

    @staticmethod
    def _node(node_id: str, ntype: str, label: str, status: str,
              position=None, ref=None, data=None) -> dict:
        return {
            "id": str(node_id), "type": ntype, "label": label, "status": status,
            "position": position or {"x": 0, "y": 0},
            "data": dict(data or {}), "ref": dict(ref or {}),
        }

    @staticmethod
    def _edge(edge_id: str, source: str, target: str, kind: str = "dependency") -> dict:
        return {"id": edge_id, "source": source, "target": target,
                "source_handle": "", "target_handle": "", "kind": kind}

    def _project(self, graph_id: str) -> List[dict]:
        """由权威任务/运行/检查点投影节点与边；节点 ID 由实体 ID 确定。"""
        nodes: List[dict] = []
        edges: List[dict] = []
        tasks = self.store.list_tasks(limit=MAX_NODES)
        for t in tasks:
            tid = str(t["id"])
            status = _status_from_task(t.get("state"))
            nodes.append(self._node(
                "task:" + tid, "task", str(t.get("goal") or tid)[:80], status,
                ref={"kind": "task", "id": tid},
                data={"priority": t.get("priority"), "version": t.get("version")}))
            runs = self.store.list_runs(tid, limit=20)
            for r in runs[:20]:
                rid = str(r["id"])
                nodes.append(self._node(
                    "run:" + rid, "run", "Run " + rid[:8],
                    ("success" if r.get("state") == "SUCCEEDED" else
                     "failed" if r.get("state") == "FAILED" else
                     "running" if r.get("state") == "RUNNING" else "idle"),
                    ref={"kind": "run", "id": rid},
                    data={"ordinal": r.get("ordinal"), "task_id": tid}))
                edges.append(self._edge(f"e:task:{tid}->run:{rid}",
                                        "task:" + tid, "run:" + rid, "causal"))
        # 超限折叠：仅保留最近 Run（按节点数上限截断，历史按需分页）
        if len(nodes) > MAX_NODES:
            nodes = [n for n in nodes if n["type"] == "task"][:MAX_NODES]
            edges = [e for e in edges if e["source"] in {n["id"] for n in nodes}
                     and e["target"] in {n["id"] for n in nodes}]
        # 应用用户布局（仅 position/viewport，不改 status/执行状态）
        layout = self._layouts.get(graph_id, {})
        for n in nodes:
            if n["id"] in layout and "position" in layout[n["id"]]:
                n["position"] = dict(layout[n["id"]]["position"])
        return nodes[:MAX_NODES]

    def snapshot(self, graph_id: str) -> dict:
        gid = c.new_id() if not graph_id else str(graph_id)
        with self._lock:
            watermark = int(self.journal.max_seq()) if self.journal is not None else 0
            nodes = self._project(gid)
            edges = self._edges_for(gid, nodes)
            rev = self._revisions.get(gid, 1)
            viewport = self._viewports.get(gid, {"x": 0, "y": 0, "zoom": 1.0})
            return {
                "version": GRAPH_VERSION, "graph_id": gid, "revision": rev,
                "watermark": watermark, "nodes": nodes, "edges": edges,
                "viewport": dict(viewport),
            }

    def _edges_for(self, graph_id: str, nodes: List[dict]) -> List[dict]:
        """基础投影边 + 用户新增布局边（受上限约束）。"""
        ids = {n["id"] for n in nodes}
        base = []
        for t in self.store.list_tasks(limit=MAX_NODES):
            tid = str(t["id"])
            if ("task:" + tid) not in ids:
                continue
            for r in self.store.list_runs(tid, limit=20)[:20]:
                if ("run:" + str(r["id"])) in ids:
                    base.append(self._edge(f"e:task:{tid}->run:{r['id']}",
                                           "task:" + tid, "run:" + str(r["id"]), "causal"))
        extra = [e for e in self._layouts.get(graph_id, {}).get("__edges__", [])
                 if e.get("source") in ids and e.get("target") in ids]
        return (base + extra)[:MAX_EDGES]

    @staticmethod
    def validate_patch(patch: dict) -> None:
        if not isinstance(patch, dict):
            raise GraphError("patch must be object")
        raw = json.dumps(patch, ensure_ascii=False, sort_keys=True)
        if len(raw.encode("utf-8")) > MAX_PATCH_BYTES:
            raise GraphError("patch exceeds 256KiB")
        ops = patch.get("ops")
        if not isinstance(ops, list) or not ops or len(ops) > 256:
            raise GraphError("ops must be 1..256 list")
        for op in ops:
            if not isinstance(op, dict) or op.get("op") not in PATCH_OPS:
                raise GraphError("unknown op")
            if op["op"] in ("upsert_node", "remove_node", "upsert_edge", "remove_edge"):
                if not str(op.get("id") or ""):
                    raise GraphError("missing op id")

    def apply_patch(self, graph_id: str, patch: dict) -> dict:
        """应用布局 patch；base_revision 不匹配抛 RevisionConflict（客户端须重取快照）。"""
        self.validate_patch(patch)
        gid = str(graph_id)
        with self._lock:
            current = self._revisions.get(gid, 1)
            base = patch.get("base_revision")
            try:
                base = int(base)
            except (TypeError, ValueError):
                raise GraphError("missing base_revision")
            if base != current:
                raise RevisionConflict(base, current)
            snap = self.snapshot(gid)
            layout = self._layouts.setdefault(gid, {})
            edges = list(layout.get("__edges__", []))
            for op in patch["ops"]:
                kind = op["op"]
                if kind == "set_viewport":
                    vp = op.get("viewport")
                    if not isinstance(vp, dict):
                        raise GraphError("invalid viewport")
                    zoom = float(vp.get("zoom", 1.0))
                    if not (0.25 <= zoom <= 2.0):
                        raise GraphError("zoom out of range")
                    self._viewports[gid] = {"x": float(vp.get("x", 0)),
                                            "y": float(vp.get("y", 0)), "zoom": zoom}
                elif kind == "upsert_node":
                    nid = str(op["id"])
                    if nid not in {n["id"] for n in snap["nodes"]}:
                        raise GraphError("观察图不能新增执行节点")
                    pos = op.get("position")
                    if not isinstance(pos, dict):
                        raise GraphError("invalid position")
                    # 仅允许布局字段，禁止篡改 status/data.ref 等执行状态
                    for k in op:
                        if k not in ("op", "id", "position"):
                            raise GraphError(f"观察图禁止变更字段: {k}")
                    layout[nid] = {"position": {"x": float(pos.get("x", 0)),
                                                "y": float(pos.get("y", 0))}}
                elif kind == "remove_node":
                    raise GraphError("观察图不能删除实体节点")
                elif kind == "upsert_edge":
                    e = op.get("edge") or {}
                    if not isinstance(e, dict) or e.get("kind") not in EDGE_KINDS:
                        raise GraphError("invalid edge")
                    src, dst = str(e.get("source") or ""), str(e.get("target") or "")
                    node_ids = {n["id"] for n in snap["nodes"]}
                    if src not in node_ids or dst not in node_ids:
                        raise GraphError("端口校验失败：边引用未知节点")
                    if src == dst:
                        raise GraphError("端口校验失败：禁止自环")
                    eid = str(op["id"])
                    if eid not in {x["id"] for x in edges}:
                        edges.append(self._edge(eid, src, dst, str(e["kind"])))
                    if len(edges) > MAX_EDGES:
                        raise GraphError("edge limit exceeded")
                elif kind == "remove_edge":
                    edges = [x for x in edges if x["id"] != str(op["id"])]
            layout["__edges__"] = edges
            self._revisions[gid] = current + 1
            return self.snapshot(gid)
