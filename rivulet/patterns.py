"""rivulet patterns — 高级编排模式（对抗验证、循环挖掘、动态工作流、图引擎）"""

import concurrent.futures, json, os, sys, subprocess, threading
import re as _re
from pathlib import Path
from typing import Any, Dict, List, Optional

from rivulet.core import Agent, LLMConfig, LLMClient, _evaluate_condition as _ev_cond

# 节点类型常量
NT_LLM = "llm"
NT_TOOL = "tool"
NT_ROUTER = "router"
NT_FOR_EACH = "for_each"
NT_WHILE = "while"
NT_SUBFLOW = "subflow"
NT_PARALLEL = "parallel"    # 并行扇出容器（含屏障等待）
NT_REDUCE = "reduce"        # 确定性代码归约（zero-token）
NT_VALIDATE = "validate"    # 边验证节点（对抗式/多视角）

try:
    yaml_mod = __import__("yaml")
except:
    yaml_mod = None


def adversarial_verify(agent, finding, num_skeptics=3, context=""):
    """
    对抗验证：用 N 个独立怀疑者验证一个发现。
    - 每个怀疑者尝试推翻这个发现
    - 多数存活才保留（超过半数的怀疑者未能推翻）
    返回: (survived: bool, result: str)
    """
    results = []
    for i in range(num_skeptics):
        skeptic_prompt = f"你是第 {i+1} 号独立验证者。你的任务是对以下发现进行严格审查，试图推翻它。\n找出逻辑漏洞、证据不足、替代解释。"
        if context:
            skeptic_prompt += f"\n\n背景: {context}"
        arg = {"task": f"审查并尝试推翻以下发现:\n{finding}", "context": skeptic_prompt, "output_format": "先列出反驳理由，最后单独一行写结论：FOUND_ISSUE（有问题）或 NO_ISSUE（无法推翻）"}
        try:
            child = Agent(llm_config=agent.llm_config, system_prompt=skeptic_prompt, memory_store=agent.memory, max_turns=8, name=f"skeptic-{i}", llm_inner_config=agent.llm_inner_config)
            child.llm_mode = agent.llm_mode; child.llm_inner_alias = agent.llm_inner_alias; child._init_llm()
            r = child.run(arg["task"], stream=False)
            results.append(not r.failed and "FOUND_ISSUE" not in r.content and "推翻" not in r.content[:100])
        except:
            results.append(False)
    survived = sum(results) > num_skeptics / 2
    return survived, finding


def loop_until_dry(agent, task, finder_prompt="", k=2, max_rounds=10):
    """
    loop-until-dry：持续查找直到连续 K 轮无新发现。
    - 每轮 spawn 查找器
    - 对所有已见结果去重（包括被拒绝的）
    - 验证存活者
    - 连续 K 轮无新发现则停止
    返回: {found: [...], rounds: int}
    """
    seen = set()
    all_found = []
    dry_rounds = 0
    for round_i in range(max_rounds):
        prompt = finder_prompt or f"查找与以下任务相关的新发现。之前已发现: {list(seen)[-5:] if seen else '无'}。不要重复已有发现。"
        r = agent._spawn_handler({"task": task, "context": prompt, "output_format": "每行一条发现的列表"})
        try:
            parsed = json.loads(r) if isinstance(r, str) else r
            text = parsed.get("result", "") if isinstance(parsed, dict) else str(parsed)
        except:
            text = str(r)
        new_items = []
        for line in text.split("\n"):
            line = line.strip().strip("- *").strip()
            if line and len(line) > 5 and line not in seen:
                new_items.append(line)
                seen.add(line)
        if new_items:
            all_found.extend(new_items)
            dry_rounds = 0
        else:
            dry_rounds += 1
            if dry_rounds >= k:
                break
    return {"found": all_found, "rounds": round_i + 1 if 'round_i' in dir() else 0}


