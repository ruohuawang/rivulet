"""Automaton — 自包含工作流迭代器内核（原 OAF Runtime）

零依赖 rivulet.core。本质是一个迭代器，
在 OAF 定义的工作流图上逐节点前进。

用法:
    # 作为迭代器使用
    runtime = Automaton.from_yaml("agent.yaml", llm=my_func)
    for step in runtime:
        print(f"[{step.node_id}] {step.status}")

    # 一键运行
    result = runtime.run()

    # 作为脚本
    python -m rivulet.oaf.core_lite --oaf agent.yaml --query "..."

设计哲学:
    - 纯函数 + 状态机分离：图工具是纯函数，迭代器是状态机
    - 依赖注入：LLM 和工具通过 Callable 传入，与框架解耦
    - 最小内核：不引入任何外部框架依赖（仅需 stdlib + pyyaml）
"""

import argparse
import ast
import concurrent.futures
import json
import os
import re
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

__all__ = ["Automaton", "StepResult", "normalize_workflow"]

# ─── 节点类型常量 ─────────────────────────────────────────
NT_LLM = "llm"
NT_TOOL = "tool"
NT_ROUTER = "router"
NT_FOR_EACH = "for_each"
NT_WHILE = "while"
NT_SUBFLOW = "subflow"
NT_PARALLEL = "parallel"
NT_REDUCE = "reduce"
NT_VALIDATE = "validate"
NT_RETRIEVAL = "retrieval"
NT_AGENT = "agent"

_ALL_NODE_TYPES = frozenset({
    NT_LLM, NT_TOOL, NT_ROUTER,
    NT_FOR_EACH, NT_WHILE, NT_SUBFLOW,
    NT_PARALLEL, NT_REDUCE, NT_VALIDATE,
    NT_RETRIEVAL, NT_AGENT,
})


# ═══════════════════════════════════════════════════════════════════════
#  StepResult — 单步执行快照
# ═══════════════════════════════════════════════════════════════════════

class InterruptRequested(BaseException):
    """工作流执行被用户打断（/stop、Ctrl+C 等）。

    继承 BaseException 以穿透引擎内部所有 `except Exception` 兜底
    （如 _exec_llm 的降级重试），由 run() 捕获转为 interrupted 结果。
    """
    pass


class StepResult:
    """迭代器每次 next() 返回的单步执行快照"""
    __slots__ = ("node_id", "node_type", "status", "output", "error",
                 "start_time", "duration", "event")

    def __init__(self, node_id: str = "", node_type: str = "",
                 status: str = "ok", output: str = "", error: str = "",
                 start_time: float = 0.0, duration: float = 0.0,
                 event: str = ""):
        self.node_id = node_id
        self.node_type = node_type
        self.status = status      # ok | error | blocked | skipped
        self.output = output
        self.error = error
        self.start_time = start_time
        self.duration = duration
        self.event = event        # node_start / node_end / node_skip / node_error

    def __repr__(self):
        return f"<Step {self.node_id} type={self.node_type} status={self.status}>"


# ═══════════════════════════════════════════════════════════════════════
#  纯函数层 — 图工具
# ═══════════════════════════════════════════════════════════════════════

def _evaluate_condition(result: str, condition: str) -> bool:
    """评估边条件（纯函数）。"""
    if not condition:
        return True
    try:
        if condition.startswith("contains:"):
            return condition[9:] in result
        if condition.startswith("not_contains:"):
            return condition[12:] not in result
        if condition == "has_error":
            return "error" in result.lower() or "ERROR" in result
        if condition == "no_error":
            return "error" not in result.lower() and "ERROR" not in result
        return True
    except Exception:
        return True


def _get_upstream(nid: str, edges: List[dict]) -> List[str]:
    """返回 nid 的所有上游节点 ID。"""
    return [e["from"] for e in edges if e["to"] == nid]


def _get_downstream(nid: str, edges: List[dict],
                    ctx: Optional[dict] = None) -> List[str]:
    """返回 nid 的下游节点 ID（可选边条件过滤）。"""
    result = []
    for e in edges:
        if e["from"] == nid:
            cond = e.get("condition", "")
            if ctx is not None and cond:
                src_val = ctx.get(e["from"], "")
                if not _evaluate_condition(str(src_val) if src_val else "", cond):
                    continue
            result.append(e["to"])
    return result


def _get_dag_output(results: dict, dag: dict) -> str:
    """从 DAG 结果中提取最终输出（终止节点中第一个非空值）。

    注意：error 结果（{"error":...}）也如实透传，不静默替换为空串——
    for_each 收集到失败时上层要能看到真实错误，而不是 ok+[""] 假象。
    """
    sinks = [nid for nid in dag["node_map"]
             if nid not in {e["from"] for e in dag["edges"]}]
    for sink in sinks:
        val = results.get(sink)
        if val and val != "None":
            return val
    return ""


def apply_edge_transform(data: Any, transform_expr: str) -> Any:
    """对边上的数据应用变换表达式（纯函数）。"""
    if not transform_expr or data is None:
        return data
    try:
        if transform_expr.startswith("json_extract:"):
            path = transform_expr[13:].strip()
            if isinstance(data, str):
                data = json.loads(data)
            for p in path.split("."):
                data = data.get(p, "") if isinstance(data, dict) else ""
            return json.dumps(data, ensure_ascii=False) if not isinstance(data, str) else data
        elif transform_expr.startswith("prefix:"):
            return transform_expr[7:] + str(data)
        elif transform_expr.startswith("suffix:"):
            return str(data) + transform_expr[7:]
        elif transform_expr.startswith("template:"):
            return transform_expr[9:].format(data=str(data))
        elif transform_expr.startswith("truncate:"):
            n = int(transform_expr[9:])
            s = str(data)
            return s[:n] + ("..." if len(s) > n else "")
        elif transform_expr == "lower":
            return str(data).lower()
        elif transform_expr == "upper":
            return str(data).upper()
        elif transform_expr == "json_encode":
            return json.dumps(data, ensure_ascii=False)
        elif transform_expr == "concat" and isinstance(data, list):
            return "\n".join(str(x) for x in data)
        return data
    except Exception:
        return data


def resolve_jsonpath(data: dict, path: str) -> Any:
    """解析 $ 开头的简易 JSONPath（纯函数）。

    路径中间节点若是 JSON 文本字符串会自动解析后再取子字段，
    如 $.parse_request.action 可穿透 LLM 输出的 JSON 字符串。
    """
    if not path or not isinstance(path, str) or not path.startswith("$"):
        return path
    cur = data
    for p in path[1:].lstrip(".").split("."):
        if isinstance(cur, str) and cur.strip().startswith(("{", "[")):
            try:
                cur = json.loads(cur)
            except Exception:
                pass
        if isinstance(cur, dict):
            cur = cur.get(p, "")
        elif isinstance(cur, (list, tuple)) and p.lstrip("-").isdigit():
            cur = cur[int(p)]
        else:
            return ""
    return cur


def _render_template(text: str, results: dict) -> str:
    """渲染 prompt 中的 {{$.path}} 引用（基于节点结果上下文）。

    未命中的引用保留原文（不报错），避免破坏 prompt。
    """
    if not text or "{{$" not in text:
        return text
    import re
    def _sub(m):
        expr = m.group(1).strip()
        default = ""
        path = expr
        if ":" in expr:  # {{$path:默认值}} 未命中时用默认值
            path, default = expr.split(":", 1)
        val = resolve_jsonpath(results, path)
        if val is None or val == "":
            if default:
                return default
            return m.group(0)  # 未命中：保留原文
        return str(val)
    return re.sub(r"\{\{\s*(\$[^}]+?)\s*\}\}", _sub, text)


# ═══════════════════════════════════════════════════════════════════════
#  纯函数层 — 工作流规范化
# ═══════════════════════════════════════════════════════════════════════

def _topo_sort(node_map: dict, edges: List[dict]) -> List[str]:
    """Kahn 拓扑排序。"""
    ids = list(node_map.keys())
    indeg = {nid: 0 for nid in ids}
    adj = {nid: [] for nid in ids}
    for e in edges:
        if e["from"] in adj and e["to"] in indeg:
            adj[e["from"]].append(e["to"])
            indeg[e["to"]] += 1
    result, remaining = [], set(ids)
    while remaining:
        ready = [n for n in remaining if indeg.get(n, 0) == 0] or [list(remaining)[0]]
        for nid in ready:
            result.append(nid)
            remaining.discard(nid)
            for nb in adj.get(nid, []):
                if nb in indeg:
                    indeg[nb] -= 1
    return result


def _topo_sort_layers(node_map: dict, edges: List[dict]) -> List[List[str]]:
    """拓扑分层排序，返回分层列表（用于并行执行）。"""
    ids = list(node_map.keys())
    indeg = {nid: 0 for nid in ids}
    adj = {nid: [] for nid in ids}
    for e in edges:
        if e["from"] in adj and e["to"] in indeg:
            adj[e["from"]].append(e["to"])
            indeg[e["to"]] += 1
    remaining = set(ids)
    layers = []
    while remaining:
        ready = [n for n in remaining if indeg.get(n, 0) == 0]
        if not ready:
            ready = [list(remaining)[0]]
        layers.append(ready)
        for nid in ready:
            remaining.discard(nid)
            for nb in adj.get(nid, []):
                if nb in indeg:
                    indeg[nb] -= 1
    return layers


def normalize_workflow(workflow: dict) -> dict:
    """将 OAF / Skill 格式统一为内部 DAG。

    返回: {start, node_map, edges, order, tools}
    """
    is_oaf = any(k in workflow for k in ("start",)) or \
             any("next" in n or "routes" in n
                 for n in workflow.get("nodes", []))
    node_map = {}
    edges = []

    for n in workflow.get("nodes", []):
        nid = n["id"]
        node_map[nid] = dict(n)
        node_map[nid].setdefault("type", NT_LLM)
        if n.get("next"):
            edges.append({
                "from": nid,
                "to": n["next"],
                "condition": "",
                "transform": n.get("edge_transform", ""),
            })
        for r in n.get("routes", []):
            edges.append({
                "from": nid,
                "to": r["to"],
                "condition": r.get("when", ""),
                "transform": "",
            })

    if not is_oaf:
        for e in workflow.get("edges", []):
            edges.append({
                "from": e["from"],
                "to": e["to"],
                "condition": e.get("condition", ""),
                "transform": e.get("transform", ""),
            })

    start = workflow.get("start", "")
    if not start and node_map:
        has_incoming = {e["to"] for e in edges}
        for nid in node_map:
            if nid not in has_incoming:
                start = nid
                break
        if not start:
            start = next(iter(node_map))

    return {
        "start": start,
        "node_map": node_map,
        "edges": edges,
        "order": _topo_sort(node_map, edges),
        "tools": workflow.get("tools", []),
    }


# ═══════════════════════════════════════════════════════════════════════
#  纯函数层 — Reduce 表达式求值
# ═══════════════════════════════════════════════════════════════════════

# 受限求值白名单：仅允许字面量/比较/属性/下标，禁止调用、dunder 与赋值
_SAFE_AST_NODES = frozenset({
    ast.Expression, ast.Compare, ast.BinOp, ast.BoolOp, ast.UnaryOp,
    ast.IfExp, ast.Name, ast.Constant, ast.Attribute, ast.Subscript,
    ast.Load, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.In, ast.NotIn, ast.And, ast.Or, ast.Not,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod,
    ast.USub, ast.UAdd, ast.Tuple, ast.List, ast.Dict, ast.Slice,
})


def _safe_eval_reduce(expr: str, env: dict):
    """受限求值 reduce 表达式：禁止函数调用与 __ 属性访问，失败返回 None。"""
    try:
        tree = ast.parse(expr, mode="eval")
    except Exception:
        return None
    for n in ast.walk(tree):
        if type(n) not in _SAFE_AST_NODES:
            return None
        if isinstance(n, ast.Attribute) and n.attr.startswith("__"):
            return None
    try:
        return eval(compile(tree, "<reduce>", "eval"),
                    {"__builtins__": {}}, env)
    except Exception:
        return None


def _eval_reduce_expr(item: Any, expr: str) -> bool:
    """求值 reduce 过滤表达式（如 impact=='high'）。"""
    if not expr:
        return True
    if isinstance(item, dict):
        for k, v in item.items():
            try:
                if _safe_eval_reduce(expr, {k: v}):
                    return True
            except Exception:
                continue
        if "item." in expr:
            try:
                r = _safe_eval_reduce(expr, {"item": item})
                if r is not None:
                    return bool(r)
            except Exception:
                pass
        return False
    r = _safe_eval_reduce(expr, {"item": item})
    return bool(r) if r is not None else True


def _extract_reduce_field(item: Any, expr: str) -> Any:
    """提取 reduce map 表达式的字段。"""
    if not expr or not isinstance(item, dict):
        return item
    parts = expr.replace("item.", "").split(".")
    cur = item
    for p in parts:
        if isinstance(cur, dict) and p:
            cur = cur.get(p, "")
        else:
            return item
    return cur


# ═══════════════════════════════════════════════════════════════════════
#  节点执行器 — 通过 ExecCtx 获取 LLM/工具/运行时工厂
# ═══════════════════════════════════════════════════════════════════════

