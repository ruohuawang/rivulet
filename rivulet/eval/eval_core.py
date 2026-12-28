# -*- coding: utf-8 -*-
"""OmniOffice-Eval 核心引擎：判据（Criterion）+ 用例（Case）+ 文档检查器库。

评估范式（借鉴 OfficeEval）：每用例 100 分制，判据细粒度加分（部分学分制），
判据全部机器可判（解析输出 OOXML/日志），不依赖 LLM/人工判分。
错误分类借鉴 OfficeEval 5 类错误分类学，自动从日志归类。
"""
import os
import re
import glob
import json

# ═══════════════════════════════════════════════════════════
# 判据与用例
# ═══════════════════════════════════════════════════════════


class Criterion:
    """一条机器可判判据。

    weight: 本判据占用例 100 分的分值（全部判据 weight 之和 = 100）。
    check:  callable(ctx) -> (ok: bool, detail: str)
            ctx 含: case / out_path / out_ext / log(原始运行日志) /
                   out_doc(惰性解析的文档对象) / work_dir
    """

    def __init__(self, name, weight, check, desc=""):
        self.name = name
        self.weight = float(weight)
        self.check = check
        self.desc = desc

    def run(self, ctx):
        try:
            ok, detail = self.check(ctx)
        except Exception as e:
            return False, f"[判据异常] {e}"
        return bool(ok), str(detail or "")


class Case:
    """一个评估用例。

    app: word|excel|ppt|agent|convert
    skill: 能力维度（读/写/格式/工具/稳健…）
    query: 发给 omni-office 的指令
    fixture: callable(work_input_dir) -> 输入文件路径列表（None 则无需输入）
    expect_ext: 期望输出扩展名 docx|xlsx|pptx（用于定位产物）
    criteria: [Criterion, ...]（weight 总和应为 100）
    human_checks: [描述, ...] 需人工复核的维度（不进入自动分）
    """

    def __init__(self, id, app, skill, title, query, criteria,
                 fixture=None, expect_ext=None, human_checks=None,
                 timeout=420, max_keywords=None):
        self.id = id
        self.app = app
        self.skill = skill
        self.title = title
        self.query = query
        self.criteria = criteria
        self.fixture = fixture
        self.expect_ext = expect_ext
        self.human_checks = human_checks or []
        self.timeout = timeout
        self.max_keywords = max_keywords  # 回答侧关键词断言（读侧语义）

    def total_weight(self):
        return sum(c.weight for c in self.criteria)


# ═══════════════════════════════════════════════════════════
# 文档检查器库（机器判据的底层能力）
# ═══════════════════════════════════════════════════════════


def find_output_file(work_dir, ext=None, since=0.0):
    """在 work_dir/output 下找最新产物文件（可选扩展名过滤）。"""
    pat = os.path.join(work_dir, "output", "*")
    files = [f for f in glob.glob(pat)
             if os.path.isfile(f) and (ext is None or f.endswith("." + ext))]
    if not files:
        return None
    files.sort(key=os.path.getmtime, reverse=True)
    return files[0] if os.path.getmtime(files[0]) >= since else None


# ── docx ──


def docx_open(path):
    from docx import Document
    return Document(path)


def docx_paragraphs(path):
    d = docx_open(path)
    return [p.text for p in d.paragraphs]


def docx_full_text(path):
    """全文 = 段落 + 全部表格单元格（人类视角的文档内容）。"""
    d = docx_open(path)
    parts = [p.text for p in d.paragraphs]
    for t in d.tables:
        for row in t.rows:
            for cell in row.cells:
                parts.append(cell.text)
    return "\n".join(parts)


def docx_has_text(path, keyword):
    t = docx_full_text(path)
    return keyword in t, f"关键词[{keyword}]在正文中"


def docx_paragraph_count(path):
    return len([p for p in docx_paragraphs(path) if p.strip()])


def docx_heading_levels(path):
    """返回 [(标题文本, level)]（python-docx style 名含 Heading N）。"""
    d = docx_open(path)
    out = []
    for p in d.paragraphs:
        st = (p.style.name or "") if p.style else ""
        m = re.match(r"Heading\s*(\d+)", st)
        if m:
            out.append((p.text, int(m.group(1))))
    return out