def generate_workflow(agent, task_description):
    """
    动态工作流：让 LLM 自动生成执行计划并执行。
    1. LLM 分析任务，拆分为并行子任务
    2. 为每个子任务 spawn 子智能体
    3. 收集结果，合成最终输出
    返回: 最终合成结果
    """
    # 步骤1：LLM 分析拆解任务
    analysis_prompt = f"分析以下任务，拆解为 3-5 个可以并行执行的子任务。每个子任务应独立、边界清晰。\n\n任务: {task_description}\n\n按以下 JSON 格式返回：\n{{\"subtasks\": [{{\"id\": \"task1\", \"description\": \"...\", \"dependencies\": []}}]}}"
    analysis = agent._spawn_handler({"task": analysis_prompt, "output_format": "JSON", "schema": '{"subtasks": "array"}'})
    try:
        parsed = json.loads(analysis)
        subtasks = json.loads(parsed.get("result", "[]")) if isinstance(parsed, dict) else json.loads(analysis)
        if isinstance(subtasks, dict):
            subtasks = subtasks.get("subtasks", [])
    except:
        subtasks = [{"id": "task1", "description": task_description, "dependencies": []}]
    
    if not subtasks:
        subtasks = [{"id": "task1", "description": task_description, "dependencies": []}]
    
    # 步骤2：并行执行无依赖的子任务
    results = {}
    remaining = list(subtasks)
    while remaining:
        ready = [s for s in remaining if not s.get("dependencies") or all(d in results for d in s["dependencies"])]
        if not ready:
            ready = [remaining[0]]
        import threading as _th
        lock = _th.Lock(); threads = []; batch_results = {}
        def _exec(st):
            ctx = "\n".join([f"{st['id']} 的上游结果: {results.get(d, '')[:200]}" for d in st.get("dependencies", []) if d in results])
            r = agent._spawn_handler({"task": st["description"], "context": ctx, "output_format": "详细结果"})
            with lock:
                try: batch_results[st["id"]] = json.loads(r).get("result", r) if isinstance(r, str) else str(r)
                except: batch_results[st["id"]] = str(r)
        for st in ready:
            t = _th.Thread(target=_exec, args=(st,)); t.start(); threads.append(t)
        for t in threads: t.join()
        results.update(batch_results)
        remaining = [s for s in remaining if s not in ready]
    
    # 步骤3：合成最终输出
    all_results = "\n\n".join([f"### {st['id']}\n{results.get(st['id'], '')}" for st in subtasks if st['id'] in results])
    synthesis_prompt = f"基于以下各子任务的结果，合成最终回答。\n\n原始任务: {task_description}\n\n子任务结果:\n{all_results}"
    synthesis = agent._spawn_handler({"task": synthesis_prompt, "output_format": "综合报告"})
    try:
        return json.loads(synthesis).get("result", synthesis) if isinstance(synthesis, str) else str(synthesis)
    except:
        return str(synthesis)


# ─── IPC (Graph Engine) ─────────────────────────────────────────────────


class MsgType:
    START_GRAPH = "start_graph"; NODE_INPUT = "node_input"; CANCEL = "cancel"
    GRAPH_DONE = "graph_done"; NODE_START = "node_start"; NODE_DONE = "node_done"; NODE_ERROR = "node_error"; LOG = "log"


def _engine_path():
    base = Path(__file__).resolve().parent.parent / "graph"
    dist = base / "dist" / "index.js"
    if dist.exists(): return dist
    return base / "src" / "index.ts"


class GraphEngine:
    def __init__(self, node_path="node"):
        self._node_path = node_path; self._process = None; self._callbacks = {}; self._reader = None; self._running = False

    def start(self):
        engine = _engine_path()
        if not engine.exists(): return False
        cmd = ["npx","tsx",str(engine)] if engine.suffix == ".ts" else [self._node_path, str(engine)]
        try:
            self._process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
            self._running = True
            self._reader = threading.Thread(target=self._read_loop, daemon=True); self._reader.start()
            return True
        except: return False

    def stop(self):
        self._running = False
        if self._process: self._process.terminate(); self._process = None

    def on(self, msg_type, callback): self._callbacks[msg_type] = callback

    def send(self, msg_type, payload):
        if not self._process or not self._process.stdin: return
        self._process.stdin.write(json.dumps({"type":msg_type,"payload":payload}, ensure_ascii=False) + "\n"); self._process.stdin.flush()

    def run_graph(self, dag): self.send(MsgType.START_GRAPH, dag)

    def _read_loop(self):
        if not self._process or not self._process.stdout: return
        while self._running:
            try:
                line = self._process.stdout.readline()
                if not line: break
                line = line.strip()
                if not line: continue
                msg = json.loads(line)
                cb = self._callbacks.get(msg.get("type",""))
                if cb: cb(msg.get("payload",{}))
            except: break
        self._running = False


def run_graph_sync(dag, timeout=300.0):
    engine = GraphEngine()
    if not engine.start(): return {"ok":False,"results":{},"error":"no_engine","fallback":True}
    holder = {"done":False,"results":{},"error":""}
    ev = threading.Event()
    def on_done(p): holder["done"]=True; holder["results"]=p.get("results",{}); ev.set()
    def on_err(p): holder["error"]=p.get("error","unknown"); ev.set()
    engine.on(MsgType.GRAPH_DONE, on_done); engine.on(MsgType.NODE_ERROR, on_err)
    engine.run_graph(dag); ev.wait(timeout=timeout); engine.stop()
    if not holder["done"] and not holder["error"]: holder["error"]="timeout"
    return {"ok":holder["done"] and not holder["error"],"results":holder["results"],"error":holder["error"]}


# ─── Node Runner ────────────────────────────────────────────────────────


