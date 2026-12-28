"""V3 生产 RunExecutor 适配器（H02/H03/H06/H08）。

把 V3 Scheduler / Workflow 的执行请求接入真实执行链：
- 不可变 RunContext（绑定 model / tools / effects / config）；
- ToolRegistry 注册真实工具（read/write/edit/grep/cmd/artifact.*/http），
  每次外部调用均经 Mandate 实时复核 + PermissionPolicy 门禁（必要时 ApprovalBroker
  审批）+ EffectRuntime.prepare/execute + 稳定 command_id + 验证器（verify）；
- 模型 HTTP 调用经真实 LLMClient + GuardedTransport（client.guarded_transport 缺失时
  拒绝发送）；FakeModel 只替换外部模型，解析、工具调用、日志与工件真实发生；
- 每次模型外发与每次 Effect 前重查 Mandate/Intent 启用与有效期（撤销/过期 0 外部调用）；
- 未知结果绝不映射 COMPLETED；UNKNOWN Effect 先 reconcile 不盲重试；
- CancelToken / pause 协作信号在每次模型/工具边界检查，支持预算挂起与 checkpoint。
"""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from rivulet.always_on import contracts as c
from rivulet.core import ToolRegistry
from rivulet.effects.contracts import EffectSpec
from rivulet.effects.executor import EffectRuntime
from rivulet.effects.results import (FAILED as R_FAILED, PARTIAL, REJECTED, SUCCESS,
                                     UNKNOWN as R_UNKNOWN, ToolResult)
from rivulet.kernel.permissions import APPROVAL_REQUIRED, ALLOW, PermissionPolicy, PermissionRequest
from rivulet.kernel.run_context import RunContext

TOOL_EFFECT_MAP = {
    "read": ("read", "read"),
    "grep": ("read", "read"),
    "write": ("write", "write"),
    "edit": ("write", "write"),
    "cmd": ("shell", "shell"),
    "shell": ("shell", "shell"),
    "http": ("send", "send"),
    "artifact.read": ("artifact_read", "artifact_read"),
    "artifact.read_file": ("artifact_read", "artifact_read"),
    "artifact.write": ("write", "write"),
}

DEFAULT_TOOL_NAMES = tuple(sorted(TOOL_EFFECT_MAP.keys()))


def _safe_json(text: str) -> dict:
    try:
        v = json.loads(text)
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


