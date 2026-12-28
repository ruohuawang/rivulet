"""rivulet 运维子命令 — init（写用户配置）/ doctor（环境自检）/ config（读改配置）。

这些命令不依赖 Textual / GUI，可在最小环境（pip 安装后的普通终端）中运行。
"""
from __future__ import annotations

import getpass
import json
import os
import sys
import time
from pathlib import Path

from rivulet import conf
from rivulet.paths import EXAMPLE_CONFIG, resolve_config_path, resolve_workspace_dir

__all__ = ["cmd_init", "cmd_doctor", "cmd_config", "PROVIDERS", "run_doctor"]

PROVIDERS = {
    "deepseek": {"base_url": "https://api.deepseek.com", "model": "deepseek-chat"},
    "openai": {"base_url": "https://api.openai.com/v1", "model": "gpt-4o"},
    "mimo": {"base_url": "https://token-plan-cn.xiaomimimo.com/v1", "model": "mimo-v2.5"},
    "custom": {"base_url": "", "model": ""},
}


def _isatty() -> bool:
    try:
        return sys.stdin.isatty()
    except Exception:
        return False


def _mask(s: str) -> str:
    if not s:
        return "(空)"
    if len(s) <= 8:
        return "***"
    return s[:3] + "***" + s[-2:]