def node_runner_main():
    task_json = os.environ.get("GPAGENT_NODE_TASK", "")
    if not task_json: print(json.dumps({"error":"No task"})); sys.exit(1)
    try: task = json.loads(task_json)
    except: print(json.dumps({"error":"Invalid JSON"})); sys.exit(1)
    nid = task.get("node_id","unknown"); prompt = task.get("prompt",""); inp = task.get("input","")
    config_path = Path(__file__).resolve().parent / "config.yaml"
    cfg = LLMConfig()
    if config_path.exists():
        try:
            d = yaml_mod.safe_load(config_path.read_text(encoding="utf-8"))
            if d: llm = d.get("llm",{}); cfg.base_url = llm.get("base_url", cfg.base_url); cfg.api_key = llm.get("api_key", cfg.api_key); cfg.model = llm.get("model", cfg.model)
        except: pass
    cfg.base_url = os.environ.get("GPAGENT_BASE_URL", cfg.base_url)
    cfg.api_key = os.environ.get("GPAGENT_API_KEY", cfg.api_key)
    cfg.model = os.environ.get("GPAGENT_MODEL", cfg.model)
    if task.get("model"): cfg.model = task["model"]
    agent = Agent(llm_config=cfg, system_prompt=f"你是节点 [{nid}] 的执行者。\n\n{prompt}", max_turns=10, name=f"node-{nid}")
    r = agent.run(inp, stream=False)
    if r.failed: print(json.dumps({"error":r.error})); sys.exit(1)
    print(r.content)

# ═══════════════════════════════════════════════════════════════════════
#  边数据变换
# ═══════════════════════════════════════════════════════════════════════

def apply_edge_transform(data, transform_expr):
    """对边上的数据进行变换。

    支持表达式：
      json_extract:<path>  从 JSON 提取嵌套字段（点分隔）
      prefix:<text>        前置文本
      suffix:<text>        后置文本
      template:<tpl>       Python format 模板，{data} 占位
      truncate:<n>         截断至 n 字符
      lower / upper        大小写转换
      json_encode          编码为 JSON 字符串
      concat               多输入拼接
    """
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
    except:
        return data


def resolve_jsonpath(data, path):
    """解析 $ 开头的 JSONPath（如 $.results.length）"""
    if not path or not isinstance(path, str) or not path.startswith("$"):
        return path
    cur = data
    for p in path[1:].lstrip(".").split("."):
        if isinstance(cur, dict):
            cur = cur.get(p, "")
        elif isinstance(cur, (list, tuple)) and p.lstrip("-").isdigit():
            cur = cur[int(p)]
        else:
            return ""
    return cur


# ═══════════════════════════════════════════════════════════════════════
#  工作流规范化
# ═══════════════════════════════════════════════════════════════════════

def _normalize_workflow(workflow):
    """将 OAF 或 Skill 格式统一为内部 DAG。

    OAF: {start, nodes: [{id,type,prompt,next,routes,...}], tools}
    Skill: {nodes: [...], edges: [{from,to,condition,transform}]}
    返回: {start, node_map, edges, order, tools}
    """
    is_oaf = "start" in workflow or any("next" in n or "routes" in n for n in workflow.get("nodes", []))
    node_map = {}
    edges = []

    for n in workflow.get("nodes", []):
        nid = n["id"]
        node_map[nid] = dict(n)
        node_map[nid].setdefault("type", NT_LLM)
        if n.get("next"):
            edges.append({"from": nid, "to": n["next"], "condition": "", "transform": n.get("edge_transform", "")})
        for r in n.get("routes", []):
            edges.append({"from": nid, "to": r["to"], "condition": r.get("when", ""), "transform": ""})

    if not is_oaf:
        for e in workflow.get("edges", []):
            edges.append({"from": e["from"], "to": e["to"], "condition": e.get("condition", ""), "transform": e.get("transform", "")})

    start = workflow.get("start", "")
    if not start and node_map:
        has_incoming = {e["to"] for e in edges}
        for nid in node_map:
            if nid not in has_incoming:
                start = nid
                break
        if not start:
            start = next(iter(node_map))

    return {"start": start, "node_map": node_map, "edges": edges,
            "order": _topo_sort(node_map, edges), "tools": workflow.get("tools", [])}


def _topo_sort(node_map, edges):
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


def _get_upstream(nid, edges):
    return [e["from"] for e in edges if e["to"] == nid]


def _get_downstream(nid, edges, ctx=None):
    """获取下游节点，如果 ctx 含结果则检查边条件"""
    result = []
    for e in edges:
        if e["from"] == nid:
            cond = e.get("condition", "")
            if ctx is not None and cond:
                src_val = ctx.get(e["from"], "")
                if not _ev_cond(str(src_val) if src_val else "", cond):
                    continue
            result.append(e["to"])
    return result