def docx_tables(path):
    d = docx_open(path)
    return [(len(t.rows), len(t.columns)) for t in d.tables]


def docx_cell_font(path, table_idx, row, col, font_name, check_east_asia=True):
    """检查表格单元格内任意 run 的字体（含 w:eastAsia）。"""
    from docx.oxml.ns import qn
    d = docx_open(path)
    try:
        cell = d.tables[table_idx].rows[row].cells[col]
    except Exception:
        return False, f"表格[{table_idx}]单元格({row},{col})不存在"
    for p in cell.paragraphs:
        for run in p.runs:
            rpr = run._element.find(qn("w:rPr"))
            if rpr is None:
                continue
            rf = rpr.find(qn("w:rFonts"))
            if rf is not None:
                got = rf.get(qn("w:eastAsia")) or rf.get(qn("w:ascii"))
                if got == font_name:
                    return True, f"单元格({row},{col})字体={got}"
            if run.font.name == font_name:
                return True, f"单元格({row},{col})run字体={run.font.name}"
    return False, f"单元格({row},{col})未找到字体[{font_name}]"


def docx_run_font(path, keyword, font_name, check_east_asia=True):
    """检查包含 keyword 的段落里任意 run 的字体（优先 eastAsia）。"""
    from docx.oxml.ns import qn
    d = docx_open(path)
    for p in d.paragraphs:
        if keyword not in p.text:
            continue
        for run in p.runs:
            rpr = run._element.find(qn("w:rPr"))
            if rpr is None:
                continue
            rf = rpr.find(qn("w:rFonts"))
            if rf is not None:
                got = rf.get(qn("w:eastAsia")) or rf.get(qn("w:ascii"))
                if got == font_name:
                    return True, f"段落[{keyword[:12]}…]字体={got}"
            if run.font.name == font_name:
                return True, f"段落[{keyword[:12]}…]run字体={run.font.name}"
    return False, f"含[{keyword[:12]}…]的段落未找到字体[{font_name}]"


def _iter_para_runs(d):
    """遍历段落及其 runs：正文段落 + 全部表格单元格段落（人类视角）。"""
    from docx.document import Document as _Doc
    if isinstance(d, _Doc) or hasattr(d, "tables"):
        for p in d.paragraphs:
            yield p
        for t in d.tables:
            for row in t.rows:
                for cell in row.cells:
                    for p in cell.paragraphs:
                        yield p
    else:
        for p in d.paragraphs:
            yield p


def docx_run_props(path, keyword, bold=None, size=None, color=None):
    """检查含 keyword 段落任意 run 的加粗/字号/颜色（任一命中即可）。

    覆盖正文段落 + 表格单元格（关键字在表格中同样判定格式）。
    """
    d = docx_open(path)
    for p in _iter_para_runs(d):
        if keyword not in p.text:
            continue
        for run in p.runs:
            ok, bits = True, []
            if bold is not None and run.bold is not True:
                ok = False
            if ok and bold is not None:
                bits.append(f"bold={run.bold}")
            if size is not None and run.font.size is not None:
                if abs(run.font.size.pt - size) > 0.5:
                    ok = False
                else:
                    bits.append(f"size={run.font.size.pt}")
            if color is not None and run.font.color and run.font.color.rgb:
                got = str(run.font.color.rgb)
                if got.upper() != str(color).upper():
                    ok = False
                else:
                    bits.append(f"color={got}")
            if ok:
                return True, "段落[" + keyword[:12] + "…] " + " ".join(bits)
    return False, f"含[{keyword[:12]}…]的段落未满足格式要求"


def docx_first_heading_text(path, level=1):
    hs = docx_heading_levels(path)
    for t, lv in hs:
        if lv == level:
            return t
    return None


# ── xlsx ──


def xlsx_open(path, data_only=False):
    import openpyxl
    return openpyxl.load_workbook(path, data_only=data_only)


def xlsx_sheet_names(path):
    wb = xlsx_open(path)
    return wb.sheetnames


