"""附件格式安全解析与范围读取（C05）。

支持矩阵：
- 文本类（txt/md/py/json/csv/yaml/...）：按字节 offset/length 分块读取；
- PDF：页范围读取（pypdf / PyMuPDF，本地解析）；
- DOCX：段落范围读取（python-docx）；
- XLSX：sheet + 单元格范围读取（openpyxl，只读模式）；
- 图片：不提供文本提取，明确不支持（需走显式授权的视觉输入通道）；
- 其他二进制：明确不支持。

所有解析均限制文件大小、压缩展开总量、条目数、页数、段落数与输出字符数；
解析失败或损坏文档返回显式错误，不抛出未捕获异常。
"""
from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any, Optional

MAX_ARTIFACT_FILE_BYTES = 10 * 1024 * 1024   # 单文件硬上限 10 MiB
MAX_ZIP_UNCOMPRESSED = 50 * 1024 * 1024      # 压缩包展开上限 50 MiB
MAX_ZIP_ENTRIES = 2000
MAX_PARSE_PAGES = 20
MAX_PARSE_PARAS = 200
MAX_PARSE_ROWS = 500
MAX_OUTPUT_CHARS = 20000

TEXT_EXT = frozenset({
    ".txt", ".md", ".markdown", ".py", ".json", ".csv", ".tsv", ".yaml", ".yml",
    ".log", ".ini", ".cfg", ".toml", ".xml", ".html", ".htm", ".css", ".js",
    ".ts", ".sh", ".bat", ".ps1", ".sql", ".rst",
})
IMAGE_EXT = frozenset({".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff"})

UNSUPPORTED_IMAGE = ("图片附件不支持文本提取；如需视觉输入，请通过显式授权的视觉通道")


def _ext(name: str) -> str:
    return Path(str(name or "")).suffix.lower()


def detect_kind(display_name: str, media_type: str = "") -> str:
    ext = _ext(display_name)
    mt = str(media_type or "").lower()
    if ext == ".pdf" or mt == "application/pdf":
        return "pdf"
    if ext == ".docx" or mt in ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",):
        return "docx"
    if ext == ".xlsx" or mt in ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",):
        return "xlsx"
    if ext in IMAGE_EXT or mt.startswith("image/"):
        return "image"
    if ext in TEXT_EXT or mt.startswith("text/"):
        return "text"
    if mt in ("application/json", "application/xml", "application/x-yaml"):
        return "text"
    return "binary"


def _check_zip_safety(path: Path) -> Optional[str]:
    """校验压缩包展开总量与条目数，防止压缩炸弹。"""
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                return f"压缩包条目过多（>{MAX_ZIP_ENTRIES}）"
            total = sum(max(0, int(i.file_size)) for i in infos)
            if total > MAX_ZIP_UNCOMPRESSED:
                return "压缩包展开超过安全上限"
    except zipfile.BadZipFile:
        return "压缩文档损坏或格式非法"
    except Exception as e:
        return f"压缩文档校验失败: {type(e).__name__}"
    return None


def _cap_text(text: str, truncated: bool) -> tuple[str, bool]:
    if len(text) > MAX_OUTPUT_CHARS:
        return text[:MAX_OUTPUT_CHARS], True
    return text, truncated


def parse_text(data: bytes, *, offset: int = 0, max_bytes: int = 65536) -> dict:
    offset = max(0, int(offset or 0))
    max_bytes = max(1, int(max_bytes or 65536))
    chunk = data[offset:offset + max_bytes]
    text = chunk.decode("utf-8", errors="replace")
    text, capped = _cap_text(text, False)
    truncated = capped or (offset + len(chunk) < len(data))
    return {"ok": True, "kind": "text", "text": text, "chars": len(text),
            "bytes": len(chunk), "pages": max(1, text.count("\f") + 1),
            "truncated": truncated, "range": {"offset": offset, "length": max_bytes}}


def parse_pdf(path: Path, *, page_start: Optional[int] = None,
              page_end: Optional[int] = None) -> dict:
    try:
        from pypdf import PdfReader
    except Exception:
        try:
            import fitz  # type: ignore
        except Exception:
            return {"ok": False, "reason": "PDF 解析器不可用"}
        try:
            doc = fitz.open(str(path))
            total = doc.page_count
            ps = max(1, int(page_start or 1))
            pe = min(total, int(page_end or total))
            if pe - ps + 1 > MAX_PARSE_PAGES:
                pe = ps + MAX_PARSE_PAGES - 1
            parts = []
            for i in range(ps - 1, pe):
                parts.append(doc.load_page(i).get_text("text") or "")
            doc.close()
            text = "\n\f\n".join(parts)
            text, capped = _cap_text(text, False)
            truncated = capped or ps > 1 or pe < total
            return {"ok": True, "kind": "pdf", "text": text, "chars": len(text),
                    "bytes": len(text.encode("utf-8")), "pages": total,
                    "page_start": ps, "page_end": pe, "truncated": truncated,
                    "range": {"page_start": ps, "page_end": pe}}
        except Exception as e:
            return {"ok": False, "reason": f"PDF 解析失败: {type(e).__name__}"}
    try:
        reader = PdfReader(str(path))
        if getattr(reader, "is_encrypted", False):
            return {"ok": False, "reason": "加密 PDF 不支持本地解析"}
        total = len(reader.pages)
        ps = max(1, int(page_start or 1))
        pe = min(total, int(page_end or total))
        if pe < ps:
            return {"ok": False, "reason": "页范围非法"}
        if pe - ps + 1 > MAX_PARSE_PAGES:
            pe = ps + MAX_PARSE_PAGES - 1
        parts = []
        for i in range(ps - 1, pe):
            try:
                parts.append(reader.pages[i].extract_text() or "")
            except Exception:
                parts.append("")
        text = "\n\f\n".join(parts)
        text, capped = _cap_text(text, False)
        truncated = capped or ps > 1 or pe < total
        return {"ok": True, "kind": "pdf", "text": text, "chars": len(text),
                "bytes": len(text.encode("utf-8")), "pages": total,
                "page_start": ps, "page_end": pe, "truncated": truncated,
                "range": {"page_start": ps, "page_end": pe}}
    except Exception as e:
        return {"ok": False, "reason": f"PDF 解析失败: {type(e).__name__}"}


