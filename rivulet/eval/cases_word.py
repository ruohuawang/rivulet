# -*- coding: utf-8 -*-
"""Word 读/写能力用例（L1 内容理解 + L2 内容生成 + L3 格式保真）。"""
from eval_core import (Case, crit, out_exists, docx_has, docx_nonempty_paragraphs,
                       docx_heading, docx_table_shape, docx_cell_has,
                       docx_font, docx_run_style, log_has)


def word_cases():
    return [
        # ── 读侧 ──
        Case(
            id="w1_read_summary", app="word", skill="read",
            title="读 docx 并总结核心内容",
            query="阅读 input/样张.docx，用三句话概括其核心内容，直接回答即可。",
            fixture=["样张.docx"],
            criteria=[
                log_has(30, "华东"),
                log_has(30, "同比增长"),
                log_has(20, "智能硬件"),
                log_has(20, "18.5%"),
            ],
            human_checks=["总结是否准确覆盖表格信息"],
        ),
        Case(
            id="w2_read_table", app="word", skill="read",
            title="读 docx 并提取表格全部数据",
            query="读取 input/样张.docx 中的表格，按行列原样列出所有单元格内容。",
            fixture=["样张.docx"],
            criteria=[
                log_has(25, "华东"),
                log_has(25, "8200"),
                log_has(25, "华南"),
                log_has(25, "18.5%"),
            ],
            human_checks=["表格是否多列了不存在的行/列"],
        ),
        Case(
            id="w3_read_format", app="word", skill="format",
            title="读 docx 格式信息（with_format）",
            query="读取 input/样张.docx 的格式信息（含字体字号），"
                  "告诉我最后一段使用的字体和字号。",
            fixture=["样张.docx"],
            criteria=[
                log_has(50, "微软雅黑"),
                log_has(30, "14"),
                log_has(20, "结论"),
            ],
            human_checks=["格式信息是否真实来自文档而非臆造"],
        ),
        # ── 写侧 ──
        Case(
            id="w4_write_basic", app="word", skill="write",
            title="从零生成 docx（标题+段落）",
            query="新建 docx 文档《项目周报》，包含 3 个要点段落，"
                  "保存到 output/project_report.docx。",
            criteria=[
                out_exists(20, "docx"),
                docx_has(20, "项目周报"),
                docx_nonempty_paragraphs(20, 3),
                docx_heading(20, 1, "项目周报"),
                log_has(20, "需要 data 参数", must_absent=True),
            ],
        ),
        Case(
            id="w5_write_font", app="word", skill="format",
            title="指定字体/字号/加粗生成 docx",
            query="生成 docx《字体测试》：正文第一段内容为"
                  "“微软雅黑字体测试内容”，要求微软雅黑、字号16、加粗，"
                  "保存到 output/font_test.docx。",
            criteria=[
                out_exists(10, "docx"),
                docx_has(20, "微软雅黑字体测试内容"),
                docx_font(30, "微软雅黑字体测试内容", "微软雅黑"),
                docx_run_style(20, "微软雅黑字体测试内容", size=16),
                docx_run_style(20, "微软雅黑字体测试内容", bold=True),
            ],
        ),
        Case(
            id="w6_write_table", app="word", skill="write",
            title="生成含表格的 docx",
            query="生成 docx《销售汇总》：包含一个 3 行 3 列表格，"
                  "表头为 区域/销售额(万元)/同比增长，"
                  "数据行：华东/8200/18.5%，华南/6100/9.2%。"
                  "保存到 output/table_test.docx。",
            criteria=[
                out_exists(10, "docx"),
                docx_table_shape(25, 3, 3),
                docx_cell_has(20, 0, 0, 0, "区域"),
                docx_cell_has(20, 0, 1, 0, "华东"),
                docx_cell_has(15, 0, 1, 1, "8200"),
                log_has(10, "需要 data 参数", must_absent=True),
            ],
        ),
        Case(
            id="w7_write_modify", app="word", skill="write",
            title="修改既有 docx（标题替换+追加段落）",
            query="修改 input/样张.docx：把标题改为"
                  "《2025年度华东区域市场分析报告（修订版）》，"
                  "并在文末追加一段“修订说明：数据已更新”，"
                  "另存为 output/modified.docx。",
            fixture=["样张.docx"],
            criteria=[
                out_exists(15, "docx"),
                docx_has(25, "修订版"),
                docx_has(25, "修订说明：数据已更新"),
                docx_has(20, "智能硬件"),
                log_has(15, "需要 data 参数", must_absent=True),
            ],
            human_checks=["原文档表格/段落是否被遗漏"],
        ),
    ]