def xlsx_cell(path, sheet, cell, data_only=True):
    """读取单元格值；data_only=True 返回公式计算结果（需文件已由 Office 缓存）。"""
    wb = xlsx_open(path, data_only=data_only)
    ws = wb[sheet] if sheet in wb.sheetnames else wb.active
    return ws[cell].value


def xlsx_cell_formula(path, sheet, cell):
    wb = xlsx_open(path, data_only=False)
    ws = wb[sheet] if sheet in wb.sheetnames else wb.active
    return ws[cell].value


def xlsx_has_formula(path, sheet=None, pattern=r"^="):
    wb = xlsx_open(path, data_only=False)
    found = []
    for sn in (sheet.split(",") if sheet else wb.sheetnames):
        ws = wb[sn]
        for row in ws.iter_rows():
            for c in row:
                if isinstance(c.value, str) and re.match(pattern, c.value.strip()):
                    found.append(f"{sn}!{c.coordinate}={c.value[:40]}")
    return found


def xlsx_chart_count(path, sheet=None):
    wb = xlsx_open(path, data_only=False)
    total = 0
    for sn in (sheet.split(",") if sheet else wb.sheetnames):
        total += len(wb[sn]._charts)
    return total


def xlsx_merged_ranges(path, sheet=None):
    wb = xlsx_open(path, data_only=False)
    out = []
    for sn in (sheet.split(",") if sheet else wb.sheetnames):
        for r in wb[sn].merged_cells.ranges:
            out.append(f"{sn}!{r}")
    return out


def xlsx_cell_bold(path, sheet, cell):
    wb = xlsx_open(path, data_only=False)
    ws = wb[sheet] if sheet in wb.sheetnames else wb.active
    return bool(ws[cell].font.bold)


def xlsx_cell_font(path, sheet, cell):
    wb = xlsx_open(path, data_only=False)
    ws = wb[sheet] if sheet in wb.sheetnames else wb.active
    f = ws[cell].font
    return {"bold": f.bold, "size": f.size, "name": f.name}


def xlsx_row_values(path, sheet, row_idx):
    wb = xlsx_open(path, data_only=False)
    ws = wb[sheet] if sheet in wb.sheetnames else wb.active
    return [c.value for c in ws[row_idx]]


# ── pptx ──


def pptx_open(path):
    from pptx import Presentation
    return Presentation(path)


def pptx_slide_count(path):
    return len(pptx_open(path).slides)


def pptx_texts(path):
    """返回每页文本列表（占位符+文本框）。"""
    prs = pptx_open(path)
    out = []
    for i, slide in enumerate(prs.slides):
        texts = []
        for sh in slide.shapes:
            if sh.has_text_frame:
                t = sh.text_frame.text.strip()
                if t:
                    texts.append(t)
        out.append((i + 1, texts))
    return out


def pptx_has_text(path, keyword):
    """PPT 文本搜索，数字关键词兼容千分位（"12,200" 命中 "12200"）。"""
    all_t = []
    for _, texts in pptx_texts(path):
        all_t.extend(texts)
    joined = "\n".join(all_t)
    n = _count_normalized(joined, keyword)
    if n:
        return True, f"含[{keyword}]（出现{n}次）"
    return False, f"未找到[{keyword}]"


# ═══════════════════════════════════════════════════════════
# 判据工厂（常用判据）
# ═══════════════════════════════════════════════════════════


def crit(name, weight, check, desc=""):
    return Criterion(name, weight, check, desc)


def out_exists(weight, ext=None):
    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "未找到输出文件"
        return True, f"产物: {os.path.basename(f)}"
    return crit(f"产物存在({ext or 'any'})", weight, _c)


def _count_normalized(text, keyword):
    """子串计数，数字关键词兼容千分位（"49,700" 命中 "49700"）。"""
    n = text.count(keyword)
    if not n and keyword.replace(",", "").isdigit():
        n = text.replace(",", "").count(keyword.replace(",", ""))
    return n


def docx_has(weight, keyword, count=1):
    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "无输出"
        t = docx_full_text(f)
        n = _count_normalized(t, keyword)
        return n >= count, f"出现{n}次（需{count}）"
    return crit(f"docx含[{keyword[:16]}]", weight, _c)


