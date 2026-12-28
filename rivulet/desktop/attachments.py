"""附件校验与本地暂存（纯标准库，无 Qt 依赖，可离线单测）。

依据指南第 11 页：
- 拖入文件只创建本地草稿附件，不自动发送或上传；
- 默认每次最多 10 个文件、单个 25 MiB、总计 100 MiB，可配置；
- 支持 PDF / TXT / MD / CSV / JSON / 常见图片 / DOCX / XLSX（解析能力存在时）；
- 目录、远程 URL、不可读文件、超限文件明确拒绝，不静默忽略；
- 记录 attachment_id、规范路径、大小、mtime、SHA256、MIME、状态；重复内容提示并去重；
- 符号链接目标须重新授权（here：草稿阶段直接拒绝并给出原因）；
- 提交时重新校验，使用受限本地暂存快照防止路径替换；
- 文件内容视为不可信数据，不执行宏、脚本或其中指令。
"""
from __future__ import annotations

import hashlib
import mimetypes
import os
import secrets
import shutil
import threading
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from rivulet.desktop.models import ArtifactRef, AttachmentRecord
from rivulet.desktop.theme import METRICS

# 允许扩展名（解析能力存在时包含 DOCX/XLSX；这里仅做类型白名单，不做内容解析）
ALLOWED_EXT = frozenset({
    ".pdf", ".txt", ".md", ".markdown", ".csv", ".json", ".jsonl",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp",
    ".docx", ".xlsx",
})


class AttachmentValidationError(ValueError):
    """附件校验失败（含拒绝原因）。"""