class _ExecCtx:
    """节点执行上下文 — 依赖注入容器"""
    __slots__ = ("llm", "tool_dispatch", "runtime_factory",
                 "retrieval_dispatch", "agent_dispatch", "on_event",
                 "on_token", "global_system", "step_mode", "step_budget",
                 "step_tools")

    def __init__(self,
                 llm: Optional[Callable] = None,
                 tool_dispatch: Optional[Callable] = None,
                 runtime_factory: Optional[Callable] = None,
                 retrieval_dispatch: Optional[Callable] = None,
                 agent_dispatch: Optional[Callable] = None,
                 on_event: Optional[Callable] = None,
                 on_token: Optional[Callable] = None,
                 global_system: str = "",
                 step_mode: str = "agent",
                 step_budget: int = 30,
                 step_tools: Optional[list] = None):
        # llm(prompt, system, model) → str
        self.llm = llm
        # tool_dispatch(name, args) → str
        self.tool_dispatch = tool_dispatch
        # runtime_factory(workflow, user_input) → Automaton
        self.runtime_factory = runtime_factory
        # retrieval_dispatch(query, config) → str
        self.retrieval_dispatch = retrieval_dispatch
        # agent_dispatch(node, inp) → str
        #   agent 节点执行器（目标驱动 react 循环，思考-工具调用交错）
        #   node 为引擎组装后的执行契约（含 system/prompt/goal/tools/max_turns
        #   与 _tools_defs 工具目录 / _dispatch 工具调度器 / _on_event 事件回传）
        self.agent_dispatch = agent_dispatch
        # on_event(event_type, data) → None
        self.on_event = on_event
        # on_token(token_text) → None（流式输出回调）
        self.on_token = on_token
        # global_system — OAF 顶层 identity.system_prompt 解析结果，
        # 作为 LLM 类节点（llm/router）未声明 system 时的全局兜底
        self.global_system = global_system
        # step_mode — 执行策略（execution.step_mode）
        #   "agent"（默认）: llm 节点由 agent 循环执行（深度自主，可深可浅）
        #   "shallow"      : llm 节点默认单发（depth: agent 可节点级开启循环）
        self.step_mode = step_mode
        # step_budget — 单步 react 循环最大轮次（成本刹车，默认 30）
        self.step_budget = step_budget
        # step_tools — 步骤级默认工具白名单（execution.tools）；
        #   llm 节点循环执行时未声明 tools 则使用它；仍无则禁用工具（纯思考）
        self.step_tools = list(step_tools or [])


def _make_llm_input(node: dict, inp: str) -> str:
    prompt = node.get("prompt", "")
    return f"{prompt}\n\n输入:\n{inp}" if inp else prompt


# ── 各节点类型执行器 ──

def _resolve_identity_system(identity: Any) -> str:
    """解析 OAF 顶层 identity.system_prompt，支持 external:./path.md 读外部文件。

    返回解析后的系统提示词字符串；无定义或读取失败返回 ""。
    """
    if not isinstance(identity, dict):
        return ""
    sp = identity.get("system_prompt", "")
    if not isinstance(sp, str) or not sp.strip():
        return ""
    sp = sp.strip()
    if sp.startswith("external:"):
        p = Path(sp[len("external:"):].strip())
        try:
            if p.exists():
                return p.read_text(encoding="utf-8").strip()
        except OSError:
            pass
        return ""
    return sp


def _match_route(results: dict, output: str, when: str) -> bool:
    """路由条件匹配：$path=value 等值 / $path 非空 / contains:X / 字面量包含。"""
    if not when:
        return True
    if when.startswith("$"):
        if when.startswith("$~") and "=" in when:
            # $~$.path=子串 包含匹配（值中任意位置含子串即命中）
            # 注意：when[2:] 取出的 path 已含 $（如 $.parse_request.action），直接使用
            path, want = when[2:].split("=", 1)
            return want in str(resolve_jsonpath(results, path))
        if "=" in when:
            path, want = when[1:].split("=", 1)
            return str(resolve_jsonpath(results, "$" + path)) == want
        val = str(resolve_jsonpath(results, when))
        return bool(val) and val not in ("", "False", "0")
    if when.startswith("contains:") and when[9:] in output:
        return True
    if when.startswith("not_contains:") and when[12:] not in output:
        return True
    if when == "has_error" and "error" in output.lower():
        return True
    if when == "no_error" and "error" not in output.lower():
        return True
    if not when.startswith(("contains:", "not_contains:")) \
            and when.lower() in output.lower():
        return True
    return False


def _exec_llm(ctx: _ExecCtx, node: dict, inp: str,
              results: dict, nid: str, dag: dict, **kw):
    """LLM 节点：默认由 agent 循环执行（深度自主，可深可浅）。

    执行策略（图顶层 execution.step_mode / 节点 depth）：
      - step_mode: agent（默认）— llm 节点走 agent 循环；无工具白名单时
        为纯思考循环，简单任务第一轮自然收敛（与单发等价，边际成本≈0）
      - step_mode: shallow — llm 节点默认单发（节点 depth: agent 可开启）
      - node.depth: 1 / single / shallow — 强制单发（节点级覆盖）
      - 确定性节点类型（tool/for_each/router/validate/parallel/...）
        天然豁免，不受本策略影响

    系统提示优先级：节点 system > identity.system_prompt > 默认。
    """
    depth = node.get("depth")
    use_loop = (depth in ("agent", "auto", "deep")
                or (depth is None and ctx.step_mode == "agent"))
    if use_loop and ctx.agent_dispatch:
        # 循环执行：复用 agent 执行链（契约组装 → agent_dispatch → 校验）
        # 未注入 agent_dispatch 时无感知降级为单发（向后兼容，保持原语义）
        _run_agent_loop(ctx, node, inp, results, nid, dag,
                        max_turns_default=ctx.step_budget,
                        tools_default=ctx.step_tools,
                        allow_all_when_missing=False)
        return
    prompt = _render_template(_make_llm_input(node, inp), results)
    system = (node.get("system")
              or ctx.global_system
              or f"你是工作流节点 [{nid}] 的执行者。")
    model = node.get("model", "")

    # 构建流式 token 回调
    def _on_tok(t: str):
        if ctx.on_event:
            ctx.on_event("node_token", {"node_id": nid, "token": t})
        if ctx.on_token:
            ctx.on_token(t)

    if ctx.llm:
        callable = ctx.llm
        try:
            # 尝试以流式方式调用（on_token 参数）
            import inspect
            sig = inspect.signature(callable)
            if "on_token" in sig.parameters:
                output = callable(prompt, system, model,
                                  on_token=_on_tok)
            else:
                output = callable(prompt, system, model)
        except Exception as e:
            # 流式调用失败：通知原因后降级为非流式重试一次（不再静默吞错）
            if ctx.on_event:
                ctx.on_event("node_token_fallback", {
                    "node_id": nid, "error": str(e)})
            try:
                output = callable(prompt, system, model)
            except Exception as e2:
                output = json.dumps(
                    {"error": f"LLM 调用失败（流式: {e}；"
                              f"非流式: {e2}）"},
                    ensure_ascii=False,
                )
    else:
        output = ""

    if not output:
        results[nid] = None
        return
    schema = node.get("output_schema")
    if schema and isinstance(schema, dict):
        try:
            parsed = json.loads(output)
            missing = [k for k in schema if k not in parsed]
            if missing:
                results[nid] = json.dumps(
                    {"error": f"输出缺少字段: {missing}", "partial": output},
                    ensure_ascii=False,
                )
                return
            results[nid] = json.dumps(parsed, ensure_ascii=False)
            return
        except json.JSONDecodeError:
            pass
    results[nid] = output

    # 支持 llm 节点 routes（按 LLM 输出或结果变量路由下游）
    routes = node.get("routes", [])
    if routes:
        for rt in routes:
            if _match_route(results, str(output), rt.get("when", "")):
                results[f"__route__{nid}"] = rt["to"]
                break


def _exec_tool(ctx: _ExecCtx, node: dict, inp: str,
               results: dict, nid: str, **kw):
    """工具节点：调用注册的工具。"""
    tool_name = node.get("tool", "")
    if not tool_name:
        results[nid] = json.dumps(
            {"error": f"tool 节点 [{nid}] 未指定 tool"},
            ensure_ascii=False,
        )
        return
    args = {}
    for k, v in node.get("args", {}).items():
        if isinstance(v, str) and v.startswith("$"):
            args[k] = resolve_jsonpath(results, v)
        else:
            args[k] = v
    # 确定性工具调用也发射事件（for_each 子节点/独立 tool 节点可见）：
    # 用户能观察到"查找/读取"步骤，而非黑盒直接出结果
    if ctx.on_event:
        ctx.on_event("node_tool_call", {
            "node_id": nid, "tool": tool_name, "args": args})
    try:
        if ctx.tool_dispatch:
            results[nid] = ctx.tool_dispatch(tool_name, args)
        else:
            results[nid] = json.dumps(
                {"error": "无工具调度器"}, ensure_ascii=False,
            )
    except Exception as e:
        results[nid] = json.dumps({"error": str(e)}, ensure_ascii=False)


def _exec_router(ctx: _ExecCtx, node: dict, inp: str,
                 results: dict, nid: str, **kw):
    """路由节点：LLM 判断后选择路径。"""
    routes = node.get("routes", [])
    if not routes:
        results[nid] = json.dumps(
            {"error": f"路由节点 [{nid}] 无 routes"},
            ensure_ascii=False,
        )
        return
    prompt = _make_llm_input(node, inp)
    system = (node.get("system")
              or ctx.global_system
              or (f"你是工作流路由节点 [{nid}]，判断输出走哪条路径。"
                  f"最后一行输出 ROUTE: <路径名>，只有一个词。"))
    output = ctx.llm(prompt, system, node.get("model", "")) if ctx.llm else ""
    results[nid] = output or json.dumps(
        {"error": "路由判断失败"}, ensure_ascii=False,
    )

    matched = ""
    for rt in routes:
        when = rt.get("when", "")
        to = rt["to"]
        if _match_route(results, output, when):
            matched = to
            break
    if matched:
        results[f"__route__{nid}"] = matched


def _exec_for_each(ctx: _ExecCtx, node: dict, inp: str,
                   results: dict, nid: str, dag: dict):
    """For_each 节点：遍历数组，对每项执行子节点。"""
    sub_nodes = node.get("node", [])
    if not sub_nodes:
        results[nid] = json.dumps(
            {"error": f"for_each [{nid}] 无子节点"},
            ensure_ascii=False,
        )
        return
    items_ref = node.get("items", "")
    if items_ref.startswith("$"):
        items = resolve_jsonpath(results, items_ref)
    else:
        items = inp
    if not isinstance(items, (list, tuple)):
        try:
            items = json.loads(items) if isinstance(items, str) else [items]
        except Exception:
            items = [items]
    items = items or []

    as_var = node.get("as", "item")
    sub_wf = {"nodes": sub_nodes}
    sub_dag = normalize_workflow(sub_wf)
    collected = []

    for idx, item in enumerate(items):
        sub_results = {"__input__": json.dumps(item, ensure_ascii=False)}
        sub_results[f"__for__{nid}"] = {"index": idx, as_var: item}
        for snid in sub_dag["order"]:
            if snid in sub_dag["node_map"]:
                sinp = json.dumps(item, ensure_ascii=False)
                _exec_node(
                    ctx, sub_dag["node_map"][snid],
                    sinp, sub_results, snid, sub_dag,
                )
        sub_out = _get_dag_output(sub_results, sub_dag)
        collected.append(sub_out)

    results[nid] = json.dumps(
        {"ok": True, "count": len(items), "collected": collected},
        ensure_ascii=False,
    )
    result_as = node.get("result_as", "")
    if result_as:
        results[result_as] = collected


# while 节点迭代次数比较表达式：iteration >= 3 / iterations > 5 等
# （通用受限求值，见 _exec_while 内 _safe_eval_reduce）


def _exec_while(ctx: _ExecCtx, node: dict, inp: str,
                results: dict, nid: str, dag: dict):
    """While 节点：条件为真时循环执行子节点直到收敛。"""
    sub_nodes = node.get("node", [])
    if not sub_nodes:
        results[nid] = json.dumps(
            {"error": f"while [{nid}] 无子节点"},
            ensure_ascii=False,
        )
        return
    condition = node.get("condition", "")
    max_iters = node.get("max_iterations", 20)
    sub_wf = {"nodes": sub_nodes}
    sub_dag = normalize_workflow(sub_wf)

    iteration = 0
    all_out = []
    seen = set()

    while iteration < max_iters:
        iteration += 1
        sub_results = dict(results)
        sub_results[f"__while__{nid}"] = {"iteration": iteration}

        if condition:
            cv = None
            if condition.startswith("$"):
                cv = resolve_jsonpath(sub_results, condition)
            elif any(op in condition for op in ("==", "!=", ">=", "<=", ">", "<")):
                # 表达式条件（如 iterations > 3 / iteration >= 3）：
                # 受限求值（禁止调用与 __ 访问），注入循环变量
                env = dict(sub_results)
                env["iteration"] = iteration
                env["iterations"] = iteration
                env["max_iterations"] = max_iters
                cv = _safe_eval_reduce(condition, env)
                if cv is None:
                    results[nid] = json.dumps(
                        {"error": f"while [{nid}] 条件表达式非法或含受限语法: {condition}"},
                        ensure_ascii=False,
                    )
                    return
            else:
                cv = str(sub_results.get(condition, inp))
            if not cv or str(cv) in ("", "False", "0"):
                break
        elif iteration > 1:
            break

        for snid in sub_dag["order"]:
            if snid in sub_dag["node_map"]:
                _exec_node(ctx, sub_dag["node_map"][snid],
                           inp, sub_results, snid, sub_dag)
        out = _get_dag_output(sub_results, sub_dag)
        all_out.append(out)

        h = hash(str(out))
        if h in seen:
            break
        seen.add(h)
        results.update(sub_results)

    results[nid] = json.dumps(
        {"ok": True, "iterations": iteration, "outputs": all_out},
        ensure_ascii=False,
    )