def docx_nonempty_paragraphs(weight, minimum):
    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "无输出"
        n = docx_paragraph_count(f)
        return n >= minimum, f"非空段落{n}（需≥{minimum}）"
    return crit(f"非空段落≥{minimum}", weight, _c)


def docx_heading(weight, level, keyword=None):
    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "无输出"
        hs = docx_heading_levels(f)
        hit = [t for t, lv in hs if lv == level and
               (keyword is None or keyword in t)]
        if keyword:
            return len(hit) >= 1, f"Level{level}标题[{keyword[:12]}…]命中{len(hit)}"
        return len(hs) >= 1, f"共{len(hs)}个标题"
    return crit(f"标题({level})", weight, _c)


def docx_table_shape(weight, min_rows=2, min_cols=2):
    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "无输出"
        ts = docx_tables(f)
        if not ts:
            return False, "无表格"
        r, c = ts[0]
        return r >= min_rows and c >= min_cols, f"表格{r}行×{c}列"
    return crit(f"表格≥{min_rows}×{min_cols}", weight, _c)


def docx_cell_has(weight, table_idx, row, col, keyword):
    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "无输出"
        d = docx_open(f)
        try:
            txt = d.tables[table_idx].rows[row].cells[col].text
        except Exception as e:
            return False, f"单元格不存在: {e}"
        return keyword in txt, f"单元格({row},{col})={txt[:20]}"
    return crit(f"表格单元格含[{keyword[:12]}]", weight, _c)


def docx_font(weight, keyword, font_name):
    return crit(f"字体[{font_name}]",
                weight,
                lambda ctx: docx_run_font(ctx["out_path"], keyword, font_name)
                if ctx["out_path"] else (False, "无输出"))


def docx_run_style(weight, keyword, bold=None, size=None, color=None):
    return crit(f"段落格式[{keyword[:12]}]",
                weight,
                lambda ctx: docx_run_props(ctx["out_path"], keyword,
                                           bold=bold, size=size, color=color)
                if ctx["out_path"] else (False, "无输出"))


def xlsx_has(weight, sheet, cell, expect):
    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "无输出"
        v = xlsx_cell(f, sheet, cell, data_only=False)
        return str(v) == str(expect), f"{sheet}!{cell}={v}（期望{expect}）"
    return crit(f"xlsx[{sheet}!{cell}]={expect}", weight, _c)


def xlsx_formula(weight, pattern=r"^=SUM"):
    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "无输出"
        found = xlsx_has_formula(f, pattern=pattern)
        return len(found) >= 1, f"公式命中: {found[:2]}"
    return crit(f"公式[{pattern}]", weight, _c)


def xlsx_chart(weight, minimum=1):
    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "无输出"
        n = xlsx_chart_count(f)
        return n >= minimum, f"图表{n}个"
    return crit(f"图表≥{minimum}", weight, _c)


def xlsx_col_sum(weight, sheet, col_letter, expect, tol=0.5):
    """校验某列数值合计是否等于期望（复合任务：模型必须自行算对汇总值）。"""
    from openpyxl.utils import column_index_from_string

    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "无输出"
        wb = xlsx_open(f, data_only=True)
        ws = wb[sheet] if sheet in wb.sheetnames else wb.active
        idx = column_index_from_string(col_letter)
        vals = [c.value for c in ws[col_letter]
                if isinstance(c.value, (int, float))]
        total = sum(vals)
        ok = abs(total - expect) <= tol
        return ok, f"{sheet}!{col_letter}列合计={total}（期望{expect}）"
    return crit(f"xlsx列合计[{sheet}!{col_letter}]={expect}", weight, _c)


def docx_table_count(weight, minimum):
    """产物 docx 中表格数量 ≥ minimum（多表复合文档）。"""
    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "无输出"
        ts = docx_tables(f)
        return len(ts) >= minimum, f"表格{len(ts)}个（需≥{minimum}）"
    return crit(f"表格数≥{minimum}", weight, _c)


def xlsx_bold(weight, sheet, cell):
    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "无输出"
        b = xlsx_cell_bold(f, sheet, cell)
        return b, f"{sheet}!{cell}加粗={b}"
    return crit(f"表头加粗[{sheet}!{cell}]", weight, _c)


