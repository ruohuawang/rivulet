"""受控附件读取工具（B05 + C03）：本地读取与模型外发分别授权。

- 生产 reader 缺少 ``EffectRuntime`` 门禁时 **fail closed**，直接拒绝读取；
- 本地读取（``artifact_read``）与发送给模型（``artifact_egress``）是两次独立授权：
  外发绑定任务、附件 sha256、内容范围（offset/limit）与目标 provider/网络区域；
- 缓存命中仍先经过权限检查与外发授权，撤销后禁止新的外发；
- 缓存限制容量与 TTL，任务终态由运行时调用 ``clear_task`` 清理；
- 原始附件文本只进入当轮模型上下文，不写入持久化 Journal（事件仅记录元数据）。
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Tuple

from rivulet.desktop.models import ArtifactRef
from rivulet.effects.artifact_parsers import (
    MAX_ARTIFACT_FILE_BYTES, detect_kind, parse_artifact,
)
from rivulet.effects.artifact_scope import (
    DEFAULT_MAX_CHARS, DEFAULT_MAX_PAGES, InvalidReadScope, build_scope,
)
from rivulet.effects.cancel import CancelToken
from rivulet.effects.contracts import COMMITTED, EffectSpec
from rivulet.effects.executor import EffectDenied, EffectRuntime
from rivulet.kernel.permissions import ALLOW, DENY, PermissionRequest

MAX_ARTIFACT_BYTES = 65536
MAX_ARTIFACT_CHARS = 20000
MAX_ARTIFACT_PAGES = 20


@dataclass(frozen=True)
class TaskArtifactContext:
    """一次任务的不可变上下文：task_id / mode / 附件引用。"""
    task_id: str
    mode: str = "auto"
    artifacts: Tuple[ArtifactRef, ...] = ()

    def by_id(self, artifact_id: str) -> Optional[ArtifactRef]:
        for ref in self.artifacts:
            if ref.artifact_id == artifact_id:
                return ref
        return None


@dataclass
class ControlledArtifactReader:
    """把模型发起的 read_artifact 转换为经 EffectRuntime 的受控读取 + 外发授权。"""

    artifact_store: object
    effects: Optional[EffectRuntime] = None
    approval: object = None
    egress_target: str = "model"
    max_cache_entries: int = 128
    cache_ttl_s: float = 300.0
    egress_guard: object = None
    _cache: dict = field(default_factory=dict)

    # ── 缓存（容量 + TTL + 任务终态清理）────────────────────────────
    def _cache_get(self, key):
        item = self._cache.get(key)
        if item is None:
            return None
        ts, val = item
        if time.time() - ts > self.cache_ttl_s:
            self._cache.pop(key, None)
            return None
        return val

    def _cache_put(self, key, val) -> None:
        now = time.time()
        for k in [k for k, (ts, _) in self._cache.items()
                  if now - ts > self.cache_ttl_s]:
            self._cache.pop(k, None)
        limit = max(1, int(self.max_cache_entries))
        while len(self._cache) >= limit:
            oldest = min(self._cache, key=lambda k: self._cache[k][0])
            self._cache.pop(oldest, None)
        self._cache[key] = (now, dict(val))

    def clear_task(self, task_id: str) -> int:
        """任务终态清理该任务的全部缓存文本（C03）。"""
        removed = 0
        for k in list(self._cache):
            if k[0] == task_id:
                self._cache.pop(k, None)
                removed += 1
        return removed

    # ── 主入口 ────────────────────────────────────────────────────
    def read(self, artifact_id: str, task_id: str, *,
             max_bytes: Optional[int] = None,
             offset: int = 0,
             page_start: Optional[int] = None,
             page_end: Optional[int] = None,
             para_start: Optional[int] = None,
             para_end: Optional[int] = None,
             sheet: Optional[str] = None,
             cell_range: Optional[str] = None,
             cancel_token: Optional[CancelToken] = None,
             provider: Optional[str] = None,
             network_region: str = "") -> dict:
        """按 artifact_id 受控读取并授权外发给模型；task_id 由运行时绑定。"""
        aid = str(artifact_id or "").strip()
        if not aid or not task_id:
            return {"ok": False, "reason": "缺少 artifact_id 或任务上下文"}
        # C03：生产 reader 缺少门禁必须 fail closed，禁止绕过授权直接读取
        if self.effects is None:
            return {"ok": False, "artifact_id": aid,
                    "reason": "缺少效果门禁，拒绝读取附件（fail closed）"}
        try:
            refs = self.artifact_store.refs_for(task_id)
        except Exception as e:
            return {"ok": False, "reason": f"附件上下文不可用: {e}"}
        ref = next((r for r in refs if r.artifact_id == aid), None)
        if ref is None:
            return {"ok": False, "reason": "附件不属于该任务或不存在", "artifact_id": aid}

        limit = max(1, min(int(max_bytes or MAX_ARTIFACT_BYTES), MAX_ARTIFACT_BYTES))
        offset = max(0, int(offset or 0))
        # C05：大于硬上限才整体拒绝；大文本/文档通过范围分块读取
        if ref.size > MAX_ARTIFACT_FILE_BYTES:
            return {"ok": False, "reason": "附件超过安全上限",
                    "artifact_id": aid, "size": ref.size}
        if offset >= max(1, ref.size) and ref.size > 0:
            return {"ok": False, "reason": "读取偏移超出附件大小", "artifact_id": aid}
        if cancel_token is not None and cancel_token.cancelled:
            return {"ok": False, "reason": "任务已取消", "artifact_id": aid}

        kind = detect_kind(ref.display_name, ref.media_type)
        # D04：不可变 ArtifactReadScope 统一缓存键、权限 payload 与命令身份
        try:
            scope = build_scope(
                task_id, aid, ref.sha256, kind,
                max_bytes=limit, max_chars=MAX_ARTIFACT_CHARS,
                max_pages=MAX_ARTIFACT_PAGES, offset=offset,
                page_start=page_start, page_end=page_end,
                para_start=para_start, para_end=para_end,
                sheet=sheet, cell_range=cell_range,
            )
        except InvalidReadScope as e:
            return {"ok": False, "reason": str(e), "artifact_id": aid}
        range_spec = scope.selector
        range_key = scope.range_key
        scope_digest = scope.digest()

        key = (task_id, scope_digest)
        cached = self._cache_get(key)
        local = self._local_read(ref, task_id, aid, limit, offset, kind,
                                 range_spec, range_key, scope, cancel_token, cached)
        if not local.get("ok"):
            return local

        prov = str(provider or self.egress_target or "model")
        egress = self._authorize_egress(ref, task_id, aid, kind, range_key,
                                        prov, network_region, scope,
                                        content_digest=local.get("content_digest", ""),
                                        cancel_token=cancel_token)
        if not egress.get("ok"):
            return {"ok": False, "artifact_id": aid,
                    "reason": egress.get("reason", "模型外发未授权")}
        # D03：登记进入任务上下文的附件来源（供发送边界门禁核对）
        if self.egress_guard is not None and hasattr(self.egress_guard, "register_source"):
            self.egress_guard.register_source(
                task_id, artifact_id=aid, sha256=ref.sha256,
                scope_digest=scope_digest,
                content_digest=str(local.get("content_digest", "")),
                range_key=range_key,
                source_label=str(local.get("source_label", "")))
        return local

    # ── 本地读取（受控）────────────────────────────────────────────
    def _local_read(self, ref, task_id: str, aid: str, limit: int, offset: int,
                    kind: str, range_spec: dict, range_key: str, scope,
                    cancel_token, cached) -> dict:
        spec = EffectSpec(
            action="artifact_read", target=aid, read_only=True,
            approval_required=True, verification_required=False,
        )
        payload = {"artifact_id": aid, "sha256": ref.sha256, "kind": kind,
                   "range": dict(range_spec), "max_bytes": limit,
                   "scope_digest": scope.digest(), "scope": scope.canonical()}
        # D04：读取身份绑定不可变范围（含预算），不同范围/预算不共用 command_id
        cid = scope.read_command_id()
        if cached is not None:
            fn = lambda: dict(cached)
        else:
            fn = lambda: self._read_blob(ref, aid, limit, offset, kind, range_spec, scope)
        res, reason = self._run_effect(task_id, spec, payload, cid, fn, cancel_token)
        if res is None:
            return {"ok": False, "reason": reason, "artifact_id": aid}
        result = res if isinstance(res, dict) else {
            "ok": False, "reason": "附件读取结果缺失", "artifact_id": aid}
        if result.get("ok") and cached is None:
            self._cache_put((task_id, scope.digest()), result)
        return result

    def _read_blob(self, ref, aid: str, limit: int, offset: int, kind: str,
                   range_spec: dict, scope) -> dict:
        blob = Path(self.artifact_store.blobs) / ref.sha256
        # D04-D：读取前校验 blob 内容与摘要一致，防篡改/错配
        try:
            raw = blob.read_bytes()
        except OSError:
            return {"ok": False, "artifact_id": aid, "reason": "附件 blob 不可读"}
        if hashlib.sha256(raw).hexdigest() != ref.sha256:
            return {"ok": False, "artifact_id": aid, "reason": "附件内容与摘要不一致"}
        kwargs = {"offset": offset, "max_bytes": limit}
        for k, v in range_spec.items():
            if k not in ("offset", "length") and v not in (None, ""):
                kwargs[k] = v
        res = parse_artifact(blob, kind, **kwargs)
        if not res.get("ok"):
            return {"ok": False, "artifact_id": aid,
                    "reason": res.get("reason", "附件解析失败")}
        res.update({"artifact_id": aid, "display_name": ref.display_name,
                    "media_type": ref.media_type, "size": ref.size,
                    "scope_digest": scope.digest(),
                    "content_digest": hashlib.sha256(
                        str(res.get("text", "")).encode("utf-8")).hexdigest(),
                    "source_label": f"{aid}:{ref.sha256}:{scope.range_key}"})
        if res.get("chars", 0) > MAX_ARTIFACT_CHARS:
            res["text"] = str(res.get("text", ""))[:MAX_ARTIFACT_CHARS]
            res["chars"] = MAX_ARTIFACT_CHARS
            res["truncated"] = True
        return res

    # ── 模型外发（独立授权；与真实 transport 边界共同把关）─────────
    def _authorize_egress(self, ref, task_id: str, aid: str, kind: str,
                          range_key: str, provider: str, network_region: str,
                          scope, content_digest: str, cancel_token) -> dict:
        spec = EffectSpec(
            action="artifact_egress", target=f"{aid}->{provider}",
            read_only=False, approval_required=True, verification_required=False,
        )
        payload = {
            "artifact_id": aid, "sha256": ref.sha256, "kind": kind,
            "range_key": range_key, "provider": provider,
            "network_region": str(network_region or ""),
            "scope_digest": scope.digest(), "content_digest": content_digest,
            "source_label": f"{aid}:{ref.sha256}:{range_key}",
        }
        cid = scope.egress_command_id(provider)
        res, reason = self._run_effect(task_id, spec, payload, cid,
                                       lambda: {"ok": True}, cancel_token)
        if res is None:
            return {"ok": False, "reason": f"模型外发未授权: {reason}"}
        return {"ok": True}

    # ── 统一门禁调用（本地读取与外发共用，权限先于缓存）──────────────
    def _run_effect(self, task_id: str, spec: EffectSpec, payload: dict,
                    cid: str, fn, cancel_token):
        ph = self.effects._payload_hash(spec, payload)
        req = PermissionRequest(
            action=spec.action, target=spec.target, task_id=task_id,
            command_id=cid, payload_hash=ph,
            data_scope=f"{payload.get('artifact_id', '')}:{payload.get('range_key', '')}",
        )
        dec = self.effects.permissions.check(req)
        approval_id = ""
        if dec.effect == DENY:
            return None, dec.reason or "授权已撤销"
        if dec.effect != ALLOW:
            if self.approval is None:
                return None, "需审批但无审批通道"
            choice = self.approval.request(req, cancel_token=cancel_token)
            if choice != "allow_once":
                return None, getattr(self.approval, "last_reason", "") or "审批拒绝或超时"
            approval_id = self.effects.permissions.approve(req, once=True, ttl_s=60)
        if cancel_token is not None and cancel_token.cancelled:
            return None, "任务已取消"
        try:
            rec = self.effects.prepare(task_id, spec, payload=payload,
                                       command_id=cid, approval_id=approval_id)
        except EffectDenied as e:
            return None, str(e)
        if rec.state == COMMITTED:
            # 已提交的幂等重放（本地读可重读；外发仅返回授权结果，无额外副作用）
            return fn(), ""
        if rec.state != "PREPARED":
            detail = ""
            try:
                detail = str((json.loads(rec.evidence or "{}") or {}).get("reason") or "")
            except Exception:
                detail = ""
            return None, detail or f"附件操作未处于可执行状态: {rec.state}"
        box: dict = {}

        def _call():
            box["res"] = fn()
            return box["res"]

        rec = self.effects.execute(rec, _call, verify=None, owner=cid,
                                   cancel_token=cancel_token)
        if rec.state != COMMITTED:
            res = box.get("res")
            # 解析器显式失败（图片不支持/损坏文档/格式非法）保留具体原因
            if isinstance(res, dict) and not res.get("ok") and res.get("reason"):
                return res, ""
            return None, f"附件操作未通过门禁: {rec.state}"
        return box.get("res"), ""
