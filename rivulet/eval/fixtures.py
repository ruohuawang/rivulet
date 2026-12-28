# -*- coding: utf-8 -*-
"""OmniOffice-Eval 标准输入文档（fixture）生成。

每个 fixture 是确定性生成的标准素材，含可程序化断言的"锚点"：
- 样张.docx：标题 + 3 段（含实体锚点）+ 3×3 表格 + 指定字体段落
- 销售数据.xlsx：2 个 sheet（2025销售/2026销售），数值可精确求和
- 课程大纲.pptx：3 页（标题/要点/表格）

真实规模数据（复合评估用，数据与锚点预计算保持一致）：
- 经营数据.xlsx：5 个 sheet（2025Q1~Q4 + 2026Q1），29 行，锚点见 ANCHORS
- 年度经营分析报告.docx：4 章多级标题 + 3 张表格，数字与经营数据一致
- 季度汇报.pptx：6 页（封面/市场/数据/区域/产品/建议）
"""
import os

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "work", "_fixtures")

# ═══════════════════════════════════════════════════════════
# 真实经营数据（确定性构造，可人工复核）
# 行结构：产品/地区/销售额(万元)/同比增长
# ═══════════════════════════════════════════════════════════

SALES_ROWS = {
    "2025Q1": [
        ["智能硬件", "华东", 3200, 0.12],
        ["智能硬件", "华南", 2100, 0.08],
        ["云服务", "华东", 2600, 0.30],
        ["云服务", "华北", 1500, 0.10],
        ["企业软件", "华东", 1200, 0.05],
        ["安全服务", "华北", 800, -0.03],
    ],
    "2025Q2": [
        ["智能硬件", "华东", 3400, 0.06],
        ["智能硬件", "华南", 2200, 0.05],
        ["云服务", "华东", 2700, 0.04],
        ["云服务", "华北", 1600, 0.07],
        ["企业软件", "华东", 1300, 0.08],
        ["数据分析服务", "华东", 900, 0.25],
    ],
    "2025Q3": [
        ["智能硬件", "华东", 3600, 0.06],
        ["智能硬件", "华南", 2300, 0.05],
        ["云服务", "华东", 2800, 0.04],
        ["云服务", "华北", 1700, 0.06],
        ["企业软件", "华东", 1350, 0.04],
        ["数据分析服务", "华东", 1100, 0.22],
    ],
    "2025Q4": [
        ["智能硬件", "华东", 3800, 0.05],
        ["智能硬件", "华南", 2400, 0.04],
        ["云服务", "华东", 3000, 0.07],
        ["云服务", "华北", 1800, 0.06],
        ["企业软件", "华东", 1400, 0.04],
        ["安全服务", "华北", 950, 0.00],
    ],
    "2026Q1": [
        ["智能硬件", "华东", 4100, 0.28],
        ["云服务", "华东", 3300, 0.27],
        ["云服务", "华北", 2000, 0.25],
        ["企业软件", "华东", 1500, 0.25],
        ["数据分析服务", "华东", 1300, 0.44],
    ],
}

# 预计算锚点（供复合用例判据断言；由 _verify_anchors 自检保证一致）
ANCHORS = {
    "TOTAL_2025": 49700,   # 2025 全年销售额合计
    "EAST_2025": 32350,    # 2025 华东区域合计
    "HW_2025": 23000,      # 2025 智能硬件合计
    "CLOUD_2025": 17700,   # 2025 云服务合计
    "Q1_2025": 11400,      # 2025Q1 小计
    "Q1_2026": 12200,      # 2026Q1 小计
}


# ═══════════════════════════════════════════════════════════
# 生成入口
# ═══════════════════════════════════════════════════════════


def ensure_fixtures():
    os.makedirs(FIXTURE_DIR, exist_ok=True)
    _make_docx_sample(os.path.join(FIXTURE_DIR, "样张.docx"))
    _make_xlsx_sales(os.path.join(FIXTURE_DIR, "销售数据.xlsx"))
    _make_pptx_course(os.path.join(FIXTURE_DIR, "课程大纲.pptx"))
    # 真实规模数据（复合评估）
    _make_real_sales(os.path.join(FIXTURE_DIR, "经营数据.xlsx"))
    _make_real_docx(os.path.join(FIXTURE_DIR, "年度经营分析报告.docx"))
    _make_real_pptx(os.path.join(FIXTURE_DIR, "季度汇报.pptx"))
    _verify_anchors()
    return FIXTURE_DIR


# ── Word 样张 ──