def _exec_subflow(ctx: _ExecCtx, node: dict, inp: str,
                  results: dict, nid: str, **kw):
    """Subflow 节点：递归执行另一个 OAF 工作流。"""
    oaf_path = node.get("oaf_path", "")
    if not oaf_path:
        results[nid] = json.dumps(
            {"error": f"subflow [{nid}] 未指定 oaf_path"},
            ensure_ascii=False,
        )
        return
    path = Path(oaf_path)
    if not path.exists():
        results[nid] = json.dumps(
            {"error": f"subflow 文件不存在: {path}"},
            ensure_ascii=False,
        )
        return
    try:
        import yaml
        sub_workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        # 兼容 oaf_schema.yaml：workflow 嵌套 vs 顶层定义（同 from_yaml）
        sub_workflow = sub_workflow.get("workflow", sub_workflow)
    except Exception as e:
        results[nid] = json.dumps(
            {"error": f"无法加载 subflow: {e}"},
            ensure_ascii=False,
        )
        return

    if not ctx.runtime_factory:
        results[nid] = json.dumps(
            {"ok": False, "error": "无 subflow 运行时工厂"},
            ensure_ascii=False,
        )
        return

    try:
        sub_runtime = ctx.runtime_factory(sub_workflow, inp)
        sub_runtime.run()
        out = _get_dag_output(sub_runtime._results, sub_runtime._dag)
        results[nid] = json.dumps({"ok": True, "output": out},
                                   ensure_ascii=False)
    except Exception as e:
        results[nid] = json.dumps(
            {"error": f"subflow 执行失败: {e}"},
            ensure_ascii=False,
        )


# ── Fanout-Reduce 节点 ──

# parallel 子节点 cid 分配：预分配递增序号（主线程串行，无竞态）
_parallel_seq = 0
_parallel_seq_lock = threading.Lock()


def _next_parallel_seq() -> int:
    global _parallel_seq
    with _parallel_seq_lock:
        _parallel_seq += 1
        return _parallel_seq


def _exec_parallel_node(ctx: _ExecCtx, node: dict, inp: str,
                        results: dict, nid: str, dag: dict):
    """并行扇出节点：并发执行全部子节点，屏障等待全部完成。

    子节点失败判定：执行异常 / 输出为 None / 输出为 {"error"...}，
    均计入 failed_ids，ok = 全部成功；无 id 子节点使用递增序号保证 cid 唯一。
    """
    children = node.get("children", node.get("nodes", []))
    if not children:
        results[nid] = json.dumps(
            {"error": f"parallel [{nid}] 无子节点"},
            ensure_ascii=False,
        )
        return

    collected = {}
    failed_ids = []

    def _run_one(child, cid):
        try:
            cr = dict(results)
            _exec_node(ctx, child, inp, cr, cid, dag)
            out = cr.get(cid)
            if out is None or (isinstance(out, str)
                               and out.startswith('{"error')):
                return cid, out, True
            return cid, out, False
        except Exception:
            return cid, None, True

    # 预分配 cid（提交前串行计算，避免线程内 id() 冲突）
    prepared = [(c, c.get("id") or f"{nid}_{_next_parallel_seq()}")
                for c in children]
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=min(len(children), 20)
    ) as pool:
        fut_map = {pool.submit(_run_one, c, cid): c
                   for c, cid in prepared}
        for f in concurrent.futures.as_completed(fut_map):
            try:
                cid, out, failed = f.result()
                collected[cid] = out
                if failed:
                    failed_ids.append(cid)
            except Exception:
                c = fut_map[f]
                cid = c.get("id", f"{nid}_?")
                collected[cid] = None
                failed_ids.append(cid)

    ordered = [collected.get(cid) for _, cid in prepared]
    results[nid] = json.dumps({
        "ok": len(failed_ids) == 0,
        "total": len(children),
        "failed": len(failed_ids),
        "failed_ids": failed_ids,
        "collected": ordered,
    }, ensure_ascii=False)
    results[f"__collected__{nid}"] = ordered


def _exec_reduce_node(ctx: _ExecCtx, node: dict, inp: str,
                      results: dict, nid: str, dag: dict):
    """归约节点：确定性操作序列（零 token）。"""
    ops = node.get("operations", node.get("ops", []))
    raw_data = inp
    if not raw_data:
        up = _get_upstream(nid, dag["edges"])
        for src in up:
            ck = f"__collected__{src}"
            if ck in results:
                raw_data = json.dumps(results[ck], ensure_ascii=False)
                break
            raw_data = results.get(src, "")

    try:
        data = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
    except Exception:
        data = raw_data
    items = data if isinstance(data, (list, tuple)) else [data]

    for op_def in ops:
        op = op_def.get("op", "")
        try:
            if op == "flatten":
                items = [
                    sub for batch in items
                    for sub in (batch if isinstance(batch, (list, tuple)) else [batch])
                ]
            elif op == "dedupe":
                key = op_def.get("key", "")
                seen = set()
                deduped = []
                for it in items:
                    k = (it.get(key, "")
                         if isinstance(it, dict) and key else str(it))
                    if k not in seen:
                        seen.add(k)
                        deduped.append(it)
                items = deduped
            elif op == "filter":
                items = [it for it in items
                         if _eval_reduce_expr(it, op_def.get("expr", ""))]
            elif op == "sort":
                by = op_def.get("by", "")
                desc = op_def.get("desc", False)
                if by:
                    items = sorted(
                        items,
                        key=lambda x: x.get(by, "") if isinstance(x, dict) else str(x),
                        reverse=desc,
                    )
                else:
                    items = sorted(items, key=str, reverse=desc)
            elif op == "map":
                items = [_extract_reduce_field(it, op_def.get("expr", ""))
                         for it in items]
            elif op == "limit":
                items = items[:int(op_def.get("n", 10))]
            elif op == "count":
                items = [{"count": len(items)}]
            elif op == "join":
                sep = op_def.get("sep", "\n")
                items = [sep.join(str(x) for x in items)]
            elif op == "group_by":
                key = op_def.get("key", "")
                groups = {}
                for it in items:
                    k = it.get(key, "") if isinstance(it, dict) else str(it)
                    groups.setdefault(k, []).append(it)
                items = [{"key": k, "items": v} for k, v in groups.items()]
        except Exception as e:
            results[nid] = json.dumps(
                {"error": f"reduce [{nid}] op={op}: {e}"},
                ensure_ascii=False,
            )
            return

    results[nid] = (
        json.dumps(items, ensure_ascii=False)
        if isinstance(items, list) else str(items)
    )


def _exec_validate_node(ctx: _ExecCtx, node: dict, inp: str,
                        results: dict, nid: str, **kw):
    """验证节点：对抗式/多视角验证，未通过则阻断数据流。"""
    vtype = node.get("validate_type", "adversarial")
    num = node.get("num_skeptics", 3)
    survived = True

    if vtype == "adversarial" and ctx.llm:
        for i in range(num):
            sp = (
                f"你是第{i+1}位独立怀疑者。严格审查，努力推翻以下发现。"
                f"最后一行输出：SURVIVED 或 FAILED"
            )
            prompt = f"发现:\n{inp}\n"
            if node.get("context"):
                prompt += f"\n背景:\n{node['context']}"
            try:
                r = ctx.llm(prompt, sp, "")
                if r and "FAILED" in r.upper()[:50]:
                    survived = False
                    break
            except Exception:
                pass
    elif vtype == "multi" and ctx.llm:
        lenses = node.get("lenses", {
            "correctness": "检查逻辑是否严密",
            "security": "检查潜在攻击面",
        })
        require_pass = node.get("require_pass", 2)
        passed = 0
        for key, desc in lenses.items():
            sp = (
                f"你是 [{key}] 视角的独立审查员。严格审查。"
                f"最后一行写结论：PASS 或 FAIL"
            )
            prompt = f"{desc}\n\n发现:\n{inp}"
            try:
                r = ctx.llm(prompt, sp, "")
                if r and "FAIL" not in r.upper()[:50]:
                    passed += 1
            except Exception:
                pass
        survived = passed >= require_pass

    if not survived:
        results[nid] = None
        results[f"__blocked__{nid}"] = json.dumps(
            {"reason": f"{vtype} 验证未通过"},
            ensure_ascii=False,
        )
        return
    results[nid] = inp
    results[f"__blocked__{nid}"] = ""


# —— Retrieval 输入源节点 ——

def _exec_retrieval(ctx: _ExecCtx, node: dict, inp: str,
                    results: dict, nid: str, **kw):
    """检索节点：调用向量检索/知识库搜索。

    支持三种模式：
      - query: 字符串（支持 $.path 引用 context）
      - source: 检索源名称（对应 retrieval.sources）
      - top_k: 返回结果数
    """
    query = node.get("query", inp)
    if isinstance(query, str) and query.startswith("$"):
        query = resolve_jsonpath(results, query)
    if not query:
        results[nid] = json.dumps(
            {"error": "检索查询为空"}, ensure_ascii=False)
        return
    top_k = node.get("top_k", 5)
    source = node.get("source", "default")
    try:
        if ctx.retrieval_dispatch:
            result = ctx.retrieval_dispatch(query, {
                "top_k": top_k, "source": source,
            })
            results[nid] = result
        else:
            # 无检索调度器时返回空
            results[nid] = json.dumps(
                {"ok": False, "error": "无检索调度器",
                 "note": "请通过 retrieval_dispatch 注册检索后端"},
                ensure_ascii=False,
            )
    except Exception as e:
        results[nid] = json.dumps(
            {"error": f"检索失败: {e}"}, ensure_ascii=False)


# ── Agent 节点（目标驱动 react 循环）──
# 契约组装逻辑供两类执行共用：
#   - agent 节点（type: agent）：显式声明，tools 缺省 = 顶层全部工具
#   - llm 节点深度循环（execution.step_mode=agent 或 node.depth=agent）：
#     tools 缺省 = execution.tools，仍无则禁用工具（纯思考循环）

def _make_agent_exec_node(ctx: _ExecCtx, node: dict, inp: str,
                          results: dict, nid: str, dag: dict,
                          max_turns_default: int,
                          tools_default: Optional[list] = None,
                          allow_all_when_missing: bool = False) -> dict:
    """组装 agent 执行契约（引擎纯净层，不实现循环本身）。

    执行器契约（外部注入，如 cli_lite 默认 react 执行器或 rivulet.core.Agent）:
      agent_dispatch(node, inp) → str
        node 内含: id/system/prompt(已渲染)/goal/tools/max_turns
                   _inp/_tools_defs(白名单过滤后工具目录)/_dispatch(工具调度器)
                   _on_event(事件回传: node_agent_think/node_tool_call/...)
    """
    prompt = _render_template(_make_llm_input(node, inp), results)
    system = (node.get("system")
              or ctx.global_system
              or f"你是工作流节点 [{nid}] 的执行者，自主推进任务直到完成。")
    tools_defs = dag.get("tools", []) or []
    allow = node.get("tools")
    if allow is None:
        if tools_default is not None:
            allow = list(tools_default)
        elif allow_all_when_missing:
            allow = [t.get("name") for t in tools_defs]
        else:
            allow = []  # 未声明白名单 → 循环内禁用工具（纯思考）
    if allow:
        tools_defs = [t for t in tools_defs if t.get("name") in allow]
    else:
        # 白名单为空（显式禁用或未声明且无默认）→ 循环内不注入任何工具（纯思考）
        tools_defs = []
    return {
        "id": nid,
        "system": system,
        "prompt": prompt,
        "goal": node.get("goal", ""),
        "tools": list(allow),
        "max_turns": int(node.get("max_turns") or max_turns_default),
        "_inp": inp,
        "_tools_defs": tools_defs,
        "_dispatch": ctx.tool_dispatch,
        "_on_event": ctx.on_event,
    }


def _run_agent_loop(ctx: _ExecCtx, node: dict, inp: str,
                    results: dict, nid: str, dag: dict,
                    max_turns_default: int,
                    tools_default: Optional[list] = None,
                    allow_all_when_missing: bool = False):
    """执行 agent 循环并落结果：契约组装 → agent_dispatch → 结果校验。

    未注入 agent_dispatch → 节点报错（同 tool 节点无调度器语义）。
    output_schema 校验（同 llm 节点语义：仅 JSON 输出时校验键存在性）。
    输出后处理：支持节点 routes（has_error/no_error/字面量包含等条件路由）。
    """
    if not ctx.agent_dispatch:
        results[nid] = json.dumps(
            {"error": f"节点 [{nid}] 需要 agent 循环执行但未注入"
                      f"agent_dispatch 调度器（见 oaf_schema.yaml 依赖注入；"
                      f"可用 depth: 1 强制单发）"},
            ensure_ascii=False,
        )
        return
    exec_node = _make_agent_exec_node(
        ctx, node, inp, results, nid, dag,
        max_turns_default=max_turns_default,
        tools_default=tools_default,
        allow_all_when_missing=allow_all_when_missing,
    )
    try:
        output = ctx.agent_dispatch(exec_node, inp)
    except Exception as e:
        output = json.dumps(
            {"error": f"节点 [{nid}] 执行失败: {e}"},
            ensure_ascii=False,
        )
    if not output:
        results[nid] = None
        return
    # output_schema 校验（同 llm 节点语义：键存在性，不校验类型）
    schema = node.get("output_schema")
    if schema and isinstance(schema, dict):
        try:
            parsed = json.loads(output)
            missing = [k for k in schema if k not in parsed]
            if missing:
                results[nid] = json.dumps(
                    {"error": f"输出缺少字段: {missing}", "partial": output},
                    ensure_ascii=False,
                )
                return
            results[nid] = json.dumps(parsed, ensure_ascii=False)
            return
        except json.JSONDecodeError:
            pass
    results[nid] = output
    # 支持循环节点 routes（按输出/结果变量路由下游）
    routes = node.get("routes", [])
    if routes:
        for rt in routes:
            if _match_route(results, str(output), rt.get("when", "")):
                results[f"__route__{nid}"] = rt["to"]
                break


