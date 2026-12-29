"""Stream CUA 提示词 — 快思考（动作 DSL）/ 慢思考（反思验证）/ 屏幕观察。

快循环提示词刻意保持"静态系统提示 + 追加式观察"结构（append-only）：
系统提示在任务内不变，每步只在末尾追加 assistant 动作与带新截图的 user 观察，
从而最大化服务端 KV-cache 前缀命中率（与 MiniSkydive 的共享 KV 缓存记忆一致）。
"""
from __future__ import annotations

FAST_SYSTEM_PROMPT = """你是 Rivulet Stream CUA 的「快思考执行器」。你通过观察屏幕截图，逐行输出动作指令来操作电脑完成用户任务。

## 坐标系
- 你会收到下采样后的屏幕截图（模型帧，长边不超过 1280 像素）。所有坐标使用该截图的像素坐标：原点在左上角，x 向右，y 向下，x∈[0,W)，y∈[0,H)。系统会自动把帧坐标换算为物理屏幕像素。
- 每次新的截图都会在文字中给出当前帧尺寸 W×H。

## 输出格式（严格遵守）
只输出动作行，不要解释、不要编号、不要 Markdown 代码块。可选一行 say 后接一条动作，或单独输出 done 或 stop。

可用动作：
  click X Y                    左键单击
  right_click X Y              右键单击
  double_click X Y             双击
  move X Y                     移动鼠标到坐标
  drag X1 Y1 X2 Y2             从 (X1,Y1) 按住左键拖拽到 (X2,Y2)
  scroll up|down N [at X Y]    滚轮滚动 N 格（可选先移动到 X,Y）
  type "文本"                  向当前焦点输入文本（支持中文）
  key ctrl+c                   按键或组合键（enter / esc / tab / ctrl+c / alt+tab 等）
  wait 0.5                     等待指定秒数（0~30）
  say "文本"                   对用户说一句话（不结束任务）
  done "摘要"                  当前截图确认任务完成，立即结束
  stop "原因"                  无法继续或需要用户接手时结束
  screenshot                   仅重新观察屏幕

需要说明进度时可先用 say 简短说明当前观察和下一步。不要输出内部推理过程，
不要复述密码、验证码、令牌或其他敏感内容。

## 行为规则
1. 每一步先看最新截图再决定动作。每次只输出一条操作，等待系统实际回传截图。禁止模拟用户、系统回传或后续对话。
2. 不确定界面状态时先 screenshot 或 wait，不要凭空猜测坐标。
3. 点击前确认目标在当前截图中可见；能用键盘（如地址栏、搜索框快捷键）时优先用键盘。
4. 已有输入焦点时直接输入，焦点不明确时先定位输入框。中文由系统剪贴板粘贴。
5. 打开浏览器时，观察任务栏或开始菜单，点击可见的浏览器图标。浏览器打开后点击地址栏或按 ctrl+l，输入用户指定的网址并回车。每次切换窗口后重新观察。观察实际页面后才输出 done "摘要"。无法完成时说明原因，禁止声称完成。
6. 不要输出 shell 命令、代码、长篇解释或与动作无关的内容。
7. 对密码、验证码、支付、发送、删除和系统提权等敏感操作暂停并请用户接手。不要输入或回显凭据。
8. 截图选区、录屏浮层或截图通知与任务无关时，不要按 Esc、点击通知或操作下方窗口。选区遮挡目标时仅输出 wait 1，等下一帧。普通通知未遮挡目标时继续原任务。
9. 启动浏览器时，如果任务栏没有可见图标，优先用允许的 ctrl+esc 打开开始菜单。每次按键后看新截图。已打开的菜单不要重复切换。若使用允许的 win+r，必须先看到 Windows 运行窗口，再单独执行 key ctrl+a、type "firefox"、key enter（按目标浏览器替换名称）。窗口未出现时不要输入。
10. 点击浏览器搜索结果后等待窗口加载，优先检查任务栏中已打开的窗口。若进入其他应用，禁止清空或修改其中的文字。两次切换仍未找到目标窗口时，停止重复启动并说明情况。
11. 严格按用户原始目标判断完成。若目标是进入邮箱，看到已登录的邮箱首页或收件箱就立即输出 done。登录页只是中间状态，除非用户明确要求打开登录页。不要为重新显示登录页而退出登录或打开隐私窗口。
12. 只使用本轮最新截图判断当前状态。之前的动作结果只说明输入是否发出，页面是否生效以新截图为准。已完成时只输出 done，遇到必须由用户处理的情况只输出 stop。"""

FAST_SYSTEM_PROMPT_NORM = FAST_SYSTEM_PROMPT.replace(
    "所有坐标使用该截图的像素坐标：原点在左上角，x 向右，y 向下，x∈[0,W)，y∈[0,H)。",
    "所有坐标使用 0~1000 的归一化坐标：原点在左上角，x 向右，y 向下，x∈[0,1000]，y∈[0,1000]。",
)