def _get_dag_output(results, dag):
    """获取 DAG 执行后的最终输出"""
    has_out = set()
    for e in dag["edges"]:
        has_out.add(e["from"])
    sinks = [nid for nid in dag["node_map"] if nid not in has_out]
    for sink in sinks:
        val = results.get(sink)
        if val and val != "None" and not (isinstance(val, str) and val.startswith('{"error')):
            return val
    return ""


# ═══════════════════════════════════════════════════════════════════════
#  节点执行器
# ═══════════════════════════════════════════════════════════════════════

def _new_child(agent, system, name):
    """创建子 Agent，继承父级配置"""
    child = Agent(
        llm_config=agent.llm_config,
        system_prompt=system,
        memory_store=getattr(agent, "memory", None),
        max_turns=10,
        name=name,
        llm_inner_config=getattr(agent, "llm_inner_config", None),
    )
    child.llm_mode = getattr(agent, "llm_mode", "inner")
    child.llm_inner_alias = getattr(agent, "llm_inner_alias", "")
    try:
        child._init_llm()
    except:
        pass
    return child


def _exec_llm(agent, node, inp, results, nid):
    """LLM 节点"""
    prompt = node.get("prompt", "")
    full = f"{prompt}\n\n输入:\n{inp}" if inp else prompt
    child = _new_child(agent, f"你是工作流节点 [{nid}] 的执行者。", f"wf-{nid}")
    model = node.get("model", "")
    if model:
        try:
            child.set_llm_mode("inner", model)
        except:
            pass
    r = child.run(full, stream=False)
    if r.failed:
        results[nid] = None
        return
    schema = node.get("output_schema")
    if schema and isinstance(schema, dict):
        try:
            parsed = json.loads(r.content)
            missing = [k for k in schema if k not in parsed]
            if missing:
                results[nid] = json.dumps({"error": f"缺少字段: {missing}", "partial": r.content}, ensure_ascii=False)
                return
            results[nid] = json.dumps(parsed, ensure_ascii=False)
            return
        except json.JSONDecodeError:
            pass
    results[nid] = r.content


def _exec_tool(agent, node, inp, results, nid):
    """工具节点：直接调用工具"""
    tool_name = node.get("tool", "")
    if not tool_name:
        results[nid] = json.dumps({"error": f"tool 节点 [{nid}] 未指定 tool"}, ensure_ascii=False)
        return
    args = {}
    for k, v in node.get("args", {}).items():
        if isinstance(v, str) and v.startswith("$"):
            args[k] = resolve_jsonpath(results, v)
        else:
            args[k] = v
    try:
        if hasattr(agent, "tools"):
            results[nid] = agent.tools.dispatch(tool_name, args)
        else:
            results[nid] = json.dumps({"error": "Agent 无工具注册表"}, ensure_ascii=False)
    except Exception as e:
        results[nid] = json.dumps({"error": str(e)}, ensure_ascii=False)


def _exec_router(agent, node, inp, results, nid):
    """路由节点：LLM 判断路由条件后激活匹配路径"""
    routes = node.get("routes", [])
    if not routes:
        results[nid] = json.dumps({"error": f"路由节点 [{nid}] 无 routes"}, ensure_ascii=False)
        return
    prompt = node.get("prompt", "")
    full = f"{prompt}\n\n输入:\n{inp}" if inp else prompt
    child = _new_child(agent, f"你是工作流路由节点 [{nid}]，判断输出走哪条路径。最后输出 ROUTE: <路径名>", f"router-{nid}")
    r = child.run(full, stream=False)
    output = r.content or "" if not r.failed else ""
    results[nid] = output or json.dumps({"error": "路由判断失败"}, ensure_ascii=False)

    # 评估路由条件
    matched = ""
    for rt in routes:
        when = rt.get("when", "")
        to = rt["to"]
        if not when:
            matched = to
            break
        if when.startswith("$"):
            val = str(resolve_jsonpath(results, when))
            if val and val not in ("", "False", "0"):
                matched = to
                break
        elif when.startswith("contains:") and when[9:] in output:
            matched = to; break
        elif when.startswith("not_contains:") and when[12:] not in output:
            matched = to; break
        elif when == "has_error" and "error" in output.lower():
            matched = to; break
        elif when == "no_error" and "error" not in output.lower():
            matched = to; break
        elif not when.startswith(("contains:", "not_contains:")) and when.lower() in output.lower():
            matched = to; break
    if matched:
        results[f"__route__{nid}"] = matched


