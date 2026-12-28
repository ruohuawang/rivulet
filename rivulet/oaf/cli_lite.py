"""cli_lite — OAF 部署包命令行入口（唯一入口，安装后以包名 {NAME} 唤起）

安装（构建 whl 后）：
  pip install dist/{NAME}-*.whl

用法（{NAME} = 包名/任务英文名，由 compile.py 替换宏后经 [project.scripts] 生成）：
  {NAME}                                  # 直接唤起对话（自动查找 config + {NAME}_oaf.yaml）
  {NAME} --query "..."                    # 单次执行（带输入）
  {NAME} --loop                           # 强制多轮会话（workflow.loop: true 时自动开启）
  {NAME} --serve --port 8888              # REST API 服务
  {NAME} --oaf {NAME}_oaf.yaml --config config.yaml   # 显式指定文件

OAF 查找顺序：--oaf 参数 → config.yaml 的 oaf 字段 → CWD 下 *_oaf.yaml → 包目录 *_oaf.yaml

依赖：core_lite（同目录），yaml，openai（可选，LLM 调用时）
"""
import argparse
import json
import os
import sys
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from core_lite import (Automaton, _build_llm_callable, _merge_top_level,
                       run_loop, _cfg_llm_mode, ask_user)  # noqa: E402
from office_cli import office_dispatch  # noqa: E402  工具调度器（挂载到引擎）


# ═══════════════════════════════════════════════════════════════════
#  agent 节点默认执行器 — 目标驱动 react 循环（思考-工具调用交错）
#  契约: agent_dispatch(node, inp) → str  (core_lite._exec_agent)
#  node 内含: id/system/prompt(已渲染)/goal/tools/max_turns
#             _inp/_tools_defs(顶层工具目录)/_dispatch(工具调度器)
#  工具定义取自 OAF 顶层 tools 块（含 name/description/parameters），
#  转 openai tools 格式后由 LLM 自主决定调用序列。
# ═══════════════════════════════════════════════════════════════════


def _parse_text_tool_calls(content: str):
    """解析文本格式工具调用（mimo 等模型输出 XML 风格而非结构化 tool_calls）。

    兼容两种格式：
      1. <tool_call>\n<function=office.build>\n<parameter=data>{...}</parameter>\n</tool_call>
      2. <invoke name="office.build"><parameter name="data">{...}</parameter></invoke>
    返回 [(工具名, 参数字典)]；无法解析时返回 []。
    """
    import re as _re
    _tc = _re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", _re.I | _re.S)
    _inv = _re.compile(
        r"<invoke\s+name\s*=\s*[\"']([^\"']+)[\"']\s*>(.*?)</invoke>",
        _re.I | _re.S)
    _fn = _re.compile(r"<function\s*=\s*([^\s>]+)>", _re.I)
    _fn2 = _re.compile(r"<function\s+name\s*=\s*[\"']([^\"']+)[\"']\s*>",
                       _re.I)
    _prm = _re.compile(
        r"<parameter(?:\s+name\s*=\s*[\"']([^\"']+)[\"']"
        r"|\s*=\s*([^\s>]+))[^>]*>(.*?)</parameter>",
        _re.I | _re.S)

    blocks = [b for b in _tc.findall(content)]
    blocks += [(m.group(1), m.group(2)) for m in _inv.finditer(content)]
    calls = []
    for blk in blocks:
        if isinstance(blk, tuple):  # <invoke> 块：名字在元组里
            name, body = blk
        else:  # <tool_call> 块：从 <function=..> 提取名字
            name, body = "", blk
        if not name:
            for m in (_fn.search(body), _fn2.search(body)):
                if m:
                    name = m.group(1) or m.group(2)
                    break
        if not name:
            continue
        args = {}
        for pm in _prm.finditer(body):
            pname = pm.group(1) or pm.group(2) or "data"
            pval = pm.group(3).strip()
            try:
                args[pname] = json.loads(pval)
            except Exception:
                args[pname] = pval
        if not args:
            continue
        calls.append((name, args))
    return calls


def _strip_text_calls(content: str) -> str:
    """剥离文本工具调用块，保留剩余思考/正文文本。"""
    import re as _re
    _tc = _re.compile(r"<tool_call>[\s\S]*?</tool_call>", _re.I)
    _inv = _re.compile(
        r"<invoke\s+name\s*=\s*[\"'][^\"']+[\"']\s*>[\s\S]*?</invoke>",
        _re.I)
    return _tc.sub("", _inv.sub("", content or "")).strip()