def _make_docx_sample(path):
    from docx import Document
    from docx.shared import Pt
    doc = Document()
    doc.add_heading("2025年度华东区域市场分析报告", level=1)
    doc.add_paragraph(
        "本报告基于华北、华东、华南三大区域的一季度销售数据，"
        "重点分析华东区域同比增长情况与产品结构变化。")
    doc.add_paragraph(
        "数据显示，华东区域销售额同比增长18.5%，其中智能硬件品类贡献最大，"
        "云服务业务增长最快。")
    p = doc.add_paragraph("以下是各区域一季度销售汇总表：")
    t = doc.add_table(rows=3, cols=3)
    data = [["区域", "销售额(万元)", "同比增长"],
            ["华东", "8200", "18.5%"],
            ["华南", "6100", "9.2%"]]
    for ri, row in enumerate(data):
        for ci, val in enumerate(row):
            t.rows[ri].cells[ci].text = val
    fp = doc.add_paragraph("结论：建议加大华东区域智能硬件投入。")
    for run in fp.runs:
        run.font.name = "微软雅黑"
        run.font.size = Pt(14)
    doc.save(path)


# ── Excel 销售数据 ──


def _make_xlsx_sales(path):
    import openpyxl
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    def _sheet(name, rows):
        ws = wb.create_sheet(name)
        headers = ["产品", "地区", "销售额(万元)", "同比增长"]
        for ci, h in enumerate(headers, 1):
            c = ws.cell(row=1, column=ci, value=h)
            c.font = openpyxl.styles.Font(bold=True)
        for ri, row in enumerate(rows, 2):
            for ci, v in enumerate(row, 1):
                ws.cell(row=ri, column=ci, value=v)

    _sheet("2025销售", [
        ["智能硬件", "华东", 3200, 0.185],
        ["智能硬件", "华南", 1800, 0.092],
        ["云服务", "华东", 2600, 0.310],
        ["云服务", "华北", 1500, 0.120],
        ["智能硬件", "华北", 2000, 0.076],
    ])
    _sheet("2026销售", [
        ["智能硬件", "华东", 3600, 0.125],
        ["云服务", "华东", 3400, 0.307],
        ["云服务", "华北", 1700, 0.133],
    ])
    wb.save(path)


# ── PPT 课程大纲 ──


def _make_pptx_course(path):
    from pptx import Presentation
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[0])
    s1.shapes.title.text = "古诗词阅读教学本体知识"
    s1.placeholders[1].text = "字法、句法、章法的运用"
    s2 = prs.slides.add_slide(prs.slide_layouts[1])
    s2.shapes.title.text = "核心框架"
    body = s2.placeholders[1].text_frame
    for item in ["字法：妆点字面与健字活字",
                 "句法：连贯句与对句",
                 "章法：常山蛇阵与起承转合"]:
        body.add_paragraph().text = item
    s3 = prs.slides.add_slide(prs.slide_layouts[5])
    s3.shapes.title.text = "教学实践建议"
    prs.save(path)


# ── 真实规模数据：经营数据.xlsx ──


def _make_real_sales(path):
    import openpyxl
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    headers = ["产品", "地区", "销售额(万元)", "同比增长"]
    for sheet, rows in SALES_ROWS.items():
        ws = wb.create_sheet(sheet)
        for ci, h in enumerate(headers, 1):
            c = ws.cell(row=1, column=ci, value=h)
            c.font = openpyxl.styles.Font(bold=True)
        for ri, row in enumerate(rows, 2):
            for ci, v in enumerate(row, 1):
                ws.cell(row=ri, column=ci, value=v)
    wb.save(path)


# ── 真实规模数据：年度经营分析报告.docx ──


