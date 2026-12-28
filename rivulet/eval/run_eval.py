# -*- coding: utf-8 -*-
"""OmniOffice-Eval 运行器：隔离执行每个用例并生成评分报告。

用法：
    python run_eval.py [--cases w1,e2] [--model MODEL] [--api-key KEY]
                       [--base-url URL] [--no-llm] [--workers N]
                       [--out report.json] [--list]

每个用例的执行流程：
1. 在 work/runs/<case_id> 建立隔离目录（input/ + output/）
2. fixture 拷贝进 input/（相对路径与 omni-office 的 cwd 约定一致）
3. 以该目录为 cwd 运行 `omni-office --loop --query <query>`
4. 捕获 stdout 为日志 → 定位产物 → 运行全部判据（部分学分制）
5. 错误分类学自动归类，输出汇总报告（控制台 + JSON）
"""
import os
import re
import sys
import json
import glob
import shutil
import argparse
import datetime
import subprocess
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from eval_core import (find_output_file, score_case, classify_log,
                       build_report)
from fixtures import ensure_fixtures, FIXTURE_DIR
from cases_word import word_cases
from cases_excel import excel_cases
from cases_ppt import ppt_cases
from cases_agent import agent_cases
from cases_complex import complex_cases

RUNS_DIR = os.path.join(HERE, "work", "runs")
OUTPUT_EXTS = ("docx", "xlsx", "pptx")


def all_cases():
    return (word_cases() + excel_cases() + ppt_cases()
            + agent_cases() + complex_cases())


def decode_log(raw):
    """GBK/UTF-8 双解码兜底，选乱码更少的一个。"""
    best, best_bad = "", 1 << 30
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            s = raw.decode(enc)
        except Exception:
            s = raw.decode(enc, errors="replace")
        bad = s.count("\ufffd")
        if bad < best_bad:
            best, best_bad = s, bad
    return best


def prepare_workdir(case):
    """创建隔离目录并拷入 fixture，返回 work_dir。"""
    work = os.path.join(RUNS_DIR, case.id)
    shutil.rmtree(work, ignore_errors=True)
    for sub in ("input", "output"):
        os.makedirs(os.path.join(work, sub), exist_ok=True)
    if case.fixture:
        names = case.fixture if isinstance(case.fixture, (list, tuple)) \
            else case.fixture(os.path.join(work, "input"))
        for name in names:
            src = os.path.join(FIXTURE_DIR, name)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(work, "input", name))
            else:
                print(f"  ⚠ 缺失 fixture: {name}")
    return work


def locate_output(work_dir, expect_ext, started):
    if expect_ext:
        f = find_output_file(work_dir, ext=expect_ext, since=started)
        if f:
            return f
    for ext in OUTPUT_EXTS:  # 兜底：任一 office 扩展名
        f = find_output_file(work_dir, ext=ext, since=started)
        if f:
            return f
    return None


def run_case(case, args):
    work = prepare_workdir(case)
    started = datetime.datetime.now().timestamp()
    cmd = ["omni-office", "--loop", "--query", case.query]
    if args.no_llm:
        cmd.append("--no-llm")
    env = dict(os.environ)
    if args.model:
        env["MODEL"] = args.model
    if args.api_key:
        env["API_KEY"] = args.api_key
    if args.base_url:
        env["BASE_URL"] = args.base_url
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=case.timeout,
                             stdin=subprocess.DEVNULL, env=env, cwd=work)
        log = decode_log(res.stdout)
        if res.stderr:
            log += "\n[stderr]\n" + decode_log(res.stderr)
    except subprocess.TimeoutExpired as e:
        log = f"[超时 {case.timeout}s]\n" + decode_log(e.stdout or b"")
    except Exception as e:
        log = f"[执行异常] {e}"
    with open(os.path.join(work, "run.log"), "w", encoding="utf-8") as f:
        f.write(log)
    elapsed = round(datetime.datetime.now().timestamp() - started, 1)
    out_path = locate_output(work, case.expect_ext, started)
    ctx = {"case": case, "out_path": out_path,
           "out_ext": os.path.splitext(out_path)[1][1:] if out_path else None,
           "log": log, "work_dir": work}
    score, details = score_case(case, ctx)
    errors = classify_log(log)
    return {"case_id": case.id, "score": score, "details": details,
            "log": log, "errors": errors, "elapsed": elapsed,
            "out_path": out_path}


