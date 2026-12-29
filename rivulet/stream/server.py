"""Stream CUA 本地 HTTP + SSE 服务（纯标准库，无第三方依赖）。

借鉴 MiniSkydive 的 127.0.0.1:8790 本地服务形态，接口更精简::

    GET  /                      内置实时看板（EventSource 订阅事件流）
    GET  /v1/status             运行状态 / 当前任务 / 模型 / 最新帧元数据
    POST /v1/task               {"task": "...", "source": "api"} → {"ok":true,"task_id":"..."}
    POST /v1/stop               停止当前任务并清空队列
    GET  /v1/events/recent      {"events": [...], "last_seq": N} 持久事件回放（GUI 重连）
    GET  /v1/events?replay=1    SSE 事件流（text/event-stream），支持 Last-Event-ID 续传
    GET  /v1/frames/latest      最新模型帧 JPEG（image/jpeg，需鉴权、禁止缓存）
    GET  /v1/config             读取观察线程等热配置
    POST /v1/config             {"proactive_watch":true,"watch_goal":"...","watch_diff_threshold":0.03}
    POST /v1/watch              {"goal": "监控下载完成"} 设置观察目标
    GET  /v1/health             存活探针（无需鉴权）

安全基线（V2 指南 P0）：
- 仅绑定回环地址（默认 127.0.0.1），校验 Host / Origin；
- 移除任意 Origin CORS（`Access-Control-Allow-Origin: *` 已删除）；
- 任务、停止、配置、截图、SSE 全部需要令牌鉴权（401/403 拒绝未授权请求）；
- 限制请求体大小（256 KiB）与并发连接数；截图响应 `Cache-Control: no-store`；
- SSE 每条事件附带单调 `id: seq`，支持 `Last-Event-ID` / `?since=` 断线续传与去重，
  队列溢出时显式重同步，绝不静默丢弃 `task.done` 终态。
"""
from __future__ import annotations

import hmac
import json
import os
import queue
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import parse_qs, urlparse

from rivulet.stream.runtime import StreamRuntime

__all__ = ["StreamServer", "create_server"]

_AUTO_TOKENS = ("", "auto", "system", "follow", "0")
_MAX_BODY = 256 * 1024          # 请求体上限 256 KiB
_MAX_CONCURRENT = 32            # 并发 HTTP 连接上限
_MAX_SSE = 8                    # 并发 SSE 订阅上限
_DRAIN_TIMEOUT_S = 2.0          # 超限请求体排空有界超时
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1", "[::1]")

