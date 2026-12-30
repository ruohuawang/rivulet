"""rivulet 统一入口 — 实时/主动型个人智能体（CLI / Stream CUA 双模式 + 电子桌宠）。

用法::

    rivulet init                           # 交互式写入用户配置（API Key 等）
    rivulet doctor [--ping]                # 环境自检
    rivulet config path|show|get|set ...   # 查看 / 修改配置
    rivulet cli [--plain] [任务]           # CLI 模式：Textual TUI 或纯文本无头
    rivulet stream [任务] [--serve]        # Stream CUA 模式：实时屏幕流 + 流式动作 DSL
    rivulet desktop [--task ...]           # 桌面悬浮小机器人（点击下任务）
    rivulet                                # 兼容旧用法：CLI 交互模式（Textual TUI）
    rivulet "写一份报告"                    # 兼容旧用法：CLI 单次任务（TUI）

也可以 ``python -m rivulet ...`` 运行。
"""
from __future__ import annotations

import argparse
import sys

_EPILOG = """示例:
  rivulet init                                          # 首次使用：写入 API Key
  rivulet doctor --ping                                 # 自检并测试模型连通性
  rivulet cli "把 input/销售数据.xlsx 汇总成 output/报告.docx"
  rivulet cli --plain "解释 rivulet/core.py 的 AgentLoop" > answer.md
  rivulet stream "打开记事本，输入 hello world 并保存"
  rivulet stream --serve --port 8790                    # 启动本地 HTTP/SSE 服务 + 看板
  rivulet stream --mock "演示任务"                       # 离线 Mock + DryRun 全链路自测
  rivulet desktop --task "帮我整理桌面"                   # 启动机器人并立即派发任务
  rivulet desktop --install-shortcut                    # 创建桌面快捷方式
"""

_SUBCOMMANDS = ("init", "doctor", "config", "knowledge", "canvas", "cli", "stream", "desktop", "-h", "--help")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="rivulet",
        description="rivulet — persistent realtime intelligence：CLI（命令/文件/办公） + Stream CUA（实时屏幕流式操控） + 电子桌宠",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_EPILOG,
    )
    sub = p.add_subparsers(dest="command", metavar="{init,doctor,config,knowledge,canvas,cli,stream,desktop}")

    sub.add_parser("knowledge", help="管理本地记忆与知识库")
    sub.add_parser("canvas", help="安装或检查本地画布资源")

    # ── 初始化 / 自检 ───────────────────────────────────────────
    pi = sub.add_parser("init", help="初始化用户配置（交互式写入 API Key / Base URL / 模型）")
    pi.add_argument("--provider", choices=["deepseek", "openai", "mimo", "custom"], default=None,
                    help="模型服务商预设（默认 deepseek）")
    pi.add_argument("--api-key", default=None, help="API Key（不填则交互式隐藏输入，或走 RIVULET_API_KEY）")
    pi.add_argument("--base-url", default=None, help="OpenAI 兼容端点 Base URL")
    pi.add_argument("--model", default=None, help="模型名，如 deepseek-chat")
    pi.add_argument("--alias", default=None, help="模型代号（写入 llm.model，默认同 provider）")
    pi.add_argument("--config", default=None, help="写入指定配置文件路径（默认用户配置目录）")
    pi.add_argument("--non-interactive", action="store_true", help="不询问，按参数直接写入")
    pi.add_argument("--force", action="store_true", help="覆盖已有字段")

    pd_ = sub.add_parser("doctor", help="环境自检：配置 / 模型 / 工作区 / 依赖 / 可选连通性探测")
    pd_.add_argument("--ping", action="store_true", help="额外向模型端点发一次最小请求验证连通性")
    pd_.add_argument("--timeout", type=float, default=15.0, help="--ping 超时秒数（默认 15）")
    pd_.add_argument("--json", action="store_true", help="输出 JSON")

    pcfg = sub.add_parser("config", help="配置管理：path / show / get / set")
    csub = pcfg.add_subparsers(dest="config_action", metavar="{path,show,get,set}")
    csub.add_parser("path", help="打印配置路径与来源、工作区路径")
    cs = csub.add_parser("show", help="显示配置（密钥脱敏）")
    cs.add_argument("--json", action="store_true", help="输出 JSON")
    cg = csub.add_parser("get", help="读取单个字段（点号路径）")
    cg.add_argument("key")
    cset = csub.add_parser("set", help="写入单个字段（点号路径，不存在自动新增）")
    cset.add_argument("key")
    cset.add_argument("value", nargs="+")

    # ── CLI 模式 ────────────────────────────────────────────────
    pc = sub.add_parser("cli", help="CLI 模式（默认 Textual TUI；--plain 为纯文本无头）")
    pc.add_argument("query", nargs="*", help="单次任务（省略则进入交互）")
    pc.add_argument("--plain", action="store_true", help="不启动 TUI，纯文本流式输出（可管道）")
    pc.add_argument("--max-turns", type=int, default=None, help="单回合最大 ReAct 轮数")

    # ── Stream CUA 模式 ─────────────────────────────────────────
    ps = sub.add_parser("stream", help="Stream CUA 模式：实时屏幕流 + 流式动作 DSL + 快慢双循环")
    ps.add_argument("task", nargs="*", help="单次任务（省略则进入 cua> 交互）")
    ps.add_argument("--serve", action="store_true", help="启动本地 HTTP/SSE 服务（默认 127.0.0.1:8790）")
    ps.add_argument("--host", default=None, help="服务监听地址（默认取 config.stream.server.host）")
    ps.add_argument("--port", type=int, default=None, help="服务端口（默认取 config.stream.server.port）")
    ps.add_argument("--mock", action="store_true", help="离线演示：MockStreamLLM + DryRun（不访问网络/不操作桌面）")
    ps.add_argument("--dry-run", action="store_true", help="使用真实模型，但桌面动作只记录不执行")
    ps.add_argument("--max-steps", type=int, default=None, help="单任务最大快循环步数")
    ps.add_argument("--max-edge", type=int, default=None, help="模型帧长边像素上限")
    ps.add_argument("--background-window", type=lambda value: int(value, 0), default=None,
                    help="使用指定 HWND 的后台窗口输入，支持十进制或十六进制")
    ps.add_argument("--list-windows", action="store_true", help="列出可选择的 Windows 窗口")
    ps.add_argument("--no-reflect", action="store_true", help="关闭慢思考验证（纯快循环）")
    ps.add_argument("--no-watch", action="store_true", help="关闭后台屏幕观察线程")
    ps.add_argument("--no-save", action="store_true", help="不把屏幕帧落盘")
    ps.add_argument("--no-repl", action="store_true", help="配合 --serve：只跑服务，不进入 cua> 交互")
    ps.add_argument("-v", "--verbose", action="store_true", help="输出状态/帧等详细事件")

    # ── 电子桌宠 ──────────────────────────────────────────────
    pd = sub.add_parser("desktop", help="打开桌面对话窗口和桌面助手")
    pd.add_argument("--backend", "--mode", dest="backend", choices=["auto", "cli", "stream"], default="auto",
                    help="任务路由：auto 自动判断 / cli / stream（默认 auto）")
    pd.add_argument("--task", default="", help="启动后立即派发的任务")
    pd.add_argument("--show-chat", action="store_true", help="兼容旧参数，启动时默认打开对话窗口")
    pd.add_argument("--dry-run", action="store_true", help="Stream 后端干跑（不操作真实桌面）")
    pd.add_argument("--install-shortcut", action="store_true", help="在桌面创建快捷方式后退出")
    pd.add_argument("--qt", action="store_true", help="强制使用 V2 PySide6 正式桌面界面（连接/启动独立 daemon）")
    pd.add_argument("--legacy", action="store_true", help="兼容旧命令行参数：转发到 Qt 入口（卡通桌宠已废弃）")
    pd.add_argument("--hotkey", default="ctrl+space", help="全局唤起快捷键（默认 ctrl+space）")
    pd.add_argument("--daemon-workspace", default=None, help="daemon 工作区目录（默认 RIVULET_WORKSPACE 或 ~/rivulet-workspace）")
    pd.add_argument("--daemon-shutdown", action="store_true", help="显式停止后台 daemon（走 D01 关闭语义）")
    return p


