"""rivulet CLI — Textual TUI 版本"""
import asyncio, io, json, os, sys, threading, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 已知命令根词 — 仅这些才触发命令模式，其他 / 开头文本（如路径）正常传给 agent
_COMMAND_ROOTS = {
    "quit", "exit", "help", "reset", "compact", "memory", "mode",
    "model", "skill", "config", "copy", "export", "break", "vision",
    # 以下由 core.py Agent.run() 处理
    "loop", "plan", "build", "undo", "audit", "goal",
}

from textual.app import App, ComposeResult
from textual.widgets import Header, Input, RichLog, Markdown, Static
from textual.containers import VerticalScroll
from rich.text import Text
from rich.panel import Panel
from rich.markdown import Markdown as RichMarkdown
from rich import box

from rivulet.core import (
    LLMConfig, Agent, MemoryStore,
    set_ask_callback, _display_options, _parse_ask_input,
    ensure_workspace_dirs, WORKSPACE_ROOT, event_bus, PhaseChangeEvent,
    BeforeToolCallEvent,
)

# ── 配置 / 工厂（共享层，不依赖 Textual 的其他模式也复用） ──────────────
from rivulet.conf import (
    load_cfg, _infer_type, config_path, _config_set, build_llm,
    _cfg_mode, _model_target_alias, _is_secret_key, _cfg_public,
    build_inner_llm_cfg,
)
from rivulet.factory import build_agent


# ── 线程安全的 ask 回调（TUI ↔ 线程通信） ────────────────────────────

_ask_lock = threading.Lock()
_ask_events: dict[int, threading.Event] = {}
_ask_pending: dict[int, dict] = {}

def tui_ask_cb(question, options):
    """在 agent 线程中调用的 ask_user 回调"""
    app = RivuletTUI._instance
    if not app:
        print(f"\n{'─'*60}\n  {question}")
        _display_options(options, print)
        print(f"{'─'*60}")
        try: return _parse_ask_input(input("  > ").strip(), options)
        except: return "(中断)"

    import time as _t
    req_id = int(_t.time() * 1000000) % (2**31)
    ev = threading.Event()
    with _ask_lock:
        _ask_events[req_id] = ev
        _ask_pending[req_id] = {"question": question, "options": list(options), "answer": None}

    # 调度到 TUI 线程显示
    app.call_from_thread(app._show_ask_prompt, req_id)
    # 等待用户输入
    ev.wait()
    with _ask_lock:
        result = _ask_pending.get(req_id, {}).get("answer", "(中断)")
        _ask_events.pop(req_id, None)
        _ask_pending.pop(req_id, None)
    return result

# ── 流式渲染治理（性能：防长回答/大代码块冻结 UI 线程）─────────────────
# rich 的 Markdown 渲染成本随文本线性增长，python 代码块语法高亮尤其昂贵
# （实测 40KB 代码 ≈ 560ms/次渲染）；而 _flush_content 每 200ms 对全部累积
# 文本做一次全量重渲染 → 长回答必须流中分块归档，把单次渲染成本封顶。

_STREAM_CHUNK_CHARS = 8000    # 累积文本超过该值且代码块外有切点 → 流中归档一段
_STREAM_TEXT_FALLBACK = 12000  # 单代码块超长 / 无切点文本超过该值 → 纯文本渲染降级
_STREAM_TEXT_HARD = 48000      # 任何超过该值的文本一律纯文本（防线性渲染失控）


def _md_fence_open(text: str) -> bool:
    """文本当前是否处于未闭合 ``` 代码围栏内（奇偶计数近似检测）。"""
    return text.count("```") % 2 == 1


def _find_chunk_cut(content: str, budget: int) -> int:
    """在代码块外找流式分块切点：归档 content[:cut]，保留 content[cut:]。

    切点必须是"非代码、非 fence 行"的行首且归档长度 ≤ budget；找不到合适
    切点（如整个累积区都在代码块内）返回 -1，由调用方走渲染降级。"""
    if len(content) <= budget:
        return -1
    lines = content.split("\n")
    starts = []
    off = 0
    for ln in lines:
        starts.append(off)
        off += len(ln) + 1
    in_code = False
    cands = []
    for i, ln in enumerate(lines):
        if ln.strip().startswith("```"):
            in_code = not in_code
            continue
        if not in_code and ln.strip():
            cands.append(i)
    pick = None
    for i in cands:
        if starts[i] > 2000 and starts[i] <= budget:
            pick = i
    if pick is None:
        return -1
    return starts[pick]