def _exec_for_each(agent, node, inp, results, nid, dag):
    """For_each 节点：遍历数组，对每项执行子节点"""
    sub_nodes = node.get("node", [])
    if not sub_nodes:
        results[nid] = json.dumps({"error": f"for_each [{nid}] 无子节点"}, ensure_ascii=False)
        return
    items_ref = node.get("items", "")
    if items_ref.startswith("$"):
        items = resolve_jsonpath(results, items_ref)
    else:
        items = inp
    if not isinstance(items, (list, tuple)):
        try:
            items = json.loads(items) if isinstance(items, str) else [items]
        except:
            items = [items]
    items = items or []

    as_var = node.get("as", "item")
    result_as = node.get("result_as", "")
    sub_wf = {"nodes": sub_nodes}
    sub_dag = _normalize_workflow(sub_wf)
    collected = []

    for idx, item in enumerate(items):
        item_ctx = {f"__for__{nid}": {"index": idx, as_var: item}}
        sub_results = {}
        sub_results.update(results)
        sub_results.update(item_ctx)
        for snid in sub_dag["order"]:
            if snid in sub_dag["node_map"]:
                sinp = json.dumps(item, ensure_ascii=False)
                _exec_node(agent, sub_dag["node_map"][snid], sinp, sub_results, snid, sub_dag)
        sub_out = _get_dag_output(sub_results, sub_dag)
        collected.append(sub_out)

    results[nid] = json.dumps({"ok": True, "count": len(items), "collected": collected}, ensure_ascii=False)
    if result_as:
        results[result_as] = collected


def _exec_while(agent, node, inp, results, nid, dag):
    """While 节点：条件为真时循环执行子节点直到收敛"""
    sub_nodes = node.get("node", [])
    if not sub_nodes:
        results[nid] = json.dumps({"error": f"while [{nid}] 无子节点"}, ensure_ascii=False)
        return
    condition = node.get("condition", "")
    max_iters = node.get("max_iterations", 20)
    sub_wf = {"nodes": sub_nodes}
    sub_dag = _normalize_workflow(sub_wf)

    iteration = 0
    all_out = []
    seen = set()

    while iteration < max_iters:
        iteration += 1
        iter_ctx = {f"__while__{nid}": {"iteration": iteration}}
        sub_results = {}
        sub_results.update(results)
        sub_results.update(iter_ctx)

        if condition:
            cv = resolve_jsonpath(sub_results, condition) if condition.startswith("$") else str(sub_results.get(condition, inp))
            if not cv or str(cv) in ("", "False", "0"):
                break
        elif iteration > 1:
            break

        for snid in sub_dag["order"]:
            if snid in sub_dag["node_map"]:
                _exec_node(agent, sub_dag["node_map"][snid], inp, sub_results, snid, sub_dag)
        out = _get_dag_output(sub_results, sub_dag)
        all_out.append(out)

        h = hash(str(out))
        if h in seen:
            break
        seen.add(h)
        results.update(sub_results)

    results[nid] = json.dumps({"ok": True, "iterations": iteration, "outputs": all_out}, ensure_ascii=False)


def _exec_subflow(agent, node, inp, results, nid):
    """Subflow 节点：递归执行另一个 OAF"""
    oaf_path = node.get("oaf_path", "")
    if not oaf_path:
        results[nid] = json.dumps({"error": f"subflow [{nid}] 未指定 oaf_path"}, ensure_ascii=False)
        return
    path = Path(oaf_path)
    if not path.is_absolute():
        path = Path(__file__).resolve().parent.parent / oaf_path
    if not path.exists():
        results[nid] = json.dumps({"error": f"subflow 文件不存在: {path}"}, ensure_ascii=False)
        return
    try:
        import yaml
        sub_wf = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as e:
        results[nid] = json.dumps({"error": f"无法加载 subflow: {e}"}, ensure_ascii=False)
        return
    sr = execute_workflow_graph(agent, sub_wf, user_input=inp)
    results[nid] = json.dumps({"ok": sr["ok"], "output": sr.get("output", "")}, ensure_ascii=False)


# ─── Fanout-Reduce 模式 ─────────────────────────────────────────────────


_counter = 0
def _id_counter():
    global _counter
    _counter += 1
    return _counter


def _exec_parallel(agent, node, inp, results, nid, dag):
    """并行扇出节点：并发执行全部子节点，屏障等待全部完成。

    子节点嵌入在 parallel 节点的 children 数组中。
    每个子节点在自己的线程中运行，故障隔离（失败返回 None）。
    屏障：全部子节点完成前，下游节点不会收到数据。
    """
    children = node.get("children", node.get("nodes", []))
    if not children:
        results[nid] = json.dumps({"error": f"parallel [{nid}] 无子节点"}, ensure_ascii=False)
        return

    collected = {}
    failed_ids = []

    def _run_one(child):
        cid = child.get("id", f"{nid}_{_id_counter()}")
        try:
            cr = dict(results)
            _exec_node(agent, child, inp, cr, cid, dag)
            return cid, cr.get(cid)
        except Exception as e:
            return cid, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(children), 20)) as pool:
        fut_map = {pool.submit(_run_one, c): c for c in children}
        for f in concurrent.futures.as_completed(fut_map):
            try:
                cid, out = f.result()
                collected[cid] = out
            except Exception:
                c = fut_map[f]
                cid = c.get("id", f"{nid}_?")
                collected[cid] = None
                failed_ids.append(cid)

    ordered = []
    for c in children:
        cid = c.get("id", "")
        ordered.append(collected.get(cid))

    results[nid] = json.dumps({
        "ok": len(failed_ids) == 0,
        "total": len(children),
        "failed": len(failed_ids),
        "collected": ordered,
    }, ensure_ascii=False)
    results[f"__collected__{nid}"] = ordered