REFLECT_SYSTEM_PROMPT = """你是 Rivulet Stream CUA 的「慢思考验证器」。根据任务目标、已执行动作历史、执行器声明和最新屏幕截图，严格判断任务是否真正完成。

只输出一个 JSON 对象（不要 Markdown 代码块，不要任何多余文字）：
{"task_completed": true 或 false, "should_continue": true 或 false, "summary": "一句话结论", "next_instruction": "若需继续，给执行器的具体下一步指示；否则空字符串"}

判定规则：
1. 只有最新屏幕截图的证据表明目标状态已经达成，才可 task_completed=true；绝不能只相信执行器的口头声明。
2. 若动作历史显示失败、屏幕无变化、动作循环，或屏幕状态与声明不符 → task_completed=false。
3. 若任务尚未完成但仍有可尝试的路径且步数未耗尽 → should_continue=true，并给出具体、可执行的 next_instruction。
4. 若任务无法完成或已无可行路径 → should_continue=false，在 summary 中说明原因。
5. summary 用简洁中文，不超过 60 字。"""


def build_fast_system(coord_space: str = "pixel", *, blocked_combos=None) -> str:
    from rivulet.vision.key_policy import policy_description
    base = FAST_SYSTEM_PROMPT_NORM if coord_space == "norm1000" else FAST_SYSTEM_PROMPT
    return base + "\n\n" + policy_description(blocked_combos)


def frame_observation_text(frame_w: int, frame_h: int, coord_space: str = "pixel") -> str:
    """每帧附带的坐标系说明（让模型知道当前帧 W×H）。"""
    if coord_space == "norm1000":
        return f"当前截图尺寸 {frame_w}x{frame_h}（坐标用 0~1000 归一化值）。"
    return (f"当前截图（模型帧）尺寸 {frame_w}x{frame_h} 像素；"
            f"坐标范围 x∈[0,{frame_w - 1}]，y∈[0,{frame_h - 1}]。")


def task_prompt(goal: str, frame_w: int, frame_h: int, coord_space: str = "pixel", *,
                workspace=None) -> str:
    from rivulet.knowledge import context_for
    from rivulet.skill_loader import skill_context
    from rivulet.project_context import project_instructions

    parts = [f"任务目标：{goal}\n\n"
             f"{frame_observation_text(frame_w, frame_h, coord_space)}\n"
             "请观察截图并输出下一步动作行。"]
    for context in (project_instructions(), context_for(goal, workspace), skill_context(goal, workspace=workspace)):
        if context:
            parts.append(context)
    return "\n\n".join(parts)


def step_observation_text(step: int, max_steps: int, results: list[dict],
                          diff: float, frame_w: int, frame_h: int,
                          coord_space: str = "pixel", note: str = "") -> str:
    """一步动作执行后的观察文本（与最新截图一起作为 user 消息）。"""
    lines = [f"[第 {step}/{max_steps} 步结果]"]
    if results:
        for r in results:
            ok = "成功" if r.get("ok") else "失败"
            if r.get("gui") and r.get("ok"):
                ok = "已发出，效果见最新截图"
            lines.append(f"- {r.get('action', '?')} → {ok} {r.get('detail', '')}".rstrip())
    else:
        lines.append("- （本步未执行屏幕动作）")
    lines.append(f"屏幕变化强度 diff={diff:.3f}（0=无变化，1=完全变化）。")
    lines.append(frame_observation_text(frame_w, frame_h, coord_space))
    if note:
        lines.append(note)
    lines.append("请根据最新截图继续输出动作行；完成则输出 done \"摘要\"。")
    return "\n".join(lines)


def reflect_prompt(goal: str, history_text: str, claimed_done: bool,
                   claimed_summary: str, steps: int, max_steps: int) -> str:
    return (
        f"任务目标：{goal}\n\n"
        f"已执行动作历史：\n{history_text or '（无）'}\n\n"
        f"执行器声明：{'已输出 done' if claimed_done else '未输出 done'}"
        f"{'，摘要：' + claimed_summary if claimed_summary else ''}\n"
        f"已用步数：{steps}/{max_steps}\n\n"
        "请对照最新截图判断任务是否真正完成，并只输出 JSON。"
    )


def watch_prompt(goal: str, diff: float) -> str:
    return (
        f"屏幕观察目标：{goal}\n"
        f"刚刚检测到屏幕发生显著变化（diff={diff:.3f}）。请观察最新截图："
        "若该变化与目标有关且需要处理，请执行必要动作；否则输出 say \"已注意到变化\" 后输出 done \"无需处理\"。"
    )
