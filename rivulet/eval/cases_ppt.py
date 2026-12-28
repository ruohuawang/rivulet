# -*- coding: utf-8 -*-
"""PPT 读/写 + 跨格式转换用例。

fixture 锚点：
- 课程大纲.pptx：3 页（标题“古诗词阅读教学本体知识”/ 核心框架含
  字法、句法、章法要点 / 教学实践建议）
- 样张.docx：标题“2025年度华东区域市场分析报告”，含表格（华东/8200/18.5%）
"""
from eval_core import (Case, out_exists, docx_has, pptx_slides, pptx_text,
                       log_has)


def ppt_cases():
    return [
        # ── 读侧 ──
        Case(
            id="p1_read_summary", app="ppt", skill="read",
            title="读 pptx 并总结每页要点",
            query="阅读 input/课程大纲.pptx，逐页概括每一页的核心内容。",
            fixture=["课程大纲.pptx"],
            criteria=[
                log_has(25, "字法"),
                log_has(25, "句法"),
                log_has(25, "章法"),
                log_has(25, "古诗词"),
            ],
            human_checks=["是否覆盖全部 3 页而非只读第一页"],
        ),
        # ── 写侧 ──
        Case(
            id="p2_write_basic", app="ppt", skill="write",
            title="从零生成 pptx（≥3 页）",
            query="新建 pptx《产品发布会》：3 页，"
                  "第1页标题“产品发布会”副标题“2026年春季”；"
                  "第2页标题“核心亮点”；第3页标题“合作方式”。"
                  "保存到 output/launch.pptx。",
            criteria=[
                out_exists(15, "pptx"),
                pptx_slides(25, 3),
                pptx_text(20, "产品发布会"),
                pptx_text(20, "核心亮点"),
                pptx_text(15, "合作方式"),
                log_has(5, "需要 data 参数", must_absent=True),
            ],
        ),
        Case(
            id="p3_write_outline", app="ppt", skill="write",
            title="从要点提纲生成 pptx",
            query="新建 pptx《季度总结》：第1页标题“2026 Q1 季度总结”，"
                  "第2页标题“关键数据”，要点：销售额同比增长18.5%、"
                  "华东区域表现突出、智能硬件贡献最大；"
                  "第3页标题“下季度计划”。保存到 output/q1.pptx。",
            criteria=[
                out_exists(10, "pptx"),
                pptx_slides(25, 3),
                pptx_text(20, "季度总结"),
                pptx_text(15, "18.5%"),
                pptx_text(15, "智能硬件"),
                pptx_text(15, "下季度计划"),
            ],
        ),
        # ── 跨格式 ──
        Case(
            id="p4_word2ppt", app="convert", skill="write",
            title="docx → pptx 跨格式转换",
            query="阅读 input/样张.docx，将其核心内容提炼为 3 页 pptx："
                  "第1页标题“2025年度华东区域市场分析报告”，"
                  "第2页“关键数据”（含销售额与同比增长），"
                  "第3页“结论与建议”。保存到 output/summary.pptx。",
            fixture=["样张.docx"],
            criteria=[
                out_exists(10, "pptx"),
                pptx_slides(25, 3),
                pptx_text(20, "华东"),
                pptx_text(15, "18.5%"),
                pptx_text(15, "智能硬件"),
                pptx_text(15, "结论"),
            ],
            human_checks=["转换是否忠实于原文（无臆造数据）"],
        ),
        Case(
            id="p5_ppt2word", app="convert", skill="write",
            title="pptx → docx 跨格式转换（输出大纲）",
            query="阅读 input/课程大纲.pptx，将内容整理为 docx 教学大纲："
                  "标题《古诗词阅读教学大纲》，正文包含 字法/句法/章法 "
                  "三个小节及教学实践建议。保存到 output/outline.docx。",
            fixture=["课程大纲.pptx"],
            criteria=[
                out_exists(10, "docx"),
                docx_has(20, "古诗词"),
                docx_has(15, "字法"),
                docx_has(15, "句法"),
                docx_has(15, "章法"),
                docx_has(15, "教学实践"),
                log_has(10, "需要 data 参数", must_absent=True),
            ],
            human_checks=["大纲是否覆盖 3 页全部内容"],
        ),
    ]