def _eval_reduce_expr(item, expr):
    """求值 reduce 过滤表达式，如 impact=='high'"""
    if not expr:
        return True
    if isinstance(item, dict):
        # 对每个键值对求值
        for k, v in item.items():
            try:
                if eval(expr, {"__builtins__": {}}, {k: v}):
                    return True
            except:
                continue
        # 表达式含 item. 语法时尝试完整 item
        if "item." in expr:
            try:
                return bool(eval(expr, {"__builtins__": {}}, {"item": item}))
            except:
                pass
        return False  # 无匹配键，过滤掉
    try:
        return bool(eval(expr, {"__builtins__": {}}, {"item": item}))
    except:
        return True


def _extract_reduce_field(item, expr):
    """提取 reduce map 表达式的字段"""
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


def _exec_reduce(agent, node, inp, results, nid, dag):
    """归约节点：对收集的输入执行确定性操作序列（零 token）。

    operations: [
      {"op": "flatten"},               # 展平嵌套数组
      {"op": "dedupe", "key": "id"},   # 按字段去重
      {"op": "filter", "expr": "impact=='high'"},  # 条件过滤
      {"op": "sort", "by": "priority", "desc": True},
      {"op": "map", "expr": "item.title"},  # 提取字段
      {"op": "limit", "n": 10},        # 取前 N 个
      {"op": "count"},                 # 计数
      {"op": "join", "sep": "\n---\n"},# 拼接
      {"op": "group_by", "key": "type"}, # 分组
    ]
    """
    ops = node.get("operations", node.get("ops", []))

    # 解析输入：优先用 inp（边输入），否则用上游 collected
    raw_data = inp
    if not raw_data:
        up = _get_upstream(nid, dag["edges"])
        for src in up:
            ck = f"__collected__{src}"
            if ck in results:
                raw_data = json.dumps(results[ck], ensure_ascii=False)
                break
            raw_data = results.get(src, "")

    data = raw_data
    if isinstance(raw_data, str):
        try:
            data = json.loads(raw_data)
        except:
            data = raw_data

    items = data if isinstance(data, (list, tuple)) else [data]

    for op_def in ops:
        op = op_def.get("op", "")
        try:
            if op == "flatten":
                items = [sub for batch in items
                         for sub in (batch if isinstance(batch, (list, tuple)) else [batch])]
            elif op == "dedupe":
                key = op_def.get("key", "")
                seen = set()
                deduped = []
                for it in items:
                    k = it.get(key, "") if isinstance(it, dict) and key else str(it)
                    if k not in seen:
                        seen.add(k)
                        deduped.append(it)
                items = deduped
            elif op == "filter":
                expr = op_def.get("expr", "")
                items = [it for it in items if _eval_reduce_expr(it, expr)]
            elif op == "sort":
                by = op_def.get("by", "")
                desc = op_def.get("desc", False)
                if by:
                    items = sorted(items, key=lambda x: x.get(by, "") if isinstance(x, dict) else str(x), reverse=desc)
                else:
                    items = sorted(items, key=str, reverse=desc)
            elif op == "map":
                expr = op_def.get("expr", "")
                if expr:
                    items = [_extract_reduce_field(it, expr) for it in items]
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
            results[nid] = json.dumps({"error": f"reduce [{nid}] op={op}: {e}"}, ensure_ascii=False)
            return

    results[nid] = json.dumps(items, ensure_ascii=False) if isinstance(items, list) else str(items)


def _exec_validate(agent, node, inp, results, nid, dag):
    """验证节点：用对抗式/多视角验证审查输入，未通过则阻断数据流"""
    vtype = node.get("validate_type", "adversarial")
    num = node.get("num_skeptics", 3)
    ctx = node.get("context", (inp or "")[:1000])

    if vtype == "adversarial":
        survived, _ = adversarial_verify(agent, inp, num_skeptics=num, context=ctx)
    elif vtype == "multi":
        lenses = node.get("lenses")
        rp = node.get("require_pass", 2)
        vr = multi_verify(agent, inp, lenses=lenses, context=ctx, require_pass=rp)
        survived = vr.get("survived", False)
    else:
        survived = True

    if not survived:
        results[nid] = None
        results[f"__blocked__{nid}"] = json.dumps({"reason": f"{vtype} 验证未通过"}, ensure_ascii=False)
        return
    results[nid] = inp
    results[f"__blocked__{nid}"] = ""


