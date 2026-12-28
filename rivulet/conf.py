"""rivulet 配置层 — 配置分层 / 环境变量覆盖 / 模型构建 / 字段写回（不依赖 Textual）。

配置分层（高 → 低）：
  1. 环境变量 ``RIVULET_API_KEY`` / ``RIVULET_BASE_URL`` / ``RIVULET_MODEL``
     （兼容 ``OPENAI_API_KEY`` / ``OPENAI_BASE_URL`` / ``OPENAI_MODEL``）
  2. 配置文件：显式 path → ``RIVULET_CONFIG`` → 用户配置目录
     （Windows ``%APPDATA%/rivulet/config.yaml``，macOS
     ``~/Library/Application Support/rivulet/config.yaml``，Linux
     ``$XDG_CONFIG_HOME/rivulet/config.yaml`` 或 ``~/.config/rivulet/config.yaml``）
  3. 开发检出回退：包目录内 ``config.yaml``（已被 .gitignore 排除）
  4. 包内只读模板：``config.example.yaml``（首次运行自动播种到用户配置目录）

配置文件结构：
  llm.mode   = default | inner        当前激活模型区（兼容旧值 outer）
  llm.model  = 激活区内的模型代号
  llm.models / llm-inner.models       两区模型表（llm-inner 为可选的内部网关区）
"""
from __future__ import annotations

import copy
import hashlib
import os
import stat
import tempfile
from pathlib import Path
from typing import Any

from rivulet.core import LLMConfig
from rivulet.paths import (
    APP_NAME, EXAMPLE_CONFIG, PACKAGE_DIR, resolve_config_path,
    resolve_workspace_dir, user_config_dir, user_config_path,
)

__all__ = [
    "APP_NAME", "EXAMPLE_CONFIG", "PACKAGE_DIR", "config_path", "config_exists",
    "config_source", "ensure_user_config", "load_cfg", "save_cfg",
    "read_cfg_file", "config_digest", "resolve_model_config",
    "env_overrides", "has_env_overrides", "apply_env_overrides",
    "_infer_type", "_config_set", "_config_get", "_cfg_mode", "_cfg_public",
    "_is_secret_key", "_model_target_alias", "build_llm", "build_inner_llm_cfg",
    "active_model_info", "config_summary",
]

_ENV_PAIRS = (
    ("api_key", "RIVULET_API_KEY", "OPENAI_API_KEY"),
    ("base_url", "RIVULET_BASE_URL", "OPENAI_BASE_URL"),
    ("model", "RIVULET_MODEL", "OPENAI_MODEL"),
)


# ── 路径与读写 ──────────────────────────────────────────────────────────

def config_path() -> Path:
    """当前生效的配置文件路径（不检查存在性）。"""
    return resolve_config_path()


def config_exists(path: str | Path | None = None) -> bool:
    return resolve_config_path(path).exists()


def _read_yaml(p: Path) -> dict:
    try:
        import yaml
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def config_source(path: str | Path | None = None) -> tuple[Path | None, str]:
    """返回 (实际读取的配置文件路径或 None, 来源标签)。

    来源标签: explicit / env / env-missing / user / package / missing
    """
    if path:
        p = Path(path).expanduser()
        return (p, "explicit") if p.exists() else (None, "missing")
    env = (os.environ.get("RIVULET_CONFIG") or "").strip()
    if env:
        p = Path(env).expanduser()
        return (p, "env") if p.exists() else (None, "env-missing")
    up = user_config_path()
    if up.exists():
        return up, "user"
    legacy = PACKAGE_DIR / "config.yaml"
    if legacy.exists():
        return legacy, "package"
    return None, "missing"


def ensure_user_config(path: str | Path | None = None, force: bool = False) -> Path:
    """确保用户配置存在：缺失（或 force）时从包内 config.example.yaml 播种。

    返回配置文件路径。非 Windows 平台尽量收紧为 0600 权限。
    """
    p = resolve_config_path(path)
    if p.exists() and not force:
        return p
    p.parent.mkdir(parents=True, exist_ok=True)
    if EXAMPLE_CONFIG.exists():
        text = EXAMPLE_CONFIG.read_text(encoding="utf-8")
    else:
        text = ("llm:\n  mode: default\n  model: deepseek\n  models:\n"
                "    deepseek:\n      base_url: https://api.deepseek.com\n"
                "      api_key: \"\"\n      model: deepseek-chat\n")
    p.write_text(text, encoding="utf-8")
    try:
        if os.name != "nt":
            os.chmod(p, 0o600)
    except OSError:
        pass
    return p