def parse_docx(path: Path, *, para_start: Optional[int] = None,
               para_end: Optional[int] = None) -> dict:
    try:
        import docx  # python-docx
    except Exception:
        return {"ok": False, "reason": "DOCX 解析器不可用"}
    try:
        doc = docx.Document(str(path))
        paras = [p.text for p in doc.paragraphs]
        total = len(paras)
        ps = max(0, int(para_start if para_start is not None else 0))
        # 段落范围与页范围一致：para_start/para_end 均为闭区间（含端点）
        pe = min(total, int(para_end) + 1 if para_end is not None else total)
        if pe < ps:
            return {"ok": False, "reason": "段落范围非法"}
        if pe - ps > MAX_PARSE_PARAS:
            pe = ps + MAX_PARSE_PARAS
        text = "\n".join(paras[ps:pe])
        text, capped = _cap_text(text, False)
        truncated = capped or ps > 0 or pe < total
        return {"ok": True, "kind": "docx", "text": text, "chars": len(text),
                "bytes": len(text.encode("utf-8")), "pages": total,
                "paragraphs": total, "para_start": ps,
                "para_end": max(ps, pe - 1),
                "truncated": truncated,
                "range": {"para_start": ps, "para_end": max(ps, pe - 1)}}
    except Exception as e:
        return {"ok": False, "reason": f"DOCX 解析失败: {type(e).__name__}"}


def parse_xlsx(path: Path, *, sheet: Optional[str] = None,
               cell_range: Optional[str] = None) -> dict:
    try:
        import openpyxl
    except Exception:
        return {"ok": False, "reason": "XLSX 解析器不可用"}
    try:
        # blob 以 sha256 命名无扩展名，openpyxl 按路径扩展名会拒绝；用文件对象加载
        with path.open("rb") as fh:
            wb = openpyxl.load_workbook(fh, read_only=True, data_only=True,
                                        keep_links=False)
            try:
                names = list(wb.sheetnames)
                ws = wb[sheet] if sheet else wb[names[0]]
                min_row = min_col = max_row = max_col = None
                if cell_range:
                    from openpyxl.utils import range_boundaries
                    min_col, min_row, max_col, max_row = range_boundaries(cell_range)
                rows_iter = ws.iter_rows(min_row=min_row, max_row=max_row,
                                         min_col=min_col, max_col=max_col,
                                         values_only=True)
                rows = []
                max_rows = MAX_PARSE_ROWS
                for i, row in enumerate(rows_iter):
                    if i >= max_rows:
                        break
                    rows.append("\t".join("" if v is None else str(v) for v in row))
                text = "\n".join(rows)
                text, capped = _cap_text(text, False)
                return {"ok": True, "kind": "xlsx", "text": text, "chars": len(text),
                        "bytes": len(text.encode("utf-8")), "pages": len(names),
                        "sheet": ws.title, "sheets": names,
                        "truncated": bool(capped or len(rows) >= max_rows),
                        "range": {"sheet": ws.title, "cell_range": cell_range or ""}}
            finally:
                wb.close()
    except Exception as e:
        return {"ok": False, "reason": f"XLSX 解析失败: {type(e).__name__}"}


def parse_artifact(path: Path, kind: str, *, offset: int = 0, max_bytes: int = 65536,
                   page_start: Optional[int] = None, page_end: Optional[int] = None,
                   para_start: Optional[int] = None, para_end: Optional[int] = None,
                   sheet: Optional[str] = None, cell_range: Optional[str] = None) -> dict:
    """按格式分发安全解析；返回统一结构，不抛出异常。"""
    try:
        if path.stat().st_size > MAX_ARTIFACT_FILE_BYTES:
            return {"ok": False, "reason": "附件超过安全上限"}
    except OSError:
        return {"ok": False, "reason": "附件不可读"}
    if kind == "image":
        return {"ok": False, "reason": UNSUPPORTED_IMAGE}
    if kind == "binary":
        return {"ok": False, "reason": f"不支持的附件格式: {path.suffix or '未知'}"}
    if kind == "text":
        try:
            data = path.read_bytes()
        except OSError:
            return {"ok": False, "reason": "附件读取失败"}
        return parse_text(data, offset=offset, max_bytes=max_bytes)
    if kind in ("pdf", "docx", "xlsx"):
        err = _check_zip_safety(path) if kind in ("docx", "xlsx") else None
        if err:
            return {"ok": False, "reason": err}
        if kind == "pdf":
            return parse_pdf(path, page_start=page_start, page_end=page_end)
        if kind == "docx":
            return parse_docx(path, para_start=para_start, para_end=para_end)
        return parse_xlsx(path, sheet=sheet, cell_range=cell_range)
    return {"ok": False, "reason": f"不支持的附件格式: {kind}"}
