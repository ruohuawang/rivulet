"""D04：不可变附件读取范围 ArtifactReadScope。

把 task_id、artifact_id、sha256、kind、parser_version、规范化 selector、
max_bytes / max_chars / max_pages 统一为不可变范围对象；缓存键、权限 payload
与命令身份全部由排序后规范 JSON 的 SHA256 派生，保证：
- 同一 PDF/DOCX/XLSX 范围不同预算产生不同身份；
- 等价 selector 规范化后身份一致；
- 读取身份与请求重投递身份分离；
- 非法范围明确拒绝，索引基准与默认值显式。

索引基准：字节 offset/length 为 0 起；页为 1 起闭区间；段落为 0 起闭区间；XLSX 单元格为 A1 记法。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Dict, Optional

PARSER_VERSION = "v2"
DEFAULT_MAX_BYTES = 65536
DEFAULT_MAX_CHARS = 20000
DEFAULT_MAX_PAGES = 20


class InvalidReadScope(ValueError):
    """非法读取范围（负偏移、倒置区间、非法单元格等）。"""


def _int(value, default=None, *, minimum=0, name="value"):
    if value is None or value == "":
        return default
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise InvalidReadScope(f"{name} 必须为整数: {value!r}")
    if v < minimum:
        raise InvalidReadScope(f"{name} 不得小于 {minimum}: {v}")
    return v


def normalize_selector(kind: str, *, offset: Optional[int] = None,
                       max_bytes: Optional[int] = None,
                       page_start: Optional[int] = None,
                       page_end: Optional[int] = None,
                       para_start: Optional[int] = None,
                       para_end: Optional[int] = None,
                       sheet: Optional[str] = None,
                       cell_range: Optional[str] = None) -> Dict[str, Any]:
    """按格式规范化 selector：显式默认值、索引基准、区间校验。"""
    off = _int(offset, DEFAULT_MAX_BYTES and 0, minimum=0, name="offset")
    sel: Dict[str, Any] = {}
    if kind == "text":
        sel["offset"] = off
        sel["length"] = _int(max_bytes, None, minimum=1, name="max_bytes")
    elif kind == "pdf":
        ps = _int(page_start, 1, minimum=1, name="page_start")
        pe = _int(page_end, DEFAULT_MAX_PAGES, minimum=1, name="page_end")
        if pe < ps:
            raise InvalidReadScope(f"页区间非法: {ps}-{pe}")
        sel["page_start"] = ps
        sel["page_end"] = pe
    elif kind == "docx":
        # 段落索引 0 起（与解析器一致），闭区间
        ps = _int(para_start, 0, minimum=0, name="para_start")
        pe = _int(para_end, 199, minimum=0, name="para_end")
        if pe < ps:
            raise InvalidReadScope(f"段落区间非法: {ps}-{pe}")
        sel["para_start"] = ps
        sel["para_end"] = pe
    elif kind == "xlsx":
        if sheet is not None and str(sheet).strip() == "":
            raise InvalidReadScope("sheet 不能为空字符串")
        if cell_range is not None and str(cell_range).strip() == "":
            raise InvalidReadScope("cell_range 不能为空字符串")
        sel["sheet"] = str(sheet) if sheet else ""
        sel["cell_range"] = str(cell_range) if cell_range else ""
    elif kind in ("image", "binary", "unknown"):
        sel["offset"] = off
        sel["length"] = _int(max_bytes, None, minimum=1, name="max_bytes")
    else:
        raise InvalidReadScope(f"未知附件格式: {kind}")
    return {k: v for k, v in sel.items() if v not in (None, "")}


@dataclass(frozen=True)
class ArtifactReadScope:
    """不可变读取范围；身份由规范 JSON 的 SHA256 派生。"""
    task_id: str
    artifact_id: str
    sha256: str
    kind: str
    parser_version: str
    selector: Dict[str, Any]
    max_bytes: int
    max_chars: int
    max_pages: int

    def canonical(self) -> str:
        return json.dumps(
            {
                "task_id": self.task_id, "artifact_id": self.artifact_id,
                "sha256": self.sha256, "kind": self.kind,
                "parser_version": self.parser_version,
                "selector": self.selector,
                "max_bytes": self.max_bytes, "max_chars": self.max_chars,
                "max_pages": self.max_pages,
            },
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )

    def digest(self) -> str:
        return hashlib.sha256(self.canonical().encode("utf-8")).hexdigest()

    def read_command_id(self) -> str:
        return f"artifact-read:{self.digest()}"

    def egress_command_id(self, provider: str) -> str:
        return f"artifact-egress:{self.digest()}:{provider}"

    @property
    def range_key(self) -> str:
        return ",".join(f"{k}={v}" for k, v in sorted(self.selector.items())) or "all"


def build_scope(task_id: str, artifact_id: str, sha256: str, kind: str, *,
                max_bytes: Optional[int] = None,
                max_chars: Optional[int] = None,
                max_pages: Optional[int] = None,
                offset: Optional[int] = None,
                page_start: Optional[int] = None,
                page_end: Optional[int] = None,
                para_start: Optional[int] = None,
                para_end: Optional[int] = None,
                sheet: Optional[str] = None,
                cell_range: Optional[str] = None) -> ArtifactReadScope:
    """构造规范化不可变范围；预算上限纳入身份，非法范围抛 InvalidReadScope。"""
    selector = normalize_selector(
        kind, offset=offset, max_bytes=max_bytes,
        page_start=page_start, page_end=page_end,
        para_start=para_start, para_end=para_end,
        sheet=sheet, cell_range=cell_range,
    )
    mb = _int(max_bytes, DEFAULT_MAX_BYTES, minimum=1, name="max_bytes")
    mc = _int(max_chars, DEFAULT_MAX_CHARS, minimum=1, name="max_chars")
    mp = _int(max_pages, DEFAULT_MAX_PAGES, minimum=1, name="max_pages")
    return ArtifactReadScope(
        task_id=str(task_id), artifact_id=str(artifact_id), sha256=str(sha256),
        kind=kind, parser_version=PARSER_VERSION, selector=selector,
        max_bytes=mb, max_chars=mc, max_pages=mp,
    )