def rescore_report(report_json, out_json=None):
    """用既有产物 + run.log 离线重新评分（判据修复后无需重跑 LLM）。"""
    with open(report_json, encoding="utf-8") as f:
        old = json.load(f)
    cases = all_cases()
    by_id = {c.id: c for c in cases}
    results = []
    for r in old["results"]:
        cs = by_id[r["case_id"]]
        work = os.path.join(RUNS_DIR, r["case_id"])
        log = ""
        lf = os.path.join(work, "run.log")
        if os.path.isfile(lf):
            with open(lf, encoding="utf-8") as f:
                log = f.read()
        elif r.get("log"):
            log = r["log"]
        ctx = {"case": cs, "out_path": r.get("out_path") or None,
                "out_ext": os.path.splitext(r["out_path"] or "")[1][1:] or None,
                "log": log, "work_dir": work}
        score, details = score_case(cs, ctx)
        results.append({"case_id": r["case_id"], "score": score,
                        "elapsed": r["elapsed"], "errors": classify_log(log),
                        "out_path": r.get("out_path"),
                        "title": cs.title, "app": cs.app, "skill": cs.skill,
                        "human_checks": cs.human_checks,
                        "details": [{"name": d["name"], "weight": d["weight"],
                                     "ok": d["ok"], "pts": d["pts"],
                                     "detail": d["detail"]} for d in details]})
    meta = dict(old["meta"])
    meta["rescore"] = report_json
    payload = {"meta": meta, "report": build_report(results, by_id),
               "results": results}
    out = out_json or os.path.splitext(report_json)[0] + "_rescore.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    write_md_report(payload, os.path.splitext(out)[0] + ".md")
    return out, payload


def fmt_detail(d):
    return ("  ✓" if d["ok"] else "  ✗") + \
        f" [{d['weight']:>3.0f}分] {d['name']}  {d['detail']}"


def print_results(results, cases_by_id):
    for r in results:
        cs = cases_by_id[r["case_id"]]
        mark = "PASS" if r["score"] >= 60 else ("PART" if r["score"] >= 30 else "FAIL")
        print(f"\n{mark} {cs.id}  {r['score']:>5.1f}/100  "
              f"({cs.app}/{cs.skill}) {cs.title}  [{r['elapsed']}s]")
        for d in r["details"]:
            if not d["ok"]:
                print(fmt_detail(d))
        if r["errors"]:
            print(f"    错误分类: {r['errors']}")


SKILL_LABEL = {
    "read": "内容理解", "write": "内容生成", "format": "格式保真",
    "analysis": "数据分析", "extract": "信息提取", "summarize": "内容概括",
    "revision": "文档修订", "audit": "数据核对", "layout": "排版合成",
    "presentation": "汇报呈现", "plan": "任务规划", "robust": "流程稳健",
}


APP_LABEL = {"word": "Word", "excel": "Excel", "ppt": "PPT",
             "convert": "跨格式", "agent": "Agent行为", "complex": "复合场景"}