def _exec_agent(ctx: _ExecCtx, node: dict, inp: str,
                results: dict, nid: str, dag: dict, **kw):
    """Agent 节点：目标驱动 react 循环（思考-工具调用交错）。

    引擎职责（保持纯净，不实现循环本身）：
      1. 渲染 prompt（{{$.path}} 模板）与输入拼接
      2. 组装执行契约 node（system/goal/tools 白名单/max_turns）
      3. 注入顶层工具目录（白名单过滤）与工具调度器
      4. 调用外部 agent_dispatch(node, inp) → str
      5. output_schema 校验 + routes 路由（同 llm 节点语义）

    tools 缺省 = 顶层全部工具；max_turns 缺省 = execution.step_budget。
    """
    _run_agent_loop(ctx, node, inp, results, nid, dag,
                    max_turns_default=ctx.step_budget,
                    tools_default=None,
                    allow_all_when_missing=True)


# ── 统一派发 ──

_NODE_DISPATCH = {
    NT_LLM: _exec_llm,
    NT_TOOL: _exec_tool,
    NT_ROUTER: _exec_router,
    NT_FOR_EACH: _exec_for_each,
    NT_WHILE: _exec_while,
    NT_SUBFLOW: _exec_subflow,
    NT_PARALLEL: _exec_parallel_node,
    NT_REDUCE: _exec_reduce_node,
    NT_VALIDATE: _exec_validate_node,
    NT_RETRIEVAL: _exec_retrieval,
    NT_AGENT: _exec_agent,
}


def _merge_top_level(oaf: dict) -> dict:
    """嵌套格式（{identity, tools, ..., workflow: {...}}）→ 顶层块合并进 workflow。

    顶层可合并键: identity / tools / retrieval / session（agent 节点的工具目录
    来自 tools，必须随 workflow 一起进入 normalize_workflow）。
    顶层展开格式（workflow 即 oaf 本身）原样返回。
    """
    wf = oaf.get("workflow")
    if wf is None or wf is oaf:
        return oaf
    merged = dict(wf)
    for k in ("identity", "tools", "retrieval", "session", "execution"):
        if k in oaf and oaf[k] is not None:
            merged[k] = oaf[k]
    return merged


def _exec_node(ctx: _ExecCtx, node: dict, inp: str,
               results: dict, nid: str, dag: dict):
    """根据节点类型派发到对应执行器。"""
    nt = node.get("type", NT_LLM)
    executor = _NODE_DISPATCH.get(nt)
    if executor is None:
        results[nid] = json.dumps(
            {"error": f"未知节点类型: {nt}"},
            ensure_ascii=False,
        )
        return
    try:
        executor(ctx, node, inp, results, nid, dag=dag)
    except Exception as e:
        results[nid] = json.dumps(
            {"error": f"节点 [{nid}] 异常: {e}"},
            ensure_ascii=False,
        )


# ═══════════════════════════════════════════════════════════════════════
#  Automaton — 迭代器式工作流执行内核
# ═══════════════════════════════════════════════════════════════════════

