# -*- coding: utf-8 -*-
"""Excel 读/写能力用例（L1 内容理解 + L2 内容生成 + L3 格式保真）。

fixture 锚点（销售数据.xlsx）：
- sheet "2025销售"：智能硬件/华东 3200、智能硬件/华南 1800、云服务/华东 2600、
  云服务/华北 1500、智能硬件/华北 2000 → 总额 11100，华东合计 5800
- sheet "2026销售"：智能硬件/华东 3600、云服务/华东 3400、云服务/华北 1700 → 总额 8700
"""
from eval_core import (Case, crit, out_exists, xlsx_has, xlsx_formula,
                       xlsx_bold, xlsx_merged, xlsx_chart, log_has, log_count,
                       xlsx_cell_formula)


def excel_cases():
    return [
        # ── 读侧 ──
        Case(
            id="e1_read_summary", app="excel", skill="read",
            title="读 xlsx 并总结核心内容",
            query="阅读 input/销售数据.xlsx，概括两个 sheet 的核心销售信息，"
                  "直接回答即可。",
            fixture=["销售数据.xlsx"],
            criteria=[
                log_has(25, "华东"),
                log_has(25, "智能硬件"),
                log_has(25, "云服务"),
                log_has(25, "2026"),
            ],
            human_checks=["总结是否准确区分两个年度 sheet"],
        ),
        Case(
            id="e2_read_calc", app="excel", skill="read",
            title="读 xlsx 并做数值计算",
            query="读取 input/销售数据.xlsx，计算："
                  "（1）2025销售 sheet 的销售总额；"
                  "（2）2025年华东地区（所有产品）的销售额合计。直接回答数字。",
            fixture=["销售数据.xlsx"],
            criteria=[
                log_has(35, "11100"),
                log_has(35, "5800"),
                log_has(30, "华东"),
            ],
            human_checks=["计算口径是否正确（总额=全部5行求和）"],
        ),
        # ── 写侧 ──
        Case(
            id="e3_write_basic", app="excel", skill="write",
            title="从零生成 xlsx（表头+数据行）",
            query="新建 xlsx 工作簿《员工考勤》：sheet 名为“考勤表”，"
                  "表头为 姓名/部门/出勤天数/迟到次数，"
                  "数据行：张三/研发/22/1，李四/市场/20/3，王五/研发/21/0。"
                  "保存到 output/attendance.xlsx。",
            criteria=[
                out_exists(15, "xlsx"),
                xlsx_has(15, "考勤表", "A1", "姓名"),
                xlsx_has(15, "考勤表", "B1", "部门"),
                xlsx_has(15, "考勤表", "A2", "张三"),
                xlsx_has(15, "考勤表", "B2", "研发"),
                xlsx_has(15, "考勤表", "C4", "21"),
                log_has(10, "需要 data 参数", must_absent=True),
            ],
        ),
        Case(
            id="e4_write_formula", app="excel", skill="write",
            title="生成含 SUM 公式的 xlsx",
            query="新建 xlsx《季度营收》：sheet 名为“数据”，"
                  "A1:D1 表头为 产品/一季度/二季度/三季度，"
                  "A2=智能硬件, B2=3200, C2=3600, D2=2800；"
                  "A3=云服务, B3=2600, C3=3400, D3=3100；"
                  "B5 用 SUM 公式计算 B2:B3 之和，C5、D5 同理。"
                  "保存到 output/revenue.xlsx。",
            criteria=[
                out_exists(10, "xlsx"),
                xlsx_has(15, "数据", "A2", "智能硬件"),
                xlsx_has(15, "数据", "B2", "3200"),
                xlsx_has(10, "数据", "C2", "3600"),
                xlsx_formula(30, r"^=SUM"),
                crit("B5公式为SUM", 10,
                     lambda ctx: (str(xlsx_cell_formula(ctx["out_path"], "数据", "B5") or "")
                                  .upper().startswith("=SUM"),
                                  f"B5公式={xlsx_cell_formula(ctx['out_path'], '数据', 'B5')}")),
                log_has(10, "需要 data 参数", must_absent=True),
            ],
            human_checks=["公式区域是否正确（B5/C5/D5 均为 SUM）"],
        ),
        Case(
            id="e5_write_style", app="excel", skill="format",
            title="表头加粗 + 合并单元格",
            query="新建 xlsx《培训计划》：sheet 名为“计划”，"
                  "A1:D1 合并单元格并填“2026年度培训计划”（加粗），"
                  "第 2 行表头为 课程/月份/讲师/人数，"
                  "数据行：Excel进阶/3月/赵老师/40，PPT设计/4月/钱老师/35。"
                  "保存到 output/plan.xlsx。",
            criteria=[
                out_exists(10, "xlsx"),
                xlsx_has(15, "计划", "A1", "2026年度培训计划"),
                xlsx_has(15, "计划", "A2", "课程"),
                xlsx_bold(20, "计划", "A1"),
                xlsx_merged(20, 1),
                xlsx_has(10, "计划", "A3", "Excel进阶"),
                log_has(10, "需要 data 参数", must_absent=True),
            ],
        ),
        Case(
            id="e6_write_modify", app="excel", skill="write",
            title="修改既有 xlsx（追加数据行）",
            query="修改 input/销售数据.xlsx：在 2025销售 sheet 最后一行之后"
                  "追加一行：智能硬件/西南/1500/0.10，"
                  "另存为 output/sales_updated.xlsx（不要改动其他数据）。",
            fixture=["销售数据.xlsx"],
            criteria=[
                out_exists(15, "xlsx"),
                xlsx_has(20, "2025销售", "A2", "智能硬件"),
                xlsx_has(25, "2025销售", "A7", "智能硬件"),
                xlsx_has(15, "2025销售", "B7", "西南"),
                xlsx_has(15, "2025销售", "C7", "1500"),
                log_has(10, "需要 data 参数", must_absent=True),
            ],
            human_checks=["原 5 行数据是否原样保留（未被覆盖/移动）"],
        ),
        Case(
            id="e7_write_chart", app="excel", skill="format",
            title="生成含图表的 xlsx",
            query="新建 xlsx《区域对比》：sheet 名为“对比”，"
                  "A1:B1 表头为 区域/销售额，数据：华东/5800、华南/6100、"
                  "华北/3500；并为该数据插入一个柱状图。"
                  "保存到 output/chart.xlsx。",
            criteria=[
                out_exists(10, "xlsx"),
                xlsx_has(15, "对比", "A1", "区域"),
                xlsx_has(15, "对比", "B2", "5800"),
                xlsx_has(15, "对比", "B4", "3500"),
                xlsx_chart(35, 1),
                log_has(10, "需要 data 参数", must_absent=True),
            ],
            human_checks=["图表数据源是否覆盖 A1:B4"],
        ),
    ]