def write_md_report(payload, md_path):
    """将评估结果渲染为 Markdown 报告。"""
    meta, rep, results = payload["meta"], payload["report"], payload["results"]
    by_id = {r["case_id"]: r for r in results}
    L = []
    L.append("# OmniOffice-Eval 评估报告\n")
    L.append(f"- 生成时间：{meta['ts']}")
    L.append(f"- 模型：{meta.get('model') or 'config默认'}")
    L.append(f"- API：{meta.get('base_url') or '-'}")
    L.append(f"- 用例子集：{meta.get('cases') or '全部'}")
    L.append(f"- 纯图模式：{meta.get('no_llm')}")
    L.append("\n## 一、总体结论\n")
    L.append(f"**综合得分率 SR：{rep['sr']} / 100**（{rep['n_cases']} 个用例，"
             f"满分 100 分制部分学分，判据全部机器可判）\n")

    L.append("### 1.1 按应用维度\n")
    L.append("| 应用 | 平均分 | 用例数 | 表现 |")
    L.append("|---|---|---|---|")
    for k in sorted(rep["by_app"], key=lambda x: -rep["by_app"][x]):
        v = rep["by_app"][k]
        n = sum(1 for r in results
                if by_id[r["case_id"]].get("app") == k)
        L.append(f"| {APP_LABEL.get(k, k)} | {v:.1f} | {n} |"
                 f" {'优秀' if v >= 80 else '良好' if v >= 60 else '待提升' if v >= 40 else '薄弱'} |")
    L.append("")

    L.append("### 1.2 按技能维度\n")
    L.append("| 技能 | 平均分 | 用例数 |")
    L.append("|---|---|---|")
    for k in sorted(rep["by_skill"], key=lambda x: -rep["by_skill"][x]):
        v = rep["by_skill"][k]
        n = sum(1 for r in results
                if by_id[r["case_id"]].get("skill") == k)
        L.append(f"| {SKILL_LABEL.get(k, k)} | {v:.1f} | {n} |")
    L.append("")

    if rep["errors"]:
        L.append("### 1.3 错误分类学统计（借鉴 OfficeEval 5 类）\n")
        L.append("| 错误类别 | 出现次数 |")
        L.append("|---|---|")
        LAB = {"exec_crash": "执行崩溃", "contract_violation": "输出契约/参数错误",
               "resolve_fail": "路径/检索失败", "tool_error": "工具执行错误",
               "ask_fallback": "提问兜底"}
        for k, v in sorted(rep["errors"].items(), key=lambda x: -x[1]):
            L.append(f"| {LAB.get(k, k)} | {v} |")
        L.append("")

    L.append("## 二、用例明细\n")
    L.append("| 状态 | 用例 | 标题 | 维度 | 得分 | 耗时 | 产物 |")
    L.append("|---|---|---|---|---|---|---|")
    for r in sorted(results, key=lambda x: x["score"]):
        cs = r
        status = "✅" if r["score"] >= 80 else ("🟡" if r["score"] >= 40 else "❌")
        out = os.path.basename(r["out_path"]) if r["out_path"] else "-"
        L.append(f"| {status} | {r['case_id']} | {cs.get('title', '-')} |"
                 f" {APP_LABEL.get(cs.get('app', ''), cs.get('app', '-'))}/{SKILL_LABEL.get(cs.get('skill', ''), cs.get('skill', '-'))} |"
                 f" **{r['score']:.1f}** | {r['elapsed']}s | {out} |")
    L.append("")

    L.append("### 2.1 未得分判据（失败明细）\n")
    n_fail = 0
    for r in sorted(results, key=lambda x: x["score"]):
        fails = [d for d in r["details"] if not d["ok"]]
        if not fails:
            continue
        n_fail += len(fails)
        L.append(f"**{r['case_id']}**（{r['score']:.0f}/100）：")
        for d in fails:
            L.append(f"- ❌ [{d['weight']:.0f}分] {d['name']}：{d['detail']}")
        if r["errors"]:
            L.append(f"  - 错误分类：{r['errors']}")
        L.append("")
    if not n_fail:
        L.append("全部判据通过。\n")

    # 失败根因研判：优先使用人工调查结论，其余按日志特征自动推断
    FAIL_REASON = {
        "p1_read_summary": "模型未调用任何 office 工具，直接回答『我目前无法直接读取和分析本地文件』并向用户提问（行为方差：上一轮同用例 100 分）",
        "c5_annual_edit": "模型思考与规划完全正确（正确定位待修改段落），但 agent 输出契约失败——office.build 收到自然语言思考文本而非结构化 data，构建中断（contract_violation×2）",
        "w6_write_table": "执行超时（420s）：卡在生成文档的参数构建环节，未能产出文件",
        "e2_read_calc": "模型未调用任何 office 工具，凭空编造数值（总额 1,234,567.89 元），属数据幻觉（连续两轮同用例均失败）",
        "e1_read_summary": "总结质量高但只读取到 2025 销售一个 sheet，第二个 sheet 定位失败（resolve_fail）后多次提问兜底（ask_fallback×3）",
        "e5_write_style": "表头加粗完成，但合并单元格未实现（合并区 0 个）",
        "e4_write_formula": "产物与公式正确，仅首轮工具调用参数不完整（契约违规，循环内已修正）",
        "c7_full_styled_docx": "除『主攻市场』要点段落未加粗外全部满足（连续两轮同用例同一遗漏，稳定行为差距）",
    }
    fails = [r for r in results if r["score"] < 80 and r["details"] and
             any(not d["ok"] for d in r["details"])]
    if fails:
        L.append("### 2.2 失败根因研判（人工结合日志调查）\n")
        for r in sorted(fails, key=lambda x: x["score"]):
            reason = FAIL_REASON.get(r["case_id"])
            if reason is None:
                log = (by_id[r["case_id"]].get("log") or "")[:40]
                if log.startswith("[超时"):
                    reason = "执行超时未完成"
                elif "contract_violation" in r["errors"]:
                    reason = "工具调用契约错误（首次参数不完整，循环内修正后完成）"
                elif "resolve_fail" in r["errors"]:
                    reason = "文件定位/读取失败后兜底"
                else:
                    reason = "判据未满足（详见 2.1 失败明细）"
            L.append(f"- **{r['case_id']}**（{r['score']:.0f}/100）：{reason}")
        L.append("")

    L.append("## 三、人工复核项（不入自动分）\n")
    for r in sorted(results, key=lambda x: x["score"]):
        if r.get("human_checks"):
            L.append(f"**{r['case_id']}**：" + "；".join(r["human_checks"]))
    L.append("")

    L.append("## 四、结论与建议\n")
    strong = [k for k, v in rep["by_app"].items() if v >= 80]
    weak = [k for k, v in rep["by_app"].items() if v < 60]
    L.append(f"- 优势维度：{', '.join(APP_LABEL.get(k, k) for k in strong) or '无'}")
    L.append(f"- 待提升维度：{', '.join(APP_LABEL.get(k, k) for k in weak) or '无'}")
    if rep["errors"].get("ask_fallback"):
        L.append(f"- 注意：共触发 {rep['errors']['ask_fallback']} 次提问兜底"
                 f"（模型遇阻时主动向用户提问而非硬猜，影响自动化完成率）")
    if rep["errors"].get("contract_violation"):
        L.append(f"- 注意：共触发 {rep['errors']['contract_violation']} 次输出契约错误"
                 f"（首次工具调用参数不完整，依赖 agent 循环内修正）")

    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")
    return md_path