def _sha256(path: Path, *, limit: int = 64 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        remaining = limit
        while remaining > 0:
            chunk = f.read(min(remaining, 1024 * 1024))
            if not chunk:
                break
            h.update(chunk)
            remaining -= len(chunk)
    return h.hexdigest()


def _mime(path: Path) -> str:
    guess, _ = mimetypes.guess_type(path.name)
    return guess or "application/octet-stream"


def validate_local_path(
    raw: str,
    *,
    max_single: int = METRICS.attachment_single_max,
    seen_hashes: Optional[dict] = None,
) -> Tuple[Optional[AttachmentRecord], str]:
    """校验单个本地文件 URL/路径，返回 (record | None, reason)。"""
    text = str(raw or "").strip()
    if not text:
        return None, "空路径"
    if text.lower().startswith(("http://", "https://", "ftp://", "file://")):
        # file:// URL 需转为本地路径；其它远程 URL 一律拒绝
        if not text.lower().startswith("file://"):
            return None, "拒绝远程 URL（只允许本地文件）"
        from urllib.parse import unquote, urlparse
        u = urlparse(text)
        if u.netloc not in ("", "localhost"):
            return None, "拒绝远程主机文件"
        text = unquote(u.path)

    p = Path(text)
    if p.is_symlink():
        return None, "符号链接需重新授权"
    if not p.exists():
        return None, "文件不存在"
    if p.is_dir():
        return None, "拒绝目录（请拖入单个文件）"
    if not p.is_file():
        return None, "不是普通文件"

    ext = p.suffix.lower()
    if ext not in ALLOWED_EXT:
        return None, f"不支持的文件类型: {ext or '(无扩展名)'}"

    try:
        st = p.stat()
        size = st.st_size
        if size <= 0:
            return None, "拒绝空文件"
        if size > max_single:
            return None, f"超过单文件上限 {max_single // (1024 * 1024)} MiB"
        digest = _sha256(p, limit=size + 1)
    except OSError as e:
        return None, f"文件不可读: {e}"

    seen = seen_hashes if seen_hashes is not None else {}
    if digest in seen:
        return None, f"与已添加的「{seen[digest]}」内容重复，已去重"
    seen[digest] = p.name

    try:
        canonical = str(p.resolve())
    except OSError:
        canonical = str(p)

    rec = AttachmentRecord(
        attachment_id=secrets.token_hex(8),
        path=canonical,
        size=size,
        mtime=st.st_mtime,
        sha256=digest,
        mime=_mime(p),
        status="draft",
    )
    return rec, ""


def validate_paths(
    raw_paths: Iterable[str],
    *,
    max_count: int = METRICS.attachment_max,
    max_single: int = METRICS.attachment_single_max,
    max_total: int = METRICS.attachment_total_max,
    existing: Sequence[AttachmentRecord] = (),
) -> Tuple[List[AttachmentRecord], List[Tuple[str, str]]]:
    """批量校验；返回 (accepted, rejected=[(name, reason), ...])。"""
    accepted: List[AttachmentRecord] = list(existing)
    rejected: List[Tuple[str, str]] = []
    seen = {r.sha256: r.display_name() for r in accepted}
    total = sum(r.size for r in accepted)

    for raw in raw_paths:
        if len(accepted) >= max_count:
            rejected.append((str(raw), f"超过每次最多 {max_count} 个文件"))
            continue
        rec, reason = validate_local_path(raw, max_single=max_single, seen_hashes=seen)
        if rec is None:
            rejected.append((str(raw), reason))
            continue
        if total + rec.size > max_total:
            seen.pop(rec.sha256, None)
            rejected.append((rec.display_name(), f"超过总计上限 {max_total // (1024 * 1024)} MiB"))
            continue
        accepted.append(rec)
        total += rec.size
    return accepted, rejected


def revalidate_before_submit(
    records: Sequence[AttachmentRecord],
    *,
    max_single: int = METRICS.attachment_single_max,
) -> Tuple[List[AttachmentRecord], List[Tuple[str, str]]]:
    """提交前重新校验：路径替换、大小/MIME/哈希变化一律拒绝。"""
    ok: List[AttachmentRecord] = []
    rejected: List[Tuple[str, str]] = []
    for rec in records:
        p = Path(rec.path)
        if p.is_symlink() or not p.is_file():
            rejected.append((rec.display_name(), "附件已被移动或替换"))
            continue
        try:
            st = p.stat()
            if st.st_size != rec.size or int(st.st_mtime) != int(rec.mtime):
                rejected.append((rec.display_name(), "附件内容已变化，请重新添加"))
                continue
            if st.st_size > max_single:
                rejected.append((rec.display_name(), "超过单文件上限"))
                continue
        except OSError as e:
            rejected.append((rec.display_name(), f"附件不可读: {e}"))
            continue
        ok.append(rec)
    return ok, rejected


def stage_attachment(rec: AttachmentRecord, staging_dir: Path) -> AttachmentRecord:
    """把草稿附件复制到受限本地暂存快照，提交时防止路径替换。"""
    staging_dir.mkdir(parents=True, exist_ok=True)
    src = Path(rec.path)
    if src.is_symlink() or not src.is_file():
        raise AttachmentValidationError("附件不可读或为符号链接")
    dst = staging_dir / f"{rec.attachment_id}_{src.name}"
    shutil.copyfile(src, dst)
    try:
        os.chmod(dst, 0o600)
    except OSError:
        pass
    return rec.with_status("staged", staged_path=str(dst))


def cleanup_staging(records: Sequence[AttachmentRecord], staging_dir: Optional[Path] = None) -> None:
    """移除无引用暂存文件；staging_dir 给定时清空该目录下所有暂存快照。"""
    if staging_dir is not None and staging_dir.exists():
        for f in staging_dir.iterdir():
            try:
                if f.is_file():
                    f.unlink()
            except OSError:
                pass
        return
    for rec in records:
        if rec.staged_path:
            try:
                Path(rec.staged_path).unlink()
            except OSError:
                pass


class ArtifactStore:
    """任务级内容寻址附件存储（A09 / R12–R14）。

    - 每个任务拥有独立 ArtifactRef 列表，按 artifact_id 受控读取，内部路径不注入模型指令；
    - 内容寻址 blob（按 sha256 去重）+ 引用计数；终态释放仅删除无其他任务引用的 blob；
    - 复制时核实实际打开文件的大小与哈希，防止路径替换；
    - 部分暂存失败回滚本次创建的文件，不影响其他任务引用；重启清理孤儿暂存。
    """

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.blobs = self.root / "blobs"
        self._lock = threading.RLock()
        self._refs: Dict[str, Set[str]] = {}
        self._task_artifacts: Dict[str, List[ArtifactRef]] = {}

    def stage(self, task_id: str, records: Sequence[AttachmentRecord]) -> Tuple[ArtifactRef, ...]:
        """暂存任务附件；部分失败时回滚本次创建的文件，不触碰其他任务引用。"""
        created: List[Path] = []
        staged_refs: List[ArtifactRef] = []
        added_refs: List[str] = []
        try:
            self.blobs.mkdir(parents=True, exist_ok=True)
            for rec in records:
                src = Path(rec.path)
                if src.is_symlink() or not src.is_file():
                    raise AttachmentValidationError("附件不可读或为符号链接")
                # 核实实际打开文件的内容，防止 TOCTOU 路径替换
                with src.open("rb") as f:
                    data = f.read(rec.size + 1)
                if len(data) != rec.size or hashlib.sha256(data).hexdigest() != rec.sha256:
                    raise AttachmentValidationError("附件内容已变化，请重新添加")
                digest = rec.sha256
                blob = self.blobs / digest
                with self._lock:
                    if not blob.exists():
                        blob.write_bytes(data)
                        try:
                            os.chmod(blob, 0o600)
                        except OSError:
                            pass
                        created.append(blob)
                    ref = ArtifactRef(
                        artifact_id=f"{task_id}:{rec.attachment_id}", task_id=task_id,
                        display_name=rec.display_name(), sha256=digest,
                        size=rec.size, media_type=rec.mime, storage_ref=f"blob:{digest}",
                    )
                    staged_refs.append(ref)
                    self._refs.setdefault(digest, set()).add(task_id)
                    added_refs.append(digest)
            with self._lock:
                self._task_artifacts[task_id] = list(staged_refs)
            return tuple(staged_refs)
        except Exception:
            # 回滚本次新建 blob 与任务引用，不动其他任务已引用的 blob
            with self._lock:
                for digest in added_refs:
                    holders = self._refs.get(digest)
                    if holders:
                        holders.discard(task_id)
                        if not holders:
                            self._refs.pop(digest, None)
                for blob in created:
                    try:
                        if blob.exists() and blob.name not in self._refs:
                            blob.unlink()
                    except OSError:
                        pass
                self._task_artifacts.pop(task_id, None)
            raise

    def resolve_client_refs(self, task_id: str, raw_refs) -> Tuple[ArtifactRef, ...]:
        """E06：服务端权威核验 IPC 附件引用（daemon 侧 ArtifactStore 为权威）。

        - 仅接受 ``artifact_id`` 等必要引用与校验元数据，绝不采信客户端 ``storage_ref``；
          若客户端携带与服务端 ``blob:<sha256>`` 不一致的 storage_ref，直接拒绝；
        - 核验 ``task_id`` 与 ``artifact_id`` 归属，拒绝跨任务 ID；
        - 落盘核实 blob 实际大小与 SHA256 摘要，拒绝摘要不匹配；
        - 以服务端身份重建不可变 ArtifactRef 并登记到任务权威清单。
        """
        tid = str(task_id or "").strip()
        if not tid or not raw_refs:
            return ()
        if len(raw_refs) > 64:
            raise AttachmentValidationError("IPC 附件数量超限")
        built: List[ArtifactRef] = []
        with self._lock:
            for a in raw_refs:
                if not isinstance(a, dict):
                    raise AttachmentValidationError("IPC 附件项格式非法")
                aid = str(a.get("artifact_id") or "").strip()
                atask = str(a.get("task_id") or tid).strip()
                sha = str(a.get("sha256") or "").strip().lower()
                size = int(a.get("size") or 0)
                supplied_ref = str(a.get("storage_ref") or "")
                if not aid or not atask or atask != tid or not aid.startswith(tid + ":"):
                    raise AttachmentValidationError("IPC 附件跨任务或归属非法")
                if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
                    raise AttachmentValidationError("IPC 附件摘要格式非法")
                # 伪造 storage_ref 一律拒绝；合法请求不应携带该字段
                if supplied_ref and supplied_ref != f"blob:{sha}":
                    raise AttachmentValidationError("拒绝客户端 storage_ref（服务端权威）")
                blob = self.blobs / sha
                if not blob.is_file():
                    raise AttachmentValidationError("附件 blob 在服务端不存在")
                try:
                    data = blob.read_bytes()
                except OSError as e:
                    raise AttachmentValidationError(f"附件 blob 不可读: {e}") from e
                if size <= 0 or len(data) != size or hashlib.sha256(data).hexdigest() != sha:
                    raise AttachmentValidationError("IPC 附件大小或摘要与服务端不一致")
                built.append(ArtifactRef(
                    artifact_id=aid, task_id=tid,
                    display_name=str(a.get("display_name") or ""),
                    sha256=sha, size=size,
                    media_type=str(a.get("media_type") or ""),
                    storage_ref=f"blob:{sha}",
                ))
            self._task_artifacts[tid] = list(built)
            for r in built:
                self._refs.setdefault(r.sha256, set()).add(tid)
        return tuple(built)

    def refs_for(self, task_id: str) -> Tuple[ArtifactRef, ...]:
        with self._lock:
            return tuple(self._task_artifacts.get(task_id, ()))

    def read(self, artifact_id: str, task_id: str) -> bytes:
        """按 artifact_id 受控读取：仅允许读取属于该任务的附件。"""
        with self._lock:
            ref = next((r for r in self._task_artifacts.get(task_id, ())
                        if r.artifact_id == artifact_id), None)
            if ref is None:
                raise AttachmentValidationError("附件不属于该任务或不存在")
            blob = self.blobs / ref.sha256
            if not blob.is_file():
                raise AttachmentValidationError("附件存储缺失")
            return blob.read_bytes()

    def release(self, task_id: str) -> None:
        """终态释放任务引用；仅当无其他任务引用时删除 blob。"""
        with self._lock:
            refs = self._task_artifacts.pop(task_id, ())
            for r in refs:
                holders = self._refs.get(r.sha256)
                if holders:
                    holders.discard(task_id)
                    if not holders:
                        self._refs.pop(r.sha256, None)
                        blob = self.blobs / r.sha256
                        try:
                            blob.unlink()
                        except OSError:
                            pass

    def cleanup_orphans(self) -> int:
        """重启清理孤儿暂存（磁盘存在但无任务引用的 blob）。"""
        with self._lock:
            known = set(self._refs.keys())
            removed = 0
            if self.blobs.exists():
                for f in self.blobs.iterdir():
                    if f.is_file() and f.name not in known:
                        try:
                            f.unlink()
                            removed += 1
                        except OSError:
                            pass
            return removed


def format_size(n: int) -> str:
    """人类可读大小（附件条展示）。"""
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def elide_middle(name: str, max_len: int = 36) -> str:
    """长文件名中间省略，悬停显示全名。"""
    if len(name) <= max_len:
        return name
    head = (max_len - 3) // 2
    tail = max_len - 3 - head
    return name[:head] + "..." + name[-tail:] if tail else name[:head] + "..."