class Automaton:
    """运行时迭代器 — 零依赖工作流执行内核。

    本质是一个 Python 迭代器（__iter__ / __next__），
    在 OAF 定义的工作流图上逐节点前进。

    LLM 和工具通过依赖注入传入，与 rivulet 框架彻底解耦。
    可独立部署（只需复制本文件 + pyyaml）。

    用法:
        # 迭代器模式 — 逐步骤观察
        runtime = Automaton.from_yaml("agent.yaml", llm=my_func)
        for step in runtime:
            print(f"[{step.node_id}] {step.status}: {step.output[:80]}")

        # 一键运行
        result = runtime.run()

        # 从 dict 手动构造
        runtime = Automaton(oaf_dict, llm=my_func, tool_dispatch=my_tools)
    """

    def __init__(self,
                 workflow: dict,
                 *,
                 llm: Callable[[str, Optional[str], Optional[str]], str] = None,
                 tool_dispatch: Callable[[str, dict], str] = None,
                 retrieval_dispatch: Callable[[str, dict], str] = None,
                 agent_dispatch: Callable[[dict, str], str] = None,
                 user_input: str = "",
                 on_token: Optional[Callable[[str], None]] = None,
                 on_event: Optional[Callable[[str, dict], None]] = None):
        self._dag = normalize_workflow(workflow)
        self._user_input = user_input
        self._on_token = on_token
        self._on_event = on_event
        self._trace_log: list[dict] = []
        # OAF 顶层 identity.system_prompt → 全局系统提示兜底
        # （支持 external:./path.md；节点 system 优先于它）
        self._global_system = _resolve_identity_system(workflow.get("identity"))
        # execution 块 → 执行策略（图定义边界，Agent 自主选择深度）
        #   step_mode: agent（默认）| shallow
        #   step_budget: 单步 react 循环最大轮次（成本刹车，默认 30）
        #   tools: 步骤级默认工具白名单（llm 节点循环时的工具源）
        _ex = workflow.get("execution") or {}
        self._step_mode = _ex.get("step_mode", "agent") or "agent"
        try:
            self._step_budget = int(_ex.get("step_budget", 30) or 30)
        except (TypeError, ValueError):
            self._step_budget = 30
        self._step_tools = list(_ex.get("tools") or [])

        def _runtime_factory(wf: dict, ui: str) -> "Automaton":
            return Automaton(
                wf, llm=llm, tool_dispatch=tool_dispatch,
                retrieval_dispatch=retrieval_dispatch,
                agent_dispatch=agent_dispatch,
                user_input=ui, on_token=on_token,
                on_event=on_event,
            )

        def _event_proxy(evt: str, data: dict):
            if on_event:
                on_event(evt, data)

        # —— 打断机制（A 基础 flag + C 流式 token 检查）——
        # 线程安全 Event；request_interrupt() 由外部（监听线程/CLI）置位，
        # 引擎在节点边界（__next__）与流式 token（_wrap_llm）处检查。
        self._interrupt = threading.Event()
        if llm:
            llm = self._wrap_llm(llm)

        self._ctx = _ExecCtx(
            llm=llm,
            tool_dispatch=tool_dispatch,
            runtime_factory=_runtime_factory,
            retrieval_dispatch=retrieval_dispatch,
            agent_dispatch=agent_dispatch,
            on_event=_event_proxy,
            on_token=on_token,
            global_system=self._global_system,
            step_mode=self._step_mode,
            step_budget=self._step_budget,
            step_tools=self._step_tools,
        )
        # —— agent loop 模式标记（workflow.loop: true 时由 cli_lite 进入多轮会话）——
        self._loop_enabled = bool(workflow.get("loop", False))
        self.reset()

    # ── 工厂 ──

    @classmethod
    def from_yaml(cls, path: str, **kwargs) -> "Automaton":
        """从 OAF YAML 文件加载工作流图。"""
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"OAF 文件不存在: {path}")
        import yaml
        oaf = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        # 兼容 oaf_schema.yaml：workflow 嵌套 vs 顶层定义
        # 嵌套格式时合并顶层 identity/tools/retrieval/session 进 workflow
        workflow = _merge_top_level(oaf)
        return cls(workflow, **kwargs)

    # ── 打断机制 ──

    def request_interrupt(self):
        """请求打断当前执行（线程安全，可跨线程调用）。

        引擎会在下一个节点边界或流式 token 处中止执行，
        run() 返回结果带 interrupted=True / stop_reason="interrupted"。
        """
        self._interrupt.set()

    def clear_interrupt(self):
        """清除打断请求（多轮会话每轮执行前调用）。"""
        self._interrupt.clear()

    @property
    def interrupted(self) -> bool:
        """是否已请求打断。"""
        return self._interrupt.is_set()

    def _check_interrupt(self):
        """节点边界打断检查：flag 置位时抛出 InterruptRequested。"""
        if self._interrupt.is_set():
            self._interrupt.clear()
            raise InterruptRequested("执行被用户打断")

    def _wrap_llm(self, llm: Callable) -> Callable:
        """包装 LLM callable，注入打断检查（C 流式 token 级）。

        每次调用前与每个 on_token 回调前检查打断请求；
        不修改原始 callable，仅返回包装器。
        """
        def _checked(prompt: str, system: str = "", model: str = "",
                     on_token: Optional[Callable[[str], None]] = None) -> str:
            self._check_interrupt()
            if on_token is None:
                return llm(prompt, system, model)
            def _tok(t: str):
                self._check_interrupt()
                on_token(t)
            return llm(prompt, system, model, on_token=_tok)
        return _checked

    # ── 迭代器协议 ──

    def reset(self):
        """重置迭代器状态到初始。"""
        self._results: Dict[str, Any] = {"__input__": self._user_input}
        self._errors: Dict[str, str] = {}
        self._routes: Dict[str, str] = {}
        self._blocked: Dict[str, str] = {}
        self._visited: set = set()
        self._queue: List[str] = (
            [self._dag["start"]] if self._dag["start"] else []
        )
        self._done: bool = False
        self._step_count: int = 0

    def __iter__(self) -> "Automaton":
        self.reset()
        return self

    def __next__(self) -> StepResult:
        """执行下一步，返回单步快照。

        每调用一次 next()，从队列取一个节点执行。
        执行后自动将下游节点加入队列。
        """
        import time as _time

        # 打断检查（A 节点边界）：flag 置位时中止执行
        self._check_interrupt()

        if self._done or not self._queue:
            self._done = True
            raise StopIteration

        # 跳过已访问节点
        nid = self._queue.pop(0)
        while nid in self._visited and self._queue:
            nid = self._queue.pop(0)
        if nid in self._visited:
            self._done = True
            raise StopIteration

        self._visited.add(nid)
        node = self._dag["node_map"].get(nid)
        t0 = _time.time()

        # 节点不存在
        if node is None:
            sr = StepResult(nid, "unknown", "error",
                            "", "节点不存在于 DAG",
                            start_time=t0, duration=0, event="node_error")
            self._errors[nid] = "节点不存在"
            self._trace_log.append({"node": nid, "event": "error",
                                     "reason": "节点不存在"})
            if self._ctx.on_event:
                self._ctx.on_event("node_error", {"node_id": nid,
                    "node_type": "unknown", "error": "节点不存在"})
            self._queue_next(nid)
            self._step_count += 1
            return sr

        # 发出 node_start 事件
        nt = node.get("type", "")
        if self._ctx.on_event:
            self._ctx.on_event("node_start", {
                "node_id": nid, "node_type": nt, "time": t0,
            })

        # 收集上游输入 + 边变换 + 边验证
        upstream = _get_upstream(nid, self._dag["edges"])
        inp_parts = []
        skip = False
        for src in upstream:
            if src not in self._results:
                # 上游未执行（如路由未经过的分支），忽略而非跳过
                continue
            raw = self._results.get(src)
            if raw is None:
                skip = True
                break
            if raw and raw != "__NULL__":
                # 边变换
                for e in self._dag["edges"]:
                    if (e["from"] == src and e["to"] == nid
                            and e.get("transform")):
                        raw = apply_edge_transform(raw, e["transform"])
                # 验证阻断
                bk = f"__blocked__{src}"
                if bk in self._results and self._results.get(bk):
                    self._blocked[nid] = f"上游 {src} 被验证阻断"
                    skip = True
                    break
                inp_parts.append(str(raw))

        if skip:
            dur = _time.time() - t0
            sr = StepResult(nid, nt, "skipped",
                            "", "上游无有效输入或已被阻断",
                            start_time=t0, duration=dur, event="node_skip")
            self._results[nid] = None
            self._trace_log.append({"node": nid, "event": "skip",
                                     "reason": "上游无有效输入"})
            if self._ctx.on_event:
                self._ctx.on_event("node_skip", {"node_id": nid,
                    "node_type": nt, "reason": "上游无有效输入"})
            self._queue_next(nid)
            self._step_count += 1
            return sr

        inp = ("\n---\n".join(inp_parts) if inp_parts
               else (self._user_input if nid == self._dag["start"] else ""))

        # 执行节点
        _exec_node(self._ctx, node, inp, self._results, nid, self._dag)

        dur = _time.time() - t0

        # 提取路由和阻断标记
        rk = f"__route__{nid}"
        if rk in self._results:
            self._routes[nid] = self._results.pop(rk)
        bk = f"__blocked__{nid}"
        if bk in self._results and self._results.get(bk):
            self._blocked[nid] = self._results.pop(bk)

        # 构建 StepResult
        output = self._results.get(nid, "")
        status = "ok"
        error = ""
        if nid in self._errors:
            status = "error"
            error = self._errors[nid]
        elif nid in self._blocked:
            status = "blocked"
            error = self._blocked[nid]
        elif output is None:
            status = "error"
            error = "节点返回空"
        elif isinstance(output, str) and output.startswith('{"error'):
            status = "error"
            error = output[:200]

        evt = ("node_error" if status == "error"
               else "node_end")
        sr = StepResult(nid, nt, status,
                        str(output)[:500] if output else "",
                        error, start_time=t0, duration=dur, event=evt)

        self._trace_log.append({"node": nid, "type": nt,
                                 "status": status, "duration": dur})
        if self._ctx.on_event:
            self._ctx.on_event(evt, {
                "node_id": nid, "node_type": nt, "status": status,
                "duration": dur, "time": _time.time(),
                "error": error,
                # 节点输出内容（截断 1000，供终端展示每步模型生成结果）
                "output": str(output)[:1000] if output else "",
                # 完整节点输出（不截断）：渲染层做结构化摘要（如 for_each
                # 的 collected 关键字段）时使用，避免截断 JSON 无法解析
                "output_full": str(output) if output else "",
            })

        # 队列下游节点
        self._queue_next(nid)
        self._step_count += 1
        return sr

    def _queue_next(self, nid: str):
        """将 nid 的下游节点加入 BFS 队列（考虑路由条件）。"""
        downstream = _get_downstream(nid, self._dag["edges"], self._results)
        if nid in self._routes:
            downstream = [d for d in downstream
                          if d == self._routes[nid]]
        for nxt in downstream:
            if nxt not in self._visited and nxt not in self._queue:
                self._queue.append(nxt)

    # ── 便捷方法 ──

    def run(self, stream: bool = False) -> dict:
        """迭代至完成，返回聚合结果字典。

        stream=True 时实时输出 LLM token 到 stdout。
        打断：request_interrupt() / Ctrl+C 在节点边界或流式 token 处中止，
        返回结果带 interrupted=True、stop_reason="interrupted" 与部分结果。
        """
        interrupted = False
        try:
            if stream:
                def _on_tok(t: str):
                    print(t, end="", flush=True)
                saved = self._on_token
                self._on_token = _on_tok
                try:
                    for _ in self:
                        pass
                finally:
                    self._on_token = saved
                print()
            else:
                for _ in self:
                    pass
        except InterruptRequested:
            interrupted = True
        except KeyboardInterrupt:
            self._interrupt.set()
            interrupted = True
        return {
            "ok": (not self._errors) and not interrupted,
            "output": _get_dag_output(self._results, self._dag),
            "results": {
                k: v for k, v in self._results.items()
                if not k.startswith("__")
            },
            "errors": dict(self._errors),
            "routes": dict(self._routes),
            "blocked": dict(self._blocked),
            "steps": self._step_count,
            "trace": list(self._trace_log),
            "interrupted": interrupted,
            "stop_reason": "interrupted" if interrupted else "",
        }

    @property
    def state(self) -> dict:
        """当前迭代器状态快照（用于序列化/检查点）。"""
        return {
            "results": dict(self._results),
            "errors": dict(self._errors),
            "routes": dict(self._routes),
            "blocked": dict(self._blocked),
            "visited": list(self._visited),
            "queue": list(self._queue),
            "done": self._done,
            "step_count": self._step_count,
        }

    # ── REST API 服务 ——

    @classmethod
    def serve(cls, oaf_path: str, host: str = "127.0.0.1",
              port: int = 8888, **kwargs):
        """启动 REST API 服务，暴露工作流为 HTTP 接口（支持多轮会话+压缩）。

        端点：
          POST /run      执行工作流（body: {"query", "session_id", "stream"}）
          GET  /health   健康检查
          GET  /schema   返回 OAF Schema 描述
          GET  /session/<id>   查看会话历史
          POST /session/reset  清空会话（body: {"session_id"}）

        会话（OAF 顶层 session 块配置，默认启用）：
          每次请求把历史上下文注入工作流 $.__input__，
          历史占用超阈值时自动压缩（保留最后用户消息，语义同 core.compact）。
        """
        import yaml
        oaf = yaml.safe_load(Path(oaf_path).read_text(encoding="utf-8")) or {}
        # 嵌套格式时合并顶层 identity/tools/retrieval 进 workflow
        workflow = _merge_top_level(oaf)
        # 会话配置
        sess_cfg = oaf.get("session", {}) or {}
        sess_enabled = sess_cfg.get("enabled", True)
        compact_ratio = sess_cfg.get("compact_ratio", 0.8)
        context_len = sess_cfg.get("context_len", 32000)
        llm_func = kwargs.get("llm")
        _sessions: Dict[str, SessionContext] = {}
        _session_lock = threading.Lock()

        def _get_session(sid: str) -> SessionContext:
            with _session_lock:
                if sid not in _sessions:
                    _sessions[sid] = SessionContext(
                        compact_ratio=compact_ratio,
                        context_len=context_len,
                    )
                return _sessions[sid]

        try:
            from http.server import HTTPServer, BaseHTTPRequestHandler

            class _Handler(BaseHTTPRequestHandler):
                def log_message(self, fmt, *a):
                    pass  # 静默日志

                def _send_json(self, data, status=200):
                    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type",
                                     "application/json; charset=utf-8")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self):
                    if self.path == "/health":
                        self._send_json({"status": "ok",
                                         "oaf": oaf_path})
                    elif self.path == "/schema":
                        # 返回工作流节点摘要
                        nodes = [{"id": n.get("id"),
                                  "type": n.get("type")}
                                 for n in workflow.get("nodes", [])]
                        self._send_json({
                            "nodes": nodes,
                            "edges": workflow.get("edges", []),
                        })
                    elif self.path.startswith("/session/"):
                        sid = self.path[len("/session/"):]
                        if not sess_enabled:
                            self._send_json({"error": "会话未启用"}, 400)
                            return
                        with _session_lock:
                            sess = _sessions.get(sid)
                        if sess is None:
                            self._send_json({"error": f"会话不存在: {sid}"},
                                            404)
                            return
                        self._send_json({
                            "session_id": sid,
                            "messages": list(sess.messages),
                            "usage": f"{sess._estimate_usage()*100:.0f}%",
                            "compact_count": sess.compact_count,
                        })
                    else:
                        self._send_json({"error": "not found"}, 404)

                def do_OPTIONS(self):
                    self.send_response(200)
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Access-Control-Allow-Methods",
                                     "GET, POST, OPTIONS")
                    self.send_header("Access-Control-Allow-Headers",
                                     "Content-Type")
                    self.end_headers()

                def do_POST(self):
                    if self.path == "/session/reset":
                        length = int(self.headers.get("Content-Length", 0))
                        body = self.rfile.read(length) if length else b"{}"
                        try:
                            req = json.loads(body or b"{}")
                        except Exception:
                            req = {}
                        sid = req.get("session_id", "")
                        with _session_lock:
                            if sid:
                                _sessions.pop(sid, None)
                                cleared = [sid]
                            else:
                                cleared = list(_sessions.keys())
                                _sessions.clear()
                        self._send_json({"ok": True,
                                         "cleared": cleared})
                        return
                    if self.path != "/run":
                        self._send_json({"error": "not found"}, 404)
                        return
                    length = int(self.headers.get("Content-Length", 0))
                    if length == 0:
                        self._send_json({"error": "empty body"}, 400)
                        return
                    body = self.rfile.read(length)
                    try:
                        req = json.loads(body)
                    except Exception:
                        self._send_json({"error": "invalid json"}, 400)
                        return
                    query = req.get("query", "")
                    stream_mode = req.get("stream", False)
                    sid = req.get("session_id", "") or "default"
                    try:
                        # —— 会话上下文：历史累积 + 超阈值压缩（保留最后用户消息）——
                        # 注意：stream=true 时 token 实时打印到服务端控制台（非 HTTP SSE）
                        compact_info = None
                        if sess_enabled:
                            sess = None
                            with _session_lock:
                                sess = _sessions.get(sid)
                                if sess is None:
                                    sess = SessionContext(
                                        compact_ratio=compact_ratio,
                                        context_len=context_len,
                                    )
                                    _sessions[sid] = sess
                                sess.messages.append(
                                    {"role": "user", "content": query})
                            if sess.should_compact():
                                compact_info = sess.compact(llm_func)
                                print(f"  会话 [{sid}] 压缩: "
                                      f"{compact_info['before']}条→"
                                      f"{compact_info['after']}条 "
                                      f"(保留用户消息: "
                                      f"{'是' if compact_info['kept_user'] else '否'})")
                            # 历史（含压缩摘要）+ 当前用户消息 注入工作流输入
                            user_input = sess.build_prompt_context(query)
                        else:
                            user_input = query
                        rt = cls(workflow, user_input=user_input, **kwargs)
                        result = rt.run(stream=stream_mode)
                        # —— 记录助手输出到会话 ——
                        output = result.get("output", "")
                        if sess_enabled and output:
                            with _session_lock:
                                sess.messages.append(
                                    {"role": "assistant",
                                     "content": str(output)[:5000]})
                        if compact_info:
                            result["compact"] = compact_info
                        result["session_id"] = sid
                        if sess_enabled:
                            result["session_history"] = list(sess.messages)
                            result["session_usage"] = \
                                f"{sess._estimate_usage()*100:.0f}%"
                        self._send_json(result)
                    except Exception as e:
                        self._send_json({"ok": False, "error": str(e)}, 500)

            server = HTTPServer((host, port), _Handler)
            print(f"  Serve: {oaf_path} on http://{host}:{port}")
            print(f"  POST /run    执行工作流")
            print(f"  GET  /health 健康检查")
            print(f"  GET  /schema 工作流描述")
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                print("\n  Serve 已停止")
                server.server_close()
        except Exception as e:
            print(f"  Serve 启动失败: {e}")


# ═══════════════════════════════════════════════════════════════════════
#  SessionContext — serve 模式会话上下文与压缩
#  语义与 core.Agent.compact 一致：超阈值压缩时保留最后一条用户消息，
#  防止模型忘记用户刚说的话。
# ═══════════════════════════════════════════════════════════════════════

_SURROGATE_RE = None


def _sanitize_surrogates(s) -> str:
    """把非法代理字符（\\ud800-\\udfff）替换为 U+FFFD。

    终端输入/流式解码异常时可能产生 surrogate（如 emoji 被错误解码），
    直接 json.dumps(ensure_ascii=False)+encode('utf-8') 会抛
    UnicodeEncodeError；统一在入口处清洗，保证下游序列化安全。
    """
    if not isinstance(s, str) or not s:
        return str(s) if s is not None else ""
    global _SURROGATE_RE
    if _SURROGATE_RE is None:
        import re as _re
        _SURROGATE_RE = _re.compile(
            r"[\ud800-\udfff]", _re.UNICODE)
    return _SURROGATE_RE.sub("\ufffd", s)