def _looks_like_json(content: str) -> bool:
    """粗略判断文本是否为合法 JSON 对象/数组。"""
    s = (content or "").strip()
    if not s or s[0] not in "{[":
        return False
    try:
        json.loads(s)
        return True
    except Exception:
        return False


def _build_agent_dispatch(api_key: str, base_url: str,
                          model: str, inner_cfg: dict | None = None,
                          step_budget: int = 30,
                          max_tokens: int = 4096) -> Callable:
    """构造 agent 节点默认执行器：openai tools 循环。

    inner_cfg 非空时走内网直连（requests，无 api_key，参考 rivulet LLMClient 内网模式），
    否则走 OpenAI SDK。

    step_budget：agent 节点未声明 max_turns 时的默认循环轮次
    （优先级：节点 max_turns > step_budget > 30）。
    max_tokens：单次输出 token 上限（yaml execution.max_tokens 配置）；
    超限时向模型注入分批提示（先写一部分，剩余部分继续生成直至完成）。

    循环语义（与 rivulet.core.AgentLoop 同构）:
      system+goal → user(prompt+输入) → LLM(带 tools)
      → 有 tool_calls → 逐个执行 _dispatch → 回填 tool 消息 → 继续
      → 无 tool_calls → 返回最终回答（LLM 自主决定停止时机）
    """
    from core_lite import _get_llm_client, _inner_post, _fit_messages

    def _to_openai_tools(defs: list) -> list:
        out = []
        for t in defs or []:
            out.append({
                "type": "function",
                "function": {
                    "name": t.get("name", ""),
                    "description": t.get("description", ""),
                    "parameters": t.get("parameters") or {
                        "type": "object", "properties": {}},
                },
            })
        return out

    def _dispatch(node: dict, inp: str) -> str:
        if not api_key and not inner_cfg:
            return "（无 API Key，跳过 agent 循环）"
        from types import SimpleNamespace
        dispatch = node.get("_dispatch")
        tools_defs = node.get("_tools_defs") or []
        max_turns = int(node.get("max_turns") or step_budget or 30)
        nid = node.get("id", "")
        # 事件回传（引擎注入）: node_agent_think / node_tool_call / node_agent_end
        evt = node.get("_on_event")

        def _emit(kind: str, **kw):
            if evt:
                evt(kind, {"node_id": nid, **kw})

        system = node.get("system") or ""
        goal = node.get("goal") or ""
        if goal:
            system = f"{system}\n\n目标: {goal}"
        prompt = node.get("prompt") or inp
        if inp and inp != prompt:
            prompt = f"{prompt}\n\n输入:\n{inp}"
        # interleaved thinking 强制：有工具时先思考再行动（思考文本随事件回传可见）
        if tools_defs:
            system = (
                f"{system}\n\n【行动规范】每次行动前必须先输出思考"
                "（推理过程），再调用工具；工具返回后先总结结果再决定下一步。")
        # 单次输出上限 + 分批写提示：内容超出限制时必须分批生成
        system = (
            f"{system}\n\n【输出限制】单次输出不得超过 {max_tokens} tokens"
            f"（约 {max_tokens // 4} 个汉字）。若内容超出该限制，必须分批："
            "每次调用 office.build 只写入一部分（每批控制在限制内），"
            "写完后继续生成剩余部分并再次调用，直到全部内容写入完成；"
            "禁止一次性超长输出。")
        messages: list = [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ]
        client = _get_llm_client(api_key, base_url) if not inner_cfg else None
        tools = _to_openai_tools(tools_defs) or None
        last_content = ""
        last_tool_out = ""  # 最近一次工具结果（空输出兜底回显，如 ask 答案）
        last_build_data = None  # 最近一次成功 office.build 的 data 参数（输出回退）
        asked_once = False  # 本循环内 office.ask 只允许阻塞一次（防重复提问）
        ask_attempts = 0  # ask 重复调用计数（≥2 强制收尾防空转）
        force_stop = False  # 重复 ask 强制收尾标记
        turns = 0
        fix_attempts = 0  # 输出契约修正次数（非 JSON 输出注入提示重新输出）
        fail_streak = 0  # 连续失败工具次数（触发自动提问）
        last_fail = ""  # 最近一次读取类失败结果（提取候选选项供自动提问）
        def _agent_chat_stream(tools):
            """流式单轮：思考→node_agent_reason（灰色实时）、正式→node_agent_text。

            返回 (content 全文, tool_calls 列表或 None)；tool_calls 元素与
            openai SDK 同构（SimpleNamespace .id/.type/.function）。
            """
            from types import SimpleNamespace as _NS
            parts, tc_map = [], {}
            if inner_cfg:
                # 输入保护：agent 循环消息持续累积（工具结果/多轮），
                # 发送前按 context_length 预算截断，避免服务端 'Request too long'
                msgs = _fit_messages(inner_cfg, messages, reserve_tokens=max_tokens)
                payload = {"model": model, "messages": msgs,
                           "temperature": 0.7, "max_tokens": max_tokens, "stream": True}
                if tools:
                    payload["tools"] = tools
                    payload["tool_choice"] = "auto"
                with _inner_post(inner_cfg, payload, stream=True) as r:
                    r.encoding = "utf-8"
                    if r.status_code != 200:
                        raise RuntimeError(
                            f"内网 LLM HTTP {r.status_code}: {r.text[:300]}")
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
                            d = ch.get("delta", {})
                            rc = d.get("reasoning_content")
                            if rc:
                                _emit("node_agent_reason", token=rc)
                            c = d.get("content")
                            if c:
                                parts.append(c)
                                _emit("node_agent_text", token=c)
                            for tcd in d.get("tool_calls") or []:
                                idx = tcd.get("index", 0)
                                e = tc_map.setdefault(
                                    idx, {"id": "", "name": "", "arguments": ""})
                                if tcd.get("id"):
                                    e["id"] = tcd["id"]
                                fn = tcd.get("function") or {}
                                if fn.get("name"):
                                    e["name"] += fn["name"]
                                if fn.get("arguments"):
                                    e["arguments"] += fn["arguments"]
            else:
                resp = client.chat.completions.create(
                    model=model, messages=messages, temperature=0.7,
                    max_tokens=max_tokens, tools=tools,
                    tool_choice="auto" if tools else None, stream=True)
                for chunk in resp:
                    if not getattr(chunk, "choices", None):
                        continue
                    d = chunk.choices[0].delta
                    rc = getattr(d, "reasoning_content", None)
                    if rc:
                        _emit("node_agent_reason", token=rc)
                    c = getattr(d, "content", None)
                    if c:
                        parts.append(c)
                        _emit("node_agent_text", token=c)
                    tcds = getattr(d, "tool_calls", None)
                    if tcds:
                        for tcd in tcds:
                            idx = tcd.index
                            e = tc_map.setdefault(
                                idx, {"id": "", "name": "", "arguments": ""})
                            if getattr(tcd, "id", None):
                                e["id"] = tcd.id
                            fn = getattr(tcd, "function", None)
                            if fn:
                                if getattr(fn, "name", None):
                                    e["name"] += fn.name
                                if getattr(fn, "arguments", None):
                                    e["arguments"] += fn.arguments
            tcs = None
            if tc_map:
                tcs = [_NS(id=v["id"] or f"call_{i}", type="function",
                           function=_NS(name=v["name"], arguments=v["arguments"]))
                       for i, v in sorted(tc_map.items())]
            return "".join(parts), tcs

        for turn in range(max_turns):
            turns += 1
            # 内网 LLM 偶发 5xx/连接类瞬时错误：自动重试（max_retries /
            # retry_delay 取自 inner_cfg，默认 3 次 / 2 秒），避免一次抖动
            # 导致整节点失败（schema 校验→修复器→构建连锁 error）
            import time as _time
            _retries = max(0, int((inner_cfg or {}).get("max_retries") or 3))
            _delay = float((inner_cfg or {}).get("retry_delay") or 2.0)
            _attempt = 0
            while True:
                try:
                    content, msg_tool_calls = _agent_chat_stream(tools)
                    break
                except Exception as e:
                    _attempt += 1
                    if _attempt > _retries:
                        return json.dumps(
                            {"error": f"agent 节点 LLM 调用失败: {e}"},
                            ensure_ascii=False,
                        )
                    _emit("node_agent_reason",
                          token=f"\n（LLM 调用失败，重试 {_attempt}/{_retries}："
                                f"{e}）\n")
                    _time.sleep(_delay)
            msg = SimpleNamespace(content=content or "",
                                  tool_calls=msg_tool_calls)
            content = msg.content or ""
            # ── 文本工具调用协议兼容 ──
            # mimo 等模型有时输出 XML 风格 <tool_call>/<invoke> 而非 OpenAI
            # 结构化 tool_calls；解析并真正执行，避免伪调用文本被当最终回答
            # （下游 tool 节点收到 "<tool_call>..." 文本导致 office.build 等
            # 解析失败、无重试直接 error）
            if not msg.tool_calls and content:
                _tcs = _parse_text_tool_calls(content)
                if _tcs:
                    from types import SimpleNamespace
                    content = _strip_text_calls(content)
                    msg.tool_calls = [
                        SimpleNamespace(
                            id=f"txt{i}", type="function",
                            function=SimpleNamespace(
                                name=n,
                                arguments=json.dumps(a, ensure_ascii=False)))
                        for i, (n, a) in enumerate(_tcs)
                    ]
            if content:
                last_content = content
            if not msg.tool_calls:
                # ── 输出契约强制修正 ──
                # 节点声明 output_schema（如 gen_content 要求严格 JSON）而模型
                # 输出自然语言总结（mimo 常见）：注入提示要求重新输出 JSON，
                # 最多修正 2 次；仍失败且本循环已成功调用 office.build →
                # 回退其 data 参数 JSON（文档已构建成功，下游幂等重建）；
                # 都没有 → 原样返回。
                if (node.get("output_schema")
                        and not _looks_like_json(content)
                        and fix_attempts < 2):
                    fix_attempts += 1
                    messages.append({"role": "user", "content":
                        "（系统）你的最终输出必须是严格 JSON 对象，禁止自然"
                        "语言总结；必须包含 output_path/output_type/doc "
                        "字段。当前输出不是合法 JSON，请立即重新输出完整 "
                        "JSON，不要任何解释。"})
                    continue
                if (node.get("output_schema")
                        and not _looks_like_json(content)
                        and last_build_data):
                    _emit("node_agent_end", turns=turns)
                    return json.dumps(last_build_data, ensure_ascii=False)
                _emit("node_agent_end", turns=turns)
                # 空输出兜底：模型连续空回复时回显最近工具结果（如 ask 答案），
                # 避免"执行了工具但用户看不到任何结果"的假象
                return (content or last_content or last_tool_out
                        or "（已执行工具，无文本输出）")
            # 思考已由 node_agent_reason 流式逐字输出（见 _agent_chat_stream），
            # 这里不再整段回传 node_agent_think，避免重复打印
            messages.append({
                "role": "assistant",
                "content": content or None,
                "tool_calls": [
                    {"id": tc.id, "type": "function",
                     "function": {"name": tc.function.name,
                                   "arguments": tc.function.arguments}}
                    for tc in msg.tool_calls
                ],
            })
            # 逐个执行工具并回填结果
            for tc in msg.tool_calls:
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                _emit("node_tool_call", tool=tc.function.name, args=args)
                if tc.function.name == "office.ask":
                    _emit("node_ask",
                          question=str(args.get("question", "")))
                    if asked_once:
                        # 防重入：已问过用户则不再阻塞，直接提示模型收尾
                        ask_attempts += 1
                        if ask_attempts >= 2:
                            force_stop = True  # 连续重复 ask → 本循环强制收尾
                        result = json.dumps(
                            {"answer": "", "note": "本任务已向用户提问过，"
                             "禁止再次调用 office.ask；请立即直接给出最终回答"},
                            ensure_ascii=False,
                        )
                    else:
                        asked_once = True
                        if dispatch:
                            result = dispatch(tc.function.name, args)
                        else:
                            result = json.dumps(
                                {"error": f"未注入工具调度器，无法执行 {tc.function.name}"},
                                ensure_ascii=False,
                            )
                elif dispatch:
                    result = dispatch(tc.function.name, args)
                else:
                    result = json.dumps(
                        {"error": f"未注入工具调度器，无法执行 {tc.function.name}"},
                        ensure_ascii=False,
                    )
                if tc.function.name == "office.ask":
                    _emit("node_ask_done")
                messages.append({"role": "tool",
                                 "tool_call_id": tc.id,
                                 "content": str(result)})
                if str(result).strip():
                    last_tool_out = str(result)
                # 记录最近一次成功 office.build 的 data 参数：模型最终输出非
                # JSON 时回退复用（文档内容已构建成功，下游幂等重建）
                if (tc.function.name == "office.build"
                        and "error" not in str(result).lower()
                        and isinstance(args, dict) and args.get("data")):
                    last_build_data = args["data"]
                # ask 已获回答：注入明确指令，防模型空回复或再次提问
                if tc.function.name == "office.ask":
                    _ans = ""
                    try:
                        _ans = (json.loads(str(result) or "{}")
                                .get("answer", ""))
                    except Exception:
                        _ans = ""
                    if _ans:
                        messages.append({"role": "user", "content":
                            f"（系统）已收到用户回答：{_ans}。"
                            "请基于此直接给出最终回答，不要再次提问。"})
                # 连续失败检测：仅统计读取类工具（list_dir 等辅助检索不改变计数）
                if tc.function.name in ("office.read", "office.docx_read",
                                        "office.docx_extract_text",
                                        "office.pptx_read"):
                    rstr = str(result)
                    if ("error" in rstr.lower() or "不存在" in rstr
                            or "无法" in rstr):
                        fail_streak += 1
                        # 保留 dict 本身（str(dict) 是 repr，单引号无法
                        # json.loads，导致自动提问选项解析失败）
                        last_fail = (result if isinstance(result, dict)
                                     else rstr)
                    else:
                        fail_streak = 0
            # 重复 ask 强制收尾：模型未遵从"禁止再次提问"指令时空转，
            # 注入终止指令后跳出循环，保证有限轮次内产出最终输出
            if force_stop:
                messages.append({"role": "user", "content":
                    "（系统）检测到连续重复提问。请立即停止调用任何工具，"
                    "直接基于已有信息给出最终回答。"})
                break
            # 失败≥3 次且已≥4 轮 → 不再让模型空转，注入提问（确定性兜底）
            if tools_defs and fail_streak >= 3 and turns >= 4:
                # 从最近失败结果提取候选文件作为 A/B/C 选项（用户可直接选）
                opts = []
                try:
                    rd = (last_fail if isinstance(last_fail, dict)
                          else json.loads(last_fail or "{}"))
                    for c in (rd.get("candidates") or [])[:3]:
                        opts.append({"label": str(c), "description": ""})
                except Exception:
                    rd = {}
                # 兜底：candidates 缺失/为空时，从错误消息
                # "附近候选文件: [...]" 文本中提取候选
                if not opts:
                    try:
                        import re as _re
                        _m = _re.search(
                            r"附近候选文件:\s*(\[.*?\])",
                            str(last_fail), _re.S)
                        if _m:
                            _cl = json.loads(
                                _m.group(1).replace("'", '"'))
                            for c in (list(_cl) if isinstance(_cl, list)
                                      else [])[:3]:
                                opts.append({"label": str(c),
                                             "description": ""})
                    except Exception:
                        pass
                q = ("多次尝试读取/查找文件未成功，"
                     "请选择正确的文件或提供路径（A/B/C 选择，D 自行输入）。")
                _emit("node_ask", question=q, options=opts, auto=True)
                ans = _ask_user(q, opts)
                _emit("node_ask_done")
                user_note = ans if ans else "（用户未响应）"
                messages.append({"role": "user", "content":
                    f"（系统）多次工具尝试失败，已向用户提问。"
                    f"用户回答：{user_note}。请基于此继续；"
                    f"若信息仍不足，如实说明无法完成的原因。"})
                fail_streak = 0
                continue
        _emit("node_agent_end", turns=turns, truncated=bool(force_stop))
        if force_stop:
            # 重复 ask 强制收尾：回显最近内容/工具结果，保证用户可见输出
            return (last_content or last_tool_out
                    or "（已多次提问用户未获完整响应，任务收尾）")
        # max_turns 截断：输出契约同样生效（非 JSON 且曾成功构建 → 回退参数）
        if (node.get("output_schema")
                and not _looks_like_json(last_content)
                and last_build_data):
            return json.dumps(last_build_data, ensure_ascii=False)
        return f"{last_content or last_tool_out or ''}\n\n（已达 max_turns={max_turns}，停止循环）"

    return _dispatch