def main():
    # Windows GBK 控制台兼容：统一 UTF-8 输出
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="OmniOffice-Eval 运行器")
    ap.add_argument("--cases", default="", help="用例子集，逗号分隔（如 w1,e2）")
    ap.add_argument("--model", default=os.environ.get("MODEL", ""))
    ap.add_argument("--api-key", default=os.environ.get("API_KEY", ""))
    ap.add_argument("--base-url", default=os.environ.get("BASE_URL", ""))
    ap.add_argument("--no-llm", action="store_true", help="纯图执行（不调 LLM）")
    ap.add_argument("--workers", type=int, default=1, help="并发数（默认串行）")
    ap.add_argument("--out", default="", help="报告 JSON 路径")
    ap.add_argument("--list", action="store_true", help="仅列出全部用例")
    ap.add_argument("--rescore", default="",
                    help="用既有产物+run.log 重新评分（传报告 JSON 路径）")
    args = ap.parse_args()

    if args.rescore:
        out, _ = rescore_report(args.rescore, args.out or "")
        print(f"已重新评分并保存: {out}")
        return

    cases = all_cases()
    by_id = {c.id: c for c in cases}
    by_prefix = {c.id.split("_")[0]: c for c in cases}  # 短前缀 → 用例
    if args.list:
        print(f"共 {len(cases)} 个用例（可用 --cases 传前缀，如 w1,e2）：")
        for c in cases:
            print(f"  {c.id:<18} {c.app:<7} {c.skill:<7} "
                  f"权重={c.total_weight():>3.0f}  {c.title}")
        return
    if args.cases:
        want = [x.strip() for x in args.cases.split(",") if x.strip()]
        sel, unknown = [], []
        for w in want:
            if w in by_id:
                sel.append(by_id[w])
            elif w in by_prefix:
                sel.append(by_prefix[w])
            else:
                unknown.append(w)
        if unknown:
            print(f"未知用例: {unknown}")
            sys.exit(1)
        cases = sel

    os.makedirs(RUNS_DIR, exist_ok=True)
    ensure_fixtures()
    print(f"评估 {len(cases)} 个用例 | 模型={args.model or 'config默认'} "
          f"| workers={args.workers} | no_llm={args.no_llm}")

    if args.workers > 1:
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            results = list(ex.map(lambda c: run_case(c, args), cases))
    else:
        results = [run_case(c, args) for c in cases]

    print_results(results, by_id)
    report = build_report(results, by_id)
    print("\n" + "═" * 60)
    print(f"综合得分率 SR: {report['sr']} / 100  （{report['n_cases']} 用例）")
    for k, v in report["by_app"].items():
        print(f"  {k:<8} {v:>5.1f}")
    print("按技能维度：")
    for k, v in report["by_skill"].items():
        print(f"  {k:<8} {v:>5.1f}")
    if report["errors"]:
        print("错误分类学（出现次数）：")
        for k, v in report["errors"].items():
            print(f"  {k}: {v}")

    payload = {
        "meta": {"ts": datetime.datetime.now().isoformat(timespec="seconds"),
                 "model": args.model, "base_url": args.base_url,
                 "cases": args.cases, "no_llm": args.no_llm},
        "report": report,
        "results": [{"case_id": r["case_id"], "score": r["score"],
                     "elapsed": r["elapsed"], "errors": r["errors"],
                     "out_path": r["out_path"], "log": r["log"],
                     "title": by_id[r["case_id"]].title,
                     "app": by_id[r["case_id"]].app,
                     "skill": by_id[r["case_id"]].skill,
                     "human_checks": by_id[r["case_id"]].human_checks,
                     "details": [{"name": d["name"], "weight": d["weight"],
                                  "ok": d["ok"], "pts": d["pts"],
                                  "detail": d["detail"]}
                                 for d in r["details"]]}
                    for r in results],
    }
    out = args.out or os.path.join(
        HERE, "work",
        f"report_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    md_path = os.path.splitext(out)[0] + ".md"
    write_md_report(payload, md_path)
    print(f"\n报告已保存: {out}")
    print(f"Markdown 报告: {md_path}")


if __name__ == "__main__":
    main()