class SessionContext:
    """serve 模式多轮会话上下文：累积对话历史，超阈值自动压缩。

    配置（OAF 顶层 session 块）：
        session:
          enabled: true
          compact_ratio: 0.8      # 占用阈值（默认 0.8）
          context_len: 32000      # 模型上下文长度（默认 32000）

    压缩语义（与 core.Agent.compact 一致）：
        历史 → [system 压缩摘要, user 最后用户消息]
    """

    def __init__(self, compact_ratio: float = 0.8,
                 context_len: int = 32000):
        self.messages: list = []
        self.compact_ratio = compact_ratio
        self.context_len = context_len
        self.compact_count = 0

    def _estimate_usage(self) -> float:
        if not self.messages:
            return 0.0
        text = json.dumps(self.messages, ensure_ascii=False)
        # errors=replace：消息含非法 surrogate 时容错（不中断会话）
        return (len(text.encode("utf-8", errors="replace")) // 3) / self.context_len

    def should_compact(self) -> bool:
        return self._estimate_usage() >= self.compact_ratio

    def compact(self,
                llm: Optional[Callable] = None) -> dict:
        """压缩历史：LLM 摘要 + 保留最后一条用户消息。

        返回压缩记录 dict（compacted/before/after/ratio/kept_user）。
        摘要失败时降级为占位文本，不阻断。
        """
        last_user = ""
        for m in reversed(self.messages):
            if m.get("role") == "user" and m.get("content"):
                last_user = str(m["content"]).strip()
                break
        before = len(self.messages)
        ratio = self._estimate_usage()
        summary = ""
        if llm:
            try:
                # 必须把对话历史传给 LLM，否则模型看不到内容、摘要会变成
                # 空泛废话（历史实质丢失）。JSON 序列化保真 role/content。
                _hist = _sanitize_surrogates(
                    json.dumps(self.messages, ensure_ascii=False))
                r = llm(
                    "请对以下对话做简洁摘要，保留关键决策、结论和未完成事项。"
                    "对话内容如下（JSON 数组，每项 role/content）：\n\n"
                    f"{_hist}\n\n"
                    "请直接输出摘要正文（200 字以内），不要输出 JSON。",
                    "你是对话摘要助手。", "",
                )
                if r and not r.startswith("{"):
                    summary = r.strip()
            except Exception:
                summary = ""
        if not summary:
            summary = (f"（上下文压缩 #{self.compact_count + 1}，"
                       f"压缩前占用 {ratio*100:.0f}%）")
        self.messages = [
            {"role": "system",
             "content": f"[上下文压缩 #{self.compact_count + 1}] {summary}"},
        ]
        if last_user:
            self.messages.append({"role": "user", "content": last_user})
        self.compact_count += 1
        return {
            "compacted": True,
            "before": before,
            "after": len(self.messages),
            "ratio": f"{ratio*100:.0f}%",
            "kept_user": bool(last_user),
            "summary": summary[:200],
        }

    def build_prompt_context(self, query: str) -> str:
        """构造注入工作流的上下文：工作目录标识 + 历史（含压缩摘要）+ 当前用户消息。

        工作流起始节点通过 $.__input__ 即可拿到完整对话上下文。
        """
        parts = []
        # 工作目录标识：给 LLM 绝对路径锚点 + 相对引用约定（输入/输出目录）
        parts.append(
            "[工作目录]\n"
            f"当前工作目录（绝对路径）: {Path.cwd()}\n"
            "- ./input/ 用户提供的输入文件通常放在这里（用户指定绝对路径的除外）\n"
            "- ./output/ 产出文件统一写入此目录\n"
            "- ./memory.json 跨会话记忆文件（存在时）"
        )
        for m in self.messages:
            role = m.get("role", "")
            content = str(m.get("content", ""))
            if role == "system":
                parts.append(f"[历史摘要]\n{content}")
            elif role == "user":
                parts.append(f"[用户消息]\n{content}")
            elif role == "assistant":
                parts.append(f"[助手回复]\n{content}")
        parts.append(f"[当前用户消息]\n{query}")
        return "\n\n".join(parts)


# ═══════════════════════════════════════════════════════════════════════
#  LiteMemory — loop 模式轻量跨会话记忆
#  语义同 core.MemoryStore：用户偏好 / 项目事实 / 经验教训 / 技术决策
# ═══════════════════════════════════════════════════════════════════════

class LiteMemory:
    """轻量跨会话记忆（memory.json），workflow.loop: true 时自动启用。

    文件默认位于 CWD/memory.json，可用 OAF 顶层 session.memory_path 覆盖。
    每轮循环自动注入记忆上下文；对话中可用 /remember 或 /memory 命令维护。
    """

    def __init__(self, path: str = "memory.json"):
        self.path = Path(path)
        self.data: Dict[str, list] = {
            "preferences": [],  # 用户偏好
            "facts": [],        # 项目事实
            "lessons": [],      # 经验教训
            "decisions": [],    # 技术决策
        }
        if self.path.exists():
            try:
                loaded = json.loads(
                    self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for k in self.data:
                        if isinstance(loaded.get(k), list):
                            self.data[k] = loaded[k]
            except Exception:
                pass

    def context(self) -> str:
        """构造注入每轮工作流的记忆上下文（无记忆时返回空串）。"""
        parts = []
        for k, v in self.data.items():
            if v:
                parts.append(f"- {k}: " + " | ".join(str(x) for x in v))
        return "\n".join(parts)

    def save(self, text: str) -> dict:
        """新增一条记忆，按关键词自动归类并落盘。返回各类计数。"""
        t = _sanitize_surrogates(str(text).strip())
        if t:
            low = t.lower()
            if any(w in t for w in ("偏好", "喜欢", "希望")) or \
                    "prefer" in low:
                self.data["preferences"].append(t)
            elif any(w in t for w in ("经验", "教训")) or "lesson" in low:
                self.data["lessons"].append(t)
            elif any(w in t for w in ("决策", "决定", "选择")) or \
                    "decide" in low:
                self.data["decisions"].append(t)
            else:
                self.data["facts"].append(t)
            try:
                self.path.write_text(
                    json.dumps(self.data, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception:
                pass
        return {k: len(v) for k, v in self.data.items()}

    def clear(self):
        self.data = {k: [] for k in self.data}
        try:
            self.path.unlink(missing_ok=True)
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════════════
#  agent loop — workflow.loop: true 多轮会话模式
#  自动启用：记忆文件（LiteMemory）+ 上下文压缩（SessionContext，rivulet 同款）
# ═══════════════════════════════════════════════════════════════════════

# 当前活动 run_loop 的提问服务（单实例多轮会话）：cli 层 _ask_user 经此取
# 答案——所有 stdin 输入由 run_loop 的唯一监听线程读取，提问答案走 ask_q
# 队列，避免多线程 input() 竞争导致"提问后需先回车才有反应"
_active_ask = [None]


def ask_user(question: str, options=None, title: str = "提问") -> str:
    """统一提问服务（供 cli/office 层调用，自动适配环境）。

    run_loop 活跃时经其唯一 stdin 监听线程取答案（ask_q 队列，无多线程
    input() 竞争，用户输入即时生效）；非 loop 环境（单次执行/脚本）直接
    input()。非交互终端（管道/服务）返回空串不阻塞。
    """
    svc = _active_ask[0]
    if svc is not None:
        return svc(question, options or [], title)
    if not sys.stdin or not sys.stdin.isatty():
        return ""
    opts = options or []
    print(f"\n[❓ {title}] {question}", flush=True)
    for i, o in enumerate(opts[:3], 1):
        lbl = o.get("label", str(o)) if isinstance(o, dict) else str(o)
        desc = o.get("description", "") if isinstance(o, dict) else ""
        line = f"  [{chr(64 + i)}] {lbl}"
        if desc:
            line += f"  ({desc})"
        print(line, flush=True)
    if opts:
        print("  [D] 自行输入", flush=True)
    try:
        ans = input("请输入指令 > ").strip()
        c = ans.upper()
        if c in ("A", "B", "C") and len(opts) >= ord(c) - ord("A") + 1:
            o = opts[ord(c) - ord("A")]
            return o.get("label", str(o)) if isinstance(o, dict) else str(o)
        return ans
    except (EOFError, KeyboardInterrupt):
        return ""


def run_loop(workflow: dict, llm=None,
             tool_dispatch: Optional[Callable[[str, dict], str]] = None,
             retrieval_dispatch: Optional[Callable[[str, dict], str]] = None,
             agent_dispatch: Optional[Callable[[dict, str], str]] = None,
             memory_path: str = "memory.json",
             compact_ratio: float = 0.8,
             context_len: int = 32000,
             initial_input: str = "",
             history_dir: str = "./history"):
    """交互式多轮循环：每轮执行完整工作流图。

    开启条件：workflow.loop: true（或 cli_lite --loop 强制）。
    每轮流程：
      1. 输入 → 累积会话历史（SessionContext）
      2. 超阈值自动 compact（保留最后用户消息）
      3. 记忆（LiteMemory）+ 历史摘要 + 当前消息 注入 $.__input__
      4. 执行工作流 → 输出加入会话历史

    内置命令：/quit 退出，/memory 查看记忆，/remember <内容> 存记忆，
              /stop 打断当前执行（B 命令触发，工作流运行中可随时输入）

    initial_input: 非交互/脚本调用时传入首轮指令（如 cli_lite --query），
                   stdin 不可用（管道/重定向）也能执行首轮后退出。

    打断机制（A+B+C）：
      - 后台线程持续读取 stdin；工作流执行中输入 /stop 立即 request_interrupt()
      - Automaton 在节点边界（A）与流式 token（C）处检查打断请求
      - run() 捕获 InterruptRequested 返回 interrupted=True 的部分结果，会话可继续
      - Ctrl+C：执行中=打断当前工作流，空闲=退出会话
    """
    import queue as _queue
    import time as _time

    mem = LiteMemory(memory_path)
    sess = SessionContext(compact_ratio=compact_ratio,
                          context_len=context_len)
    # 自动创建工作目录约定：./input（用户输入文件）与 ./output（产出文件）
    for _d in ("input", "output"):
        Path(_d).mkdir(parents=True, exist_ok=True)

    # 对话历史记录：本会话完整落盘为时间戳命名 md（history_dir 目录，
    # 每轮问答/工具调用/错误即时追加 flush，中断也不丢）
    hist_lines: list = []
    hist_path = None
    try:
        _hd = Path(history_dir or "./history")
        _hd.mkdir(parents=True, exist_ok=True)
        hist_path = _hd / f"{_time.strftime('%Y%m%d_%H%M%S')}.md"
        _wn = (workflow.get("identity") or {}).get("name") or ""
        hist_lines.append(f"# 对话记录 {_time.strftime('%Y-%m-%d %H:%M:%S')}")
        if _wn:
            hist_lines.append(f"\n- 工作流: {_wn}")
        hist_lines.append("")
    except OSError:
        hist_path = None  # 无法创建记录文件时静默关闭历史功能


    # 后台 stdin 单读者监听：唯一调用 input() 的线程——提问（office.ask/
    # 自动提问）经 ask_q 取答案，其余输入排队到主循环作为下一条指令，
    # 执行中输入 /stop 打断当前工作流。避免多线程竞争 stdin 导致提问
    # 输入被监听线程抢走（用户需先回车才有反应）。
    cmd_q: "_queue.Queue" = _queue.Queue()
    ask_q: "_queue.Queue" = _queue.Queue()
    state: dict = {"rt": None, "asking": False}

    def _listener():
        while True:
            try:
                line = input()
            except EOFError:
                cmd_q.put(("__eof__", ""))
                return
            except KeyboardInterrupt:
                continue  # 打断由主线程处理（执行中=打断工作流，空闲=退出）
            s = line.strip()
            if state.get("asking"):
                # 提问独占期：答案直接给 ask 队列（不当作下条指令）
                ask_q.put(line)
                continue
            if s.lower() == "/stop" and state["rt"] is not None:
                state["rt"].request_interrupt()
                continue
            cmd_q.put(("cmd", line))

    # 非交互首轮指令：脚本/管道调用时不用等 stdin（否则 EOF 立即退出）
    # 注意：必须在后台监听线程启动前入队，否则无 stdin 环境下
    # __eof__ 先入队会抢在 initial_input 之前被主循环取出。
    if initial_input and initial_input.strip():
        cmd_q.put(("cmd", initial_input))

    threading.Thread(target=_listener, daemon=True).start()

    def _ask_blocking(question: str, options=None,
                      title: str = "提问") -> str:
        """阻塞式提问：经唯一监听线程的 ask_q 取答案（不直接 input，
        避免与监听线程竞争 stdin 导致"先回车才有反应"）。

        A/B/C → 对应选项 label；其他输入原样返回；非交互返回空串。
        """
        if not sys.stdin or not sys.stdin.isatty():
            return ""
        opts = options or []
        print(f"\n[❓ {title}] {question}", flush=True)
        for i, o in enumerate(opts[:3], 1):
            lbl = o.get("label", str(o)) if isinstance(o, dict) else str(o)
            desc = o.get("description", "") if isinstance(o, dict) else ""
            line = f"  [{chr(64 + i)}] {lbl}"
            if desc:
                line += f"  ({desc})"
            print(line, flush=True)
        if opts:
            print("  [D] 自行输入", flush=True)
        print("请输入指令 > ", end="", flush=True)
        state["asking"] = True
        try:
            ans = ask_q.get()
        except (EOFError, KeyboardInterrupt):
            ans = ""
        finally:
            state["asking"] = False
        c = (ans or "").strip().upper()
        if c in ("A", "B", "C") and len(opts) >= ord(c) - ord("A") + 1:
            o = opts[ord(c) - ord("A")]
            return o.get("label", str(o)) if isinstance(o, dict) else str(o)
        return (ans or "").strip()

    # 注册为全局提问服务：cli/office 层经 ask_user 进入此处（唯一 stdin 读者）
    _active_ask[0] = _ask_blocking

    _orig_td = tool_dispatch

    def _td_wrap(name: str, args: dict):
        """工具调度包装：office.ask 重定向到队列提问（ABC 选项兜底），
        其余工具透传原调度器（cli 层的 defaults 合并已在其内完成）。"""
        if name == "office.ask":
            question = str(args.get("question", "") or "").strip()
            raw = args.get("options") or []
            options = []
            for o in raw[:3]:
                if isinstance(o, dict):
                    lbl = str(o.get("label", "") or "").strip()
                    if lbl:
                        options.append({
                            "label": lbl,
                            "description": str(o.get("description", "")
                                               or "").strip()})
                else:
                    options.append({"label": str(o), "description": ""})
            if not question:
                return {"error": "office.ask 需要 question 参数"}
            if not sys.stdin or not sys.stdin.isatty():
                return {"answer": "", "options": options,
                        "note": "无法向用户提问（当前环境无交互终端）。"
                                "请勿再次调用 office.ask；"
                                "直接基于已有信息给出完整回答。"}
            # ABC 兜底：模型未传 options 时也给出可选分支，用户永远有 A/B/C
            if not options:
                options = [{"label": "按已有信息继续",
                            "description": "不再提问，直接回答"},
                           {"label": "我来提供信息",
                            "description": "选 D 自行输入补充内容"},
                           {"label": "跳过此问题",
                            "description": "忽略并继续"}]
            ans = _ask_blocking(question, options)
            return {"answer": ans}
        if _orig_td:
            return _orig_td(name, args)
        return {"error": f"未注入工具调度器，无法执行 {name}"}

    while True:
        # 对话提示符：后台监听线程的 input() 会接住输入，回显在此提示符后
        print("\n请输入指令 > ", end="", flush=True)
        try:
            typ, payload = cmd_q.get()
        except KeyboardInterrupt:
            break
        if typ == "__eof__":
            break
        query = _sanitize_surrogates(payload.strip())
        if not query:
            continue
        low = query.lower().strip()
        # 界面提示使用 /quit 退出，此前只认不带斜杠的 quit/q——用户按提示
        # 输入 /quit 会被当成普通消息送进 parse_request（"退出不生效"）。
        # 现兼容带斜杠命令与中文"退出"。
        if low in ("exit", "quit", "q", "/quit", "/exit", "/q", "退出"):
            break
        if low == "/stop":
            continue
        if low == "/memory":
            ctx = mem.context()
            print(f"  记忆文件: {memory_path}")
            print(ctx if ctx else "  （空）")
            continue
        if low.startswith("/remember "):
            stats = mem.save(query[len("/remember "):])
            print(f"  已记忆: {stats}")
            continue
        if low == "/remember":
            print("  用法: /remember <内容>")
            continue
        # 会话历史 + 自动压缩
        sess.messages.append({"role": "user",
                              "content": _sanitize_surrogates(query)})
        hist_lines.append(f"\n## 用户\n\n{query}\n")
        if sess.should_compact():
            info = sess.compact(llm)
            print(f"  [compact] {info['before']}条→{info['after']}条 "
                  f"(保留用户消息: "
                  f"{'是' if info['kept_user'] else '否'})")
        ctx = sess.build_prompt_context(query)
        mem_ctx = mem.context()
        if mem_ctx:
            ctx = f"[跨会话记忆]\n{mem_ctx}\n\n{ctx}"
        # 结束节点（无 next 且无 routes，即不指向下游）识别：
        # 其 LLM token 直接流式上屏，其余节点显示进度标记
        _nodes = workflow.get("nodes", []) if isinstance(workflow, dict) else []
        _ends = {_n.get("id") for _n in _nodes
                 if _n.get("id") and not _n.get("next") and not _n.get("routes")}
        _streamed: dict = {}  # 结束节点流式累积文本（用于避免最终重复打印）
        _stream_any: set = set()  # 已流式上屏的节点（node_end 不再重复打印 └）
        _lnl = [True]  # 当前输出是否处于行首（连续换行压缩，防空行堆叠）

        def _norm_chunk(s: str) -> str:
            """流式片段：压缩连续换行并更新行首状态，返回可打印文本。"""
            out = []
            nl = _lnl[0]
            for ch in s:
                if ch == "\n":
                    if nl:
                        continue
                    nl = True
                    out.append(ch)
                else:
                    nl = False
                    out.append(ch)
            _lnl[0] = nl
            return "".join(out)

        def _ensure_nl():
            """保证下一行从新行开始（不在行首时只补一个换行，不堆叠空行）。"""
            if not _lnl[0]:
                print("", flush=True)
                _lnl[0] = True

        def _on_event(evt: str, data: dict):
            nid = data.get("node_id", "")
            if evt == "node_start":
                _ensure_nl()
                print(f"▸ {nid}", flush=True)
                _lnl[0] = True
                hist_lines.append(f"\n### {nid}\n")
            elif evt == "node_token" and nid in _ends:
                tok = data.get("token", "")
                _streamed[nid] = _streamed.get(nid, "") + tok
                _c = _norm_chunk(tok)
                if _c:
                    print(_c, end="", flush=True)
            elif evt == "node_end":
                _ensure_nl()
                print(f"  ✓ ({data.get('duration', 0):.1f}s)", flush=True)
                _lnl[0] = True
                # 展示中间节点输出（模型生成内容可见，如 parse_request 的解析
                # JSON）；结束节点不在此展示——其内容在最终输出完整打印一次，
                # 避免重复（chat/answer 等收尾节点只出现一遍）；流式上屏过的
                # 节点（agent 循环逐字输出）同样跳过，内容不会出现两遍
                out = str(data.get("output", "") or "").strip()
                if out and nid not in _ends and nid not in _stream_any:
                    _pretty = None
                    # for_each 收集结果（如 read_files 的文档全文）优先摘要展示：
                    # 提取 ok/count 与每项关键字段（path_resolution/path_used/
                    # paragraphs/error），避免 1000 字符截断把"命中说明"等切掉
                    try:
                        _j = json.loads(
                            str(data.get("output_full", "") or "") or out)
                        if isinstance(_j, dict) and "collected" in _j:
                            _sums = []
                            for _c in (_j.get("collected") or []):
                                if isinstance(_c, str):
                                    try:
                                        _cj = json.loads(_c)
                                    except Exception:
                                        _cj = None
                                else:
                                    _cj = _c
                                if isinstance(_cj, dict):
                                    _sums.append({k: _cj.get(k) for k in
                                                  ("path_resolution",
                                                   "path_used", "paragraphs",
                                                   "ok", "error")
                                                  if _cj.get(k) is not None})
                                else:
                                    _sums.append(str(_c)[:80])
                            _pretty = json.dumps(
                                {"ok": _j.get("ok"),
                                 "count": _j.get("count"),
                                 "collected": _sums}, ensure_ascii=False)
                            _plen = len(str(data.get("output_full", "") or ""))
                            _pretty = (_pretty +
                                       f"…（collected 全文 {_plen} 字符，"
                                       "已摘要展示关键字段）")
                    except Exception:
                        _pretty = None
                    if _pretty:
                        out = _pretty
                    if len(out) > 1000:
                        out = (out[:1000] +
                               f"…（共 {len(str(data.get('output'))) if data.get('output') else 0} 字符，已截断）")
                    print(f"    └ {out}", flush=True)
                    _lnl[0] = True
            elif evt == "node_error":
                _ensure_nl()
                print(f"  ✗ {data.get('error', '')}", flush=True)
                _lnl[0] = True
                hist_lines.append(f"- 错误: {data.get('error', '')}")
            elif evt == "node_skip":
                _ensure_nl()
                print(f"  ⊘ 跳过（{data.get('reason', '')}）", flush=True)
                _lnl[0] = True
            elif evt == "node_agent_reason":
                # agent 循环的思考流（reasoning_content 逐字实时输出，灰色显示）
                _t = data.get("token", "")
                if _t:
                    _c = _norm_chunk(_t)
                    if _c:
                        if sys.stdout.isatty():
                            print(f"\033[90m{_c}\033[0m", end="", flush=True)
                        else:
                            print(_c, end="", flush=True)
            elif evt == "node_agent_text":
                # agent 循环的正式回答流（逐字实时输出）
                _t = data.get("token", "")
                if _t:
                    _stream_any.add(nid)
                    if nid in _ends:
                        _streamed[nid] = _streamed.get(nid, "") + _t
                    _c = _norm_chunk(_t)
                    if _c:
                        print(_c, end="", flush=True)
            elif evt == "node_agent_think":
                # 思考内容完整展示（超长截断 4000）
                _txt = str(data.get("text", "") or "").strip()
                if len(_txt) > 4000:
                    _txt = _txt[:4000] + "…（思考超长已截断）"
                _ensure_nl()
                print(f"  ● 思考: {_txt}", flush=True)
                _lnl[0] = True
            elif evt == "node_tool_call":
                # 工具调用行（行首对齐，不再叠加前导换行产生空行）
                _ensure_nl()
                print(f"  ● 工具: {data.get('tool', '')}"
                      f" {str(data.get('args', ''))[:300]}", flush=True)
                _lnl[0] = True
                hist_lines.append(
                    f"- 工具: {data.get('tool', '')} "
                    f"{str(data.get('args', ''))[:2000]}")
            # node_ask：不在此打印——问题与 A/B/C 选项由实际的提问实现
            # （cli 层 _ask_user / office.ask）完整展示并接收输入，避免重复
            elif evt == "node_agent_end":
                _extra = "（已达轮次上限）" if data.get("truncated") else ""
                _ensure_nl()
                print(f"  ● 循环 {data.get('turns', 0)} 轮{_extra}", flush=True)
                _lnl[0] = True

        # 执行工作流（A 节点边界 + C 流式 token 打断检查；节点进度可见）
        # asking 置位期间监听线程把输入转交 ask_q（office.ask/自动提问独占）

        rt = Automaton(workflow, user_input=ctx, llm=llm,
                       tool_dispatch=_td_wrap,
                       retrieval_dispatch=retrieval_dispatch,
                       agent_dispatch=agent_dispatch,
                       on_event=_on_event)
        rt.clear_interrupt()
        state["rt"] = rt
        state["running"] = True
        try:
            result = rt.run()
        finally:
            state["rt"] = None
            state["running"] = False
        output = result.get("output", "")
        if output and not any(
                output.strip() in _s or _s in output.strip()
                for _s in _streamed.values() if _s.strip()):
            # 结束节点已流式输出时不再重复打印
            print(f"\n{output}\n")
        sess.messages.append({"role": "assistant",
                              "content": _sanitize_surrogates(str(output)[:5000])})
        # 本轮落盘（完整助手输出；工具调用/错误已在事件中记录）
        hist_lines.append(f"\n## 助手\n\n{output or '（无输出）'}\n")
        if hist_path is not None:
            try:
                hist_path.write_text("\n".join(hist_lines),
                                     encoding="utf-8")
            except OSError:
                pass

    # run_loop 退出：注销提问服务（进程内单实例）
    _active_ask[0] = None


# ═══════════════════════════════════════════════════════════════════════
#  CLI 入口
# ═══════════════════════════════════════════════════════════════════════

# OpenAI client 缓存：按 (api_key, base_url) 复用连接
_client_cache: dict = {}
_client_cache_lock = threading.Lock()


def _get_llm_client(api_key: str, base_url: str):
    """按 (api_key, base_url) 缓存 OpenAI client，避免每次调用新建连接。"""
    key = (api_key, base_url)
    with _client_cache_lock:
        c = _client_cache.get(key)
        if c is None:
            from openai import OpenAI
            c = OpenAI(api_key=api_key, base_url=base_url)
            _client_cache[key] = c
        return c


# ── 内网模型支持（参考 rivulet core.py LLMClient 的 inner 模式：无 api_key，
#    requests 直连完整 URL + 自定义 headers/动态 token/verify_ssl）──


def _fit_messages(inner_cfg: dict, messages: list,
                 reserve_tokens: int = 0, safety: float = 0.85) -> list:
    """输入保护：把 messages 压缩到 context_length 预算内，
    防止推理服务报 'Request too long'（服务端硬上限，超限直接 500）。

    - 预算 = (context_length - reserve_tokens) * safety 个字符
      （中文约 1 字≈1 token，safety 默认 0.85 预留协议/工具定义开销）
    - 压缩策略：从最旧消息开始逐条截断（每条至少保留 512 字符），
      最后一条消息（最新上下文）获得全部剩余预算；截断处加提示，
      引导 agent 用工具重读缺失部分。
    - context_length 未配置/非正数 → 原样返回（不保护，向后兼容）。
    - reserve_tokens：为本次输出预留的 token 数（execution.max_tokens）。
    """
    try:
        ctx_len = int(inner_cfg.get("context_length") or 0)
    except Exception:
        ctx_len = 0
    if ctx_len <= 0 or not messages:
        return messages
    try:
        reserve = max(0, int(reserve_tokens))
    except Exception:
        reserve = 0
    budget = int((ctx_len - reserve) * safety)
    if budget < 1024:
        budget = max(1024, int(ctx_len * safety))
    total = sum(len(str(m.get("content") or "")) for m in messages)
    if total <= budget:
        return messages
    out, remaining, n = [], budget, len(messages)
    for i, m in enumerate(messages):
        content = str(m.get("content") or "")
        if i == n - 1:
            cap = max(1024, remaining)          # 最新上下文优先保全
        else:
            cap = max(512, remaining // max(1, n - i))
        if len(content) > cap:
            content = (content[:cap] +
                       "\n…（输入超出上下文预算，本条已截断；"
                       "若信息缺失可用工具重新读取相关部分）")
        remaining -= len(content)
        if remaining < 0:
            remaining = 0
        nm = dict(m)
        nm["content"] = content
        out.append(nm)
    return out


def _inner_headers(inner_cfg: dict) -> dict:
    """构造内网请求 headers：静态 headers + 动态 token（get_headers 模块）+ api-key。"""
    h = dict(inner_cfg.get("headers") or {})
    if bool(inner_cfg.get("token", False)):
        try:
            import get_headers
            if hasattr(get_headers, "get_headers"):
                dyn = get_headers.get_headers()
                if isinstance(dyn, dict):
                    h.update({str(k): str(v) for k, v in dyn.items()
                              if v is not None})
        except Exception:
            pass
    ak = inner_cfg.get("api-key") or inner_cfg.get("api_key") or ""
    if ak and "Authorization" not in h:
        h["Authorization"] = f"Bearer {ak}"
    h.setdefault("Content-Type", "application/json")
    return h


def _inner_post(inner_cfg: dict, payload: dict, stream=False):
    """内网直连 POST（requests）。返回响应对象；失败抛异常。"""
    import requests
    url = str(inner_cfg.get("api_base", "")).strip()
    if not url:
        raise RuntimeError("llm-inner 配置缺少 api_base（完整 URL，含 /chat/completions）")
    timeout = float(inner_cfg.get("timeout", 300))
    verify = inner_cfg.get("verify_ssl", True)
    kw = {"json": payload, "headers": _inner_headers(inner_cfg),
          "timeout": timeout, "verify": verify}
    if stream:
        kw["stream"] = True
    return requests.post(url, **kw)


def _inner_chat_once(inner_cfg: dict, model: str, messages: list,
                     tools=None, temperature=0.7, max_tokens=4096):
    """内网直连一次 chat（OpenAI 兼容协议），返回 SimpleNamespace 结构。

    返回对象与 openai SDK 的 response 同构：resp.choices[0].message
    （.content / .tool_calls，tool_calls 元素为 SimpleNamespace(.id/.type/.function)），
    供 agent 循环等调用方无差别使用。

    5xx/连接类瞬时错误自动重试（max_retries/retry_delay 取自 inner_cfg，
    默认 3 次 / 2 秒）——内网服务偶发 500 时重试后往往成功，避免
    一次抖动导致整个节点链路（schema 校验→修复器→构建）连锁失败。
    """
    from types import SimpleNamespace
    import time as _time
    # 输入保护：超 context_length 预算时先截断，避免服务端 'Request too long'
    messages = _fit_messages(inner_cfg, messages, reserve_tokens=max_tokens)
    payload = {"model": model, "messages": messages,
               "temperature": temperature, "max_tokens": max_tokens}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    _retries = max(0, int(inner_cfg.get("max_retries") or 3))
    _delay = float(inner_cfg.get("retry_delay") or 2.0)
    for _attempt in range(_retries + 1):
        try:
            r = _inner_post(inner_cfg, payload)
            r.encoding = "utf-8"
            if r.status_code == 200:
                data = r.json()
                msg = data.get("choices", [{}])[0].get("message", {})
                tcs = None
                raw_tcs = msg.get("tool_calls") or []
                if raw_tcs:
                    tcs = []
                    for tc in raw_tcs:
                        fn = tc.get("function", {})
                        tcs.append(SimpleNamespace(
                            id=tc.get("id", "call_x"), type="function",
                            function=SimpleNamespace(name=fn.get("name", ""),
                                                     arguments=fn.get("arguments", "{}"))))
                m = SimpleNamespace(content=msg.get("content") or "",
                                    tool_calls=tcs)
                return SimpleNamespace(choices=[SimpleNamespace(message=m)],
                                       _error="")
            # 5xx/网络瞬时错误：重试后仍失败才返回错误
            if _attempt < _retries and r.status_code >= 500:
                _time.sleep(_delay)
                continue
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content="", tool_calls=None))],
                _error=f"内网 LLM HTTP {r.status_code}: {r.text[:300]}")
        except Exception as e:
            if _attempt < _retries:
                _time.sleep(_delay)
                continue
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content="", tool_calls=None))], _error=f"内网 LLM 调用失败: {e}")
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
        content="", tool_calls=None))], _error="内网 LLM 调用失败")