def _ask_user(question: str, options=None) -> str:
    """向用户提问（自动提问兜底触发）：委托统一提问服务。

    run_loop 活跃时经其唯一 stdin 监听线程取答案（无多线程 input() 竞争，
    无需先回车）；非 loop 环境直接 input()；非交互终端返回空串不阻塞。
    """
    return ask_user(question, options or [], title="自动提问")


def _load_config(path: str = "") -> dict:
    """加载 config.yaml。查找顺序：--config → CWD → 包目录。"""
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
    """从 config.yaml 提取默认 LLM 配置（与 rivulet cli.py build_llm 逻辑一致）。"""
    llm_section = cfg.get("llm", {})
    default_alias = llm_section.get("default_model", "")
    models = llm_section.get("models", {})
    if default_alias and default_alias in models:
        return models[default_alias]
    return llm_section


def _find_oaf(explicit: str, cfg: dict) -> str:
    """查找 OAF 文件。

    优先级：--oaf 参数 → config.yaml 的 oaf 字段 → CWD 下 *_oaf.yaml → 包目录 *_oaf.yaml
    返回文件路径；找不到返回空串。
    """
    cands = []
    if explicit:
        cands.append(Path(explicit))
    if cfg.get("oaf"):
        cands.append(Path(str(cfg["oaf"])))
    for base in (Path.cwd(), Path(__file__).resolve().parent):
        cands.append(base)
    for p in cands:
        if p.is_file() and p.exists():
            return str(p)
        if p.is_dir():
            hits = sorted(p.glob("*_oaf.yaml"))
            if hits:
                return str(hits[0])
    return ""


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="OAF 工作流运行时（单次/多轮会话/REST）— 安装后直接以包名唤起",
    )
    parser.add_argument("--oaf", default="",
                        help="OAF YAML 文件路径（默认自动查找 config.yaml / *_oaf.yaml）")
    parser.add_argument("--config", default="",
                        help="config.yaml 路径（默认自动查找包目录）")
    parser.add_argument("--query", default="",
                        help="初始输入（单次执行模式）")
    parser.add_argument("--loop", action="store_true",
                        help="强制多轮会话模式（workflow.loop: true 时自动开启）")
    parser.add_argument("--serve", action="store_true",
                        help="REST API 服务模式")
    parser.add_argument("--port", type=int, default=8888,
                        help="REST 端口（默认 8888）")
    parser.add_argument("--host", default="127.0.0.1",
                        help="REST 地址（默认 127.0.0.1）")
    parser.add_argument("--api-key", default="",
                        help="LLM API Key（默认取 config.yaml）")
    parser.add_argument("--model", default="",
                        help="LLM 模型（默认取 config.yaml）")
    parser.add_argument("--base-url", default="",
                        help="LLM API 地址（默认取 config.yaml）")
    parser.add_argument("--no-llm", action="store_true",
                        help="纯图执行模式，不调 LLM（测试用）")
    parser.add_argument("--step", action="store_true",
                        help="逐步骤模式（每步按 Enter 继续）")
    parser.add_argument("--stream", action="store_true",
                        help="流式输出模式")
    parser.add_argument("--trace", action="store_true",
                        help="显示详细追踪信息")
    # ── Windows GBK 控制台/重定向：中文 print 可能 UnicodeEncodeError → 强制 UTF-8 ──
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = parser.parse_args(argv)

    # ── 配置加载（config.yaml = LLM API 配置唯一来源，与 rivulet/config.yaml 同源）──
    cfg = _load_config(args.config)

    # ── 加载 OAF（自动查找；oaf.yaml 专注智能体设计架构）──
    p = _find_oaf(args.oaf, cfg)
    if not p:
        print("  未找到 OAF 文件（用 --oaf 显式指定，或放置 xxx_oaf.yaml 于当前目录）")
        sys.exit(1)
    import yaml
    oaf = yaml.safe_load(Path(p).read_text(encoding="utf-8")) or {}
    # 配置分工：config.yaml 提供 default/llm/llm-inner（API 接入）；
    # OAF yaml 提供 session/execution 等执行策略（同名键 config.yaml 优先）。
    for _k in ("llm", "llm-inner", "default", "session", "execution"):
        if _k in oaf and _k not in cfg:
            cfg[_k] = oaf[_k]

    # ── LLM 配置（优先级：CLI > config.yaml/OAF 内嵌 > 环境变量）──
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

    # 单次输出 token 上限（yaml execution.max_tokens，默认 4096）：
    # 同时作用于 llm 节点与 agent 节点；超限时向模型注入分批提示
    max_tokens = int((cfg.get("execution") or {}).get("max_tokens") or 4096)
    llm_func = (None if args.no_llm
                else _build_llm_callable(api_key, base_url, model,
                                         inner_cfg=inner_cfg,
                                         max_tokens=max_tokens))
    agent_dispatch = (None if args.no_llm
                      else _build_agent_dispatch(api_key, base_url, model,
                                                 inner_cfg=inner_cfg,
                                                 step_budget=(
                                                     int((cfg.get("execution")
                                                          or {}).get(
                                                             "step_budget")
                                                         or 30)),
                                                 max_tokens=max_tokens))

    # ── 嵌套格式时合并顶层 identity/tools/retrieval/session 进 workflow
    workflow = _merge_top_level(oaf)
    # config.yaml 的 execution 块可覆盖 OAF 文件 execution 块
    # （部署级控制 agent 循环轮次，无需改 OAF yaml）：
    #   execution.step_budget — llm/agent 节点循环默认最大轮次
    #   execution.step_mode   — agent（默认）| shallow（llm 节点单发）
    _cfg_ex = cfg.get("execution") or {}
    if _cfg_ex:
        _wf_ex = dict(workflow.get("execution") or {})
        _wf_ex.update({k: v for k, v in _cfg_ex.items()
                       if v is not None})
        workflow["execution"] = _wf_ex

    # 工具默认参数 yaml 化：顶层 tools 定义的 defaults 块覆盖 office_cli 内建
    # TOOL_DEFS 默认值（调用参数优先，模型未传的键用默认值；未在 yaml 中列出
    # 的工具保留内建默认——office_cli.py 单文件自包含，移植 rivulet 无需 yaml）
    import office_cli as _oc
    for _t in (oaf.get("tools") or []):
        if isinstance(_t, dict) and _t.get("name"):
            _d = _t.get("defaults") or {}
            if isinstance(_d, dict):
                _oc.TOOL_DEFAULTS[_t["name"]] = _d

    # ── 会话/压缩/记忆配置（OAF 顶层 session 块）──
    sess_cfg = oaf.get("session", {}) or {}
    memory_path = sess_cfg.get("memory_path", "memory.json")
    compact_ratio = sess_cfg.get("compact_ratio", 0.8)
    context_len = sess_cfg.get("context_len", 32000)
    history_dir = sess_cfg.get("history_dir", "./history")

    # 对话模式判定：--loop 强制 / workflow.loop: true / 无 --query 且无 --serve 时默认对话
    loop_enabled = (args.loop
                    or bool(workflow.get("loop", False))
                    or (not args.query and not args.serve))

    # ── REST API 服务模式 ──
    if args.serve:
        Automaton.serve(p, host=args.host,
                        port=args.port, llm=llm_func,
                        agent_dispatch=agent_dispatch,
                        tool_dispatch=office_dispatch)
        return

    # ── 多轮会话模式（workflow.loop: true / --loop / 默认唤起）──
    if loop_enabled:
        run_loop(
            workflow, llm=llm_func,
            agent_dispatch=agent_dispatch,
            tool_dispatch=office_dispatch,
            memory_path=memory_path,
            compact_ratio=compact_ratio,
            context_len=context_len,
            history_dir=history_dir,
            initial_input=args.query,
        )
        return

    # ── 单次执行模式 ──
    if args.stream:
        def _on_tok(t: str):
            print(t, end="", flush=True)
        runtime = Automaton.from_yaml(
            p, llm=llm_func,
            user_input=args.query, on_token=_on_tok,
            agent_dispatch=agent_dispatch,
            tool_dispatch=office_dispatch,
        )
    else:
        runtime = Automaton.from_yaml(
            p, llm=llm_func, user_input=args.query,
            agent_dispatch=agent_dispatch,
            tool_dispatch=office_dispatch,
        )

    if args.step:
        try:
            for step in runtime:
                dn = getattr(step, "duration", 0) or 0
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
        except KeyboardInterrupt:
            pass
        return

    result = runtime.run(stream=args.stream)
    if result.get("interrupted"):
        return
    output = result.get("output", "")
    if output:
        print(f"\n─── 输出 ───\n{output[:2000]}")

    # 节点结果摘要
    if runtime._results:
        print("\n─── 节点结果摘要 ───")
        for k, v in runtime._results.items():
            if not k.startswith("__"):
                print(f"  {k}: {str(v)[:100]}")


if __name__ == "__main__":
    main()
