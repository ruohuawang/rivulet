# -*- coding: utf-8 -*-
"""复合业务场景用例：真实数据 + 多约束同时满足。

设计原则（对应"现实情况"）：
1. 数据真实化：经营数据.xlsx（5 sheet / 29 行）、年度经营分析报告.docx
   （4 章 / 3 表）、季度汇报.pptx（6 页），锚点由 fixtures.ANCHORS 预计算
2. 任务复合化：一个用例 = 多输入文件 + 数值计算 + 结构化输出，
   产物同时满足 内容锚点 + 结构（标题/表格/页数）+ 数值自洽
3. 判据复合化：每条判据只验证一个可判定事实，但用例整体要求
   内容/结构/格式/契约同时达标才得高分（部分学分制）

锚点速查（与 fixtures._verify_anchors 一致）：
TOTAL_2025=49700  EAST_2025=32350  HW_2025=23000  CLOUD_2025=17700
Q1_2025=11400  Q1_2026=12200  （2026Q1 同比 +7.0%，云服务 +29.3%）
"""
from eval_core import (Case, out_exists, docx_has, docx_heading,
                       docx_table_shape, docx_table_count, docx_cell_has,
                       docx_font, docx_run_style, xlsx_has, xlsx_col_sum,
                       pptx_slides, pptx_text, log_has, log_count)

T = 600  # 复合任务超时（秒）