def _build_inner_llm_callable(inner_cfg: dict, model: str,
                              max_tokens: int = 4096) -> Callable:
    """构造内网 LLM 调用函数（requests 直连，无 api_key），支持流式。

    max_tokens：单次输出 token 上限（yaml execution.max_tokens 配置，
    默认 4096）。
    """
    def _call(prompt: str, system: str = "",
              model_name: str = "",
              on_token: Optional[Callable[[str], None]] = None) -> str:
        actual_model = model_name or model
        messages: list = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        # 输入保护：超 context_length 预算时先截断再发送
        messages = _fit_messages(inner_cfg, messages, reserve_tokens=max_tokens)
        try:
            if on_token:
                payload = {"model": actual_model, "messages": messages,
                           "temperature": 0.7, "max_tokens": max_tokens,
                           "stream": True}
                parts = []
                with _inner_post(inner_cfg, payload, stream=True) as r:
                    r.encoding = "utf-8"
                    if r.status_code != 200:
                        return json.dumps(
                            {"error": f"内网 LLM HTTP {r.status_code}: {r.text[:200]}"},
                            ensure_ascii=False)
                    for line in r.iter_lines(decode_unicode=True):
                        if not line or not line.startswith("data: "):
                            continue
                        ds = line[6:].strip()
                        if ds == "[DONE]":
                            break
                        try:
                            chunk = json.loads(ds)
                        except Exception:
                            continue
                        for ch in chunk.get("choices", []):
                            c = ch.get("delta", {}).get("content")
                            if c:
                                parts.append(c)
                                on_token(c)
                return "".join(parts)
            resp = _inner_chat_once(inner_cfg, actual_model, messages,
                                    temperature=0.7, max_tokens=max_tokens)
            if getattr(resp, "_error", ""):
                return json.dumps({"error": resp._error}, ensure_ascii=False)
            return resp.choices[0].message.content or ""
        except Exception as e:
            return json.dumps({"error": f"内网 LLM 调用失败: {e}"},
                              ensure_ascii=False)
    return _call