class ProductionRunExecutor:
    """真实 RunExecutor：可被 Scheduler(execute_run) 与 WorkflowService(executor) 复用。"""

    def __init__(self, *, workspace: str | Path, store=None, admission=None,
                 model=None, effects: Optional[EffectRuntime] = None,
                 permissions: Optional[PermissionPolicy] = None,
                 egress_guard=None, approval_broker=None,
                 bundle_lease=None, budget: Optional[c.Budget] = None):
        self.workspace = Path(workspace)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.store = store
        self.admission = admission
        self.model = model
        self.egress_guard = egress_guard
        self.approval_broker = approval_broker
        self._lease = bundle_lease
        if effects is None or permissions is None:
            if bundle_lease is None:
                from rivulet.effects.bootstrap import acquire_effects
                self._lease = acquire_effects(self.workspace, exclusive_lease=False)
            lease = self._lease
            self.effects = effects or lease.effects
            self.permissions = permissions or lease.policy
            self.journal = self.effects.journal
        else:
            self.effects = effects
            self.permissions = permissions
            self.journal = effects.journal
        if self.egress_guard is None:
            from rivulet.effects.egress_guard import EgressGuard
            self.egress_guard = EgressGuard(
                effects=self.effects, approval=approval_broker,
                permissions=self.permissions, journal=self.journal)
            self._owns_egress_guard = True
        else:
            self._owns_egress_guard = False
        self.budget = budget or c.Budget()
        self.tools = ToolRegistry()
        self._handlers: Dict[str, Callable[[dict, dict], ToolResult]] = {}
        self._verifiers: Dict[str, Callable[[dict, dict, dict], bool]] = {}
        self._custom_tools: set = set()
        self._model_cache = None
        self._guard_transport = None
        self._register_builtin_tools()

    # ── 工具注册与内建实现 ───────────────────────────────────────────
    def register_tool(self, name: str, description: str, parameters: dict,
                      handler: Callable[[dict], Any], *, effect_action: str = "compute",
                      read_only: bool = True, target_key: str = "path",
                      verify: Optional[Callable[[dict], bool]] = None) -> None:
        """注册自定义工具（仍强制经 Mandate 复核 + EffectRuntime + 权限门禁）。"""
        self._custom_tools.add(name)
        TOOL_EFFECT_MAP[name] = (effect_action, effect_action)

        def _wrap(args: dict, ctx: dict) -> ToolResult:
            out = handler(dict(args))
            if isinstance(out, ToolResult):
                return out
            if isinstance(out, dict) and ("ok" in out or "error" in out):
                from rivulet.effects.results import tool_result_from
                return tool_result_from(out)
            return ToolResult(SUCCESS, "custom tool ok", {"value": out})

        self._handlers[name] = _wrap
        self._verifiers[name] = verify
        self.tools.register(name, description, parameters,
                           lambda a, _n=name: self._dispatch_json(_n, a))

    def _register_builtin_tools(self) -> None:
        obj = lambda props, req=(): {"type": "object", "properties": props,
                                     "required": list(req)}
        specs = [
            ("read", "读取工作区或授权目录内文本文件", obj({"path": {"type": "string"}}, ["path"])),
            ("write", "写入文件（需 write 权限）", obj({"path": {"type": "string"},
                                                      "content": {"type": "string"}}, ["path"])),
            ("edit", "替换文件子串（需 write 权限）", obj({"path": {"type": "string"},
                        "old": {"type": "string"}, "new": {"type": "string"}}, ["path"])),
            ("grep", "在文件中搜索子串", obj({"path": {"type": "string"},
                                            "pattern": {"type": "string"}}, ["path", "pattern"])),
            ("cmd", "执行本地命令（需 shell 审批）", obj({"cmd": {"type": "string"},
                                                       "command": {"type": "string"}}, [])),
            ("http", "受 GuardedTransport 约束的 HTTP GET（需审批与目标授权）",
             obj({"url": {"type": "string"}}, ["url"])),
            ("artifact.read", "读取本地工件内容", obj({"path": {"type": "string"}}, ["path"])),
            ("artifact.write", "写入任务工件并登记 SHA256",
             obj({"name": {"type": "string"}, "content": {"type": "string"}}, ["content"])),
        ]
        for name, desc, schema in specs:
            self.tools.register(name, desc, schema,
                               lambda a, _n=name: self._dispatch_json(_n, a))

    def _dispatch_json(self, name: str, args: dict) -> str:
        """供 ToolRegistry 直接 dispatch 的入口（无 Effect 上下文时仅允许安全动作走包装器）。"""
        handler = self._handlers.get(name)
        if handler is None:
            return json.dumps({"ok": False, "error": f"handler not wired: {name}"}, ensure_ascii=False)
        tr = handler(args, {})
        return json.dumps({"status": tr.status, "ok": tr.ok, "evidence": tr.evidence,
                           "data": tr.data}, ensure_ascii=False, default=str)

    def _resolve_path(self, raw: str) -> Path:
        p = Path(str(raw or "")).expanduser()
        if not p.is_absolute():
            p = (self.workspace / p).resolve()
        else:
            p = p.resolve()
        return p

    def _builtin_handler(self, name: str, args: dict, ctx: dict) -> ToolResult:
        """内建工具纯外部操作体（仅在 EffectRuntime 准入并消费权限后调用）。"""
        try:
            if name == "read":
                p = self._resolve_path(args.get("path", ""))
                if not p.is_file():
                    return ToolResult(R_FAILED, f"文件不存在: {p}")
                text = p.read_text(encoding="utf-8", errors="replace")
                return ToolResult(SUCCESS, "read ok", {"path": str(p), "content": text})
            if name in ("write", "artifact.write"):
                if name == "artifact.write":
                    base = self.workspace / "artifacts" / str(ctx.get("task_id") or "default")
                    base.mkdir(parents=True, exist_ok=True)
                    fname = os.path.basename(str(args.get("name") or "output.txt")) or "output.txt"
                    p = (base / fname).resolve()
                else:
                    p = self._resolve_path(args.get("path", ""))
                content = str(args.get("content", ""))
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
                raw = p.read_bytes()
                sha = hashlib.sha256(raw).hexdigest()
                ctx["produced_file"] = str(p)
                return ToolResult(SUCCESS, "write verified-pending",
                                  {"path": str(p), "sha256": sha, "bytes": len(raw)})
            if name == "edit":
                p = self._resolve_path(args.get("path", ""))
                if not p.is_file():
                    return ToolResult(R_FAILED, f"文件不存在: {p}")
                text = p.read_text(encoding="utf-8")
                old = str(args.get("old", ""))
                new = str(args.get("new", ""))
                if old and old not in text:
                    return ToolResult(R_FAILED, "未找到待替换子串", {"path": str(p)})
                updated = text.replace(old, new, 1) if old else new
                p.write_text(updated, encoding="utf-8")
                ctx["produced_file"] = str(p)
                return ToolResult(SUCCESS, "edit ok",
                                  {"path": str(p), "content": updated,
                                   "sha256": hashlib.sha256(updated.encode("utf-8")).hexdigest()})
            if name == "grep":
                p = self._resolve_path(args.get("path", ""))
                pat = str(args.get("pattern", ""))
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
                matches = [ln for ln in lines if pat in ln][:200]
                return ToolResult(SUCCESS, "grep ok", {"path": str(p), "matches": matches})
            if name in ("cmd", "shell"):
                cmd = args.get("cmd") or args.get("command") or ""
                if isinstance(cmd, str):
                    argv = shlex.split(cmd, posix=(os.name != "nt"))
                else:
                    argv = [str(x) for x in cmd]
                if not argv:
                    return ToolResult(R_FAILED, "空命令")
                proc = subprocess.run(argv, cwd=str(self.workspace), capture_output=True,
                                      text=True, timeout=float(args.get("timeout_s") or 30))
                ctx["produced_output"] = proc.stdout
                ctx["produced_rc"] = proc.returncode
                data = {"returncode": proc.returncode, "stdout": proc.stdout[-8000:],
                        "stderr": proc.stderr[-4000:], "cmd": argv}
                if proc.returncode == 0:
                    return ToolResult(SUCCESS, "exit 0", data)
                return ToolResult(R_FAILED, f"exit {proc.returncode}", data)
            if name in ("artifact.read", "artifact.read_file"):
                p = self._resolve_path(args.get("path", ""))
                if not p.is_file():
                    return ToolResult(R_FAILED, "工件不存在")
                raw = p.read_bytes()
                return ToolResult(SUCCESS, "artifact read ok", {
                    "path": str(p), "content": raw.decode("utf-8", errors="replace"),
                    "sha256": hashlib.sha256(raw).hexdigest()})
            if name == "http":
                url = str(args.get("url") or "")
                if self._guard_transport is None:
                    from rivulet.effects.transport import GuardedTransport
                    self._guard_transport = GuardedTransport(
                        guard=self.egress_guard,
                        default_endpoint=url, default_provider="http-tool",
                        default_timeout=20.0)
                resp, meta = self._guard_transport.send(
                    task_id=ctx.get("task_id", ""), run_id=ctx.get("run_id", ""),
                    payload={"method": "GET", "url": url}, endpoint=url,
                    method="GET", cancel_token=ctx.get("cancel_token"))
                code = int(getattr(resp, "status_code", 0) or 0)
                body = (getattr(resp, "text", "") or "")[:8000]
                data = {"status_code": code, "body": body, "egress": meta}
                if 200 <= code < 300:
                    return ToolResult(SUCCESS, f"http {code}", data)
                return ToolResult(R_FAILED, f"http {code}", data)
            return ToolResult(R_UNKNOWN, f"未知内建工具 {name}")
        except Exception as e:
            # 外部操作异常无法确认是否已生效 → UNKNOWN（不盲重试）
            return ToolResult(R_UNKNOWN, f"{type(e).__name__}: {e}")

    def _builtin_verify(self, name: str, args: dict, ctx: dict) -> Optional[bool]:
        if name in ("write", "artifact.write", "edit"):
            p = ctx.get("produced_file")
            return bool(p and Path(p).is_file())
        if name in ("cmd", "shell"):
            return ctx.get("produced_rc") == 0
        # read/grep/http/artifact.read：执行成功由 ToolResult.SUCCESS 明确给出
        return True

    # ── Effect 包装执行（Mandate + 权限审批 + EffectRuntime + 持久日志）──
    def _effect_target(self, name: str, effect_action: str, args: dict) -> str:
        if effect_action in ("read", "write", "artifact_read"):
            return str(self._resolve_path(args.get("path", "")))
        if effect_action == "shell":
            return str(args.get("cmd") or args.get("command") or "")[:512]
        if effect_action == "send":
            return str(args.get("url") or "")
        return str(name)

    def _prepare_with_approval(self, *, task_id: str, spec: EffectSpec,
                              payload: dict, command_id: str,
                              cancel_token=None, approval_id: str = "") -> Tuple[Any, str]:
        from rivulet.effects.contracts import PREPARED
        ph = self.effects._payload_hash(spec, payload)
        req = PermissionRequest(action=spec.action, target=spec.target,
                                task_id=task_id, command_id=command_id,
                                payload_hash=ph)
        dec = self.permissions.check(req, approval_id=approval_id)
        if dec.effect != ALLOW:
            if dec.effect != APPROVAL_REQUIRED or self.approval_broker is None:
                return None, f"权限拒绝: {dec.reason}"
            choice = self.approval_broker.request(req, cancel_token=cancel_token)
            if choice not in ("allow_once", "allow"):
                return None, "审批拒绝或超时（0 外部调用）"
            aid = self.permissions.approve(
                req, once=True, ttl_s=300.0, task_id=task_id,
                command_id=command_id, payload_hash=ph)
            try:
                return self.effects.prepare(task_id, spec, payload,
                                            command_id=command_id, approval_id=aid), ""
            except Exception as e:
                return None, f"prepare 失败: {e}"
        try:
            rec = self.effects.prepare(task_id, spec, payload, command_id=command_id,
                                       approval_id=approval_id or dec.approval_id)
            return rec, ""
        except Exception:
            # prepare 内部权限检查失败（例如缺 approval_id）再走一次显式审批
            if approval_id:
                return None, "权限校验未通过"
            return self._explicit_approve(task_id, spec, payload, command_id, ph, req, cancel_token)

    def _explicit_approve(self, task_id, spec, payload, command_id, ph, req, cancel_token):
        choice = (self.approval_broker.request(req, cancel_token=cancel_token)
                  if self.approval_broker is not None else "deny")
        if choice not in ("allow_once", "allow"):
            return None, "审批拒绝（0 外部调用）"
        aid = self.permissions.approve(req, once=True, ttl_s=300.0,
                                       task_id=task_id, command_id=command_id, payload_hash=ph)
        try:
            return self.effects.prepare(task_id, spec, payload, command_id=command_id,
                                        approval_id=aid), ""
        except Exception as e:
            return None, str(e)

    def _control_stop(self, task_id: str, control=None, cancel_token=None) -> str:
        """协作控制检查（取消/暂停/DB CANCELLED）；返回 CANCELLED/PAUSED 或空串。"""
        ct = cancel_token or getattr(control, "cancel_token", None)
        if ct is not None and getattr(ct, "cancelled", False):
            return c.TASK_CANCELLED
        if control is not None and getattr(control, "pause_requested", False):
            return c.TASK_PAUSED
        if self.store is not None and task_id:
            t = self.store.get_task(task_id)
            if t is not None and t["state"] == c.TASK_CANCELLED:
                return c.TASK_CANCELLED
        return ""

    def _call_tool(self, name: str, args: dict, *, task_id: str, run_id: str = "",
                   node_id: str = "", command_id: str, effect_index: int = 0,
                   cancel_token=None, task: Optional[dict] = None,
                   control=None) -> dict:
        """H03 复核 → 控制检查 → 缓存/UNKNOWN → EffectRuntime 准入执行 → 记录日志。"""
        from rivulet.effects.contracts import COMMITTED, DENIED, PREPARED
        args = dict(args or {})
        args_digest = c.digest_json(args)
        name_canon = str(name or "").strip()
        stop = self._control_stop(task_id, control, cancel_token)
        if stop == c.TASK_CANCELLED:
            return {"ok": False, "effect_state": "CANCELLED", "state": "CANCELLED",
                    "error": "cancelled before effect admission"}
        if stop == c.TASK_PAUSED:
            return {"ok": False, "effect_state": "PAUSED", "state": "PAUSED",
                    "error": "paused before effect admission"}
        # 权限/动作映射：tool_name 先查 TOOL_EFFECT_MAP
        if name_canon not in TOOL_EFFECT_MAP:
            self._record_tool(command_id, task_id, run_id, node_id, name_canon,
                              "", args_digest, "DENIED", {"error": "unknown tool"})
            return {"ok": False, "effect_state": DENIED, "error": f"未知或未注册工具: {name_canon}"}
        eff_action = TOOL_EFFECT_MAP[name_canon][1]
        target = self._effect_target(name_canon, eff_action, args)
        dest = "local" if eff_action not in ("send", "upload", "artifact_egress") else target

        # H03：每次 Effect 准入前实时复核授权（0 外部调用保证）
        if self.admission is not None and self.store is not None:
            fresh_task = self.store.get_task(task_id) or task or {}
            ok, reason = self.admission.check_task_authorization(
                fresh_task, action=name_canon, tool_name=name_canon,
                effect_action=eff_action, target=target,
                destination=(target if eff_action == "send" else "local"))
            if not ok:
                self._record_tool(command_id, task_id, run_id, node_id, name_canon,
                                  target, args_digest, "DENIED", {"error": reason})
                return {"ok": False, "effect_state": DENIED, "error": reason, "auth_denied": True}

        # 已有 COMMITTED 工具调用（重启/恢复重放同一 command_id）→ 直接复用结果不重复执行
        if self.store is not None:
            row = self.store.read_one("SELECT state,result_json FROM v3_tool_calls WHERE command_id=?",
                                      (command_id,))
            if row is not None and row["state"] == COMMITTED:
                cached = _safe_json(row["result_json"])
                return {"ok": True, "effect_state": COMMITTED,
                        "output": cached.get("output", cached), "replayed": True}

        # 目标校验函数：先执行后独立读取验证目标达成
        box: dict = {}
        if name_canon in self._custom_tools:
            custom_verify = self._verifiers.get(name_canon)
            verify_arg = (lambda _v=custom_verify, _a=args: bool(_v(_a))) if custom_verify else None
        else:
            verify_arg = lambda _n=name_canon, _a=args, _b=box: self._builtin_verify(_n, _a, _b)

        def _fn(_name=name_canon, _args=args, _b=box):
            handler = self._handlers.get(_name)
            if handler is not None and _name in self._custom_tools:
                res = handler(_args, _b)
            else:
                res = self._builtin_handler(_name, _args, _b)
            _b["result"] = res
            return res

        rec = self.effects.get(command_id)
        from rivulet.effects.contracts import UNKNOWN as E_UNKNOWN, EXECUTED_UNVERIFIED
        if rec is not None and rec.state in (E_UNKNOWN, EXECUTED_UNVERIFIED):
            # H06：UNKNOWN 必须先 reconcile（只观察目标是否已达成，绝不直接重执行）
            rec = self.effects.reconcile(rec, verify=lambda: self._observe_only(name_canon, args, box))
            if rec.state != COMMITTED:
                st = rec.state
                self._record_tool(command_id, task_id, run_id, node_id, name_canon,
                                  target, args_digest, st, {"error": "reconcile 未确认达成", "state": st})
                return {"ok": False, "effect_state": st,
                        "state": "UNKNOWN" if st in (E_UNKNOWN, "RECONCILING") else st,
                        "error": "effect reconcile 未达成，禁止盲重试"}

        if rec is None or rec.state == PREPARED:
            spec = EffectSpec(
                action=eff_action, target=target,
                read_only=(eff_action in ("read", "compute", "noop", "artifact_read")),
                idempotency=("idempotent" if eff_action in ("write", "read", "compute") else "none"),
                approval_required=(eff_action not in ("read", "compute", "noop")),
                verification_required=(verify_arg is not None),
                resource_keys=([target] if eff_action in ("write", "shell") and target else []),
            )
            payload = {"tool": name_canon, "args": args, "effect_index": int(effect_index)}
            rec, err = self._prepare_with_approval(
                task_id=task_id, spec=spec, payload=payload,
                command_id=command_id, cancel_token=cancel_token)
            stop2 = self._control_stop(task_id, control, cancel_token)
            if stop2 == c.TASK_CANCELLED:
                if rec is not None and rec.state == PREPARED:
                    try:
                        self.effects.cancel(command_id, reason="cancelled before execute")
                    except Exception:
                        pass
                self._record_tool(command_id, task_id, run_id, node_id, name_canon,
                                  target, args_digest, "CANCELLED",
                                  {"error": "cancelled before effect execute"})
                return {"ok": False, "effect_state": "CANCELLED", "state": "CANCELLED",
                        "error": "cancelled before effect execute"}
            if stop2 == c.TASK_PAUSED:
                return {"ok": False, "effect_state": "PAUSED", "state": "PAUSED",
                        "error": "paused before effect execute"}
            if rec is None:
                self._record_tool(command_id, task_id, run_id, node_id, name_canon,
                                  target, args_digest, DENIED, {"error": err})
                return {"ok": False, "effect_state": DENIED, "error": err}

        stop2 = self._control_stop(task_id, control, cancel_token)
        if stop2 == c.TASK_CANCELLED:
            try:
                self.effects.cancel(command_id, reason="cancelled before execute")
            except Exception:
                pass
            self._record_tool(command_id, task_id, run_id, node_id, name_canon,
                              target, args_digest, "CANCELLED",
                              {"error": "cancelled before effect execute"})
            return {"ok": False, "effect_state": "CANCELLED", "state": "CANCELLED",
                    "error": "cancelled before effect execute"}
        if stop2 == c.TASK_PAUSED:
            return {"ok": False, "effect_state": "PAUSED", "state": "PAUSED",
                    "error": "paused before effect execute"}

        rec = self.effects.execute(rec, _fn, verify=verify_arg, cancel_token=cancel_token)
        state = rec.state
        tr: ToolResult = box.get("result") or ToolResult(R_UNKNOWN, "无执行返回")
        out_data = dict(tr.data or {}) if isinstance(tr.data, dict) else {"value": tr.data}
        out_data.pop("content", None) if name_canon == "edit" else None
        result_record = {"output": out_data, "evidence": tr.evidence, "effect_state": state}
        self._record_tool(command_id, task_id, run_id, node_id, name_canon,
                          target, args_digest, state, result_record)
        # 工件落盘索引（write/edit/artifact.write 产物记录 sha256）
        if state == COMMITTED and self.store is not None and box.get("produced_file"):
            p = Path(box["produced_file"])
            if p.is_file():
                raw = p.read_bytes()
                self.store.record_artifact(
                    task_id=task_id, run_id=run_id, path=str(p),
                    sha256=hashlib.sha256(raw).hexdigest(), size=len(raw))
        ok = (state == COMMITTED)
        out = {"ok": ok, "effect_state": state, "output": out_data,
               "evidence": tr.evidence}
        if state in (E_UNKNOWN, "RECONCILING"):
            out["state"] = "UNKNOWN"
        elif state == "CANCELLED":
            out["state"] = "CANCELLED"
        elif state == "PAUSED":
            out["state"] = "PAUSED"
        return out

    def _builtin_names(self):
        return {"read", "write", "edit", "grep", "cmd", "shell", "http",
                "artifact.read", "artifact.read_file", "artifact.write"}

    def _observe_only(self, name: str, args: dict, box: dict) -> Optional[bool]:
        """reconcile 观察器：只读检查目标状态，不执行副作用。"""
        custom_v = self._verifiers.get(name) if name in self._custom_tools else None
        if custom_v is not None:
            try:
                return bool(custom_v(args))
            except Exception:
                return None
        eff = TOOL_EFFECT_MAP.get(name, ("compute", "compute"))[1]
        if eff == "write":
            p = self._resolve_path(args.get("path", ""))
            if name == "artifact.write":
                return None  # 无固定路径无法安全确认 → 保持 UNKNOWN，不盲重试
            if not p.is_file():
                return False
            expected = str(args.get("content", ""))
            try:
                return p.read_text(encoding="utf-8") == expected
            except Exception:
                return None
        # shell/send 等不可安全重观察的动作 → 返回 None 保持 UNKNOWN（绝不盲重试）
        return None

    def _record_tool(self, command_id, task_id, run_id, node_id, tool,
                     target, args_digest, state, result) -> None:
        if self.store is None:
            return
        try:
            self.store.record_tool_call(
                command_id=command_id, task_id=task_id, run_id=run_id or "",
                node_id=node_id or "", tool=tool, target=target or "",
                args_digest=args_digest, state=state, result=result)
        except Exception:
            pass

    # ── 模型调用（RunContext + GuardedTransport / FakeModel）────────────
    def _resolve_model(self):
        if self.model is not None:
            return self.model
        if self._model_cache is None:
            if os.environ.get("RIVULET_OFFLINE") == "1":
                raise RuntimeError("离线模式且未注入 FakeModel：显式 UNAVAILABLE（禁止构造真实 provider）")
            from rivulet.stream.llm import StreamLLM
            self._model_cache = StreamLLM(egress_guard=self.egress_guard)
        return self._model_cache

    def _call_model(self, messages: list, *, task: dict, run: dict,
                    cancel_token=None, budget: Optional[c.Budget] = None,
                    budget_used: Optional[dict] = None, control=None) -> dict:
        """返回 {ok, response, tool_calls, final_text, error, unknown, unavailable}。"""
        task_id = str(task.get("id") or "task")
        run_id = str(run.get("id") or "") if run else ""
        stop = self._control_stop(task_id, control, cancel_token)
        if stop == c.TASK_CANCELLED:
            return {"ok": False, "cancelled": True, "error": "cancelled before model egress"}
        if stop == c.TASK_PAUSED:
            return {"ok": False, "paused": True, "error": "paused before model egress"}
        # H03：每次模型外发前复核授权（撤销/过期 → 0 外部 HTTP 发送）
        if self.admission is not None and self.store is not None:
            ok, reason = self.admission.check_task_authorization(self.store.get_task(task_id) or task)
            if not ok:
                return {"ok": False, "error": f"authorization denied before model egress: {reason}",
                        "auth_denied": True}
        # 预算检查（跨重启累计）
        used = budget_used if budget_used is not None else {}
        bud = budget or c.Budget.from_dict(_safe_json(str(run.get("budget_json") or "{}"))) if run else (budget or self.budget)
        if int(used.get("model_calls", 0)) >= int(bud.max_model_calls):
            return {"ok": False, "budget_exceeded": True, "error": "max_model_calls budget exceeded"}
        est_tokens = sum(len(str(m.get("content", ""))) for m in messages) // 4 + 1
        if int(used.get("tokens", 0)) + est_tokens > int(bud.max_tokens):
            return {"ok": False, "budget_exceeded": True, "error": "max_tokens budget exceeded"}

        try:
            model = self._resolve_model()
        except Exception as e:
            return {"ok": False, "unavailable": True,
                    "error": f"model UNAVAILABLE: {type(e).__name__}: {e}"}

        resp = None
        try:
            client = model if (hasattr(model, "chat") and hasattr(model, "_post")) else getattr(model, "client", None)
            if client is not None and hasattr(client, "chat") and hasattr(client, "_post"):
                # 真实 LLMClient：强制绑定 GuardedTransport，绝不裸连 HTTP
                if getattr(client, "guarded_transport", None) is None:
                    return {"ok": False, "error": "缺少 GuardedTransport，拒绝模型外发"}
                from rivulet.effects.transport import EgressSendUnknownError
                resp = client.chat(messages, tools=self.tools.get_definitions(),
                                   task_id=task_id, run_id=run_id, cancel_token=cancel_token)
            elif hasattr(model, "stream"):
                # FakeStreamLLM / FakeModelProvider（仅替换外部模型）
                ev = getattr(cancel_token, "_event", None)
                if ev is None and cancel_token is not None:
                    ev = getattr(cancel_token, "event", None)
                resp = model.stream(messages, interrupt_event=ev)
            elif hasattr(model, "complete"):
                resp = model.complete(messages)
            elif callable(model):
                resp = model(messages)
            else:
                return {"ok": False, "unavailable": True, "error": "model UNAVAILABLE: unsupported interface"}
        except Exception as e:
            # 传输异常视为结果未知（不得盲目重发或报 COMPLETED）
            return {"ok": False, "unknown": True, "error": f"{type(e).__name__}: {e}"}
        finally:
            used["model_calls"] = int(used.get("model_calls", 0)) + 1

        content = str(getattr(resp, "content", "") or "")
        usage = dict(getattr(resp, "usage", {}) or {})
        tok = int(usage.get("total_tokens") or usage.get("completion_tokens") or 0)
        used["tokens"] = int(used.get("tokens", 0)) + max(tok, len(content) // 4 + 1)
        stop_reason = str(getattr(resp, "stop_reason", "") or "")
        error = str(getattr(resp, "error", "") or "")
        if error or stop_reason in ("error", "egress_denied", "interrupted"):
            return {"ok": False, "error": error or f"model stop_reason={stop_reason}",
                    "denied": stop_reason == "egress_denied",
                    "cancelled": stop_reason == "interrupted", "response": resp}
        if stop_reason == "egress_unknown":
            return {"ok": False, "unknown": True, "error": error or "模型外发结果 UNKNOWN",
                    "response": resp}

        calls: List[dict] = []
        raw_tcs = getattr(resp, "tool_calls", None) or []
        for tc in raw_tcs:
            t_name = getattr(tc, "name", "") or (tc.get("name", "") if isinstance(tc, dict) else "")
            t_args = getattr(tc, "arguments", None)
            if t_args is None and isinstance(tc, dict):
                t_args = tc.get("arguments") or tc.get("args")
            if isinstance(t_args, str):
                t_args = _safe_json(t_args)
            calls.append({"name": str(t_name), "args": dict(t_args or {})})

        final_text = content
        if not calls and content:
            parsed = self._parse_text_tool_directive(content)
            if parsed is not None:
                if parsed.get("final") is not None or parsed.get("done") is not None or parsed.get("answer") is not None:
                    final_text = str(parsed.get("final") or parsed.get("done") or parsed.get("answer") or "")
                elif parsed.get("tool"):
                    calls.append({"name": str(parsed["tool"]),
                                  "args": dict(parsed.get("args") or parsed.get("arguments") or {})})
        return {"ok": True, "response": resp, "tool_calls": calls, "final_text": final_text,
                "budget_used": used}

    @staticmethod
    def _parse_text_tool_directive(content: str) -> Optional[dict]:
        s = content.strip()
        if s.startswith("```"):
            lines = [ln for ln in s.splitlines() if not ln.strip().startswith("```")]
            s = "\n".join(lines).strip()
        for cand in (s, *[ln.strip() for ln in s.splitlines() if ln.strip().startswith("{")]):
            try:
                obj = json.loads(cand)
            except Exception:
                continue
            if isinstance(obj, dict) and (("tool" in obj) or any(k in obj for k in ("final", "done", "answer"))):
                return obj
        return None

    def _build_run_context(self, task: dict, model_handle=None) -> RunContext:
        return RunContext(task_id=str(task.get("id") or ""), mode="auto",
                          model=model_handle if model_handle is not None else self.model,
                          vision=model_handle if model_handle is not None else self.model,
                          executor=self, tools=self.tools, effects=self.effects,
                          config={"workspace": str(self.workspace), "budget": self.budget.to_dict()})

    # ── Scheduler Run 入口 ─────────────────────────────────────────
    def __call__(self, ctx: dict) -> dict:
        return self.run_task(ctx)

    def run_task(self, ctx: dict) -> dict:
        task = dict(ctx.get("task") or {})
        run = dict(ctx.get("run") or {})
        task_id = str(task.get("id") or "")
        run_id = str(run.get("id") or "")
        control = ctx.get("control")
        cancel_token = ctx.get("cancel_token") or getattr(control, "cancel_token", None)
        pause_check = (lambda: bool(getattr(control, "pause_requested", False))) if control is not None else (lambda: False)

        # 恢复：合并历史预算与 checkpoint 进度
        budget_used = _safe_json(str(task.get("budget_used_json") or "{}"))
        cp_state = dict(ctx.get("checkpoint_state") or {})
        if not cp_state and self.store is not None:
            cp = self.store.latest_checkpoint(task_id)
            if cp is not None:
                try:
                    cp_state = json.loads(cp["state_json"] or "{}")
                except Exception:
                    cp_state = {}
        prior_used = cp_state.get("budget_used") or {}
        for k in ("model_calls", "tool_calls", "tokens"):
            budget_used[k] = max(int(budget_used.get(k) or 0), int(prior_used.get(k) or 0))
        start_tool_index = int(cp_state.get("next_tool_index") or cp_state.get("tool_index") or 0)
        next_tool_index = [start_tool_index]
        tool_history = list(cp_state.get("tool_history") or [])
        messages = list(cp_state.get("messages") or [])
        bud = c.Budget.from_dict(_safe_json(str(run.get("budget_json") or "{}")))
        start_mono = time.monotonic()

        run_context = self._build_run_context(task, (ctx.get("provider_snapshot") or {}).get("model"))
        goal = str(task.get("goal") or "")
        if not messages:
            messages.append({"role": "system", "content": (
                "你是 Rivulet Always-On 执行器。使用 JSON 工具调用："
                "{\"tool\":\"read\",\"args\":{\"path\":\"...\"}} 或回复最终答案文本。"
                "可用工具：" + ", ".join(self.tools.names))})
            messages.append({"role": "user", "content": goal})

        last_text = ""
        max_turns = max(4, int(bud.max_model_calls) + 1)
        for _turn in range(max_turns):
            # H08：取消 / 暂停边界检查（一旦取消/暂停，不再发起任何后续模型或工具外部调用）
            if (cancel_token is not None and cancel_token.cancelled):
                return {"state": c.TASK_CANCELLED, "summary": "cancelled by cancel token",
                        "budget_used": budget_used, "tool_index": next_tool_index[0],
                        "checkpoint": self._ckpt_state(messages, tool_history, budget_used, next_tool_index[0])}
            if pause_check():
                return {"state": c.TASK_PAUSED, "summary": "paused by user",
                        "budget_used": budget_used,
                        "checkpoint": self._ckpt_state(messages, tool_history, budget_used, next_tool_index[0])}
            if time.monotonic() - start_mono > float(bud.max_duration_s):
                return {"state": c.TASK_PAUSED, "summary": "budget max_duration_s exceeded",
                        "budget_used": budget_used,
                        "checkpoint": self._ckpt_state(messages, tool_history, budget_used, next_tool_index[0])}

            mr = self._call_model(messages, task=task, run=run, cancel_token=cancel_token,
                                  budget=bud, budget_used=budget_used, control=control)
            budget_used = mr.get("budget_used") or budget_used
            if not mr.get("ok"):
                if mr.get("budget_exceeded") or mr.get("paused"):
                    return {"state": c.TASK_PAUSED, "summary": mr.get("error", "paused"),
                            "budget_used": budget_used,
                            "checkpoint": self._ckpt_state(messages, tool_history, budget_used, next_tool_index[0])}
                st = (c.TASK_CANCELLED if (mr.get("cancelled") or (cancel_token is not None and cancel_token.cancelled))
                      else c.TASK_FAILED)
                return {"state": st, "summary": mr.get("error", "model call failed"),
                        "model_unavailable": bool(mr.get("unavailable")),
                        "unknown": bool(mr.get("unknown")), "budget_used": budget_used,
                        "checkpoint": self._ckpt_state(messages, tool_history, budget_used, next_tool_index[0])}

            calls = mr.get("tool_calls") or []
            if not calls:
                last_text = mr.get("final_text", "")
                return {"state": c.TASK_COMPLETED, "summary": last_text,
                        "budget_used": budget_used,
                        "checkpoint": self._ckpt_state(messages, tool_history, budget_used, next_tool_index[0])}

            messages.append({"role": "assistant", "content": mr.get("final_text") or c.canonical_json(calls)})
            for call in calls:
                if (cancel_token is not None and cancel_token.cancelled):
                    return {"state": c.TASK_CANCELLED, "summary": "cancelled before next tool",
                            "budget_used": budget_used,
                            "checkpoint": self._ckpt_state(messages, tool_history, budget_used, next_tool_index[0])}
                if pause_check():
                    return {"state": c.TASK_PAUSED, "summary": "paused before next tool",
                            "budget_used": budget_used,
                            "checkpoint": self._ckpt_state(messages, tool_history, budget_used, next_tool_index[0])}
                if int(budget_used.get("tool_calls", 0)) >= int(bud.max_tool_calls):
                    return {"state": c.TASK_PAUSED, "summary": "max_tool_calls budget exceeded",
                            "budget_used": budget_used,
                            "checkpoint": self._ckpt_state(messages, tool_history, budget_used, next_tool_index[0])}
                logical_idx = next_tool_index[0]
                next_tool_index[0] += 1
                cid = f"{task_id}:tool:{logical_idx}"
                budget_used["tool_calls"] = int(budget_used.get("tool_calls", 0)) + 1
                tr = self._call_tool(call["name"], call["args"], task_id=task_id, run_id=run_id,
                                     command_id=cid, effect_index=logical_idx,
                                     cancel_token=cancel_token, task=task, control=control)
                tool_history.append({"command_id": cid, "tool": call["name"],
                                     "state": tr.get("effect_state"), "ok": tr.get("ok")})
                messages.append({"role": "tool", "name": call["name"],
                                 "tool_call_id": str(logical_idx),
                                 "content": c.canonical_json(tr)[:12000]})
                if tr.get("effect_state") in ("UNKNOWN", "RECONCILING"):
                    return {"state": c.TASK_PAUSED, "summary": f"Effect UNKNOWN at tool {call['name']}，需 reconcile",
                            "unknown_effect": True, "budget_used": budget_used,
                            "checkpoint": self._ckpt_state(messages, tool_history, budget_used, next_tool_index[0])}
                if tr.get("effect_state") == "CANCELLED" or (cancel_token is not None and cancel_token.cancelled):
                    return {"state": c.TASK_CANCELLED, "summary": "Effect cancelled",
                            "budget_used": budget_used,
                            "checkpoint": self._ckpt_state(messages, tool_history, budget_used, next_tool_index[0])}
                if tr.get("effect_state") == "PAUSED" or pause_check():
                    return {"state": c.TASK_PAUSED, "summary": "paused before next tool",
                            "budget_used": budget_used,
                            "checkpoint": self._ckpt_state(messages, tool_history, budget_used, next_tool_index[0])}
        return {"state": c.TASK_PAUSED, "summary": "turn limit reached (budget suspend)",
                "budget_used": budget_used,
                "checkpoint": self._ckpt_state(messages, tool_history, budget_used, next_tool_index[0])}

    @staticmethod
    def _ckpt_state(messages: list, tool_history: list, budget_used: dict, start_idx: int) -> dict:
        return {"messages": messages[-40:], "tool_history": tool_history[-40:],
                "budget_used": budget_used, "next_tool_index": int(start_idx), "tool_index": int(start_idx)}

    # ── Workflow 节点执行入口（供 WorkflowService.executor 调用）────────
    def execute_node(self, payload: dict) -> dict:
        nt = str(payload.get("type") or "")
        params = dict(payload.get("params") or {})
        task_id = str(payload.get("task_id") or "")
        node_id = str(payload.get("node_id") or "")
        cmd_id = str(payload.get("command_id") or f"{task_id}:{node_id}:0")
        inputs = payload.get("inputs") or {}
        control = payload.get("control")
        cancel_token = payload.get("cancel_token") or getattr(control, "cancel_token", None)
        run_id = str(payload.get("run_id") or "")
        budget = payload.get("budget") or self.budget
        task = (self.store.get_task(task_id) if self.store is not None else None) or {"id": task_id}
        stop = self._control_stop(task_id, control, cancel_token)
        if stop == c.TASK_CANCELLED:
            return {"ok": False, "state": "CANCELLED", "error": "cancelled before node start"}
        if stop == c.TASK_PAUSED:
            return {"ok": False, "state": "PAUSED", "error": "paused before node start"}
        if nt == "tool.call":
            tool = str(params.get("tool") or "")
            effect_index = int(payload.get("effect_index") if payload.get("effect_index") is not None
                               else params.get("effect_index") or 0)
            args = dict(params.get("args") or {})
            for k, v in params.items():
                if k not in ("tool", "args", "effect_index"):
                    args.setdefault(k, v)
            out = self._call_tool(tool, args, task_id=task_id, run_id=run_id, node_id=node_id,
                                  command_id=cmd_id, effect_index=effect_index,
                                  cancel_token=cancel_token, task=task, control=control)
            if out.get("effect_state") in ("UNKNOWN", "RECONCILING"):
                return {"ok": False, "state": "UNKNOWN", "output": out.get("output") or {}}
            if out.get("effect_state") == "CANCELLED" or out.get("state") == "CANCELLED":
                return {"ok": False, "state": "CANCELLED",
                        "error": out.get("error") or "cancelled", "output": out.get("output") or {}}
            if out.get("effect_state") == "PAUSED" or out.get("state") == "PAUSED":
                return {"ok": False, "state": "PAUSED",
                        "error": out.get("error") or "paused", "output": out.get("output") or {}}
            if not out.get("ok"):
                return {"ok": False, "state": out.get("effect_state") or "FAILED",
                        "error": out.get("error") or out.get("evidence") or "tool failed",
                        "output": out.get("output") or {}}
            return {"ok": True, "output": out.get("output") or {}}
        if nt == "agent.run":
            model = self._resolve_model() if (self.model is not None or self._model_cache is not None) else None
            rc = self._build_run_context(task, model)
            prompt = str(params.get("prompt") or params.get("instruction") or task.get("goal") or node_id)
            bud = budget if hasattr(budget, "to_dict") else self.budget
            mr = self._call_model(
                [{"role": "system", "content": "完成指定工作流节点任务，直接给出结果文本或 JSON 工具指令。"},
                 {"role": "user", "content": prompt + ("\n上下文输入: " + c.canonical_json(inputs)[:4000] if inputs else "")}],
                task=task, run={"id": run_id, "budget_json": c.canonical_json(bud.to_dict())},
                cancel_token=cancel_token, control=control, budget=bud)
            if not mr.get("ok"):
                if mr.get("paused"):
                    return {"ok": False, "state": "PAUSED", "error": mr.get("error", "paused")}
                if mr.get("cancelled") or (cancel_token is not None and getattr(cancel_token, "cancelled", False)):
                    return {"ok": False, "state": "CANCELLED", "error": mr.get("error", "model cancelled")}
                if mr.get("unknown"):
                    return {"ok": False, "state": "UNKNOWN", "error": mr.get("error", "model UNKNOWN")}
                return {"ok": False, "state": "FAILED", "error": mr.get("error", "model failed")}
            # 节点内也支持一轮工具调用（仍走 EffectRuntime 与稳定逻辑索引）
            for idx, tc in enumerate(mr.get("tool_calls") or []):
                stop = self._control_stop(task_id, control, cancel_token)
                if stop == c.TASK_CANCELLED:
                    return {"ok": False, "state": "CANCELLED", "error": "cancelled before node tool"}
                if stop == c.TASK_PAUSED:
                    return {"ok": False, "state": "PAUSED", "error": "paused before node tool"}
                cid_n = f"{task_id}:{node_id}:tool:{idx}"
                t_out = self._call_tool(tc["name"], tc["args"], task_id=task_id, run_id=run_id,
                                        node_id=node_id, command_id=cid_n, effect_index=idx,
                                        cancel_token=cancel_token, task=task, control=control)
                if t_out.get("effect_state") in ("UNKNOWN", "RECONCILING"):
                    return {"ok": False, "state": "UNKNOWN", "output": {}}
                if t_out.get("effect_state") == "CANCELLED" or t_out.get("state") == "CANCELLED":
                    return {"ok": False, "state": "CANCELLED", "error": t_out.get("error", "tool cancelled")}
                if t_out.get("effect_state") == "PAUSED" or t_out.get("state") == "PAUSED":
                    return {"ok": False, "state": "PAUSED", "error": t_out.get("error", "tool paused")}
                if not t_out.get("ok"):
                    return {"ok": False, "state": t_out.get("effect_state") or "FAILED",
                            "error": t_out.get("error") or "node tool failed"}
            return {"ok": True, "output": {"text": mr.get("final_text") or "",
                                           "tool_calls_executed": len(mr.get("tool_calls") or []),
                                           "run_context_task": rc.task_id}}
        if nt == "artifact.output":
            # 汇合/输出聚合：确定性本地计算（无外部副作用）
            merged = {}
            for v in inputs.values():
                if isinstance(v, dict):
                    merged.update(v)
            merged["inputs"] = inputs
            return {"ok": True, "output": merged}
        return {"ok": True, "output": {}}


    def reconcile_node(self, payload: dict) -> dict:
        """H06：工作流节点 UNKNOWN 只读对账（绝不调用 executor 重执行外部副作用）。"""
        from rivulet.effects.contracts import COMMITTED
        cmd_id = str(payload.get("command_id") or "")
        rec = self.effects.get(cmd_id) if cmd_id else None
        tool = str((payload.get("params") or {}).get("tool") or "")
        args = dict((payload.get("params") or {}).get("args") or {})
        for k, v in (payload.get("params") or {}).items():
            if k not in ("tool", "args", "effect_index"):
                args.setdefault(k, v)
        verify = (lambda: self._observe_only(tool, args, {}))
        if rec is not None and rec.state in ("UNKNOWN", "EXECUTED_UNVERIFIED"):
            rec = self.effects.reconcile(rec, verify=verify)
        if rec is None:
            # Effect 记录不存在且 v3_tool_calls 已 COMMITTED 可视为已确认；否则保持 UNKNOWN
            if self.store is not None:
                row = self.store.read_one("SELECT state,result_json FROM v3_tool_calls WHERE command_id=?", (cmd_id,))
                if row is not None and row["state"] == COMMITTED:
                    return {"ok": True, "state": COMMITTED, "output": (_safe_json(row["result_json"]).get("output") or {})}
            return {"ok": False, "state": "UNKNOWN"}
        if rec.state == COMMITTED:
            out = {}
            if self.store is not None:
                row = self.store.read_one("SELECT state,result_json FROM v3_tool_calls WHERE command_id=?", (cmd_id,))
                if row is not None and row["state"] == COMMITTED:
                    out = _safe_json(row["result_json"]).get("output") or {}
            return {"ok": True, "state": COMMITTED, "output": out}
        if rec.state in ("FAILED", "DENIED", "CANCELLED"):
            return {"ok": False, "state": rec.state}
        if rec.state == "PREPARED":
            # PREPARED 在 EffectRuntime.execute 线性化边界之前，可证明从未执行外部动作
            return {"ok": False, "state": "FAILED", "error": "effect remained PREPARED (never executed)"}
        return {"ok": False, "state": "UNKNOWN"}

    def reconcile_unresolved(self) -> int:
        """H10 恢复前核对未决 Effect：PREPARED 未执行安全取消/标记，UNKNOWN 仅观察对账。"""
        from rivulet.effects.contracts import COMMITTED
        count = 0
        if self.store is None:
            return 0
        try:
            rows = self.store.read(
                "SELECT command_id,tool,target,args_digest,state,result_json FROM v3_tool_calls "
                "WHERE state IN ('PREPARED','UNKNOWN','EXECUTING') LIMIT 200")
        except Exception:
            return 0
        for r in rows:
            cid = r["command_id"]
            rec = self.effects.get(cid)
            if rec is not None and rec.state in ("UNKNOWN", "EXECUTED_UNVERIFIED"):
                self.effects.reconcile(rec, verify=lambda _c=cid: self._observe_by_command(_c))
                count += 1
            elif rec is not None and rec.state == "PREPARED":
                # 崩溃发生在 EffectRuntime.execute 之前：PREPARED 尚未消费权限未执行外部动作，可安全 DENY
                try:
                    self.effects.deny(cid, reason="重启恢复：PREPARED 未执行")
                except Exception:
                    pass
        return count

    def _observe_by_command(self, command_id: str) -> Optional[bool]:
        return None

    def close(self) -> None:
        try:
            if self._owns_egress_guard and self.egress_guard is not None:
                self.egress_guard.close()
        except Exception:
            pass
        if self._lease is not None:
            try:
                self._lease.release()
            except Exception:
                pass
            self._lease = None