def _make_real_docx(path):
    from docx import Document
    from docx.shared import Pt
    doc = Document()
    doc.add_heading("2025年度经营分析报告", level=1)
    doc.add_paragraph(
        "本报告基于 2025 年四个季度的销售经营数据编制，覆盖智能硬件、"
        "云服务、企业软件、数据分析服务、安全服务五类产品及华东、华南、"
        "华北三大区域，全年销售额合计 49700 万元。")

    doc.add_heading("1 概述", level=2)
    doc.add_paragraph(
        "2025 年公司整体经营稳中有升。从季度趋势看，销售额逐季增长，"
        "Q4 达到全年峰值 13350 万元。华东区域贡献最大，全年合计 "
        "32350 万元，占总销售额的 65.1%。")

    doc.add_heading("2 市场表现", level=2)
    doc.add_heading("2.1 区域分析", level=3)
    doc.add_paragraph(
        "华东区域保持领先地位，智能硬件与云服务双轮驱动；华南区域"
        "以智能硬件为主；华北区域云服务表现稳定。")
    t1 = doc.add_table(rows=4, cols=3)
    region_rows = [["区域", "全年销售额(万元)", "占比"],
                   ["华东", "32350", "65.1%"],
                   ["华南", "9000", "18.1%"],
                   ["华北", "8350", "16.8%"]]
    for ri, row in enumerate(region_rows):
        for ci, val in enumerate(row):
            t1.rows[ri].cells[ci].text = val

    doc.add_heading("2.2 产品分析", level=3)
    doc.add_paragraph(
        "智能硬件全年销售额 23000 万元，是公司第一大品类；云服务"
        "全年 17700 万元，增速最稳健。")
    t2 = doc.add_table(rows=6, cols=3)
    prod_rows = [["产品", "全年销售额(万元)", "全年占比"],
                 ["智能硬件", "23000", "46.3%"],
                 ["云服务", "17700", "35.6%"],
                 ["企业软件", "5250", "10.6%"],
                 ["数据分析服务", "2000", "4.0%"],
                 ["安全服务", "1750", "3.5%"]]
    for ri, row in enumerate(prod_rows):
        for ci, val in enumerate(row):
            t2.rows[ri].cells[ci].text = val

    doc.add_heading("3 问题与挑战", level=2)
    doc.add_paragraph(
        "智能硬件在华南区域增速放缓；安全服务全年仅 1750 万元，"
        "规模偏小。2026 年需在西南、西北等空白区域开拓渠道。")

    doc.add_heading("4 2026年展望", level=2)
    doc.add_paragraph(
        "2026Q1 开局良好，销售额 12200 万元，同比 2025Q1 增长 7.0%，"
        "其中云服务同比增长 29.3%，是增长最快的品类。")
    doc.add_heading("4.1 重点举措", level=3)
    doc.add_paragraph("加大云服务在华东以外的区域投入。")
    doc.add_paragraph("推进数据分析服务产品化，复制华东经验。")
    doc.save(path)


# ── 真实规模数据：季度汇报.pptx ──


def _make_real_pptx(path):
    from pptx import Presentation
    prs = Presentation()
    pages = [
        ("2026Q1 经营汇报", ["市场概览、区域与产品表现", "汇报人：经营分析部"]),
        ("市场概况", ["2026Q1 销售额 12200 万元", "同比 2025Q1 增长 7.0%"]),
        ("关键数据", ["华东区域 2025 全年 32350 万元",
                     "智能硬件 2025 全年 23000 万元",
                     "云服务 2026Q1 同比增长 29.3%"]),
        ("区域分析", ["华东：双轮驱动，占比 65.1%",
                     "华南：智能硬件为主",
                     "华北：云服务稳定"]),
        ("产品分析", ["智能硬件：第一大品类 23000 万元",
                     "云服务：增速最稳健 17700 万元",
                     "数据分析服务：华东试点成效显著"]),
        ("行动建议", ["加大云服务全国化投入", "开拓西南、西北市场"]),
    ]
    for i, (title, body) in enumerate(pages):
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = title
        tf = slide.placeholders[1].text_frame
        tf.text = body[0]
        for item in body[1:]:
            tf.add_paragraph().text = item
    prs.save(path)


# ── 锚点自检：程序重算并与 ANCHORS 对比 ──


def _verify_anchors():
    total = east = hw = cloud = q1_25 = q1_26 = 0
    for sheet, rows in SALES_ROWS.items():
        for _p, region, amt, _g in rows:
            if sheet == "2025Q1":
                q1_25 += amt
            if sheet == "2026Q1":
                q1_26 += amt
            if sheet.startswith("2025"):
                total += amt
                if region == "华东":
                    east += amt
            if _p == "智能硬件" and sheet.startswith("2025"):
                hw += amt
            if _p == "云服务" and sheet.startswith("2025"):
                cloud += amt
    expect = {"TOTAL_2025": total, "EAST_2025": east, "HW_2025": hw,
              "CLOUD_2025": cloud, "Q1_2025": q1_25, "Q1_2026": q1_26}
    bad = {k: (v, expect[k]) for k, v in ANCHORS.items()
           if v != expect[k]}
    if bad:
        raise RuntimeError(f"锚点不一致: {bad}")


if __name__ == "__main__":
    d = ensure_fixtures()
    print("fixtures:", os.listdir(d))
    print("anchors ok:", ANCHORS)
