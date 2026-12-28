"""Strict file-backed model profile edits, separate from environment overrides."""
from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from urllib.parse import urlsplit

from rivulet.conf import read_cfg_file, save_cfg

# 同 origin 下 clear_key 时剥离的常见鉴权请求头（跨 origin 默认清空全部 headers）
_AUTH_HEADER_NAMES = frozenset({
    "authorization", "proxy-authorization", "api-key", "x-api-key",
    "x-auth-token", "token", "access-token",
})


def validate_api_endpoint(endpoint: str) -> str:
    """严格校验 HTTP(S) API 地址；返回去除首尾空白后的地址，非法时抛可读 ValueError。

    拒绝：非 http(s) 协议、空主机、无效/越界端口（仅允许 1–65535）、畸形 IPv6、
    userinfo（用户名/密码@），以及字符串内任意位置的控制字符（含 \\x00-\\x1f、\\x7f）
    和内部空白字符。
    """
    raw = str(endpoint if endpoint is not None else "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("API 地址包含控制字符（如换行、制表或 NUL）")
    text = raw.strip()
    if not text:
        raise ValueError("API 地址不能为空")
    try:
        parsed = urlsplit(text)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        port = parsed.port  # 端口越界（<0 或 >65535）或非整数在此抛出 ValueError
    except ValueError as exc:
        raise ValueError("API 地址语法或端口无效：端口须为 1-65535") from exc
    if scheme not in ("http", "https"):
        raise ValueError("API 地址必须使用 http 或 https 协议")
    if not hostname:
        raise ValueError("API 地址缺少有效主机名")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("API 地址不允许包含 userinfo（用户名/密码@主机）")
    if any(ch.isspace() for ch in text):
        raise ValueError("API 地址不允许包含内部空白字符")
    netloc_host = parsed.netloc.rsplit("@", 1)[-1]
    if netloc_host.startswith("["):
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError as exc:
            raise ValueError("API 地址包含畸形 IPv6 地址") from exc
    elif ":" in netloc_host:
        host_part, sep, port_part = netloc_host.rpartition(":")
        if sep and (not host_part or not port_part):
            raise ValueError("API 地址端口部分为空或格式无效")
    if "[" in hostname or "]" in hostname:
        raise ValueError("API 地址包含畸形 IPv6 地址")
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("API 地址端口超出有效范围 1-65535")
    return text


def endpoint_origin(endpoint: str) -> tuple[str, str, int] | None:
    """规范化 (scheme, host, port)，用于判定 API 目标是否跨 origin。

    端口缺省时按协议取 80/443；显式端口必须在 1–65535 内。
    无法解析或未通过严格校验的旧地址返回 None。
    """
    try:
        text = validate_api_endpoint(str(endpoint if endpoint is not None else ""))
        parsed = urlsplit(text)
        scheme = parsed.scheme.lower()
        port = parsed.port
        if port is None:
            port = 443 if scheme == "https" else 80
        return scheme, parsed.hostname.lower(), port
    except ValueError:
        return None


def origin_key(origin: tuple[str, str, int] | None) -> str | None:
    """把规范化 (scheme, host, port) 序列化为稳定字符串键。"""
    if origin is None:
        return None
    scheme, host, port = origin
    host_s = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host_s}:{port}"


def canonical_origin_key(endpoint: str) -> str | None:
    """由 API 地址计算绑定确认用的规范化 origin 字符串（scheme://host:port）。"""
    return origin_key(endpoint_origin(endpoint))


def _strip_auth_headers(headers: dict) -> dict:
    return {k: v for k, v in headers.items()
            if str(k).lower() not in _AUTH_HEADER_NAMES}


def _validate_headers_value(headers) -> dict:
    if (not isinstance(headers, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items())):
        raise ValueError("自定义请求头必须是字符串映射")
    return dict(headers)


