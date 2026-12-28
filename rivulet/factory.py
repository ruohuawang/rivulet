"""rivulet 智能体工厂 — 从配置构建 CLI 模式的 Agent（不依赖 Textual）。

CLI 模式（TUI / --plain）、电子桌宠的 CLI 后端共用此工厂。
Stream CUA 模式不走这里（由 rivulet.stream.runtime 直接管理视觉流式循环）。
"""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path

from rivulet.conf import (
    load_cfg, build_llm, build_inner_llm_cfg, _cfg_mode, _model_target_alias,
)
from rivulet.core import Agent, MemoryStore


def build_agent(cfg: dict | None = None, *, quiet: bool = False,
                with_vision: bool | None = None, max_turns: int | None = None,
                approval=None):
    """按 config.yaml 构建一个完整的 CLI 模式 Agent。

    - 装配 llm（外网/内网两区）、tools.json 原子工具、MemoryStore、审批配置
    - with_vision=None 时跟随 config.vision.enabled；True 强制尝试注册 17 个视觉工具
    - quiet=True 时吞掉初始化提示（避免污染 --plain 的 stdout / 电子桌宠日志）
    - 返回 Agent 实例；调用方负责在销毁前 agent.shutdown()
    """
    cfg = cfg if cfg is not None else load_cfg()
    sink = io.StringIO()
    ctx = contextlib.redirect_stdout(sink) if quiet else contextlib.nullcontext()
    with ctx:
        llm_cfg = build_llm(cfg)
        llm_inner_cfg = build_inner_llm_cfg(cfg)
        tool_defs = None
        tj_path = Path(__file__).resolve().parent / "tools.json"
        if tj_path.exists():
            try:
                tool_defs = json.loads(tj_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        tool_config = cfg.get("tools", {})
        memory = MemoryStore()
        agent_cfg = cfg.get("agent", {})
        approval_config = {}
        for t in ("write", "edit", "cmd"):
            tc = tool_config.get(t, {})
            if isinstance(tc, dict) and tc.get("approval"):
                approval_config[t] = True
        # V2.1 A01/R15 + B04：CLI 原子工具经统一 EffectRuntime 门禁；
        # 交互模式使用真实『允许一次/拒绝』审批，非交互默认拒绝（不关闭门禁）。
        from rivulet.effects.approval import ApprovalBroker
        from rivulet.effects.bootstrap import acquire_effects
        from rivulet.effects.cli_approval import cli_approval_callback
        # C01：CLI 也是工作区执行入口，必须持有共享 bundle 租约（跨进程唯一 daemon）
        lease = acquire_effects(exclusive_lease=True)
        effects = lease.effects
        if approval is None:
            approval = ApprovalBroker(callback=cli_approval_callback(),
                                      timeout_s=30.0)
        try:
            agent = Agent(
                llm_config=llm_cfg, memory_store=memory,
                max_turns=max_turns if max_turns is not None else agent_cfg.get("max_turns", 30),
                compact_ratio=agent_cfg.get("compact_ratio", 0.8),
                on_token=None, llm_inner_config=llm_inner_cfg,
                tool_config=tool_config, tool_defs=tool_defs,
                approval_config=approval_config,
                llm_outer_config=cfg.get("llm", {}),
                effects=effects, approval=approval,
            )
        except Exception:
            # E03/D02：构造失败必须释放已取得的共享执行租约，不遗留锁文件句柄
            lease.release()
            raise
        agent._effect_lease = lease
        # 初始模式/模型：llm.mode 定网络区，llm.model 定该区激活代号（v2.2）。
        try:
            init_mode, init_alias = _model_target_alias(cfg, _cfg_mode(cfg))
            agent.set_llm_mode(init_mode, init_alias)
        except Exception as e:
            print(f"[config] 初始模型应用失败，保持默认: {e}")
        # ── vision 可选模块：注册 17 个桌面操作工具 ──
        v = cfg.get("vision", {}) or {}
        want_vision = v.get("enabled") if with_vision is None else with_vision
        if want_vision:
            try:
                from rivulet.vision import register_vision_tools, is_available
                ok, missing = is_available()
                if not ok:
                    print(f"[vision] 依赖缺失: {missing}，请安装 rivulet[vision]（pip install rivulet[vision]）")
                else:
                    names = register_vision_tools(agent, cfg)
                    # 刷新 loop 的工具定义快照（AgentLoop 在 _init_llm 时已建好）
                    agent.loop.tool_defs = agent.tools.get_definitions()
                    print(f"[vision] 已注册 {len(names)} 个桌面工具: {', '.join(names)}")
            except ImportError as e:
                print(f"[vision] 提示: {e}（安装 rivulet[vision] 后可用）")
    if quiet:
        # 静默模式下仅保留错误级信息（vision 依赖缺失等）不输出
        pass
    return agent