def xlsx_merged(weight, minimum=1):
    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "无输出"
        m = xlsx_merged_ranges(f)
        return len(m) >= minimum, f"合并区{len(m)}个: {m[:3]}"
    return crit(f"合并单元格≥{minimum}", weight, _c)


def pptx_slides(weight, minimum):
    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "无输出"
        n = pptx_slide_count(f)
        return n >= minimum, f"幻灯片{n}页"
    return crit(f"幻灯片≥{minimum}", weight, _c)


def pptx_text(weight, keyword):
    def _c(ctx):
        f = ctx["out_path"]
        if not f:
            return False, "无输出"
        ok, d = pptx_has_text(f, keyword)
        return ok, d
    return crit(f"PPT含[{keyword[:16]}]", weight, _c)


def log_has(weight, keyword, must_absent=False):
    """日志断言：出现（或必须不出现）某关键字（agent 行为/错误检查）。"""
    def _c(ctx):
        log = ctx.get("log") or ""
        if must_absent:
            return keyword not in log, f"日志不含[{keyword[:20]}]"
        return keyword in log, f"日志含[{keyword[:20]}]"
    return crit(f"日志{'不含' if must_absent else '含'}[{keyword[:20]}]",
                weight, _c)


def log_count(weight, pattern, minimum=1):
    def _c(ctx):
        log = ctx.get("log") or ""
        n = len(re.findall(pattern, log))
        return n >= minimum, f"日志命中{n}次（需≥{minimum}）"
    return crit(f"日志命中[{pattern[:20]}]≥{minimum}", weight, _c)


# ═══════════════════════════════════════════════════════════
# 错误分类学（借鉴 OfficeEval 5 类，自动归类）
# ═══════════════════════════════════════════════════════════

ERROR_TAXONOMY = [
    ("exec_crash", "执行崩溃",
     r"(LLM 调用失败|Traceback|执行失败|agent 节点执行失败|无法执行)"),
    ("contract_violation", "输出契约/参数错误",
     r"(需要 data 参数|输出缺少字段|不是合法 JSON|非法 JSON)"),
    ("resolve_fail", "路径/检索失败",
     r"(未找到|不存在|无法找到|没有找到|检索失败)"),
    ("tool_error", "工具执行错误",
     r"(office\.[a-z_]+ 执行失败|工具执行错误|解析失败)"),
    ("ask_fallback", "提问兜底",
     r"(多次尝试|已向用户提问|自动提问)"),
]


def classify_log(log):
    """返回 {类别: 出现次数}。"""
    out = {}
    for key, _label, pat in ERROR_TAXONOMY:
        n = len(re.findall(pat, log or ""))
        if n:
            out[key] = n
    return out


# ═══════════════════════════════════════════════════════════
# 报告
# ═══════════════════════════════════════════════════════════


def score_case(case, ctx):
    """执行用例全部判据，返回 (得分, [{name,weight,ok,detail}])。"""
    details = []
    earned = 0.0
    for c in case.criteria:
        ok, detail = c.run(ctx)
        pts = c.weight if ok else 0.0
        earned += pts
        details.append({"name": c.name, "weight": c.weight,
                        "ok": ok, "detail": detail, "pts": pts})
    return round(earned, 1), details


def build_report(results, cases_by_id):
    """results: [{case_id, score, details, log, errors, elapsed}]"""
    total = sum(r["score"] for r in results)
    sr = round(total / len(results), 1) if results else 0.0
    apps = {}
    skills = {}
    for r in results:
        cs = cases_by_id[r["case_id"]]
        apps.setdefault(cs.app, []).append(r["score"])
        skills.setdefault(cs.skill, []).append(r["score"])
    err_agg = {}
    for r in results:
        for k, v in r["errors"].items():
            err_agg[k] = err_agg.get(k, 0) + v
    return {
        "sr": sr,
        "n_cases": len(results),
        "by_app": {k: round(sum(v) / len(v), 1) for k, v in apps.items()},
        "by_skill": {k: round(sum(v) / len(v), 1) for k, v in skills.items()},
        "errors": err_agg,
    }