def save_model_profile(path: str | Path, mode: str, alias: str, values: dict, *,
                       expected_digest: str, create: bool = False,
                       clear_key: bool = False,
                       confirm_headers_origin: str | None = None) -> None:
    """保存模型配置。

    R03/R04 凭据与请求头规则（底层独立执行，不依赖 GUI 字段是否存在于 values）：
    - 同 origin（scheme/host/port 相同，仅路径变化）：保留旧 key 与 headers，可正常更新。
    - 跨 origin：存在旧 api_key 时须输入新 key 或 clear_key=True；旧 headers **默认全部清空**
      （含非标准认证名与大小写混合名），即使 values 中携带了未编辑的旧 headers 也不会落盘。
      只有 ``confirm_headers_origin`` 解析后的规范化 origin 与本次目标 origin 完全一致时，
      才采用本次 values["headers"]（确认绑定目标 origin，目标 origin 变化即失效）。
    - 旧 origin 无法解析（或为空）而旧 profile 存在凭据/请求头时：同样拒绝隐式迁移
      （旧 api_key 不得隐式保留，旧 headers 默认清空；仅明确确认或显式清除可继续）。
    """
    if mode not in ("default", "inner"):
        raise ValueError("模型类型必须是 default 或 inner")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", alias) or alias == "env":
        raise ValueError("模型别名无效或为只读环境变量模型")
    section = "llm" if mode == "default" else "llm-inner"
    endpoint_key = "base_url" if mode == "default" else "api_base"
    model_key = "model" if mode == "default" else "model_name"
    secret_key = "api_key" if mode == "default" else "api-key"
    cfg = read_cfg_file(path)
    side = cfg.setdefault(section, {})
    if not isinstance(side, dict):
        raise ValueError("模型配置区格式无效")
    models = side.setdefault("models", {})
    if not isinstance(models, dict):
        raise ValueError("模型列表格式无效")
    if create and alias in models:
        raise ValueError("模型别名已存在")
    if not create and alias not in models:
        raise ValueError("模型别名不存在")
    before = dict(models.get(alias) or {})
    spec = dict(before)
    if "display_name" in values:
        display_name = str(values["display_name"] or "").strip()
        if display_name:
            spec["display_name"] = display_name
        else:
            spec.pop("display_name", None)
    for key in (model_key, endpoint_key):
        if key in values:
            spec[key] = str(values[key]).strip()
    endpoint = validate_api_endpoint(spec.get(endpoint_key))
    spec[endpoint_key] = endpoint
    if not spec.get(model_key):
        raise ValueError("模型 ID 或 HTTP(S) API 地址无效")

    if mode == "inner":
        existing_key = before.get("api-key") or before.get("api_key") or ""
        explicit_key = values.get("api-key") or values.get("api_key")
    else:
        existing_key = before.get("api_key") or ""
        explicit_key = values.get("api_key")

    old_raw_endpoint = str(before.get(endpoint_key) or "")
    old_origin = endpoint_origin(old_raw_endpoint)
    new_origin = endpoint_origin(endpoint)
    raw_old_headers = before.get("headers")
    old_headers = raw_old_headers if isinstance(raw_old_headers, dict) else {}
    has_old_credentials = bool(existing_key or old_headers or before.get("token"))

    cross_origin = (not create and old_origin is not None
                    and new_origin is not None and old_origin != new_origin)
    old_origin_unknown = (not create and (
        (endpoint_key not in before and has_old_credentials)
        or (endpoint_key in before and old_origin is None
            and (bool(old_raw_endpoint.strip()) or has_old_credentials))
    ))
    origin_guard = cross_origin or old_origin_unknown

    if origin_guard and existing_key and not clear_key and not explicit_key:
        raise ValueError("API 地址已变更到不同来源或旧来源无法解析，请重新输入目标密钥或勾选"
                         "「明确清除已保存的密钥」；禁止将旧凭据隐式带往新地址")

    if mode == "inner":
        # 统一规范字段为 api-key；清理兼容字段 api_key，避免清除后旧密钥残留或被运行时回退读取
        incoming = values.get("api-key") or values.get("api_key")
        existing = spec.get("api-key") or spec.get("api_key") or ""
        if clear_key:
            spec["api-key"] = ""
        elif incoming:
            spec["api-key"] = str(incoming)
        elif "api-key" in spec or "api_key" in spec:
            spec["api-key"] = str(existing)
        spec.pop("api_key", None)

        confirm_ok = bool(
            confirm_headers_origin
            and new_origin is not None
            and endpoint_origin(confirm_headers_origin) == new_origin
        )
        if origin_guard:
            # 跨 origin / 旧 origin 不可验证：默认清空全部旧 headers；仅目标 origin 绑定确认才采用新 headers
            if confirm_ok and "headers" in values:
                headers = _validate_headers_value(values["headers"])
                if headers:
                    spec["headers"] = headers
                else:
                    spec.pop("headers", None)
            else:
                spec.pop("headers", None)
        else:
            # 同 origin（含仅路径变化）或全新 profile：正常编辑请求头；clear_key 剥离常见鉴权头
            if "headers" in values:
                headers = _validate_headers_value(values["headers"])
                if headers:
                    spec["headers"] = headers
                else:
                    spec.pop("headers", None)
            if clear_key and isinstance(spec.get("headers"), dict):
                cleaned = _strip_auth_headers(spec["headers"])
                if cleaned:
                    spec["headers"] = cleaned
                else:
                    spec.pop("headers", None)
    elif clear_key:
        spec[secret_key] = ""
    elif values.get(secret_key):
        spec[secret_key] = str(values[secret_key])

    models[alias] = spec
    save_cfg(cfg, path, expected_digest=expected_digest)