def read_cfg_file(path: str | Path) -> dict:
    """Strict raw-file reader for editing; environment overrides are never persisted."""
    import yaml
    p = Path(path)
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError("配置文件 YAML 无效，请修复后重试") from exc
    value = {} if raw is None else raw
    if not isinstance(value, dict):
        raise ValueError("配置文件 YAML 顶层必须是映射")
    return value


def config_digest(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def save_cfg(cfg: dict, path: str | Path | None = None, *, expected_digest: str | None = None) -> Path:
    """Atomically replace one YAML file; a stale editor cannot overwrite newer bytes."""
    import yaml
    from rivulet.effects.workspace_lock import WorkspaceFileLock
    p = resolve_config_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lock = WorkspaceFileLock(p.with_name(p.name + ".lock"))
    if not lock.try_acquire():
        raise ValueError("配置文件正在由另一个进程修改，请稍后重试")
    try:
        if expected_digest is not None and (not p.exists() or config_digest(p) != expected_digest):
            raise ValueError("配置文件已变化，请重新打开后再保存")
        data = yaml.safe_dump(cfg or {}, default_flow_style=False, allow_unicode=True, sort_keys=False)
        mode = stat.S_IMODE(p.stat().st_mode) if p.exists() else 0o600
        descriptor, temp_name = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=p.parent)
        temp = Path(temp_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temp, mode)
            if expected_digest is not None and (not p.exists() or config_digest(p) != expected_digest):
                raise ValueError("配置文件已变化，请重新打开后再保存")
            os.replace(temp, p)
        finally:
            temp.unlink(missing_ok=True)
    finally:
        lock.release()
    return p


def load_cfg(path: str | Path | None = None) -> dict:
    """读取配置并应用环境变量覆盖。

    解析顺序：显式 path → RIVULET_CONFIG → 用户配置目录（首次运行自动播种）
              → 开发检出包内 config.yaml → 包内示例模板（内存回退）。
    """
    src, kind = config_source(path)
    if src is None:
        env_cfg = (os.environ.get("RIVULET_CONFIG") or "").strip()
        if kind == "missing" and not path and not env_cfg:
            # 首次运行：把示例配置播种到用户配置目录（失败则退回内存模板）
            try:
                src = ensure_user_config()
            except OSError:
                src = None
        elif kind == "env-missing":
            # RIVULET_CONFIG 指向不存在的文件：退回示例模板，避免静默使用默认值
            src = None
    if src is not None:
        cfg = _read_yaml(src)
    elif EXAMPLE_CONFIG.exists():
        cfg = _read_yaml(EXAMPLE_CONFIG)
    else:
        cfg = {}
    return apply_env_overrides(cfg)


# ── 环境变量覆盖 ────────────────────────────────────────────────────────

def env_overrides() -> dict:
    """读取环境变量覆盖项（RIVULET_* 优先，兼容 OPENAI_*）。"""
    out = {}
    for key, primary, fallback in _ENV_PAIRS:
        out[key] = (os.environ.get(primary) or os.environ.get(fallback) or "").strip()
    return out


def has_env_overrides() -> bool:
    return any(env_overrides().values())


def apply_env_overrides(cfg: dict) -> dict:
    """把环境变量注入为激活模型代号 ``env``（强制 default 区），返回新 dict。

    只设置其中一个变量时，其余字段沿用当前激活模型（没有则用 OpenAI 默认值）。
    """
    ov = env_overrides()
    if not any(ov.values()):
        return cfg
    cfg = copy.deepcopy(cfg or {})
    llm = cfg.get("llm")
    if not isinstance(llm, dict):
        llm = {}
        cfg["llm"] = llm
    models = llm.get("models")
    if not isinstance(models, dict):
        models = {}
        llm["models"] = models
    cur = llm.get("model") or llm.get("default_model") or ""
    base = dict(models.get(cur) or {}) if cur in models and isinstance(models.get(cur), dict) else {}
    base.setdefault("base_url", "https://api.openai.com/v1")
    base.setdefault("model", "gpt-4o")
    base.setdefault("temperature", 0.7)
    if ov["base_url"]:
        base["base_url"] = ov["base_url"]
    if ov["api_key"]:
        base["api_key"] = ov["api_key"]
    if ov["model"]:
        base["model"] = ov["model"]
    models["env"] = base
    llm["mode"] = "default"
    llm["model"] = "env"
    return cfg