def _prompt(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        v = input(f"{label}{suffix}: ").strip()
    except EOFError:
        v = ""
    return v or default


# ── init ────────────────────────────────────────────────────────────────

def cmd_init(args) -> int:
    """交互式（或参数式）写入用户配置，返回退出码。"""
    explicit = getattr(args, "config", None)
    path = resolve_config_path(explicit)
    interactive = _isatty() and not getattr(args, "non_interactive", False)

    existing = conf._read_yaml(path) if path.exists() else {}
    if not existing and EXAMPLE_CONFIG.exists():
        try:
            existing = conf._read_yaml(EXAMPLE_CONFIG)
        except Exception:
            existing = {}
    cfg = existing if isinstance(existing, dict) else {}

    provider = (getattr(args, "provider", None) or "").strip().lower()
    if not provider:
        if interactive:
            print("Rivulet 初始化 — 选择模型服务商:")
            print("  1) deepseek  https://api.deepseek.com")
            print("  2) openai    https://api.openai.com/v1")
            print("  3) mimo      https://token-plan-cn.xiaomimimo.com/v1")
            print("  4) custom    自定义 OpenAI 兼容端点")
            choice = _prompt("选择 [1-4]", "1")
            provider = {"1": "deepseek", "2": "openai", "3": "mimo", "4": "custom"}.get(choice, choice)
            if provider not in PROVIDERS:
                provider = "deepseek"
        else:
            provider = "deepseek"
    if provider not in PROVIDERS:
        print(f"错误: 未知 provider {provider!r}，可选: {', '.join(PROVIDERS)}")
        return 2
    defaults = PROVIDERS[provider]

    base_url = getattr(args, "base_url", None) or (defaults["base_url"] if provider != "custom" else "")
    model = getattr(args, "model", None) or defaults["model"]
    alias = getattr(args, "alias", None) or provider
    api_key = getattr(args, "api_key", None) or ""

    if interactive:
        base_url = _prompt("Base URL", base_url)
        model = _prompt("模型名 (model)", model)
        alias = _prompt("模型代号 (alias)", alias)
        if not api_key:
            try:
                api_key = getpass.getpass("API Key（输入不回显，可留空稍后用环境变量）: ").strip()
            except Exception:
                api_key = ""
    else:
        if not base_url or not model:
            print("错误: 非交互模式需要 --base-url 与 --model（custom 服务商必填）")
            return 2

    llm = cfg.setdefault("llm", {})
    if not isinstance(llm, dict):
        llm = {}
        cfg["llm"] = llm
    models = llm.get("models")
    if not isinstance(models, dict):
        models = {}
        llm["models"] = models
    prev = models.get(alias) if isinstance(models.get(alias), dict) else {}
    entry = dict(prev)
    entry.update({
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "temperature": entry.get("temperature", 0.7),
        "max_retries": entry.get("max_retries", 3),
        "retry_delay": entry.get("retry_delay", 2.0),
        "timeout": entry.get("timeout", 120.0),
    })
    models[alias] = entry
    llm["mode"] = "default"
    llm["model"] = alias

    if not cfg.get("stream"):
        tpl = conf._read_yaml(EXAMPLE_CONFIG) if EXAMPLE_CONFIG.exists() else {}
        for k in ("stream", "desktop", "tools", "agent", "vision"):
            if k in tpl and k not in cfg:
                cfg[k] = tpl[k]

    try:
        saved = conf.save_cfg(cfg, path)
    except OSError as e:
        print(f"错误: 无法写入配置文件 {path}: {e}")
        return 1

    print(f"已写入配置: {saved}")
    print(f"  激活模型: default/{alias}  model={model}  base_url={base_url}")
    print(f"  API Key : {_mask(api_key)}")
    if conf.has_env_overrides():
        print("  注意: 检测到环境变量 RIVULET_* / OPENAI_* 覆盖，运行时会优先使用环境变量。")
    print("下一步:")
    print("  rivulet doctor            # 自检（加 --ping 可测试模型连通性）")
    print("  rivulet cli --plain \"你好\" # CLI 模式")
    print("  rivulet stream --dry-run \"打开记事本\"   # Stream CUA 干跑")
    print("  rivulet desktop           # 电子桌宠")
    return 0


# ── doctor ──────────────────────────────────────────────────────────────

def _dep_status() -> list[tuple[str, str, str, str]]:
    """返回 [(分组, 包名, pip 名, 状态)]，状态: ok / missing。"""
    import importlib.util
    groups = [
        ("核心", "yaml", "pyyaml", "核心"),
        ("核心", "requests", "requests", "核心"),
        ("CLI TUI", "textual", "textual", "cli"),
        ("CLI TUI", "rich", "rich", "cli"),
        ("vision", "PIL", "pillow", "vision"),
        ("vision", "pyautogui", "pyautogui", "vision"),
        ("vision", "pyperclip", "pyperclip", "vision"),
        ("desktop", "tkinter", "tkinter(系统组件)", "desktop"),
    ]
    out = []
    for group, mod, pipname, extra in groups:
        try:
            ok = importlib.util.find_spec(mod) is not None
        except Exception:
            ok = False
        out.append((group, pipname, extra, "ok" if ok else "missing"))
    return out


def run_doctor(ping: bool = False, ping_timeout: float = 15.0) -> tuple[list[dict], dict]:
    """执行自检，返回 (检查项列表, 附加信息)。每项 {name, status, detail}。"""
    rows: list[dict] = []

    def add(name: str, status: str, detail: str = "") -> None:
        rows.append({"name": name, "status": status, "detail": detail})

    # 1. Python
    v = sys.version_info
    py_ok = (v.major, v.minor) >= (3, 10)
    add("Python", "ok" if py_ok else "fail", f"{v.major}.{v.minor}.{v.micro} ({sys.executable})")

    # 2. 配置来源（先 load_cfg：首次运行会把模板播种到用户配置目录）
    cfg = conf.load_cfg()
    src, kind = conf.config_source()
    cfg_path = conf.config_path()
    if src is None:
        add("配置", "warn", f"未找到 {cfg_path}（将使用示例模板）；运行 rivulet init 写入 API Key")
    else:
        add("配置", "ok", f"{src}  [{kind}]")

    # 3. 激活模型
    info = conf.active_model_info(cfg)
    models = ((cfg.get("llm", {}) or {}).get("models", {}) or {}) if info["mode"] == "default" else {}
    mc = (models.get(info["alias"], {}) if isinstance(models, dict) else {}) or {}
    api_key = mc.get("api_key", "") if info["mode"] == "default" else mc.get("api-key", mc.get("api_key", ""))
    key_txt = _mask(api_key) if api_key else "(未设置)"
    model_detail = f"{info['label']}  model={info['model'] or '-'}  base_url={info['base_url'] or '-'}  api_key={key_txt}"
    if info.get("env"):
        add("激活模型", "ok", model_detail + "  [环境变量覆盖]")
    elif not info["model"]:
        add("激活模型", "fail", "未解析到激活模型：运行 rivulet init 或检查 llm.models / llm.model")
    elif not api_key:
        add("激活模型", "fail", model_detail + "  → 运行 rivulet init 或设置 RIVULET_API_KEY")
    else:
        add("激活模型", "ok", model_detail)

    # 4. 环境变量
    ov = conf.env_overrides()
    if any(ov.values()):
        parts = []
        if ov["api_key"]:
            parts.append(f"api_key={_mask(ov['api_key'])}")
        if ov["base_url"]:
            parts.append(f"base_url={ov['base_url']}")
        if ov["model"]:
            parts.append(f"model={ov['model']}")
        add("环境变量", "ok", "RIVULET_*/OPENAI_* 覆盖生效: " + "  ".join(parts))
    else:
        add("环境变量", "warn", "未设置 RIVULET_API_KEY / RIVULET_BASE_URL / RIVULET_MODEL（可选）")

    # 5. 工作区
    ws = resolve_workspace_dir()
    try:
        ws.mkdir(parents=True, exist_ok=True)
        probe = ws / ".doctor_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        add("工作区", "ok", f"{ws}（可写）")
    except OSError as e:
        add("工作区", "fail", f"{ws} 不可写: {e}")

    # 6. 依赖
    deps = _dep_status()
    core_missing = [p for g, p, e, s in deps if e == "核心" and s == "missing"]
    core_ok = [p for g, p, e, s in deps if e == "核心" and s == "ok"]
    add("核心依赖", "fail" if core_missing else "ok",
        ("缺失: " + ", ".join(core_missing)) if core_missing else ", ".join(core_ok))
    for label, extra in (("CLI 依赖", "cli"), ("vision 依赖", "vision"), ("桌面依赖", "desktop")):
        miss = [p for g, p, e, s in deps if e == extra and s == "missing"]
        okk = [p for g, p, e, s in deps if e == extra and s == "ok"]
        if miss:
            add(label, "warn", f"缺失: {', '.join(miss)}（可选，按需安装 extras）")
        else:
            add(label, "ok", ", ".join(okk))

    # 7. 可选连通性探测
    extra_info: dict = {}
    if ping:
        if not info["model"] or (not api_key and not info.get("env")):
            add("连通性", "fail", "缺少模型或 API Key，跳过探测")
        else:
            try:
                from rivulet.core import LLMClient
                from rivulet.effects.egress_guard import EgressGuard
                llm_cfg = conf.build_llm(cfg)
                llm_cfg.timeout = float(ping_timeout)
                llm_cfg.max_retries = 1
                llm_cfg.retry_delay = 0.2
                # E01：doctor --ping 显式用户诊断同样经 GuardedTransport 外发门禁
                guard = EgressGuard(allow_policy_only=True)
                client = LLMClient(llm_cfg, egress_guard=guard)
                t0 = time.time()
                resp = client.chat([{"role": "user", "content": "ping, reply with pong"}], max_tokens=8)
                dt = time.time() - t0
                if getattr(resp, "error", None):
                    add("连通性", "fail", f"{llm_cfg.base_url} 请求失败: {str(resp.error)[:160]}")
                else:
                    add("连通性", "ok", f"{llm_cfg.base_url} 响应正常（{dt:.2f}s）: {str(getattr(resp, 'content', '') or '').strip()[:40]}")
                extra_info["ping_s"] = round(dt, 3)
            except Exception as e:
                add("连通性", "fail", f"探测异常: {e}")
    return rows, extra_info


def cmd_doctor(args) -> int:
    rows, extra = run_doctor(ping=bool(getattr(args, "ping", False)),
                             ping_timeout=float(getattr(args, "timeout", 15.0) or 15.0))
    as_json = bool(getattr(args, "json", False))
    if as_json:
        print(json.dumps({"checks": rows, "info": extra}, ensure_ascii=False, indent=2))
    else:
        icons = {"ok": "✓", "warn": "!", "fail": "✗"}
        print("Rivulet doctor")
        for r in rows:
            print(f"  {icons.get(r['status'], '?')} {r['name']:<10} {r['detail']}")
        n_fail = sum(1 for r in rows if r["status"] == "fail")
        n_warn = sum(1 for r in rows if r["status"] == "warn")
        print(f"\n结果: {'全部通过' if not n_fail and not n_warn else f'{n_fail} 项失败, {n_warn} 项提示'}")
    return 1 if any(r["status"] == "fail" for r in rows) else 0


# ── config ──────────────────────────────────────────────────────────────

def cmd_config(args) -> int:
    action = getattr(args, "config_action", None) or "show"
    path = conf.config_path()
    if action == "path":
        src, kind = conf.config_source()
        print(f"配置路径: {path}")
        print(f"配置文件: {src if src else '(不存在)'}  [{kind}]")
        print(f"工作区  : {resolve_workspace_dir()}")
        return 0

    if action == "show":
        raw = conf._read_yaml(path) if path.exists() else {}
        public = conf._cfg_public(raw)
        if getattr(args, "json", False):
            print(json.dumps(public, ensure_ascii=False, indent=2))
        else:
            import yaml
            print(f"# {path}")
            print(yaml.safe_dump(public, default_flow_style=False, allow_unicode=True, sort_keys=False))
            if conf.has_env_overrides():
                ov = conf.env_overrides()
                keys = [k for k, v in ov.items() if v]
                print(f"# 注意: 环境变量覆盖生效中（{', '.join(keys)}），实际运行值优先取环境变量")
        return 0

    if action == "get":
        key = getattr(args, "key", "") or ""
        val = conf._config_get(key)
        if val is None:
            print(f"字段未找到: {key}")
            return 1
        if conf._is_secret_key(key.split(".")[-1]) and isinstance(val, str) and val:
            print("***")
            return 0
        print(json.dumps(conf._cfg_public(val), ensure_ascii=False) if isinstance(val, (dict, list))
              else conf._cfg_public(val))
        return 0

    if action == "set":
        key = getattr(args, "key", "") or ""
        values = getattr(args, "value", None) or []
        if not key or not values:
            print("用法: rivulet config set <key> <value>")
            return 2
        val = " ".join(values)
        try:
            conf._config_set(key, val, path)
        except OSError as e:
            print(f"错误: 写入失败 {path}: {e}")
            return 1
        shown = "***" if (conf._is_secret_key(key.split(".")[-1]) and val) else val
        print(f"已写入 {path}: {key} = {shown}")
        if conf.has_env_overrides():
            print("提示: 环境变量覆盖生效中，运行时会优先使用环境变量。")
        return 0

    print(f"未知 config 子命令: {action}")
    return 2