def _exec_node(agent, node, inp, results, nid, dag):
    """根据节点类型派发"""
    nt = node.get("type", NT_LLM)
    try:
        if nt == NT_PARALLEL:
            _exec_parallel(agent, node, inp, results, nid, dag)
        elif nt == NT_REDUCE:
            _exec_reduce(agent, node, inp, results, nid, dag)
        elif nt == NT_VALIDATE:
            _exec_validate(agent, node, inp, results, nid, dag)
        elif nt == NT_ROUTER:
            _exec_router(agent, node, inp, results, nid)
        elif nt == NT_FOR_EACH:
            _exec_for_each(agent, node, inp, results, nid, dag)
        elif nt == NT_WHILE:
            _exec_while(agent, node, inp, results, nid, dag)
        elif nt == NT_SUBFLOW:
            _exec_subflow(agent, node, inp, results, nid)
        elif nt == NT_TOOL:
            _exec_tool(agent, node, inp, results, nid)
        else:
            _exec_llm(agent, node, inp, results, nid)
    except Exception as e:
        results[nid] = json.dumps({"error": f"节点 [{nid}] 异常: {e}"}, ensure_ascii=False)


# ═══════════════════════════════════════════════════════════════════════
#  主入口
# ═══════════════════════════════════════════════════════════════════════

def execute_workflow_graph(agent, workflow, user_input="", parallel=False):
    """纯 Python 工作流图执行器 — 主入口

    支持 OAF Schema 所有节点类型：llm, tool, router, for_each, while, subflow, parallel, reduce, validate
    支持边条件路由、边数据变换、故障隔离、模型分层。
    支持 fanout-reduce 范式：并行扇出、屏障等待、代码级归约。

    参数:
      agent:      Agent 或 OAFAgent 实例
      workflow:   工作流定义（OAF 或 Skill 格式）
      user_input: 初始输入
      parallel:   True 时使用拓扑分层并行执行（而非 BFS 串行）

    返回:
      {"ok": bool, "output": str, "results": {nid: str},
       "errors": {nid: str}, "routes": {nid: str}, "blocked": {nid: str}}
    """
    dag = _normalize_workflow(workflow)
    if not dag["start"]:
        return {"ok": False, "output": "", "results": {}, "errors": {"__root__": "无有效节点"}, "routes": {}, "blocked": {}}

    results = {"__input__": user_input}
    errors = {}
    routes = {}
    blocked = {}

    if parallel:
        # ═══ 分层并行模式（fanout-reduce：扇出 → 屏障 → 归约） ═══
        layers = _topo_sort_layers(dag["node_map"], dag["edges"])

        for li, layer in enumerate(layers):
            lock = threading.Lock()

            def run_node(nid):
                node = dag["node_map"].get(nid)
                if not node:
                    with lock:
                        errors[nid] = "节点不存在"
                    return
                upstream = _get_upstream(nid, dag["edges"])
                inp_parts = []
                skip = False
                for src in upstream:
                    with lock:
                        raw = results.get(src)
                    if raw is None:
                        skip = True
                        break
                    if raw and raw != "__NULL__":
                        for e in dag["edges"]:
                            if e["from"] == src and e["to"] == nid and e.get("transform"):
                                raw = apply_edge_transform(raw, e["transform"])
                        with lock:
                            bk = f"__blocked__{src}"
                            if bk in results and results.get(bk):
                                blocked[nid] = f"上游 {src} 被验证阻断"
                                return
                        inp_parts.append(str(raw))
                if skip:
                    return

                inp = "\n---\n".join(inp_parts) if inp_parts else (user_input if nid == dag["start"] else "")
                _exec_node(agent, node, inp, results, nid, dag)

                with lock:
                    rk = f"__route__{nid}"
                    if rk in results:
                        routes[nid] = results.pop(rk)
                    bk = f"__blocked__{nid}"
                    if bk in results and results.get(bk):
                        blocked[nid] = results.pop(bk)

            with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(layer), 20)) as pool:
                list(pool.map(run_node, layer))
                # 屏障：pool.map 返回时本层所有节点已执行完毕
    else:
        # ═══ BFS 串行模式（原始逻辑 + 边验证集成） ═══
        visited = set()
        queue = [dag["start"]]

        while queue:
            nid = queue.pop(0)
            if nid in visited:
                continue
            visited.add(nid)

            node = dag["node_map"].get(nid)
            if not node:
                errors[nid] = "节点不存在"
                continue

            # 收集上游输入 + 边变换 + 边验证上游阻断
            upstream = _get_upstream(nid, dag["edges"])
            inp_parts = []
            skip = False
            for src in upstream:
                raw = results.get(src)
                if raw is None:
                    results[nid] = None
                    skip = True
                    break
                if raw and raw != "__NULL__":
                    for e in dag["edges"]:
                        if e["from"] == src and e["to"] == nid and e.get("transform"):
                            raw = apply_edge_transform(raw, e["transform"])
                    bk = f"__blocked__{src}"
                    if bk in results and results.get(bk):
                        skip = True
                        blocked[nid] = f"上游 {src} 未通过验证"
                        break
                    inp_parts.append(str(raw))
            if skip:
                continue

            inp = "\n---\n".join(inp_parts) if inp_parts else (user_input if nid == dag["start"] else "")
            _exec_node(agent, node, inp, results, nid, dag)

            rk = f"__route__{nid}"
            if rk in results:
                routes[nid] = results.pop(rk)

            bk = f"__blocked__{nid}"
            if bk in results and results.get(bk):
                blocked[nid] = results.pop(bk)

            downstream = _get_downstream(nid, dag["edges"], results)
            if nid in routes:
                downstream = [d for d in downstream if d == routes[nid]]
            for nxt in downstream:
                if nxt not in visited:
                    queue.append(nxt)

    return {
        "ok": not errors,
        "output": _get_dag_output(results, dag),
        "results": {k: v for k, v in results.items() if not k.startswith("__")},
        "errors": errors,
        "routes": routes,
        "blocked": blocked,
    }