# ── Textual TUI ──────────────────────────────────────────────────────

class RivuletTUI(App):
    """rivulet Textual TUI — 通用智能体"""

    _instance = None

    CSS = """
    Screen {
        background: $surface;
    }

    #conversation-view {
        height: 1fr;
        min-height: 5;
        border: none;
        overflow-y: auto;
    }

    #status-bar {
        height: 1;
        background: $primary 20%;
        color: $text;
        padding: 0 1;
    }

    #input {
        dock: bottom;
        margin: 0 1 1 1;
    }

    Static#stream-content {
        padding: 0 1;
        margin: 0 0 1 0;
    }

    RichLog#conversation {
        padding: 0 1;
    }
    """

    TITLE = "rivulet"
    SUB_TITLE = "通用智能体框架"

    def __init__(self, agent, one_shot_query=""):
        super().__init__()
        self.agent = agent
        self.one_shot_query = one_shot_query
        self._content_acc: list[str] = []
        self._archived: list[str] = []  # 已归档为绿色框的助手消息（供 /copy /export）
        self._flush_timer = None
        self._flushing = False
        self._agent_running = False
        self._ask_active = False
        self._current_req_id: int | None = None
        RivuletTUI._instance = self

    def compose(self):
        yield Header(show_clock=True)
        yield Static(id="status-bar")
        with VerticalScroll(id="conversation-view", can_focus=True):
            yield RichLog(id="conversation", markup=True, highlight=True)
            yield Static(id="stream-content")
        yield Input(id="input", placeholder="输入消息或命令...")

    def on_mount(self):
        set_ask_callback(tui_ask_cb)

        if self.one_shot_query:
            self.query_one("#input").display = False
            self._start_agent_run(self.one_shot_query)
        else:
            static_w = self.query_one("#stream-content", Static)
            static_w.update(
                RichMarkdown("# rivulet\n\n"
                f"模型: `{self.agent.current_model_label}`\n\n"
                "输入消息开始对话，输入 `/help` 查看命令")
            )
            # 禁止鼠标交互避免竞态
            static_w.can_focus = False

    # ── 输入处理 ──

    async def on_input_submitted(self, event: Input.Submitted):
        text = event.value.strip()
        self.query_one("#input").clear()

        # ask 回复模式
        if self._ask_active and self._current_req_id is not None:
            answer = _parse_ask_input(text, _ask_pending.get(self._current_req_id, {}).get("options", []))
            with _ask_lock:
                if self._current_req_id in _ask_pending:
                    _ask_pending[self._current_req_id]["answer"] = answer
                ev = _ask_events.get(self._current_req_id)
            if ev:
                ev.set()
            self._ask_active = False
            self._current_req_id = None
            iw = self.query_one("#input", Input)
            iw.placeholder = "输入消息或命令..."
            return

        if not text:
            return

        if text.startswith("/"):
            cmd_root = text[1:].split(maxsplit=1)[0].lower()
            if cmd_root in _COMMAND_ROOTS:
                await self._handle_command(text)
                return
            # /开头但不是已知命令（如路径），继续传给 agent

        if self._agent_running:
            # 运行中输入通道（steer）：不再拒收——文本入队，由 core 在
            # 当前 react 轮工具执行完毕后、下一轮模型调用前注入对话。
            # （ask 弹窗时上述分支已接管输入；此处只处理普通消息。）
            if not self.agent.steer(text):
                log = self.query_one("#conversation", RichLog)
                log.write(Text("  ↳ 消息为空，未入队", style="dim yellow"))
                return
            self._show_user_message(text)  # 蓝色 You 面板回显 + 写入 history
            log = self.query_one("#conversation", RichLog)
            log.write(Text("  ↳ 已入队：将在当前工具轮结束后注入", style="dim cyan"))
            return

        self._start_agent_run(text)

    # ── ask 对话框 ──

    def _show_ask_prompt(self, req_id: int):
        """在 TUI 中显示 ask_user 提示（从 agent 线程调度）"""
        with _ask_lock:
            info = _ask_pending.get(req_id)
        if not info:
            return
        # ★ 先归档当前流式思考为绿色 Assistant Panel，再显示 ask 面板：
        # 模型思考可能已塞满屏幕（仍在 stream 区流式渲染），若直接写 ask 面板，
        # 黄色框会被推高到视口上方，用户滚动到底部也看不到——必须先落框再提问。
        self._archive_streaming()
        log = self.query_one("#conversation", RichLog)
        buf = io.StringIO()
        buf.write(info["question"])
        _display_options(info["options"], lambda x: buf.write(f"\n{x}"))
        log.write(Panel(
            buf.getvalue().strip(),
            title="[yellow]询问用户[/yellow]",
            box=box.ROUNDED,
        ))

        self._ask_active = True
        self._current_req_id = req_id
        iw = self.query_one("#input", Input)
        iw.placeholder = "输入 A/B/C/D..."
        iw.focus()

        sv = self.query_one("#conversation-view", VerticalScroll)
        sv.scroll_end(animate=False)

    # ── 命令处理 ──

    async def _handle_command(self, text: str):
        log = self.query_one("#conversation", RichLog)
        parts = text[1:].split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1] if len(parts) > 1 else ""

        if cmd in ("quit", "exit"):
            self.exit()

        elif cmd == "help":
            help_text = (
                "  /compact          手动压缩上下文\n"
                "  /copy             复制最后一条助手消息到剪贴板\n"
                "  /export           导出当前会话为 Markdown 文件（rivulet/output/）\n"
                "  /break            打断当前对话（不退出，可继续输入）\n"
                "  运行中输入          实时插入请求（当前工具轮结束后生效）\n"
                "  /loop <mode>      循环模式 (turn/goal/active/off)\n"
                "  /skill <name>     加载 Skill\n"
                "  /skill list       列出\n"
                "  /config list      列出配置（密钥脱敏）\n"
                "  /config show [key]  展示全部/单个配置字段（api key 除外）\n"
                "  /config get <key>  获取配置字段（密钥脱敏）\n"
                "  /config set <k> <v>  修改配置字段（不存在自动新增）\n"
                "  /model            展示全部可用模型与当前模型\n"
                "  /config set llm.mode default|inner  切换模型区\n"
                "  /config set llm.model <代号>      切换当前模型\n"
                "  /vision on|off    开启/关闭桌面操作（视觉 TUI，需 rivulet[vision]）\n"
                "  /memory           查看记忆\n"
                "  /reset            重置\n"
                "  /mode             当前模式\n"
                "  /help             帮助\n"
                "  /quit             退出"
            )
            log.write(Panel(help_text, title="[cyan]命令[/cyan]", box=box.ROUNDED))

        elif cmd == "reset":
            if self._agent_running:
                log.write(Text("  [agent 正在运行中，请先 /break 或等待完成后重置]",
                               style="dim yellow"))
            else:
                self.agent.reset()
                from rivulet.core import DEFAULT_SYSTEM_PROMPT
                self.agent.system_prompt = self.agent.loop.system_prompt = DEFAULT_SYSTEM_PROMPT
                self._archived = []
                log.write(Text("  已重置", style="bold green"))
                static_w = self.query_one("#stream-content", Static)
                static_w.update("")

        elif cmd == "compact":
            if self._agent_running:
                log.write(Text("  [agent 正在运行中，请先 /break 或等待完成后压缩]",
                               style="dim yellow"))
            else:
                before = len(self.agent.messages)
                ratio = self.agent._estimate_usage()
                self.agent.compact()
                after = len(self.agent.messages)
                log.write(Text(
                    f"  手动压缩完成: {before}条→{after}条, "
                    f"{ratio*100:.0f}%→{self.agent._estimate_usage()*100:.0f}%",
                    style="green",
                ))

        elif cmd == "copy":
            # 复制最后一条助手消息（优先已归档的绿色框，其次当前流式内容）
            last = self._archived[-1] if self._archived else "".join(self._content_acc).strip()
            if not last:
                log.write(Text("  暂无可复制的内容（还没有助手回复）", style="dim"))
            elif self._copy_to_clipboard(last):
                log.write(Text(f"  已复制最后一条助手消息（{len(last)} 字符）", style="bold green"))
            else:
                log.write(Text("  复制失败：当前终端/系统不支持剪贴板", style="bold red"))

        elif cmd == "break":
            # 打断当前对话：agent 线程在循环/流式边界收尾，不退出 TUI
            if self._agent_running:
                self.agent.request_interrupt()
                log.write(Text("  已请求打断，等待当前步骤结束...", style="bold yellow"))
            else:
                log.write(Text("  当前没有正在运行的对话", style="dim"))

        elif cmd == "export":
            try:
                p = self._export_session()
                log.write(Text(f"  已导出会话 → {p}", style="bold green"))
            except Exception as e:
                log.write(Text(f"  导出失败: {e}", style="bold red"))

        elif cmd == "memory":
            log.write(str(self.agent.memory.list_all()))

        elif cmd == "mode":
            parts = [f"LLM: {self.agent.current_model_label}"]
            log.write(Text(f"  [{', '.join(parts)}]", style="dim"))

        elif cmd == "model":
            # v2.2: /model 仅展示（合并原 list）——当前模型与全部可用模型；
            # 切换语义统一收敛到 /config set llm.mode / llm.model。
            mode = self.agent.current_mode
            cur_alias = (self.agent.llm_inner_alias if mode == "inner" else
                         self.agent.llm_outer_alias or "")
            lines = [
                f"当前: {self.agent.current_model_label}",
                f"切换模型区: /config set llm.mode default|inner"
                f"（当前 llm.mode={mode}）",
                f"切换模型: /config set llm.model <代号>",
                "",
            ]
            default_on = mode == "default"
            lines.append("默认模型 (llm.models):" + ("  [当前区]" if default_on else ""))
            for m in self.agent.list_outer_models():
                mark = "  ◀ 当前" if default_on and m["alias"] == cur_alias else ""
                lines.append(f"  {m['alias']} -> {m['model_name']}{mark}")
            lines.append("")
            inner_on = mode == "inner"
            lines.append("内网模型 (llm-inner.models):" + ("  [当前区]" if inner_on else ""))
            for m in self.agent.list_inner_models():
                tok = " [token]" if m["token"] else ""
                mark = "  ◀ 当前" if inner_on and m["alias"] == cur_alias else ""
                lines.append(f"  {m['alias']} -> {m['model_name']}{tok}{mark}")
            log.write("\n".join(lines))

        elif cmd == "skill":
            from rivulet.skill_loader import discover_skills, legacy_skill_path
            skills_dir = WORKSPACE_ROOT / "skill"
            if arg == "list" or not arg:
                local = discover_skills()
                names = [f"{s.name} — {s.description}" for s in local.values()]
                if skills_dir.exists():
                    for y in sorted(skills_dir.glob("*.yaml")):
                        try:
                            legacy_skill_path(y.stem, skills_dir)
                        except (OSError, ValueError):
                            continue
                        if y.stem.casefold() not in local:
                            names.append(y.stem)
                log.write(Text("\n".join(f"  - {name}" for name in names) if names else "  无 Skill"))
            else:
                if self._agent_running:
                    log.write(Text("  [agent 正在运行中，请先 /break 或等待完成后加载 Skill]",
                                   style="dim yellow"))
                else:
                    try:
                        if arg.casefold() in discover_skills():
                            self.agent.load_local_skill(arg)
                        else:
                            self.agent.load_skill(legacy_skill_path(arg, skills_dir))
                        self.agent.reset()
                        log.write(Text(f"  已加载 Skill: {arg}", style="bold green"))
                    except Exception as e:
                        log.write(Text(f"  加载失败: {e}", style="bold red"))

        elif cmd == "config":
            parts = arg.split(maxsplit=1)
            sub = parts[0].lower() if parts else ""
            sub_arg = parts[1] if len(parts) > 1 else ""
            import yaml
            if not sub or sub == "list" or (sub == "show" and not sub_arg):
                # list / show 无参：全量展示。统一经 _cfg_public 脱敏——
                # 任何 api key（api_key/api-key/Authorization 等非空值）不展示。
                cfg = yaml.safe_load(config_path().read_text(encoding="utf-8")) or {}
                log.write(Panel(
                    yaml.safe_dump(_cfg_public(cfg), default_flow_style=False, allow_unicode=True, sort_keys=False),
                    title="[cyan]配置（api key 已脱敏）[/cyan]",
                    box=box.ROUNDED,
                ))
            elif sub in ("get", "show"):
                if not sub_arg:
                    log.write(Text("  用法: /config get|show <key>", style="red"))
                else:
                    cfg = yaml.safe_load(config_path().read_text(encoding="utf-8")) or {}
                    parts_key = sub_arg.split(".")
                    d = cfg
                    for part in parts_key:
                        if isinstance(d, dict) and part in d:
                            d = d[part]
                        else:
                            d = None
                            break
                    if d is None:
                        log.write(Text(f"  字段未找到: {sub_arg}", style="red"))
                    else:
                        log.write(Text(f"  {sub_arg} = {json.dumps(_cfg_public(d), ensure_ascii=False)}", style="green"))
            elif sub == "set":
                sp = sub_arg.split(maxsplit=1)
                if len(sp) < 2:
                    log.write(Text("  用法: /config set <key> <value>", style="red"))
                elif self._agent_running:
                    log.write(Text("  [agent 正在运行中，请先 /break 或等待完成后修改配置]",
                                   style="dim yellow"))
                else:
                    key, val = sp[0], sp[1]
                    try:
                        if key in ("llm.mode", "llm.model"):
                            # 模型区/当前模型热切换：校验→落盘→原地 set_llm_mode，
                            # 会话上下文保留（不同于其它键的重建 agent 生效）。
                            cfg_now = yaml.safe_load(config_path().read_text(encoding="utf-8")) or {}
                            if key == "llm.mode":
                                mode, alias = _model_target_alias(cfg_now, val)
                            else:
                                mode, alias = _model_target_alias(cfg_now, _cfg_mode(cfg_now), val)
                            _config_set(key, val)
                            if alias != (cfg_now.get("llm", {}) or {}).get("model"):
                                _config_set("llm.model", alias)
                            self.agent.set_llm_mode(mode, alias)
                            log.write(Text(
                                f"  已设置 {key} = {val}（热应用，会话保留）\n"
                                f"  当前: {mode}/{alias}",
                                style="bold green"))
                            self._update_status_bar("就绪")
                        else:
                            new_cfg = _config_set(key, val)
                            # 重建 agent：先退订旧实例的审批监听（shutdown），
                            # 否则 event_bus 上累积过期 handler，新旧 agent 同时弹审批窗。
                            # （代价：messages/undo/历史上下文随旧实例销毁清空。）
                            self.agent.shutdown()
                            self.agent = build_agent(new_cfg)
                            set_ask_callback(tui_ask_cb)
                            log.write(Text(f"  已设置 {key} = {val}（重启 agent 生效，会话已清空）", style="bold green"))
                    except Exception as e:
                        log.write(Text(f"  设置失败: {e}", style="bold red"))
            elif sub == "reset":
                log.write(Text("  用法: 请直接编辑 config.yaml 后重启", style="dim"))
            else:
                log.write(Text(f"  未知子命令: /config {sub}", style="red"))
        elif cmd == "vision":
            # 桌面操作开关（默认关闭；/vision on 注册 17 个工具）。
            # 切换采用原地注册/注销而非重建 agent——重建会清空会话上下文
            # （messages/undo/历史全丢），且旧实例审批监听退订不干净
            sub = arg.split()[0] if arg else ""
            try:
                from rivulet.vision import TOOL_NAMES, is_available
            except ImportError:
                TOOL_NAMES, is_available = [], lambda: (False, ["rivulet.vision"])
            if sub == "on":
                if self._agent_running:
                    log.write(Text("  [agent 正在运行中，请先 /break 或等待完成后开启 vision]",
                                   style="dim yellow"))
                else:
                    ok, missing = is_available()
                    if not ok:
                        # 依赖缺失：不落盘 enabled，避免下次启动仍尝试注册并报错
                        log.write(Text(
                            f"  无法开启：vision 依赖缺失 {missing}（pip install rivulet[vision]）",
                            style="bold red"))
                    else:
                        from rivulet.vision import register_vision_tools
                        new_cfg = _config_set("vision.enabled", True)
                        names = register_vision_tools(self.agent, new_cfg)
                        log.write(Text(
                            f"  已开启 vision，注册工具: {', '.join(names)}\n"
                            "  截图目录: rivulet/screenshots/（时间戳文件名）", style="bold green"))
            elif sub == "off":
                if self._agent_running:
                    log.write(Text("  [agent 正在运行中，请先 /break 或等待完成后关闭 vision]",
                                   style="dim yellow"))
                else:
                    from rivulet.vision import unregister_vision_tools
                    new_cfg = _config_set("vision.enabled", False)
                    unregister_vision_tools(self.agent)
                    log.write(Text("  已关闭 vision（工具已移除，会话上下文保留）", style="bold green"))
            else:
                import yaml
                cfg = yaml.safe_load(config_path().read_text(encoding="utf-8")) or {}
                v = cfg.get("vision", {}) or {}
                ok, missing = is_available()
                lines = [
                    f"enabled: {v.get('enabled', False)}",
                    f"依赖: {'齐全' if ok else '缺失 ' + str(missing)}",
                    f"截图目录: {v.get('screenshots_dir') or 'rivulet/screenshots/'}",
                    f"工具: {', '.join(TOOL_NAMES)}" if v.get("enabled") else "工具: （未注册，/vision on 开启）",
                    "用法: /vision on | off",
                ]
                log.write("\n".join(lines))
        else:
            # 这些命令由 core.py 处理（loop/plan/build/undo/audit/goal），交给 agent。
            # agent 运行中不可执行（loop.run 有忙锁、双线程并发改 messages 有竞态）：
            # 按 run 中命令语义提示先 /break，与 reset/compact 等守卫一致
            if self._agent_running:
                log.write(Text("  [agent 正在运行中，请先 /break 或等待完成后使用该命令；"
                               "想补充指示可直接输入普通消息]", style="dim yellow"))
            else:
                self._start_agent_run(text)

        sv = self.query_one("#conversation-view", VerticalScroll)
        sv.scroll_end(animate=False)

    # ── Agent 执行 ──

    def _show_user_message(self, text: str):
        """把一条用户消息显示为蓝色 You 面板并写入 history。

        普通输入（_start_agent_run）与运行中 steer 注入共用：保证 UI 面板与
        history 流水一致。"""
        log = self.query_one("#conversation", RichLog)
        log.write(Panel(
            text,
            title="[bold white on blue] You [/bold white on blue]",
            title_align="right",
            border_style="blue",
            box=box.ROUNDED,
            padding=(0, 1),
        ))
        self._write_to_history("user", text)
        try:
            sv = self.query_one("#conversation-view", VerticalScroll)
            sv.scroll_end(animate=False)
        except Exception:
            pass

    def _start_agent_run(self, query: str):
        self._agent_running = True
        self._content_acc = []
        self._update_status_bar("运行中...")

        # 添加用户消息到 conversation（全宽右对齐）
        self._show_user_message(query)

        # 清空 stream-content 准备流式输出
        static_widget = self.query_one("#stream-content", Static)
        static_widget.update("")

        def on_phase(ev):
            try:
                if ev.to_phase == "retry":
                    self.call_from_thread(self._log_status, f"  [retry] {ev.reason}")
                elif ev.to_phase == "compaction":
                    self.call_from_thread(self._log_status, "  [compact] 压缩上下文...")
            except (asyncio.CancelledError, RuntimeError):
                pass

        event_bus.subscribe(PhaseChangeEvent, on_phase)

        thread = threading.Thread(
            target=self._run_agent,
            args=(query, on_phase),
            daemon=True,
            name="agent-run",
        )
        thread.start()

    def _run_agent(self, query: str, phase_listener):
        try:
            def on_token(t):
                self._content_acc.append(t)

            def on_tool(name, args, result):
                args_preview = json.dumps(args, ensure_ascii=False)[:200]
                result_preview = str(result)[:100].replace("\n", "\\n")
                try:
                    self.call_from_thread(self._show_tool, name, args_preview, result_preview)
                except (asyncio.CancelledError, RuntimeError):
                    pass

            self.agent.on_token = on_token
            self.agent.loop.on_token = on_token
            self.agent.tools.on_tool_call = on_tool

            try:
                self.call_from_thread(self._start_flush)
            except (asyncio.CancelledError, RuntimeError):
                return

            result = self.agent.run(query, stream=True)

            if getattr(result, "stop_reason", "") == "interrupted":
                try:
                    self.call_from_thread(self._log_status, "  [break] 对话已打断，可继续输入")
                except (asyncio.CancelledError, RuntimeError):
                    pass

            try:
                self.call_from_thread(self._finalize, result)
            except (asyncio.CancelledError, RuntimeError):
                pass

        finally:
            event_bus.unsubscribe(PhaseChangeEvent, phase_listener)
            self.agent.on_token = None
            self.agent.loop.on_token = None
            self.agent.tools.on_tool_call = None
            self._agent_running = False
            try:
                self.call_from_thread(self._update_status_bar, "就绪")
            except (asyncio.CancelledError, RuntimeError):
                pass

    def _update_status_bar(self, status: str):
        try:
            bar = self.query_one("#status-bar", Static)
            # 第二行状态栏：模型 | 状态 | token 计数（↑输入 ↓输出，来自 LLM usage）
            t_in = getattr(self.agent, "token_in", 0) or 0
            t_out = getattr(self.agent, "token_out", 0) or 0
            usage = f"  |  ↑{t_in:,} ↓{t_out:,}" if (t_in or t_out) else ""
            bar.update(f"  {self.agent.current_model_label}  |  {status}{usage}")
        except:
            pass

    def _log_status(self, msg: str):
        log = self.query_one("#conversation", RichLog)
        log.write(Text(msg, style="dim"))

    def _write_to_history(self, role: str, content: str):
        """实时写入一条消息到历史文件"""
        sid = self.agent.session_id
        if not sid:
            return
        import time as _t
        history_path = WORKSPACE_ROOT / "history" / f"{sid}.md"
        history_path.parent.mkdir(parents=True, exist_ok=True)
        ts = _t.strftime("%Y-%m-%d %H:%M:%S")
        label = {"user": "用户", "assistant": "助手", "toolcall": "工具调用"}.get(role, role)
        with open(history_path, "a", encoding="utf-8") as f:
            f.write(f"\n## {label} @ {ts}\n\n{content}\n")

    # ── 流式 Markdown 刷新 ──

    def _start_flush(self):
        self._flush_timer = self.set_interval(0.2, self._flush_content)

    def _stream_renderable(self, content: str):
        """流式内容渲染决策：超长/超长代码文本降级为纯 Text（语法高亮渲染
        40KB python 代码实测约 560ms/次，会冻结 UI 线程）；常规内容走 Markdown。"""
        if len(content) >= _STREAM_TEXT_FALLBACK and "```" in content:
            return Text(content)
        if len(content) >= _STREAM_TEXT_HARD:
            return Text(content)
        return RichMarkdown(content)

    def _archive_panel(self, content: str):
        """把一段已完成文本渲染为绿色 Assistant Panel（写历史 + 记录 archived）。"""
        log = self.query_one("#conversation", RichLog)
        log.write(Panel(
            self._stream_renderable(content),
            title="[bold white on green] Assistant [/bold white on green]",
            title_align="left",
            border_style="green",
            box=box.ROUNDED,
            padding=(0, 1),
        ))
        self._write_to_history("assistant", content)
        self._archived.append(content)

    def _maybe_chunk_stream(self):
        """流中分块：累积文本超阈值且代码块外存在切点时，归档前缀为
        Assistant Panel 并继续累积残余——单次渲染成本由此封顶，长回答
        不会让每 200ms 的全量重渲染随长度增长而冻结 UI。"""
        if not self._content_acc:
            return
        total = sum(len(s) for s in self._content_acc)
        if total < _STREAM_CHUNK_CHARS:
            return
        content = "".join(self._content_acc)
        cut = _find_chunk_cut(content, _STREAM_CHUNK_CHARS)
        if cut < 0:
            return  # 整个累积区在代码块内等：无可切点，交给渲染降级
        prefix, rest = content[:cut], content[cut:]
        if not rest.strip():
            return
        self._archive_panel(prefix)
        # 残余继续累积（去掉前导换行，避免面板间空行堆积）
        self._content_acc = [rest.lstrip("\n")]

    def _archive_streaming(self) -> str:
        """归档当前流式思考为绿色 Assistant Panel，并清空 stream 区。

        在 ask 提问、工具调用、一轮收尾前调用，保证每段思考都先落成
        绿色框再继续，后续面板（ask/工具调用）不会被长思考内容遮挡。
        返回归档内容（无内容返回空串）。
        """
        content = ""
        if self._content_acc:
            self._content_acc[-1] = self._content_acc[-1].rstrip("\n")
            content = "".join(self._content_acc).strip()
            if content:
                self._archive_panel(content)
            self._content_acc = []
        # 清理 streaming widget
        try:
            sw = self.query_one("#stream-content", Static)
            sw.update("")
        except Exception:
            pass
        return content

    # ── 剪贴板 / 导出 ──

    def _copy_to_clipboard(self, text: str) -> bool:
        """复制文本到系统剪贴板。

        优先级：Windows 桌面剪贴板（tkinter，可靠）→ Windows clip.exe →
        终端 OSC52（textual 原生，跨平台但依赖终端支持且无法确认结果）。
        """
        if not text:
            return False
        if sys.platform.startswith("win"):
            try:
                import tkinter as tk
                r = tk.Tk()
                r.withdraw()
                r.clipboard_clear()
                r.clipboard_append(text)
                r.update()
                r.destroy()
                return True
            except Exception:
                try:
                    import subprocess
                    p = subprocess.Popen(["clip"], stdin=subprocess.PIPE)
                    p.communicate(text.encode("utf-16-le", errors="replace") + b"\x00\x00")
                    return p.returncode == 0
                except Exception:
                    pass
        try:
            self.copy_to_clipboard(text)  # textual 8.x 原生（OSC52）
            return True
        except Exception:
            return False

    def _export_session(self) -> Path:
        """导出当前会话全部对话到 rivulet/output/，返回导出文件路径。"""
        out_dir = WORKSPACE_ROOT / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
        sid = self.agent.session_id or "unsaved"
        path = out_dir / f"对话导出-{sid}.md"
        lines = [f"# rivulet 对话导出（{sid}）", "",
                 f"导出时间: {time.strftime('%Y-%m-%d %H:%M:%S')}", ""]
        hist = None
        if self.agent.session_id:
            hist = WORKSPACE_ROOT / "history" / f"{sid}.md"
        if hist and hist.exists():
            lines.append(hist.read_text(encoding="utf-8"))
        else:
            lines.append("（暂无历史记录）")
        if self._archived:
            lines.append("")
            lines.append("## 未写入历史的消息")
            for i, c in enumerate(self._archived, 1):
                lines.append(f"\n### 消息 {i}\n\n{c}")
        path.write_text("\n".join(lines), encoding="utf-8")
        return path

    def _flush_content(self):
        if self._flushing or not self._content_acc:
            return
        self._flushing = True
        try:
            # 流中分块归档（渲染成本封顶的前提：先归档再渲染残余）
            self._maybe_chunk_stream()
            if not self._content_acc:
                return
            content = "".join(self._content_acc)
            static_widget = self.query_one("#stream-content", Static)
            if content:
                static_widget.update(self._stream_renderable(content))
        except Exception:
            pass
        finally:
            self._flushing = False

    # ── 工具调用显示 ──

    def _show_tool(self, name: str, args: str, result: str):
        """显示工具调用 — 归档当前思考为 Assistant Panel，工具结果为 Toolcall Panel"""
        log = self.query_one("#conversation", RichLog)

        # 1. 归档当前 streaming 思考为 Assistant Panel
        self._archive_streaming()

        # 2. 工具调用作为 Toolcall 角色
        log.write(Panel(
            f"**{name}**({args})",
            title="[bold white on yellow] Toolcall [/bold white on yellow]",
            title_align="left",
            border_style="yellow",
            box=box.ROUNDED,
            padding=(0, 1),
        ))

        # 4. 工具结果
        log.write(Panel(
            result,
            title="[bold white on yellow] Toolcall Result [/bold white on yellow]",
            title_align="left",
            border_style="yellow",
            box=box.ROUNDED,
            padding=(0, 1),
        ))
        self._write_to_history("toolcall", f"{name}({args})\n\nresult: {result}")

        sv = self.query_one("#conversation-view", VerticalScroll)
        sv.scroll_end(animate=False)

    # ── 执行完毕 ──

    def _finalize(self, result):
        """agent 执行完毕 — 归档剩余思考、清理"""
        if self._flush_timer:
            self._flush_timer.stop()
            self._flush_timer = None

        log = self.query_one("#conversation", RichLog)

        # 归档剩余的 streaming 内容
        self._archive_streaming()

        if result.failed:
            err = result.error[:300] if result.error else "未知错误"
            log.write(Text(f"  [error] {err}", style="bold red"))

        self._update_status_bar("就绪")

        sv = self.query_one("#conversation-view", VerticalScroll)
        sv.scroll_end(animate=False)

        # 一键模式（用 set_timer 避免重复触发）
        if self.one_shot_query:
            self.set_timer(3, self._exit_if_one_shot)

    def _exit_if_one_shot(self):
        self.exit()


# ── 运行入口 ─────────────────────────────────────────────────────────

def main():
    cfg = load_cfg()
    one_shot = len(sys.argv) > 1 and not sys.argv[1].startswith("-")
    query = " ".join(sys.argv[1:]) if one_shot else ""

    if not cfg and one_shot:
        print("错误: 未找到 config.yaml")
        sys.exit(1)
    if not cfg:
        pass

    agent = build_agent(cfg)
    set_ask_callback(tui_ask_cb)

    app = RivuletTUI(agent=agent, one_shot_query=query)
    app.run()


if __name__ == "__main__":
    main()