# ── 字段读写 ────────────────────────────────────────────────────────────

def _infer_type(v: str):
    """自动推断配置值的类型（数字/布尔/None）。"""
    if not isinstance(v, str):
        return v
    vl = v.lower().strip()
    if vl in ("true", "yes"):
        return True
    if vl in ("false", "no"):
        return False
    if vl in ("null", "none"):
        return None
    try:
        if "." in v:
            return float(v)
        return int(v)
    except ValueError:
        pass
    return v


def _config_set(key: str, value, config_path: str | Path | None = None):
    """修改配置文件的指定字段（支持点号嵌套 key，路径不存在自动新增）。"""
    p = resolve_config_path(config_path)
    cfg = _read_yaml(p) if p.exists() else {}
    value = _infer_type(value)

    parts = key.split(".")
    d = cfg
    for part in parts[:-1]:
        if part not in d or not isinstance(d[part], dict):
            d[part] = {}
        d = d[part]
    d[parts[-1]] = value

    save_cfg(cfg, p)
    return cfg


def _config_get(key: str, config_path: str | Path | None = None):
    """按点号路径读取配置字段；不存在返回 None。"""
    cfg = load_cfg(config_path)
    d: Any = cfg
    for part in str(key).split("."):
        if isinstance(d, dict) and part in d:
            d = d[part]
        else:
            return None
    return d


# ── 模型构建 ────────────────────────────────────────────────────────────

def build_llm(cfg: dict) -> LLMConfig:
    """按当前激活网络区/模型代号构建 LLMConfig（环境变量覆盖优先）。"""
    cfg = apply_env_overrides(cfg)
    s = cfg.get("llm", {}) or {}
    default_alias = s.get("model") or s.get("default_model") or "default"
    models = s.get("models", {}) or {}
    m = models.get(default_alias, s) if models else s
    if not isinstance(m, dict):
        m = s
    return LLMConfig(
        base_url=m.get("base_url", "https://api.openai.com/v1"),
        api_key=m.get("api_key", ""),
        model=m.get("model", "gpt-4o"),
        temperature=m.get("temperature", 0.7),
        max_tokens=m.get("max_tokens"),
        max_retries=m.get("max_retries", 3),
        retry_delay=m.get("retry_delay", 2.0),
        timeout=m.get("timeout", 120.0),
    )


def resolve_model_config(cfg: dict, mode: str, alias: str) -> LLMConfig:
    """Resolve an explicit profile without changing the active CLI/Stream model."""
    mode, alias = _model_target_alias(cfg, mode, alias)
    section = "llm" if mode == "default" else "llm-inner"
    spec = cfg[section]["models"][alias]
    if not isinstance(spec, dict):
        raise ValueError(f"模型 {mode}/{alias} 配置无效")
    if mode == "default":
        return LLMConfig(
            base_url=spec.get("base_url", "https://api.openai.com/v1"),
            api_key=spec.get("api_key", ""), model=spec.get("model", "gpt-4o"),
            temperature=spec.get("temperature", 0.7), max_tokens=spec.get("max_tokens"),
            max_retries=spec.get("max_retries", 3), retry_delay=spec.get("retry_delay", 2.0),
            timeout=spec.get("timeout", 120.0))
    return LLMConfig(
        base_url=spec.get("api_base", ""), api_key=spec.get("api-key", spec.get("api_key")) or "",
        model=spec.get("model_name", ""), temperature=spec.get("temperature", 0.5),
        timeout=spec.get("timeout", 300), max_retries=3, retry_delay=2.0,
        inner_mode=True, verify_ssl=spec.get("verify_ssl", False),
        token_auth=spec.get("token", False), extra_headers=spec.get("headers", {}) or {})