_DASHBOARD_HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Rivulet Stream CUA</title>
<style>
 body{margin:0;font-family:system-ui,'Microsoft YaHei',sans-serif;background:#181B20;color:#E8EAED}
 header{padding:14px 20px;background:#24282E;display:flex;gap:16px;align-items:center;border-bottom:1px solid #353941}
 header h1{font-size:16px;margin:0;color:#85CBBB}
 #state{font-size:13px;padding:2px 10px;border-radius:999px;background:#353941}
 main{display:grid;grid-template-columns:1fr 340px;gap:16px;padding:16px;max-width:1100px;margin:auto}
 .card{background:#24282E;border:1px solid #353941;border-radius:12px;padding:14px}
 input[type=text]{width:calc(100% - 96px);padding:9px 10px;border-radius:8px;border:1px solid #353941;background:#181B20;color:#E8EAED}
 button{padding:9px 14px;border:0;border-radius:8px;background:#85CBBB;color:#181B20;cursor:pointer;margin-left:6px;font-weight:600}
 button.stop{background:#E49B96}
 #log{height:420px;overflow:auto;font:12px/1.6 ui-monospace,Consolas,monospace;white-space:pre-wrap}
 .t-token{color:#A1ADB7}.t-action{color:#ECB669}.t-action.result{color:#85CBBB}
 .t-task\.done{color:#85CBBB;font-weight:700}.t-reflect{color:#A090E6}.t-parse\.error{color:#E49B96}
 #frame{width:100%;border-radius:8px;border:1px solid #353941;background:#000}
 .muted{color:#A1ADB7;font-size:12px}
</style></head><body>
<header><h1>Rivulet Stream CUA</h1><span id="state">connecting…</span><span class="muted" id="model"></span></header>
<main>
 <div class="card">
  <div style="margin-bottom:10px"><input id="task" type="text" placeholder="给 Stream CUA 下个任务，例如：打开记事本输入 hello">
  <button onclick="submitTask()">下发任务</button><button class="stop" onclick="stopTask()">停止</button></div>
  <div id="log"></div>
 </div>
 <div class="card"><div class="muted" style="margin-bottom:6px">最新模型帧（自动刷新）</div>
  <img id="frame" alt="latest frame"><div class="muted" id="frameMeta" style="margin-top:6px"></div></div>
</main>
<script>
const TOKEN = __RIVULET_TOKEN__;
const logEl=document.getElementById('log'), stateEl=document.getElementById('state');
let tokenBuf='';
function add(ev){
  const d=ev.data||{}; let text='';
  if(ev.type==='token'){tokenBuf+=d.delta||''; renderToken(); return;}
  else if(ev.type==='state') text='[state] '+d.state+' '+(d.action||d.label||'');
  else if(ev.type==='action') text='▶ '+d.raw;
  else if(ev.type==='action.result') text='  ↳ '+(d.ok?'✓':'✗')+' '+d.action+' '+d.detail;
  else if(ev.type==='say') text='💬 '+d.text;
  else if(ev.type==='reflect') text='🧠 '+JSON.stringify(d.decision);
  else if(ev.type==='task.done') text='🏁 ['+d.status+'] '+d.summary+' (steps='+d.steps+', '+d.elapsed+'s)';
  else if(ev.type==='frame'||ev.type==='watch.frame'){refreshFrame(d); text='🖼 frame#'+d.seq+' '+d.width+'x'+d.height+' diff='+(d.diff||0).toFixed(3);}
  else if(ev.type==='parse.error') text='⚠ '+d.error+' :: '+d.line;
  else return;
  tokenBuf=''; append(text, 't-'+ev.type);
}
function append(text, cls){const div=document.createElement('div'); if(cls) div.className=cls; div.textContent=text; logEl.appendChild(div); logEl.scrollTop=logEl.scrollHeight;}
function renderToken(){/* tokens are shown in the task.done/action flow; kept minimal */}
function refreshFrame(d){document.getElementById('frame').src='/v1/frames/latest?token='+encodeURIComponent(TOKEN)+'&t='+Date.now();
 document.getElementById('frameMeta').textContent='#'+d.seq+' '+d.width+'×'+d.height+' → 物理 '+d.phys_width+'×'+d.phys_height+' · diff '+(d.diff||0).toFixed(3);}
function post(path, body){return fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-Rivulet-Token':TOKEN},body:JSON.stringify(body||{})});}
function submitTask(){const t=document.getElementById('task').value.trim(); if(!t)return;
 post('/v1/task',{task:t}); document.getElementById('task').value='';}
function stopTask(){post('/v1/stop',{});}
const es=new EventSource('/v1/events?replay=1&token='+encodeURIComponent(TOKEN));
es.onmessage=e=>{try{add(JSON.parse(e.data));}catch(_){}};
es.onerror=()=>{stateEl.textContent='reconnecting…';};
fetch('/v1/status',{headers:{'X-Rivulet-Token':TOKEN}}).then(r=>r.json()).then(s=>{stateEl.textContent=s.state; document.getElementById('model').textContent=s.model;});
</script></body></html>"""


def _resolve_host(host) -> str:
    """监听地址：auto/system/follow/localhost/空 → 127.0.0.1（回环，跨机器通用）。"""
    s = str(host if host is not None else "").strip()
    if s.lower() in _AUTO_TOKENS or s.lower() == "localhost":
        return "127.0.0.1"
    return s


def _resolve_port(port) -> int:
    """监听端口：auto/system/follow/0/空 → 0（由系统分配空闲端口）。"""
    if port is None:
        return 8790
    if isinstance(port, str):
        s = port.strip().lower()
        if s in _AUTO_TOKENS:
            return 0
        return int(s)
    return int(port)


class StreamServer:
    """把 StreamRuntime 暴露为本地 HTTP/SSE 服务（带令牌鉴权）。

    host/port 支持 "auto"/0 跟随系统：host 归一化为 127.0.0.1，port=0 由操作系统
    分配空闲端口（绑定后可从 ``server.port`` / ``server.base_url`` 读到实际端口）。
    ``auto_port=True`` 时若首选端口被占用，自动改用系统分配的空闲端口。

    ``auth_token`` 未指定时自动生成随机令牌（``server.auth_token``），也可通过
    config.yaml 的 ``stream.server.auth_token`` 或环境变量 ``RIVULET_STREAM_TOKEN``
    指定。客户端在请求头 ``X-Rivulet-Token`` / ``Authorization: Bearer`` 或查询参数
    ``token`` 中携带令牌（EventSource 使用查询参数；内置看板从同源页面读取）。
    """

    def __init__(self, runtime: StreamRuntime, host: str = "127.0.0.1", port=8790,
                 auto_port: bool = True, auth_token: Optional[str] = None,
                 allow_screenshots: bool = True, *,
                 approvals=None, tasks_provider=None, shutdown_callback=None, desktop_authority=None,
                 v3_api=None, idle_shutdown_callback=None):
        self.runtime = runtime
        # C07：独立 daemon 的审批队列 / 任务投影 / 显式退出回调（可选）
        self.approvals = approvals
        self.desktop_authority = desktop_authority
        self.tasks_provider = tasks_provider
        self.shutdown_callback = shutdown_callback
        self.idle_shutdown_callback = idle_shutdown_callback
        self._v3_mutation_lock = threading.Lock()
        self._v3_mutations_inflight = 0
        self._replacement_reserved = False
        self.emergency_hotkey_status = "unavailable"
        self.emergency_hotkey_paused = lambda: False
        # V3.3：/v3/* HTTP/IPC 处理核心（可选，未装配时 /v3/* 返回 404）
        self.v3_api = v3_api
        self.host = _resolve_host(host)
        self.port = _resolve_port(port)
        self.auto_port = bool(auto_port)
        self.auth_token = str(auth_token if auth_token is not None else
                              os.environ.get("RIVULET_STREAM_TOKEN") or secrets.token_urlsafe(24))
        self.allow_screenshots = bool(allow_screenshots)
        self.httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._conn_lock = threading.Lock()
        self._conn_count = 0
        self._sse_count = 0

    def _build(self) -> ThreadingHTTPServer:
        runtime = self.runtime
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "RivuletStream/2.0"

            def log_message(self, fmt, *args):  # 静默访问日志（避免污染终端流式输出）
                return

            # ── 安全校验 ────────────────────────────────────────
            def _host_origin_ok(self) -> bool:
                host_hdr = (self.headers.get("Host") or "").strip()
                if not host_hdr:
                    return False
                hostname = host_hdr.rsplit(":", 1)[0] if ":" in host_hdr else host_hdr
                if hostname.strip("[]").lower() not in _LOOPBACK_HOSTS:
                    return False
                origin = (self.headers.get("Origin") or "").strip()
                if origin:
                    parsed = urlparse(origin)
                    if parsed.hostname not in _LOOPBACK_HOSTS or parsed.scheme not in ("http", "https"):
                        return False
                return True

            def _authorized(self, u) -> bool:
                token = outer.auth_token
                supplied = (self.headers.get("X-Rivulet-Token")
                            or self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
                            or parse_qs(u.query).get("token", [""])[0])
                return bool(supplied) and hmac.compare_digest(str(supplied), str(token))

            def _guard(self, u, *, need_auth: bool = True) -> bool:
                """返回 True=通过；否则已写出 401/403 并返回 False。"""
                if not self._host_origin_ok():
                    self._send_error_close(403, "forbidden host/origin")
                    return False
                if need_auth and not self._authorized(u):
                    self._send_error_close(401, "unauthorized")
                    return False
                return True

            # ── 响应工具 ────────────────────────────────────────
            def _send_json(self, code: int, obj: dict, extra_headers=None) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                for k, v in (extra_headers or {}).items():
                    self.send_header(str(k), str(v))
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = True

            def _dispatch_v3(self, method: str, u, body: Optional[dict] = None) -> None:
                """V3.3：/v3/* 由 V3API 处理；Host/Origin 已由 _guard 校验。"""
                api = outer.v3_api
                if api is None:
                    self._send_json(404, {"error": "v3 api unavailable"})
                    return
                from rivulet.always_on.api import V3API, V3SecurityError
                # 静态画布资源：白名单，禁止目录遍历，附加严格 CSP
                if u.path.startswith("/v3/canvas/"):
                    from rivulet import canvas as canvas_pkg
                    from rivulet.always_on.api import V3API as _V3API
                    rel = u.path[len("/v3/canvas/"):]
                    # 静态构建资源无敏感内容，按路径白名单与 CSP 提供；
                    # 所有 /v3/* 数据 API 仍需 cookie 会话或令牌鉴权。
                    res = canvas_pkg.read_static(rel) if canvas_pkg.available() else None
                    if res is None:
                        self._send_json(404, {"error": "canvas asset not found"},
                                        {"Content-Security-Policy": _V3API.csp_header()})
                        return
                    body, ctype = res
                    self._send_bytes(200, body, ctype,
                                     {"Content-Security-Policy": _V3API.csp_header()})
                    return
                hdrs = {k: v for k, v in self.headers.items()}
                try:
                    if method == "POST":
                        with outer._v3_mutation_lock:
                            if outer._replacement_reserved:
                                self._send_json(409, {"error": "daemon is shutting down"})
                                return
                            outer._v3_mutations_inflight += 1
                    try:
                        code, obj, extra = api.handle(
                            method, u.path, query=parse_qs(u.query), body=body or {},
                            headers=hdrs, token_ok=self._authorized(u))
                    finally:
                        if method == "POST":
                            with outer._v3_mutation_lock:
                                outer._v3_mutations_inflight -= 1
                    extra = dict(extra or {})
                    extra.setdefault("Content-Security-Policy", V3API.csp_header())
                    self._send_json(code, obj, extra)
                except V3SecurityError as e:
                    self._send_json(int(e.code), {"error": str(e)},
                                    {"Content-Security-Policy": V3API.csp_header()})
                except Exception:
                    # 禁止返回秘密或堆栈
                    self._send_json(500, {"error": "internal error"},
                                    {"Content-Security-Policy": V3API.csp_header()})

            def _send_bytes(self, code: int, body: bytes, ctype: str, extra_headers=None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                for k, v in (extra_headers or {}).items():
                    self.send_header(str(k), str(v))
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = True

            def _send_error_close(self, code: int, msg: str) -> None:
                """拒绝请求（401/403/413）：有界排空请求体后关闭，降低 Windows 写时 RST 概率。"""
                try:
                    n = int(self.headers.get("Content-Length", "0") or 0)
                except ValueError:
                    n = 0
                if 0 < n <= _MAX_BODY:
                    remaining = min(n, 64 * 1024)
                    deadline = time.monotonic() + 0.05
                    try:
                        self.connection.settimeout(0.05)
                        while remaining > 0 and time.monotonic() < deadline:
                            chunk = self.rfile.read(min(remaining, 16 * 1024))
                            if not chunk:
                                break
                            remaining -= len(chunk)
                    except (OSError, TimeoutError):
                        pass
                    finally:
                        try:
                            self.connection.settimeout(None)
                        except OSError:
                            pass
                body = json.dumps({"error": msg}, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = True

            def _read_json(self) -> Optional[dict]:
                try:
                    n = int(self.headers.get("Content-Length", "0") or 0)
                except ValueError:
                    n = -1
                if n < 0 or n > _MAX_BODY:
                    # 有界排空请求体（上限 8 MiB + 2s 超时），避免慢客户端长时间占用连接，
                    # 同时减少关闭时内核发 RST 覆盖 413 响应的概率。
                    if n > 0:
                        remaining = min(n, 8 * 1024 * 1024)
                        deadline = time.monotonic() + _DRAIN_TIMEOUT_S
                        try:
                            self.connection.settimeout(_DRAIN_TIMEOUT_S)
                            while remaining > 0 and time.monotonic() < deadline:
                                chunk = self.rfile.read(min(remaining, 64 * 1024))
                                if not chunk:
                                    break
                                remaining -= len(chunk)
                        except (OSError, TimeoutError):
                            pass
                        finally:
                            try:
                                self.connection.settimeout(None)
                            except OSError:
                                pass
                    self._send_error_close(413, "request body too large")
                    return None
                if n == 0:
                    return {}
                raw = self.rfile.read(n)
                try:
                    d = json.loads(raw.decode("utf-8"))
                    return d if isinstance(d, dict) else {}
                except Exception:
                    return {}

            # ── GET ─────────────────────────────────────────────
            def do_GET(self):
                u = urlparse(self.path)
                path = u.path.rstrip("/") or "/"
                if path.startswith("/v3/"):
                    # Host/Origin 校验在 _guard 内强制；鉴权由 V3API 按 session/token 判定
                    if not self._guard(u, need_auth=False):
                        return
                    self._dispatch_v3("GET", u)
                    return
                if not self._guard(u, need_auth=(path != "/")):
                    return
                if path == "/":
                    # 内置看板：把本会话令牌注入同源页面（不对外暴露 CORS）
                    html = _DASHBOARD_HTML.replace("__RIVULET_TOKEN__",
                                                   json.dumps(outer.auth_token))
                    self._send_bytes(200, html.encode("utf-8"), "text/html; charset=utf-8")
                elif path == "/v1/status":
                    from rivulet import __version__
                    st = runtime.status()
                    st["daemon_pid"] = os.getpid()
                    st["rivulet_version"] = __version__
                    if outer.idle_shutdown_callback is not None:
                        st["idle_shutdown_protocol"] = 1
                    st["emergency_hotkey_status"] = (
                        "paused" if outer.emergency_hotkey_status == "registered"
                        and outer.emergency_hotkey_paused() else outer.emergency_hotkey_status)
                    if outer.desktop_authority is not None:
                        from rivulet.stream.protocol import DESKTOP_CUA_PROTOCOL
                        st["desktop_cua_protocol"] = DESKTOP_CUA_PROTOCOL
                    self._send_json(200, st)
                elif path == "/v1/events/recent":
                    try:
                        limit = min(10000, max(1, int(parse_qs(u.query).get("limit", ["1000"])[0])))
                    except ValueError:
                        limit = 1000
                    events = runtime.recent_events(limit)
                    self._send_json(200, {
                        "events": events,
                        "last_seq": max((int(e.get("seq", 0)) for e in events), default=0),
                    })
                elif path == "/v1/config":
                    self._send_json(200, runtime.update_config({}))
                elif path == "/v1/events":
                    qs = parse_qs(u.query)
                    replay = qs.get("replay", ["0"])[0] in ("1", "true", "yes")
                    last_id = self.headers.get("Last-Event-ID") or qs.get("since", [""])[0]
                    try:
                        since = int(last_id) if str(last_id).strip() else 0
                    except ValueError:
                        since = 0
                    self._serve_sse(replay, since)
                elif path == "/v1/frames/latest":
                    if not outer.allow_screenshots:
                        self._send_json(403, {"error": "screenshot disabled"})
                        return
                    frame = runtime.latest_frame
                    if frame is None:
                        self._send_json(404, {"error": "尚无屏幕帧"})
                    else:
                        self._send_bytes(200, frame.jpeg, "image/jpeg")
                elif path == "/v1/approvals":
                    if outer.approvals is None:
                        self._send_json(200, {"approvals": []})
                    else:
                        self._send_json(200, {"approvals": outer.approvals.list_pending()})
                elif path == "/v1/desktop-grants":
                    grants = outer.desktop_authority.list_active() if outer.desktop_authority else []
                    self._send_json(200, {"grants": grants})
                elif path == "/v1/tasks":
                    tasks = outer.tasks_provider() if outer.tasks_provider else []
                    self._send_json(200, {"tasks": tasks})
                elif path == "/v1/task/status":
                    tid = parse_qs(u.query).get("task_id", [""])[0]
                    if not tid or len(tid) > 128:
                        self._send_json(400, {"error": "invalid task_id"})
                    else:
                        self._send_json(200, {"task": runtime.task_status(tid)})
                elif path == "/v1/health":
                    self._send_json(200, {"ok": True})
                else:
                    self._send_json(404, {"error": f"未知路径: {path}"})

            # ── POST ────────────────────────────────────────────
            def do_POST(self):
                u = urlparse(self.path)
                path = u.path.rstrip("/") or "/"
                if path.startswith("/v3/"):
                    if not self._guard(u, need_auth=False):
                        return
                    body = self._read_json()
                    if body is None:
                        return  # 已发送 413
                    self._dispatch_v3("POST", u, body)
                    return
                if not self._guard(u):
                    return
                body = self._read_json()
                if body is None:
                    return  # 已发送 413
                if path == "/v1/task":
                    task = str(body.get("task", "")).strip()
                    tid_hint = str(body.get("task_id", "")).strip() or None
                    atts = body.get("attachments") or []
                    if not task and not atts:
                        self._send_json(400, {"ok": False, "error": "缺少 task 字段"})
                        return
                    try:
                        payload = task
                        if atts or body.get("mode"):
                            # E06：daemon 侧 ArtifactStore 为权威；IPC 仅接受 artifact_id
                            # 等必要引用，核验任务归属/摘要/范围，绝不信任客户端 storage_ref
                            from rivulet.desktop.attachments import AttachmentValidationError
                            from rivulet.desktop.models import TaskRequest
                            if atts and not tid_hint:
                                raise AttachmentValidationError("带附件提交必须提供 task_id")
                            store = getattr(runtime, "artifact_store", None)
                            if atts and store is None:
                                raise AttachmentValidationError("服务端无权威 ArtifactStore，拒绝附件")
                            refs = (store.resolve_client_refs(tid_hint, atts)
                                    if atts and store is not None else ())
                            payload = TaskRequest(
                                task_id=tid_hint or "", text=task,
                                mode=str(body.get("mode", "auto") or "auto"),
                                attachments=refs,
                            )
                        task_id = runtime.submit(payload, source=str(body.get("source", "api")),
                                                 task_id=tid_hint)
                        self._send_json(200, {"ok": True, "task_id": task_id})
                    except (ValueError, TypeError, KeyError) as e:
                        self._send_json(400, {"ok": False, "error": str(e)})
                    except Exception as e:
                        self._send_json(500, {"ok": False, "error": str(e)})
                elif path == "/v1/stop":
                    runtime.cancel("api_stop")
                    self._send_json(200, {"ok": True})
                elif path == "/v1/task/cancel":
                    tid = str(body.get("task_id") or "")
                    self._send_json(200, {"ok": bool(tid and runtime.cancel_task(tid))})
                elif path == "/v1/permissions/revoke":
                    # E02：权限 API 撤销与 EgressGuard / 权限 UI 共用同一撤销状态
                    aid = str(body.get("approval_id") or "")
                    tid = body.get("task_id")
                    act = str(body.get("action") or "")
                    tgt = str(body.get("target") or "")
                    policy = getattr(runtime, "permissions", None) or (
                        runtime.effects.permissions if getattr(runtime, "effects", None) else None)
                    guard = getattr(runtime, "egress_guard", None)
                    if guard is not None:
                        guard.revoke(task_id=(str(tid) if tid is not None else None),
                                     approval_id=(aid or None))
                    if policy is not None:
                        if aid:
                            policy.revoke(aid)
                        if act:
                            policy.revoke(act, tgt)
                    self._send_json(200, {"ok": True})
                elif path == "/v1/config":
                    self._send_json(200, {"ok": True, "config": runtime.update_config(body)})
                elif path == "/v1/watch":
                    runtime.set_watch_goal(str(body.get("goal", "")))
                    self._send_json(200, {"ok": True, "watch_goal": runtime._watch_goal})
                elif path == "/v1/approvals":
                    if outer.approvals is None:
                        self._send_json(404, {"ok": False, "error": "无审批队列"})
                        return
                    rid = str(body.get("request_id", ""))
                    decision = str(body.get("decision", "deny"))
                    ok = outer.approvals.resolve(rid, decision)
                    self._send_json(200 if ok else 404,
                                    {"ok": bool(ok), "request_id": rid})
                elif path == "/v1/desktop-grants":
                    ok = bool(outer.desktop_authority and outer.desktop_authority.revoke(
                        str(body.get("grant_id", ""))))
                    self._send_json(200 if ok else 404, {"ok": ok})
                elif path == "/v1/shutdown-if-idle":
                    if outer.idle_shutdown_callback is None:
                        self._send_json(404, {"ok": False, "error": "unsupported"})
                        return
                    if not outer._v3_mutation_lock.acquire(blocking=False):
                        self._send_json(409, {"ok": False, "reason": "V3 request in progress"})
                        return
                    try:
                        if outer._v3_mutations_inflight:
                            self._send_json(409, {"ok": False, "reason": "V3 request in progress"})
                            return
                        result = outer.idle_shutdown_callback()
                        if result.get("accepted"):
                            outer._replacement_reserved = True
                        self._send_json(200 if result.get("completed") else 202 if result.get("accepted") else 409,
                                        result)
                    finally:
                        outer._v3_mutation_lock.release()
                elif path == "/v1/shutdown":
                    result = None
                    if outer.shutdown_callback is not None:
                        try:
                            result = outer.shutdown_callback()
                        except Exception as e:
                            result = {"completed": False, "state": "DRAINING",
                                      "reason": f"{type(e).__name__}: {e}"}
                    if result is None:
                        self._send_json(200, {"ok": True})
                    else:
                        completed = bool(getattr(result, "completed", True))
                        payload = (result.asdict() if hasattr(result, "asdict")
                                   else dict(result))
                        payload["ok"] = completed
                        self._send_json(200 if completed else 202, payload)
                else:
                    self._send_json(404, {"ok": False, "error": f"未知路径: {path}"})

            def do_OPTIONS(self):
                # 不开放任意 Origin 的跨域预检；仅同源 loopback 返回 204，无 CORS 头
                if not self._host_origin_ok():
                    self._send_json(403, {"error": "forbidden origin"})
                    return
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()

            # ── SSE ─────────────────────────────────────────────
            def _write_event(self, ev: dict) -> None:
                payload = f"id: {ev.get('seq', 0)}\ndata: " + json.dumps(ev, ensure_ascii=False) + "\n\n"
                self.wfile.write(payload.encode("utf-8"))
                self.wfile.flush()

            def _serve_sse(self, replay: bool, since: int) -> None:
                with outer._conn_lock:
                    if outer._sse_count >= _MAX_SSE:
                        self._send_json(429, {"error": "too many SSE subscribers"})
                        return
                    outer._sse_count += 1
                q: "queue.Queue[dict]" = queue.Queue(maxsize=1000)
                resync = threading.Event()
                last_seq = [since]

                def cb(ev: dict) -> None:
                    try:
                        q.put_nowait(ev)
                    except queue.Full:
                        resync.set()  # 溢出：显式标记重同步，不静默丢弃终态

                def flush_recent() -> None:
                    """从续传页补齐事件，避免断线超过环形窗口时丢失终态。"""
                    high_water = runtime.event_high_water()
                    while last_seq[0] < high_water:
                        page = runtime.events_after(last_seq[0], limit=1000)
                        if not page:
                            break
                        before = last_seq[0]
                        for ev in page:
                            seq = int(ev.get("seq", 0))
                            if last_seq[0] < seq <= high_water:
                                self._write_event(ev)
                                last_seq[0] = seq
                        if last_seq[0] == before:
                            break

                unsub = runtime.subscribe(cb)
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache, no-store")
                    self.send_header("Connection", "keep-alive")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()
                    if replay or since > 0:
                        flush_recent()
                    else:
                        self.wfile.write(b": connected\n\n")
                        self.wfile.flush()
                    while True:
                        try:
                            ev = q.get(timeout=3.0)
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                            if resync.is_set():
                                resync.clear()
                                self.wfile.write(b": resync\n\n")
                                self.wfile.flush()
                                flush_recent()
                            continue
                        if resync.is_set() and not q.empty():
                            # 队列曾溢出：先从缓冲补齐，跳过已发序号
                            resync.clear()
                            self.wfile.write(b": resync\n\n")
                            self.wfile.flush()
                            flush_recent()
                        seq = int(ev.get("seq", 0))
                        if seq > last_seq[0]:
                            self._write_event(ev)
                            last_seq[0] = seq
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    unsub()
                    with outer._conn_lock:
                        outer._sse_count = max(0, outer._sse_count - 1)

        class _Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True
            request_queue_size = 16

            def process_request_thread(self, request, client_address):
                with outer._conn_lock:
                    if outer._conn_count >= _MAX_CONCURRENT:
                        allow = False
                    else:
                        outer._conn_count += 1
                        allow = True
                if not allow:
                    try:
                        request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    except OSError:
                        pass
                    try:
                        request.close()
                    except OSError:
                        pass
                    return
                try:
                    super().process_request_thread(request, client_address)
                finally:
                    with outer._conn_lock:
                        outer._conn_count = max(0, outer._conn_count - 1)

            def handle_error(self, request, client_address):
                # SSE 客户端断开时 socketserver 默认会打印堆栈；连接类异常静默忽略
                import sys
                exc = sys.exc_info()[1]
                if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError)):
                    return
                super().handle_error(request, client_address)

        return _Server((self.host, self.port), Handler)

    def _bind(self) -> ThreadingHTTPServer:
        """绑定端口；auto_port 且首选端口被占用时回退到系统分配的空闲端口。"""
        try:
            return self._build()
        except OSError:
            if self.auto_port and self.port != 0:
                preferred = self.port
                self.port = 0  # 让操作系统挑一个空闲端口
                try:
                    return self._build()
                except OSError:
                    self.port = preferred
                    raise
            raise

    def start_background(self) -> "StreamServer":
        """后台线程启动服务（不阻塞）；返回 self。"""
        if self.httpd is not None:
            return self
        self.httpd = self._bind()
        self.port = int(self.httpd.server_address[1])  # 解析 auto/回退后的真实端口
        self._thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.2},
                                        name="rivulet-stream-http", daemon=True)
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        """阻塞运行（Ctrl+C 退出）。"""
        if self.httpd is None:
            self.httpd = self._bind()
            self.port = int(self.httpd.server_address[1])
        try:
            self.httpd.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
            try:
                self.httpd.server_close()
            except Exception:
                pass
            self.httpd = None

    @property
    def base_url(self) -> str:
        host = "127.0.0.1" if self.host in ("0.0.0.0", "::") else self.host
        return f"http://{host}:{self.port}"


def create_server(runtime: StreamRuntime, host: str = "127.0.0.1", port=8790,
                  auto_port: bool = True, auth_token: Optional[str] = None, *,
                  v3_api=None) -> StreamServer:
    return StreamServer(runtime, host=host, port=port, auto_port=auto_port,
                        auth_token=auth_token, v3_api=v3_api)