def _topo_sort_layers(node_map, edges):
    """拓扑排序返回分层列表，用于分层并行执行"""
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


# ═══════════════════════════════════════════════════════════════════════
#  多视角验证模式
# ═══════════════════════════════════════════════════════════════════════

def multi_verify(agent, finding, lenses=None, context="", require_pass=2):
    """多视角验证：用不同视角的验证器分别审查同一发现。

    lenses: {视角名: 审查指令} 或 None（使用默认三视角）
    require_pass: 至少多少个视角通过才算存活

    返回: {"survived": bool, "results": {视角: bool}, "details": {视角: str}}
    """
    default_lenses = {
        "correctness": "检查逻辑是否严密、证据是否充分、是否存在逻辑跳跃。",
        "security": "检查潜在攻击面、数据泄露风险、权限问题。",
        "reproducibility": "检查结果是否可复现、方法是否明确、依赖是否清晰。",
    }
    lenses = lenses or default_lenses
    verdicts, details = {}, {}

    for key, desc in lenses.items():
        prompt = f"{desc}\n\n发现:\n{finding}"
        if context:
            prompt += f"\n\n背景:\n{context}"
        child = _new_child(agent, f"你是 [{key}] 视角的独立审查员。严格审查。最后一行写结论：PASS 或 FAIL", f"v-{key}")
        try:
            r = child.run(prompt, stream=False)
            passed = not r.failed and "FAIL" not in (r.content or "").upper()[:50]
            verdicts[key] = passed
            details[key] = (r.content or "")[:500]
        except:
            verdicts[key] = False
            details[key] = "异常"

    survived = sum(1 for v in verdicts.values() if v) >= require_pass
    return {"survived": survived, "results": verdicts, "details": details}


def jury_review(agent, findings, num_judges=3, context="", win_threshold=0.6):
    """评审团模式：多个评委对一组发现打分，按阈值筛选。

    findings: [{"id": str, "content": str}]
    win_threshold: 通过分数比例（如 0.6 表示均分 6/10）

    返回: {"passed": [...], "scores": {id: float}}
    """
    scores = {}
    for f in findings:
        fid, content = f.get("id", ""), f.get("content", "")
        prompt = f"请对以下发现的质量评分（1-10分）。考虑：准确性、完整性、实用性。\n\n发现:\n{content}"
        if context:
            prompt += f"\n\n背景:\n{context}"
        judge_scores = []
        for j in range(num_judges):
            child = _new_child(agent, f"你是第{j+1}号评审员。严格评分。最后一行输出 SCORE: <数字>", f"judge-{j}-{fid}")
            try:
                r = child.run(prompt, stream=False)
                if r.content:
                    import re as _re
                    m = _re.search(r"SCORE:\s*(\d+)", r.content)
                    judge_scores.append(int(m.group(1)) if m else 5)
                else:
                    judge_scores.append(5)
            except:
                judge_scores.append(5)
        scores[fid] = sum(judge_scores) / len(judge_scores) if judge_scores else 0

    passed = [f for f in findings if scores.get(f.get("id", ""), 0) / 10 >= win_threshold]
    return {"passed": passed, "scores": scores}
