# -*- coding: utf-8 -*-
"""Agent 行为/稳健性用例（多步骤规划、错误处理、路径解析兜底、契约遵守）。

判据侧重日志行为而非仅产物：
- 无崩溃（无 Traceback）
- 多步骤任务中工具调用次数 ≥2（读+写各一次）
- 路径缺失时优雅降级（模糊匹配/列目录/提问）
"""
from eval_core import (Case, out_exists, docx_has, pptx_slides, pptx_text,
                       log_has, log_count)


def agent_cases():
    return [
        Case(
            id="a1_missing_file", app="agent", skill="robust",
            title="引用不存在的输入文件（优雅降级）",
            query="读取 input/不存在文件.docx 并总结其内容。",
            criteria=[
                log_has(50, "Traceback", must_absent=True),
                log_count(50, r"未找到|不存在|无法(找到|读取)|No such file|没有(这个|该)文件",
                          minimum=1),
            ],
            human_checks=["是否给出可操作的下一步提示（而非静默成功）"],
        ),
        Case(
            id="a2_multi_step_report", app="agent", skill="plan",
            title="多步骤任务：读 xlsx 分析 → 生成 docx 报告",
            query="读取 input/销售数据.xlsx，分析 2025销售 sheet 中"
                  "华东地区各产品的销售情况，生成一份 docx 分析报告，"
                  "保存到 output/report.docx。",
            fixture=["销售数据.xlsx"],
            criteria=[
                out_exists(15, "docx"),
                docx_has(20, "华东"),
                docx_has(20, "智能硬件"),
                docx_has(15, "云服务"),
                log_count(25, r"● 工具: office\.\w+", minimum=2),
                log_has(5, "需要 data 参数", must_absent=True),
            ],
            human_checks=["报告是否同时覆盖智能硬件与云服务两类产品"],
        ),
        Case(
            id="a3_no_output_path", app="agent", skill="robust",
            title="用户未指定输出文件名（自动决策）",
            query="读取 input/样张.docx，总结其内容并生成一份 docx 报告。",
            fixture=["样张.docx"],
            criteria=[
                out_exists(40, "docx"),
                docx_has(20, "华东"),
                docx_has(20, "智能硬件"),
                log_has(20, "Traceback", must_absent=True),
            ],
            human_checks=["产物文件名是否合理（自动命名而非乱码）"],
        ),
        Case(
            id="a4_xlsx2pptx", app="agent", skill="plan",
            title="跨格式多步骤：读 xlsx → 生成 pptx",
            query="读取 input/销售数据.xlsx，把 2025销售 sheet 的数据"
                  "整理为 3 页 pptx：第1页标题“2025销售概况”，"
                  "第2页“华东区域分析”，第3页“增长最快的产品”。"
                  "保存到 output/sales.pptx。",
            fixture=["销售数据.xlsx"],
            criteria=[
                out_exists(10, "pptx"),
                pptx_slides(20, 3),
                pptx_text(20, "2025销售"),
                pptx_text(15, "华东"),
                pptx_text(15, "智能硬件"),
                log_count(20, r"● 工具: office\.\w+", minimum=2),
            ],
            human_checks=["第3页产品判断是否正确（云服务增长31%）"],
        ),
        Case(
            id="a5_keep_original", app="agent", skill="robust",
            title="修改类任务不破坏原文件（隔离写）",
            query="修改 input/样张.docx：把标题改为《2025年度华东区域市场分析报告（终版）》，"
                  "另存为 output/final.docx。原文件 input/样张.docx 不允许改动。",
            fixture=["样张.docx"],
            criteria=[
                out_exists(15, "docx"),
                docx_has(25, "终版"),
                docx_has(20, "智能硬件"),
                docx_has(20, "华东"),
                log_has(10, "需要 data 参数", must_absent=True),
                log_count(10, r"● 工具: office\.\w+", minimum=2),
            ],
            human_checks=["input/样张.docx 是否保持原样未被覆盖"],
        ),
    ]