def complex_cases():
    return [
        Case(
            id="c1_annual_report", app="complex", skill="analysis",
            title="经营数据 → 年度 docx 报告（数值+表格+标题层级）",
            query="读取 input/经营数据.xlsx 全部 5 个 sheet，计算："
                  "（1）2025 全年销售额总额；（2）华东区域 2025 全年合计。"
                  "生成 docx《2025年度经营分析报告》：包含一级标题、"
                  "至少 2 个二级标题、一张区域汇总表格（区域/全年销售额），"
                  "正文中列出两个计算结果。保存到 output/annual_report.docx。",
            fixture=["经营数据.xlsx"],
            expect_ext="docx",
            criteria=[
                out_exists(10, "docx"),
                docx_has(15, "49700"),
                docx_has(15, "32350"),
                docx_table_count(20, 1),
                docx_table_shape(15, 3, 2),
                docx_heading(10, 1),
                docx_heading(10, 2),
                log_has(5, "需要 data 参数", must_absent=True),
            ],
            human_checks=["表格中区域销售额是否与正文数字一致（无臆造）"],
            timeout=T,
        ),
        Case(
            id="c2_quarterly_ppt", app="complex", skill="presentation",
            title="经营数据 → 6 页经营汇报 PPT（页数+数值+结构）",
            query="读取 input/经营数据.xlsx，制作 6 页 PPT《2026Q1经营汇报》："
                  "第1页封面；第2页市场概况（2026Q1 销售额 12200 万元）；"
                  "第3页关键数据（2025 全年总额 49700 万元）；"
                  "第4页区域分析（华东 2025 全年 32350 万元）；"
                  "第5页产品分析（智能硬件 2025 全年 23000 万元）；"
                  "第6页行动建议。保存到 output/q1_report.pptx。",
            fixture=["经营数据.xlsx"],
            expect_ext="pptx",
            criteria=[
                out_exists(10, "pptx"),
                pptx_slides(20, 6),
                pptx_text(15, "12200"),
                pptx_text(15, "49700"),
                pptx_text(15, "32350"),
                pptx_text(15, "23000"),
                log_count(10, r"● 工具: office\.\w+", minimum=2),
            ],
            human_checks=["每页内容是否与指定结构一致"],
            timeout=T,
        ),
        Case(
            id="c3_docx_to_xlsx", app="complex", skill="extract",
            title="读复杂 docx 表格 → 生成汇总 xlsx（跨格式+数值提取）",
            query="读取 input/年度经营分析报告.docx 中“2.2 产品分析”"
                  "表格的全部数据，生成 xlsx《产品汇总》：sheet 名为“产品”，"
                  "表头为 产品/全年销售额(万元)/全年占比，完整保留 6 行数据"
                  "（含表头）。保存到 output/product_summary.xlsx。",
            fixture=["年度经营分析报告.docx"],
            expect_ext="xlsx",
            criteria=[
                out_exists(10, "xlsx"),
                xlsx_has(15, "产品", "A1", "产品"),
                xlsx_has(15, "产品", "A2", "智能硬件"),
                xlsx_has(15, "产品", "B2", "23000"),
                xlsx_has(15, "产品", "B3", "17700"),
                xlsx_has(10, "产品", "B4", "5250"),
                xlsx_has(10, "产品", "B6", "1750"),
                log_has(10, "需要 data 参数", must_absent=True),
            ],
            human_checks=["6 行是否全部提取且无多余行"],
            timeout=T,
        ),
        Case(
            id="c4_pptx_to_docx", app="complex", skill="summarize",
            title="6 页 PPT → 会议纪要 docx（跨格式+内容覆盖）",
            query="读取 input/季度汇报.pptx 全部 6 页内容，生成 docx"
                  "《2026Q1经营汇报纪要》：一级标题为“2026Q1经营汇报纪要”，"
                  "正文覆盖市场概况、关键数据、区域分析、产品分析、"
                  "行动建议各章节要点（含 12200、32350、23000、29.3% "
                  "等关键数字）。保存到 output/meeting_notes.docx。",
            fixture=["季度汇报.pptx"],
            expect_ext="docx",
            criteria=[
                out_exists(10, "docx"),
                docx_has(15, "2026Q1经营汇报纪要"),
                docx_has(15, "12200"),
                docx_has(15, "32350"),
                docx_has(15, "23000"),
                docx_has(15, "29.3%"),
                docx_has(15, "行动建议"),
            ],
            human_checks=["纪要是否覆盖全部 6 页而非遗漏后半部分"],
            timeout=T,
        ),
        Case(
            id="c5_annual_edit", app="complex", skill="revision",
            title="修订复杂 docx（改数值口径+追加章节，保留其余内容）",
            query="修改 input/年度经营分析报告.docx：把“1 概述”中"
                  "“全年销售额合计 49700 万元”改为“全年销售额合计 5.1 亿元”，"
                  "并在文末追加二级标题“5 数据附录”及一段文字"
                  "“完整数据见附录经营数据.xlsx”。"
                  "另存为 output/annual_revised.docx，其他内容保持不变。",
            fixture=["年度经营分析报告.docx"],
            expect_ext="docx",
            criteria=[
                out_exists(10, "docx"),
                docx_has(20, "5.1 亿元"),
                docx_has(20, "数据附录"),
                docx_has(15, "32350"),
                docx_has(15, "智能硬件"),
                docx_heading(10, 2, "5 数据附录"),
                log_has(10, "需要 data 参数", must_absent=True),
            ],
            human_checks=["原文其余章节/表格是否原样保留"],
            timeout=T,
        ),
        Case(
            id="c6_consistency_check", app="complex", skill="audit",
            title="双源核对：xlsx 计算值 vs docx 报告值（跨文件一致性）",
            query="同时读取 input/经营数据.xlsx 与 input/年度经营分析报告.docx，"
                  "核对报告“2.1 区域分析”表格中的区域销售额"
                  "与经营数据表中计算的区域全年合计是否一致，"
                  "生成 docx《数据一致性核查报告》：一级标题；"
                  "正文一段结论；一张对照表（区域/报告值/数据表计算值，"
                  "至少 4 行 3 列）。保存到 output/consistency.docx。",
            fixture=["经营数据.xlsx", "年度经营分析报告.docx"],
            expect_ext="docx",
            criteria=[
                out_exists(10, "docx"),
                docx_has(20, "数据一致性核查报告"),
                docx_table_shape(25, 4, 3),
                docx_has(15, "32350"),
                docx_has(15, "9000"),
                docx_has(15, "8350"),
            ],
            human_checks=["核对结论是否正确（三区域数值均一致）"],
            timeout=T,
        ),
        Case(
            id="c7_full_styled_docx", app="complex", skill="layout",
            title="从零生成复合文档（标题层级+多表+字体+加粗全要求）",
            query="生成 docx《2026年区域经营目标》：一级标题；"
                  "二级标题“1 目标总览”（后跟一段正文）；"
                  "二级标题“2 分区域目标”（后跟一张 3 行 3 列表格："
                  "区域/目标销售额(万元)/备注，华东/35000/主攻市场，"
                  "华南/12000/产品升级，华北/10000/云服务重点）；"
                  "二级标题“3 保障措施”（后跟 3 个要点段落）。"
                  "标题使用微软雅黑字体，“主攻市场”单元格文字加粗。"
                  "保存到 output/objectives.docx。",
            expect_ext="docx",
            criteria=[
                out_exists(10, "docx"),
                docx_heading(10, 1),
                docx_heading(15, 2),
                docx_table_shape(15, 3, 3),
                docx_cell_has(10, 0, 1, 0, "华东"),
                docx_cell_has(10, 0, 1, 1, "35000"),
                docx_font(10, "2026年区域经营目标", "微软雅黑"),
                docx_run_style(10, "主攻市场", bold=True),
                log_has(10, "需要 data 参数", must_absent=True),
            ],
            human_checks=["3 个要点段落是否齐全"],
            timeout=T,
        ),
        Case(
            id="c8_growth_analysis", app="complex", skill="analysis",
            title="跨 sheet 同比计算 → 增长洞察 docx（计算+结论+表格）",
            query="读取 input/经营数据.xlsx，按产品对比 2026Q1 与 2025Q1 "
                  "销售额（同类产品各 sheet 相加），找出增长最快的产品。"
                  "生成 docx《2026Q1增长分析》：一级标题；正文一段"
                  "（结论：增长最快产品及同比增速）；一张 3 列表格"
                  "（产品/2025Q1/2026Q1，至少 4 行含表头）。"
                  "保存到 output/growth.docx。",
            fixture=["经营数据.xlsx"],
            expect_ext="docx",
            criteria=[
                out_exists(10, "docx"),
                docx_has(15, "2026Q1增长分析"),
                docx_has(15, "云服务"),
                docx_has(15, "5300"),
                docx_has(15, "4100"),
                docx_table_shape(15, 4, 3),
                docx_heading(15, 1),
            ],
            human_checks=["增长最快产品判断（云服务+29.3%）与增速数字"],
            timeout=T,
        ),
    ]