def _cfg_mode(cfg: dict) -> str:
    """当前激活的模型区: llm.mode（default | inner）；兼容旧值 outer 与顶层 default。"""
    m = (cfg.get("llm", {}) or {}).get("mode")
    if m == "outer":  # 旧值兼容
        return "default"
    if m in ("inner", "default"):
        return m
    d = cfg.get("default", "inner")
    return "default" if d == "outer" else d


def _model_target_alias(cfg: dict, mode: str, alias=""):
    """解析/校验 llm.mode、llm.model 指向的激活模型代号。

    mode 为目标模型区（default/inner，兼容旧值 outer）；alias 提供时必须存在于该区 models；
    未提供时按 llm.model → 该区 default_model（default 兼容 llm.default_model
    旧键）→ 该区 models 首个键 依次解析；目标区无 models 抛 ValueError。
    返回 (mode, alias)。"""
    if mode == "outer":  # 旧值兼容
        mode = "default"
    if mode not in ("inner", "default"):
        raise ValueError(f"llm.mode 仅支持 default/inner，收到 {mode!r}")
    if mode == "inner":
        side = cfg.get("llm-inner", {}) or {}
        dkey = "default_model"
        zone = "内网"
    else:
        side = cfg.get("llm", {}) or {}
        dkey = "default_model"
        zone = "外网"
    models = side.get("models", {})
    if not isinstance(models, dict) or not models:
        raise ValueError(f"llm.mode={mode} 需要 {('llm-inner' if mode == 'inner' else 'llm')}.models 配置")
    if alias:
        if alias not in models:
            raise ValueError(f"模型代号 '{alias}' 不在{zone}模型区，可用: {list(models)}")
        return mode, alias
    cur = (cfg.get("llm", {}) or {}).get("model", "")
    if cur in models:
        return mode, cur
    d = side.get(dkey, "")
    if d in models:
        return mode, d
    return mode, next(iter(models))


def _is_secret_key(k: str) -> bool:
    """键名是否为密钥类字段（api_key/api-key/authorization/secret 等）。"""
    kl = str(k).lower().replace("-", "_")
    return "api_key" in kl or "apikey" in kl or "authorization" in kl or "secret" in kl


def _cfg_public(obj):
    """config 脱敏拷贝：密钥字段的非空字符串值掩码为 '***'
    （空串/None/布尔保留——空串表示未设置，需与已设置可区分）。"""
    if isinstance(obj, dict):
        return {k: ("***" if (_is_secret_key(k) and isinstance(v, str) and v) else _cfg_public(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_cfg_public(x) for x in obj]
    return obj


def build_inner_llm_cfg(cfg: dict):
    inner = cfg.get("llm-inner", {}) or {}
    if not inner.get("models"):
        return None
    return inner


def active_model_info(cfg: dict) -> dict[str, Any]:
    """返回当前激活模型的摘要（脱敏），供入口/服务状态展示。"""
    mode = _cfg_mode(cfg)
    try:
        mode, alias = _model_target_alias(cfg, mode)
    except Exception:
        alias = ""
    if mode == "inner":
        mc = ((cfg.get("llm-inner", {}) or {}).get("models", {}) or {}).get(alias, {}) or {}
        return {"mode": "inner", "alias": alias, "model": mc.get("model_name", ""),
                "base_url": mc.get("api_base", ""), "label": f"inner/{alias}", "env": False}
    mc = ((cfg.get("llm", {}) or {}).get("models", {}) or {}).get(alias, {}) or {}
    return {"mode": "default", "alias": alias, "model": mc.get("model", ""),
            "base_url": mc.get("base_url", ""), "label": f"default/{alias}",
            "env": alias == "env" and has_env_overrides()}


def config_summary(cfg: dict | None = None) -> dict[str, Any]:
    """当前配置来源与模型摘要（供 doctor / 状态展示）。"""
    src, kind = config_source()
    cfg = cfg if cfg is not None else load_cfg()
    info = active_model_info(cfg)
    ov = env_overrides()
    return {
        "config_path": str(config_path()),
        "config_source": kind,
        "config_file": str(src) if src else "",
        "model": info,
        "env_overrides": {k: ("***" if k == "api_key" and v else v) for k, v in ov.items() if v},
        "workspace": str(resolve_workspace_dir()),
    }