def _build_llm_callable(api_key: str, base_url: str,
                        model: str, inner_cfg: dict | None = None,
                        max_tokens: int = 4096) -> Callable:
    """构造 LLM 调用函数（基于 openai SDK），支持流式输出。

    inner_cfg 非空时走内网直连（requests，无 api_key），否则走 OpenAI SDK。
    max_tokens：单次输出 token 上限（yaml execution.max_tokens 配置，
    默认 4096）。
    """
    if inner_cfg:
        return _build_inner_llm_callable(inner_cfg, model,
                                         max_tokens=max_tokens)
    def _call(prompt: str, system: str = "",
              model_name: str = "",
              on_token: Optional[Callable[[str], None]] = None) -> str:
        if not api_key:
            return "（无 API Key，跳过 LLM 调用）"
        actual_model = model_name or model
        try:
            client = _get_llm_client(api_key, base_url)
            messages: list = []
            if system:
                messages.append({"role": "system", "content": system})
            messages.append({"role": "user", "content": prompt})
            if on_token:
                # 流式模式
                parts = []
                r = client.chat.completions.create(
                    model=actual_model,
                    messages=messages,
                    temperature=0.7,
                    max_tokens=max_tokens,
                    stream=True,
                )
                for chunk in r:
                    choices = chunk.choices
                    if choices and choices[0].delta.content:
                        tok = choices[0].delta.content
                        parts.append(tok)
                        on_token(tok)
                return "".join(parts)
            else:
                r = client.chat.completions.create(
                    model=actual_model,
                    messages=messages,
                    temperature=0.7,
                    max_tokens=max_tokens,
                )
                return r.choices[0].message.content or ""
        except Exception as e:
            return json.dumps(
                {"error": f"LLM 调用失败: {e}"},
                ensure_ascii=False,
            )
    return _call


def _load_config(path: str = "") -> dict:
    """加载 config.yaml，返回配置字典。

    查找顺序：
    1. 显式指定的 --config 路径
    2. CWD/config.yaml
    3. 脚本所在目录/config.yaml（即 rivulet/config.yaml）
    """
    import yaml as _yaml
    candidates = []
    if path:
        candidates.append(Path(path))
    candidates.append(Path.cwd() / "config.yaml")
    candidates.append(Path(__file__).resolve().parent / "config.yaml")
    for p in candidates:
        if p.exists():
            try:
                return _yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            except Exception:
                pass
    return {}


def _cfg_get_llm(cfg: dict) -> dict:
    """从 config.yaml 提取默认 LLM 配置（与 cli.py build_llm 逻辑一致）。"""
    llm_section = cfg.get("llm", {})
    default_alias = llm_section.get("default_model", "")
    models = llm_section.get("models", {})
    if default_alias and default_alias in models:
        return models[default_alias]
    return llm_section


def _cfg_llm_mode(cfg: dict) -> tuple:
    """按 config.yaml 的 default: default|inner 解析 LLM 模式。

    返回 ("default"|"inner", 配置 dict)。inner 对应 llm-inner 块
    （无 api_key，requests 直连 + headers/token），default 对应 llm 块；旧值 outer 兼容。
    """
    mode = str(cfg.get("default", "default")).strip().lower()
    if mode == "outer":  # 旧值兼容
        mode = "default"
    if mode == "inner":
        inner = cfg.get("llm-inner", {}) or {}
        alias = str(inner.get("default_model", "")).strip()
        models = inner.get("models", {}) or {}
        if alias and alias in models:
            inner_cfg = dict(models[alias])
            inner_cfg.setdefault("model_name", alias)
            return "inner", inner_cfg
        # default_model 未匹配（配置笔误）：回退到第一个 model
        if models:
            first_alias, first_cfg = next(iter(models.items()))
            inner_cfg = dict(first_cfg)
            inner_cfg.setdefault("model_name", first_alias)
            return "inner", inner_cfg
        return "inner", dict(inner)
    return "default", _cfg_get_llm(cfg)


def main():
    # Windows GBK 控制台兼容：强制 UTF-8 输出，避免中文 print 编码错误
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(
        description="OAF Runtime — 独立工作流迭代器",
    )
    parser.add_argument("--oaf", required=True,
                        help="OAF YAML 文件路径")
    parser.add_argument("--config", default="",
                        help="config.yaml 路径（默认自动查找 rivulet/config.yaml）")
    parser.add_argument("--query", default="",
                        help="初始输入")
    parser.add_argument("--api-key", default="",
                        help="LLM API Key（默认取 config.yaml 或 OPENAI_API_KEY）")
    parser.add_argument("--model", default="",
                        help="LLM 模型（默认取 config.yaml 或 OPENAI_MODEL）")
    parser.add_argument("--base-url", default="",
                        help="LLM API 地址（默认取 config.yaml 或 OPENAI_BASE_URL）")
    parser.add_argument("--step", action="store_true",
                        help="逐步骤模式（每步按 Enter 继续）")
    parser.add_argument("--stream", action="store_true",
                        help="流式输出模式（实时显示 LLM token）")
    parser.add_argument("--trace", action="store_true",
                        help="显示详细追踪信息（执行时序）")
    parser.add_argument("--serve", action="store_true",
                        help="以 REST API 服务模式启动")
    parser.add_argument("--port", type=int, default=8888,
                        help="REST API 服务端口（默认 8888）")
    parser.add_argument("--host", default="127.0.0.1",
                        help="REST API 服务地址（默认 127.0.0.1）")
    parser.add_argument("--no-llm", action="store_true",
                        help="纯图执行模式，不调 LLM（测试用）")
    args = parser.parse_args()

    # ── 加载 config.yaml 并合并 LLM 配置（支持 llm-inner 内网模式）──
    cfg = _load_config(args.config)
    llm_mode, cfg_llm = _cfg_llm_mode(cfg)
    inner_cfg = cfg_llm if llm_mode == "inner" else None
    api_key = (args.api_key
               or ("" if inner_cfg else cfg_llm.get("api_key", ""))
               or os.environ.get("OPENAI_API_KEY", ""))
    base_url = (args.base_url
                or ("" if inner_cfg else cfg_llm.get("base_url", ""))
                or os.environ.get("OPENAI_BASE_URL",
                                  "https://api.openai.com/v1"))
    model = (args.model
             or (inner_cfg.get("model_name") or inner_cfg.get("model") if inner_cfg else "")
             or cfg_llm.get("model", "")
             or os.environ.get("OPENAI_MODEL", "gpt-4o"))



    def _make_llm():
        if args.no_llm:
            return None
        if inner_cfg:
            return _build_llm_callable(api_key, base_url, model,
                                       inner_cfg=inner_cfg)
        return _build_llm_callable(api_key=api_key, base_url=base_url,
                                   model=model)

    # —— REST API 服务模式 ——
    if args.serve:
        Automaton.serve(
            args.oaf,
            host=args.host,
            port=args.port,
            llm=_make_llm(),
        )
        return

    llm_func = _make_llm()



    if args.stream:
        # 流式模式：on_token 实时输出
        def _on_tok(t: str):
            print(t, end="", flush=True)
        runtime = Automaton.from_yaml(
            args.oaf,
            llm=llm_func,
            user_input=args.query,
            on_token=_on_tok,
        )
    else:
        runtime = Automaton.from_yaml(
            args.oaf,
            llm=llm_func,
            user_input=args.query,
        )

    if args.trace:
        def _trace_event(evt, data):
            if evt == "node_start":
                print(f"[TRACE] ▶ {data['node_id']} ({data['node_type']})")
            elif evt == "node_end":
                print(f"[TRACE] ✓ {data['node_id']} "
                      f"({data['duration']:.2f}s)")
            elif evt == "node_skip":
                print(f"[TRACE] ⊘ {data['node_id']} 跳过")
            elif evt == "node_error":
                print(f"[TRACE] ✗ {data['node_id']}: {data.get('error','')}")
        # 直接绑定 _ctx.on_event（_event_proxy 闭包不读实例属性，绑定实例属性无效）
        runtime._ctx.on_event = _trace_event

    if args.step:

        input()
        for step in runtime:
            dn = step.duration or 0
            print(f"\n─── Step [{step.node_id}] "
                  f"type={step.node_type} ({dn:.2f}s) ───")
            print(f"  状态: {step.status}")
            if step.error:
                print(f"  错误: {step.error}")
            if step.output:
                preview = step.output[:200]
                ellipsis = "..." if len(step.output) > 200 else ""
                print(f"  输出: {preview}{ellipsis}")
            input("  按 Enter 继续...")

    else:
        result = runtime.run(stream=args.stream)

        output = result.get("output", "")
        if output:
            print(f"\n─── 输出 ───\n{output[:2000]}")

    # 打印所有节点结果摘要
    if runtime._results:
        print(f"\n─── 节点结果摘要 ───")
        for k, v in runtime._results.items():
            if not k.startswith("__"):
                print(f"  {k}: {str(v)[:100]}")


if __name__ == "__main__":
    main()