def _run_tui(query: str = "") -> int:
    """原有 CLI 交互模式（Textual TUI）；无子命令时保持向后兼容。"""
    import rivulet.cli as tui
    cfg = tui.load_cfg()
    if not cfg and query:
        print("错误: 未找到配置文件（运行 rivulet init 初始化）")
        return 1
    agent = tui.build_agent(cfg)
    tui.set_ask_callback(tui.tui_ask_cb)
    app = tui.RivuletTUI(agent=agent, one_shot_query=query)
    app.run()
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    # 兼容旧用法：无参数 → TUI；首参不是子命令也不是选项 → 视为 TUI 单次任务
    if not argv:
        return _run_tui("")
    first = argv[0]
    if first == "knowledge":
        from rivulet.knowledge import main as knowledge_main
        return knowledge_main(argv[1:])
    if first == "canvas":
        from rivulet.canvas.manager import main as canvas_main
        return canvas_main(argv[1:])
    if first not in _SUBCOMMANDS and not first.startswith("-"):
        return _run_tui(" ".join(argv))

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 0

    if args.command == "init":
        from rivulet.commands import cmd_init
        return cmd_init(args)

    if args.command == "doctor":
        from rivulet.commands import cmd_doctor
        return cmd_doctor(args)

    if args.command == "config":
        from rivulet.commands import cmd_config
        return cmd_config(args)

    if args.command == "cli":
        query = " ".join(args.query).strip()
        if args.plain:
            from rivulet.plain import run_plain
            return run_plain(query, max_turns=args.max_turns)
        return _run_tui(query)

    if args.command == "stream":
        args.task = " ".join(args.task).strip() or None
        from rivulet.stream.console import run_console
        return run_console(args)

    if args.command == "desktop":
        if args.install_shortcut:
            from rivulet.desktop.shortcut import install_shortcut
            lnk = install_shortcut()
            print(f"[desktop] 已创建桌面快捷方式: {lnk}")
            print("[desktop] 双击桌面上的「Rivulet」即可启动 Organic Flow Qt 角色（pythonw 无控制台窗口）")
            return 0
        # Organic Flow 合同：默认统一为 Qt AmbientWindow；--legacy 与旧开关仅作兼容转发，
        # 不再默认回落到卡通 Tk RobotPet。生产默认走正式 daemon 模式（D05）。
        from rivulet.desktop.app import qt_available, qt_enabled
        if args.legacy or not qt_enabled():
            print("[desktop] 提示：旧 Tk 电子桌宠入口已废弃，兼容转发到 Qt AmbientWindow。", file=sys.stderr)
        if not qt_available():
            print("[desktop] PySide6 未安装；请安装桌面依赖：pip install -e '.[desktop]'", file=sys.stderr)
            return 2
        from rivulet.desktop.app import main as qt_main
        from rivulet.desktop.daemon_bridge import DaemonConnector
        connector = DaemonConnector(workspace=args.daemon_workspace)
        return qt_main(hotkey=args.hotkey, daemon_mode=True,
                       daemon_connector=connector,
                       daemon_shutdown=args.daemon_shutdown,
                       **({"show_chat": True} if not args.daemon_shutdown else {}))

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
