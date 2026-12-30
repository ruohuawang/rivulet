"""Stream CUA 运行时 — 实时屏幕流 + 流式动作执行 + 快慢双循环 + 事件流。

核心思想（借鉴 MiniSkydive 的 "Real-Time Streaming / Fast Action & Deep Planning"
与 Opensky 的桌面代理循环，并接入 rivulet 的配置/事件体系）：

1. **快循环（Fast Action，无思维链）**
   把最新屏幕帧作为多模态 user 消息追加到 append-only 对话，视觉模型以纯文本
   逐行流式输出动作 DSL。`LineActionParser` 在 token 到达换行符时立即提交该行，
   运行时在流式回调内**同步执行**动作（不等整段回复结束），动作后再抓一帧新截图
   作为下一步观察。一步 = 一次模型流式调用 + 其间立即执行的所有动作行。

2. **可选验证**
   默认由视觉代理依据最新截图输出 `done` 或 `stop` 结束任务。显式启用验证时，
   暂停快循环，把任务目标 + 动作历史 + 最新截图交给慢思考模型，要求严格输出
   JSON：`task_completed / should_continue / summary / next_instruction`。
   只有截图证据表明完成才结束；未完成但可继续则带着 next_instruction 回到快循环。

3. **观察线程（Screen Watch）**
   后台按 `watch_interval_s` 抓帧，计算与上一帧的视觉差分；超过阈值发
   `watch.change` 事件；若配置了 `proactive_watch` 与 `watch_goal`，则自动提交
   一个观察任务（受冷却时间约束，且只在空闲时触发）。

4. **事件流**
   所有状态变化、token、动作、执行结果、反思、完成都编码为
   `{"seq","ts","type","data"}` 事件，经 subscribe 回调分发给终端、HTTP/SSE、
   电子桌宠；内置 200 条环形缓冲供迟到订阅者回放。

状态机::

    idle ──submit──▶ queued ──worker──▶ observing ──▶ thinking ──token/行──▶ acting
                                          ▲                                  │
                                          └────────── 新帧观察 ◀─────────────┘
    thinking/acting ──done|stop──▶ completed/incomplete──▶ idle
    any ──cancel──▶ stopped ──▶ idle
"""
from __future__ import annotations

import queue
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from rivulet.core import WORKSPACE_ROOT
from rivulet.raw_history import raw_event, trace_stream_execution, timing, set_trace_step
from rivulet.effects.cancel import CancelToken
from rivulet.effects.guard import GuardedExecutor
from rivulet.stream.actions import ActionCommand, CoordMapper, LineActionParser
from rivulet.stream.executor import ActionExecutor, DryRunExecutor, GUI_ACTIONS
from rivulet.stream.llm import MockStreamLLM, StreamLLM
from rivulet.stream.prompts import (
    REFLECT_SYSTEM_PROMPT, build_fast_system, reflect_prompt,
    step_observation_text, task_prompt, watch_prompt,
)
from rivulet.stream.screen import (
    ScreenFrame, capture_frame, save_frame, visual_diff_ratio, target_visual_diff,
)

__all__ = ["StreamConfig", "StreamRuntime", "ShutdownResult", "DrainResult", "parse_reflect_json"]

# C01：多个运行时共享同一 Journal 时，事件序号分配与落盘需串行化，保证全局唯一
_JOURNAL_EMIT_LOCK = threading.Lock()

# D01：关闭生命周期（RUNNING → DRAINING → STOPPED）
LIFECYCLE_RUNNING = "RUNNING"
LIFECYCLE_DRAINING = "DRAINING"
LIFECYCLE_STOPPED = "STOPPED"


@dataclass
class ShutdownResult:
    """结构化关闭结果：超时返回 DRAINING 并保留 Journal/资源锁/工作区租约。"""
    completed: bool = True
    state: str = LIFECYCLE_STOPPED
    pending: dict = field(default_factory=dict)
    reason: str = ""

    def asdict(self) -> dict:
        return asdict(self)


@dataclass
class DrainResult:
    """结构化 drain 结果（E03）：只有 completed=True 才允许最终清理。"""
    completed: bool = False
    pending: dict = field(default_factory=dict)
    reason: str = ""
    timed_out: bool = False

# 运行时状态常量
S_IDLE = "idle"
S_QUEUED = "queued"
S_OBSERVING = "observing"
S_THINKING = "thinking"
S_ACTING = "acting"
S_REFLECTING = "reflecting"


def _coerce(value: Any, default: Any) -> Any:
    """按默认值类型转换配置项（yaml 值容错）。"""
    if value is None:
        return default
    try:
        if isinstance(default, bool):
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            return bool(value)
        if isinstance(default, int):
            return int(value)
        if isinstance(default, float):
            return float(value)
        return type(default)(value)
    except Exception:
        return default


@dataclass
class StreamConfig:
    """Stream CUA 可调参数（config.yaml 的 stream: 段）。"""
    max_edge: int = 1280          # 模型帧长边像素（下采样上限）
    jpeg_quality: int = 60        # 模型帧 JPEG 质量
    context_window_tokens: int = 128000  # 模型上下文窗口估计值
    max_steps: int = 9999           # 单任务最多快循环步数
    fast_burst_steps: int = 8     # 兼容旧配置，不再触发周期验证
    reflect: bool = False         # 显式启用额外验证，仅用于兼容调用方
    reflect_max_rounds: int = 2   # 单任务最多反思轮数（含继续执行的轮次）
    settle_s: float = 0.35        # GUI 动作后等待界面稳定的秒数
    action_delay_s: float = 0.12  # 动作间最小间隔（防抖）
    coord_space: str = "pixel"    # pixel | norm1000
    max_tokens: Optional[int] = 768  # 快循环单次输出上限（动作行很短）
    visual_output_timeout_s: float = 60.0  # 等待首个动作文本或后续输出的最长时间
    watch_interval_s: float = 0.8    # 观察线程采样间隔
    watch_diff_threshold: float = 0.03  # 触发 watch.change 的视觉差分阈值
    proactive_watch: bool = False    # 是否允许观察线程自动提交任务
    save_frames: bool = True      # 帧是否落盘
    frames_dir: str = ""          # 帧落盘目录（空 = rivulet/screenshots/stream）
    overlay_ring: bool = True     # 动作前显示光标高亮圈（Windows）
    background_hwnd: int = 0      # 显式选择后台窗口，0 使用原桌面模式
    dry_run: bool = False         # 干跑：不执行真实桌面操作
    mock: bool = False            # 离线演示/自测：MockStreamLLM + DryRunExecutor
    auto_watch: bool = True       # 是否启动后台观察线程

    @classmethod
    def from_config(cls, cfg: Optional[dict] = None) -> "StreamConfig":
        cfg = cfg or {}
        raw = cfg.get("stream", {}) or {}
        base = cls()
        out = cls()
        for f in base.__dataclass_fields__:
            default = getattr(base, f)
            setattr(out, f, _coerce(raw.get(f), default))
        # Old example configs enabled reflect by default. The new opt-in is explicit.
        out.reflect = _coerce(raw.get("verify_completion"), False)
        if out.coord_space not in ("pixel", "norm1000"):
            out.coord_space = "pixel"
        out.max_edge = max(256, min(4096, out.max_edge))
        out.jpeg_quality = max(20, min(95, out.jpeg_quality))
        out.context_window_tokens = max(2048, out.context_window_tokens)
        out.max_steps = max(1, out.max_steps)
        out.visual_output_timeout_s = max(1.0, out.visual_output_timeout_s)
        out.fast_burst_steps = max(1, min(out.max_steps, out.fast_burst_steps))
        return out

    def public_dict(self) -> dict:
        return asdict(self)


def parse_reflect_json(text: str, fallback_completed: bool = False) -> Dict[str, Any]:
    """解析慢思考 JSON（容错：去代码围栏、截取首尾花括号）；失败按声明降级。"""
    raw = (text or "").strip()
    default = {
        "task_completed": False,
        "should_continue": False,
        "summary": "反思输出无法解析，结果未经验证",
        "next_instruction": "",
        "unverified": True,
    }
    if not raw:
        return default
    cleaned = raw.replace("```json", "").replace("```JSON", "").replace("```", "").strip()
    cand = cleaned
    i, j = cleaned.find("{"), cleaned.rfind("}")
    if i != -1 and j > i:
        cand = cleaned[i:j + 1]
    try:
        import json
        d = json.loads(cand)
    except Exception:
        return default
    if (not isinstance(d, dict) or type(d.get("task_completed")) is not bool
            or ("should_continue" in d and type(d["should_continue"]) is not bool)
            or (not d["task_completed"] and "should_continue" not in d)):
        return default
    return {
        "task_completed": bool(d.get("task_completed", False)),
        "should_continue": bool(d.get("should_continue", False)),
        "summary": str(d.get("summary", "") or "").strip(),
        "next_instruction": str(d.get("next_instruction", "") or "").strip(),
        "unverified": False,
    }


def _detect_cycle(sigs: List[str], max_period: int = 3) -> int:
    """检测末尾动作签名序列是否出现周期为 1/2/3 的重复；返回周期长度或 0。"""
    n = len(sigs)
    for k in range(1, max_period + 1):
        if n >= 2 * k and sigs[-k:] == sigs[-2 * k:-k]:
            return k
    return 0


class StreamRuntime:
    """Stream CUA 引擎：任务队列 + 工作线程 + 观察线程 + 事件总线。"""

    def __init__(self, cfg: Optional[dict] = None, *, stream_config: Optional[StreamConfig] = None,
                 llm=None, executor=None, screen_source: Optional[Callable[..., ScreenFrame]] = None,
                 frames_dir: Optional[str | Path] = None, auto_watch: Optional[bool] = None,
                 effects=None, approval=None, permissions=None,
                 snapshots=None, provider_handles: Optional[dict] = None,
                 artifact_reader=None, egress_guard=None,
                 clock: Callable[[], float] = time.monotonic):
        self.cfg = stream_config or StreamConfig.from_config(cfg)
        self.background = None
        if self.cfg.background_hwnd and not (self.cfg.dry_run or self.cfg.mock):
            if executor is not None or screen_source is not None:
                raise ValueError("后台窗口模式不能混用自定义执行器或截图源")
            from rivulet.vision.background_stream import BackgroundStream
            self.background = BackgroundStream(self.cfg.background_hwnd, self.cfg.max_edge,
                                               self.cfg.jpeg_quality, cancelled=lambda: self._cancel.is_set())
            executor = self.background
            screen_source = self.background.capture
        self._owns_egress_guard = False
        if egress_guard is None and effects is not None:
            # 有 EffectRuntime 的运行时自动装配默认外发门禁（显式传 egress_guard=None
            # 且 effects=None 的裸测试运行时仍会在 _egress_call 拒绝模型发送）
            from rivulet.effects.egress_guard import EgressGuard
            egress_guard = EgressGuard(
                effects=effects, approval=approval,
                permissions=permissions or getattr(effects, "permissions", None),
                journal=getattr(effects, "journal", None))
            self._owns_egress_guard = True
        self.egress_guard = egress_guard
        self.llm = llm if llm is not None else (MockStreamLLM() if self.cfg.mock else StreamLLM(cfg, egress_guard=egress_guard))
        if executor is not None:
            inner = executor
        elif self.cfg.dry_run or self.cfg.mock:
            inner = DryRunExecutor()
        else:
            inner = ActionExecutor(action_delay=self.cfg.action_delay_s,
                                   overlay_ring=self.cfg.overlay_ring)
        self.effects = effects
        self.approval = approval
        if effects is not None:
            from rivulet.effects.approval import ApprovalBroker
            from rivulet.effects.guard import GuardedExecutor
            self._raw_executor = inner
            self.approval = approval or ApprovalBroker()
            self.executor = GuardedExecutor(
                inner, effects, permissions or effects.permissions, self.approval,
                cancel_check=lambda: self._cancel.is_set(),
            )
            if self.background is not None:
                from rivulet.vision.background_stream import WindowDesktopAuthority
                self.executor.desktop_authority = WindowDesktopAuthority(self.background)
        else:
            self._raw_executor = inner
            self.executor = inner
        self.snapshots = snapshots
        self.artifact_reader = artifact_reader
        # D03：实际模型传输统一外发门禁；所有 Stream/反思/重试/fallback 请求经过
        # （egress_guard 已在上方初始化）
        self._provider_handles = dict(provider_handles or {})
        self._task_handles: Dict[str, dict] = {}
        self._task_contexts: Dict[str, object] = {}
        self._screen_source = screen_source
        self._frames_dir = Path(frames_dir) if frames_dir else (
            Path(self.cfg.frames_dir) if self.cfg.frames_dir else (WORKSPACE_ROOT / "screenshots" / "stream"))

        # 事件总线
        self._ev_lock = threading.Lock()
        self._subs: set = set()
        self._recent: deque = deque(maxlen=200)
        self._journal = effects.journal if effects is not None else None
        self._ev_seq = self._journal.max_seq() if self._journal is not None else 0
        self._rt_id = uuid.uuid4().hex[:8]

        # 状态
        self._state_lock = threading.RLock()
        self._state = S_IDLE
        self._state_detail: Dict[str, Any] = {}
        self._busy = False
        self._current: Optional[Dict[str, Any]] = None
        self._last_result: Optional[Dict[str, Any]] = None
        self._tasks_done = 0

        # D01/E03：关闭生命周期与在途活动计数（含外部调用、验证、Journal 持久化）
        self._lifecycle = LIFECYCLE_RUNNING
        self._lifecycle_lock = threading.RLock()
        self._idle_shutdown_reserved = False
        self._drain_cv = threading.Condition(threading.RLock())
        self._inflight: Dict[str, int] = {}
        self._shutdown_result: Optional[ShutdownResult] = None
        self._drain_thread: Optional[threading.Thread] = None
        self._finalize_lock = threading.Lock()
        self._clock = clock
        self._bg_drain_budget_s = 3600.0
        self._journal_write_lock = threading.RLock()
        self._journal_closed_flag = False
        self._cleanup_done: Dict[str, bool] = {}

        # 任务队列 / 线程
        self._queue: "queue.Queue[Optional[dict]]" = queue.Queue()
        self._cancel = threading.Event()
        self._interrupt = threading.Event()
        self._shutdown = threading.Event()
        self._cancel_tokens: Dict[str, CancelToken] = {}
        self._current_cancel_token: Optional[CancelToken] = None
        self._effect_seq = 0
        # C01：共享 bundle 租约由 build_guarded_stream_runtime 注入；close() 只释放
        # 自己的租约，不直接关闭可能仍被其他客户端共享的 Journal。
        self._effect_lease = None
        # C06：任务终态资源（附件引用/缓存）由运行时所有者清理，不依赖 GUI 投影
        self.artifact_store = None
        self._worker: Optional[threading.Thread] = None
        self._watcher: Optional[threading.Thread] = None
        self._started = False
        self._auto_watch = self.cfg.auto_watch if auto_watch is None else bool(auto_watch)

        # 帧状态
        self._grab_lock = threading.Lock()
        self._frame_seq = 0
        self._last_frame: Optional[ScreenFrame] = None

        # 观察线程配置
        self._watch_goal: str = ""
        self._watch_cooldown_until = 0.0
        self._done_events: Dict[str, threading.Event] = {}

    # ── D01：在途活动跟踪与关闭生命周期 ─────────────────────────
    @property
    def lifecycle(self) -> str:
        return self._lifecycle

    def reserve_idle_shutdown(self) -> bool:
        """Atomically prevent new submissions only when no task is pending or running."""
        with self._lifecycle_lock:
            with self._drain_cv:
                if (self._lifecycle != LIFECYCLE_RUNNING or self._idle_shutdown_reserved
                        or self._inflight or self._cancel_tokens or self._busy
                        or not self._queue.empty()):
                    return False
                self._idle_shutdown_reserved = True
                return True

    def release_idle_shutdown(self) -> None:
        with self._lifecycle_lock:
            self._idle_shutdown_reserved = False

    def _exit_inflight(self, name: str) -> None:
        with self._drain_cv:
            left = self._inflight.get(name, 0) - 1
            if left <= 0:
                self._inflight.pop(name, None)
            else:
                self._inflight[name] = left
            self._drain_cv.notify_all()

    @contextmanager
    def _activity(self, name: str):
        """登记一项在途活动；退出时唤醒 drain 等待者。"""
        with self._drain_cv:
            self._inflight[name] = self._inflight.get(name, 0) + 1
        try:
            yield
        finally:
            self._exit_inflight(name)

    @contextmanager
    def _admit_external(self, name: str):
        """E03：停止新准入与活动计数登记共用同一把 _lifecycle_lock。

        close() 在 _lifecycle_lock 下切换到 DRAINING 后，任何外部准入立即失败且
        无任何副作用；此前已进入的外部准入已计入 _inflight，close 必然等待它完成。
        """
        with self._lifecycle_lock:
            if self._lifecycle != LIFECYCLE_RUNNING or self._idle_shutdown_reserved:
                raise RuntimeError(f"运行时状态 {self._lifecycle}，拒绝新准入")
            with self._drain_cv:
                self._inflight[name] = self._inflight.get(name, 0) + 1
        try:
            yield
        finally:
            self._exit_inflight(name)

    def _pending_snapshot(self) -> dict:
        with self._drain_cv:
            pending = dict(self._inflight)
        cur = threading.current_thread()
        threads = {}
        for label, t in (("worker", self._worker), ("watcher", self._watcher)):
            if t is not None and t is not cur and t.is_alive():
                threads[label] = True
        if threads:
            pending["threads"] = sorted(threads)
        return pending

    def _wait_drain(self, deadline: float, *, clock: Optional[Callable[[], float]] = None) -> DrainResult:
        """E03：结构化等待结果；只有活动计数为 0、生产者线程退出、Journal 写入完成才 completed。

        ``clock`` 默认真实单调时钟（前台 close(timeout) 的真实等待期限）；
        后台 drain 可注入可控时钟以检验「时钟推进超过 1h 仍有活动不得释放资源」。
        """
        now = clock or time.monotonic
        cur = threading.current_thread()
        while True:
            with self._drain_cv:
                if not self._inflight:
                    break
                left = deadline - now()
                if left <= 0:
                    return DrainResult(False, pending=self._pending_snapshot(),
                                       reason="在途活动超过等待期限仍未完成", timed_out=True)
                self._drain_cv.wait(timeout=max(0.001, min(0.05, left)))
        for t in (self._worker, self._watcher):
            if t is None or t is cur or not t.is_alive():
                continue
            left = deadline - now()
            if left <= 0:
                return DrainResult(False, pending=self._pending_snapshot(),
                                   reason="生产者线程未在期限内退出", timed_out=True)
            t.join(timeout=max(0.001, min(0.05, left)))
            if t.is_alive():
                return DrainResult(False, pending=self._pending_snapshot(),
                                   reason="生产者线程仍存活", timed_out=True)
        return DrainResult(True, pending={})

    def _finalize(self) -> ShutdownResult:
        """最终清理（E03）：仅在活动为 0 时执行；步骤幂等、失败可重试、不提前清空引用。

        顺序：停止生产者（已完成）→ 等待消费者与持久化（已完成）→ 关闭审批消费者
        → 关闭非管理 Journal → 释放 BundleLease → 关闭自有外发门禁存储。
        任一步骤异常或未确认完成：保持 DRAINING，返回 completed=False 与诊断信息。
        """
        with self._finalize_lock:
            with self._lifecycle_lock:
                if self._lifecycle == LIFECYCLE_STOPPED:
                    return self._shutdown_result or ShutdownResult(True, LIFECYCLE_STOPPED)
            # 硬保护：仍有活动计数时绝不清理（即使后台时钟推进超过一小时）
            with self._drain_cv:
                active_left = dict(self._inflight)
            if active_left:
                res = ShutdownResult(False, LIFECYCLE_DRAINING,
                                     pending=active_left,
                                     reason="仍存在在途活动，禁止释放资源")
                with self._lifecycle_lock:
                    self._shutdown_result = res
                return res
            self._started = False
            done = self._cleanup_done
            errors: Dict[str, str] = {}

            # 1) 审批消费者（close() 首次进入 DRAINING 时已尝试唤醒，这里确认并幂等重试）
            if not done.get("approval", False):
                if self.approval is None:
                    done["approval"] = True
                else:
                    try:
                        self.approval.close()
                        closed_flag = getattr(self.approval, "_closed", None)
                        if closed_flag is None or closed_flag.is_set():
                            done["approval"] = True
                        else:
                            errors["approval"] = "approval.close 未确认完成"
                    except Exception as e:
                        errors["approval"] = f"{type(e).__name__}: {e}"

            # 2) Journal（仅非管理 Journal 在此直接关闭；管理 Journal 由最后租约所有者关闭）
            j = getattr(self, "_effect_journal", None)
            if done.get("approval", False) and not done.get("journal", False):
                if j is None or getattr(j, "managed", False):
                    done["journal"] = True
                else:
                    try:
                        with self._journal_write_lock:
                            if not j.closed:
                                j.close()
                            if j.closed:
                                self._journal_closed_flag = True
                                done["journal"] = True
                            else:
                                errors["journal"] = "journal.close 后仍处于打开状态"
                    except Exception as e:
                        errors["journal"] = f"{type(e).__name__}: {e}"

            # 3) 租约释放（前序步骤完成后才执行；失败保留 self._effect_lease 引用以便重试）
            if (done.get("approval", False) and done.get("journal", False)
                    and not done.get("lease", False)):
                lease = getattr(self, "_effect_lease", None)
                if lease is None:
                    done["lease"] = True
                else:
                    try:
                        lease.release()
                        if bool(getattr(lease, "released", True)):
                            # 非管理场景下若租约释放了共享 Journal，标记不再写入
                            if j is not None and getattr(j, "closed", False):
                                with self._journal_write_lock:
                                    self._journal_closed_flag = True
                            self._effect_lease = None
                            done["lease"] = True
                        else:
                            errors["lease"] = "lease.release 后租约仍为已持有状态"
                    except Exception as e:
                        errors["lease"] = f"{type(e).__name__}: {e}"

            # 4) 自有外发门禁审计存储/监听器（不影响执行资源锁，但仍须幂等关闭）
            if (done.get("lease", False) and not done.get("egress", False)):
                if self._owns_egress_guard and self.egress_guard is not None:
                    try:
                        self.egress_guard.close()
                    except Exception as e:
                        errors["egress"] = f"{type(e).__name__}: {e}"
                        with self._lifecycle_lock:
                            self._shutdown_result = ShutdownResult(
                                False, LIFECYCLE_DRAINING,
                                pending={"cleanup_errors": dict(errors)},
                                reason="外发门禁审计资源关闭失败: " + str(errors["egress"]))
                        return self._shutdown_result
                done["egress"] = True

            if errors:
                # 清理失败保持 DRAINING（可诊断、可通过再次 close() 重试失败步骤）
                res = ShutdownResult(
                    False, LIFECYCLE_DRAINING,
                    pending={"cleanup_errors": errors,
                             "done_steps": sorted(k for k, v in done.items() if v)},
                    reason="最终清理步骤失败（可重试）: " +
                           "; ".join(f"{k}: {v}" for k, v in errors.items()))
                with self._lifecycle_lock:
                    self._lifecycle = LIFECYCLE_DRAINING
                    self._shutdown_result = res
                return res

            res = ShutdownResult(True, LIFECYCLE_STOPPED)
            with self._lifecycle_lock:
                self._lifecycle = LIFECYCLE_STOPPED
                self._shutdown_result = res
            return res

    def _start_background_drain(self) -> None:
        if self._drain_thread is not None and self._drain_thread.is_alive():
            return

        def _drain():
            # E03：后台超时绝不调用 _finalize()；继续等待并保留租约/Journal/诊断状态
            while True:
                dr = self._wait_drain(
                    self._clock() + self._bg_drain_budget_s, clock=self._clock)
                if dr.completed:
                    break
                with self._lifecycle_lock:
                    if self._lifecycle == LIFECYCLE_STOPPED:
                        return
                    self._shutdown_result = ShutdownResult(
                        False, LIFECYCLE_DRAINING, pending=dr.pending,
                        reason=f"后台 drain 超时，继续保留资源等待: {dr.reason}")
            self._finalize()

        self._drain_thread = threading.Thread(
            target=_drain, name="rivulet-stream-drain", daemon=True)
        self._drain_thread.start()

    # ── 事件 ────────────────────────────────────────────────────
    def subscribe(self, callback: Callable[[dict], None]) -> Callable[[], None]:
        """订阅事件；返回取消订阅函数。回调在发射线程中同步执行，须轻量。"""
        with self._ev_lock:
            self._subs.add(callback)

        def _unsub():
            with self._ev_lock:
                self._subs.discard(callback)
        return _unsub

    def _emit(self, etype: str, **data: Any) -> dict:
        if etype.startswith(("action", "task.", "parse.")) or etype == "reflect":
            raw_event("computer_event", type=etype, data=data)
        with self._ev_lock:
            # C01：多个运行时共享同一 Journal 时，事件 seq 必须全局唯一，
            # 否则 (task_id, seq) / event_id 冲突会被幂等丢弃（静默丢终态）。
            with _JOURNAL_EMIT_LOCK:
                if self._journal is not None:
                    try:
                        self._ev_seq = max(self._ev_seq, self._journal.max_seq())
                    except Exception:
                        pass
                self._ev_seq += 1
                ts = time.time()
                ev = {"seq": self._ev_seq, "ts": ts, "type": etype, "data": data,
                      "event_id": f"ev-{self._rt_id}-{self._ev_seq}"}
                # A08：Journal 是任务状态的权威来源，持久化后再通知订阅者
                if self._journal is not None:
                    from rivulet.kernel.event_bus import Event
                    jev = Event(
                        event_id=ev["event_id"], task_id=str(data.get("task_id") or ""),
                        seq=ev["seq"], type=etype, source="runtime", timestamp=ts,
                        payload=dict(data), schema_version=1,
                    )
                    try:
                        with self._journal_write_lock:
                            # E03：Journal 一旦关闭，任何线程不得再向其写入
                            if not self._journal_closed_flag and not self._journal.closed:
                                with self._activity("journal.append"):
                                    self._journal.append(jev)
                    except Exception:
                        pass
            self._recent.append(ev)
            subs = list(self._subs)
        for cb in subs:
            try:
                cb(ev)
            except Exception:
                pass
        return ev

    def recent_events(self, limit: int = 100) -> List[dict]:
        """回放最近事件；超出内存环形窗口时从 Journal 持久日志读取。"""
        with self._ev_lock:
            recent = list(self._recent)
            if self._journal is not None and limit > 200:
                rows = self._journal.read(after_seq=max(0, self._ev_seq - limit), limit=limit)
                return [self._from_journal_event(e) for e in rows]
            return recent[-limit:]

    def events_after(self, after_seq: int, limit: int = 1000) -> List[dict]:
        """按序读取续传页；有 Journal 时不受内存环形窗口限制。"""
        with self._ev_lock:
            if self._journal is not None:
                return [self._from_journal_event(e) for e in
                        self._journal.read(after_seq=after_seq, limit=limit)]
            return [e for e in self._recent if e["seq"] > after_seq][:limit]

    def event_high_water(self) -> int:
        """包括重启前已写入 Journal 的序号。"""
        with self._ev_lock:
            return self._ev_seq

    @staticmethod
    def _from_journal_event(e) -> dict:
        return {"seq": e.seq, "ts": e.timestamp, "type": e.type,
                "data": dict(e.payload), "event_id": e.event_id}

    def subscribe_from(self, after_seq: int, callback: Callable[[dict], None],
                       *, page_size: int = 1000) -> Callable[[], None]:
        """高水位边界订阅（A08 / R11 / C06）：按 seq 分页回放到固定高水位，
        回放期间实时事件先缓冲，回放完成后按序交接；事件显式标记 ``replay``。

        - 不再受单次 10000 条上限限制：按 seq 分页直到固定 high_water；
        - 回放事件带 ``replay=True``，实时事件带 ``replay=False``；
        - 重复 event_id / seq 去重。
        """
        delivered: set = set()
        pending: list = []
        state = {"replaying": True, "last_seq": int(after_seq)}

        def deliver(ev: dict, *, is_replay: bool) -> None:
            key = ev.get("event_id") or ev.get("seq")
            if key in delivered:
                return
            delivered.add(key)
            out = dict(ev)
            out["replay"] = bool(is_replay)
            callback(out)

        def live(ev: dict) -> None:
            if state["replaying"]:
                pending.append(ev)
                return
            if ev["seq"] > state["last_seq"]:
                deliver(ev, is_replay=False)

        with self._ev_lock:
            high_water = self._ev_seq
            self._subs.add(live)
            replay: list = []
            if self._journal is not None:
                cursor = int(after_seq)
                while True:
                    rows = self._journal.read(after_seq=cursor, limit=page_size)
                    if not rows:
                        break
                    rows = [e for e in rows if e.seq <= high_water]
                    if not rows:
                        break
                    replay.extend(self._from_journal_event(e) for e in rows)
                    last = rows[-1].seq
                    if last <= cursor:
                        break
                    cursor = last
                    if len(rows) < page_size:
                        break
            else:
                replay = [e for e in self._recent
                          if int(after_seq) < e["seq"] <= high_water]
        for ev in replay:
            deliver(ev, is_replay=True)
        if replay:
            state["last_seq"] = max(state["last_seq"], replay[-1]["seq"])
        state["replaying"] = False
        # 回放期间缓冲的实时事件按 seq 排序后交接，避免与历史乱序
        for ev in sorted(pending, key=lambda e: e.get("seq", 0)):
            if ev["seq"] > state["last_seq"]:
                deliver(ev, is_replay=False)

        def _unsub():
            with self._ev_lock:
                self._subs.discard(live)
        return _unsub

    def _set_state(self, state: str, task_id: str = "", **detail: Any) -> None:
        with self._state_lock:
            if state == self._state and detail == self._state_detail:
                return
            self._state = state
            self._state_detail = dict(detail)
        self._emit("state", state=state, task_id=task_id, **detail)

    # ── 帧抓取 ──────────────────────────────────────────────────
    def _grab(self, label: str, emit: bool = True, screen_source=None) -> ScreenFrame:
        with self._grab_lock:
            self._frame_seq += 1
            seq = self._frame_seq
            src = screen_source if screen_source is not None else self._screen_source
            if src is not None:
                frame = src(seq=seq, label=label)
            else:
                frame = capture_frame(max_edge=self.cfg.max_edge, quality=self.cfg.jpeg_quality,
                                      seq=seq, label=label)
            frame.seq = seq
            frame.label = label
            if self.cfg.save_frames:
                try:
                    save_frame(frame, self._frames_dir)
                except Exception:
                    pass
            prev = self._last_frame
            frame.diff = visual_diff_ratio(prev, frame) if prev is not None else 0.0
            self._last_frame = frame
        if emit:
            self._emit("frame", **frame.meta())
        return frame

    @property
    def latest_frame(self) -> Optional[ScreenFrame]:
        return self._last_frame

    def _mapper(self, frame: ScreenFrame) -> CoordMapper:
        return CoordMapper(frame_w=frame.width, frame_h=frame.height,
                           phys_w=frame.phys_width, phys_h=frame.phys_height,
                           space=self.cfg.coord_space)

    # ── 生命周期 ────────────────────────────────────────────────
    def start(self) -> "StreamRuntime":
        with self._lifecycle_lock:
            if self._lifecycle == LIFECYCLE_STOPPED:
                return self
            if self._started:
                return self
            self._started = True
        self._shutdown.clear()
        self._worker = threading.Thread(target=self._worker_loop, name="rivulet-stream-worker", daemon=True)
        self._worker.start()
        if self._auto_watch:
            self._watcher = threading.Thread(target=self._watch_loop, name="rivulet-stream-watch", daemon=True)
            self._watcher.start()
        return self

    def close(self, timeout: float = 2.0) -> ShutdownResult:
        """D01：RUNNING → DRAINING → STOPPED；等待在途/验证/持久化完成后才清理。

        超时返回 ``ShutdownResult(completed=False, state="DRAINING", pending=...)``，
        保留 Journal、资源锁与工作区租约；后台继续 drain，也可由调用方再次 close(timeout=...)
        等待。重复 close 幂等。禁止当前工作线程 join 自身。
        """
        with self._lifecycle_lock:
            if self._lifecycle == LIFECYCLE_STOPPED:
                return self._shutdown_result or ShutdownResult(True, LIFECYCLE_STOPPED)
            first = self._lifecycle == LIFECYCLE_RUNNING
            self._lifecycle = LIFECYCLE_DRAINING
        if first:
            # 进入 DRAINING：停止新任务/新动作准入、停止观察器、取消排队任务并唤醒审批等待
            self._shutdown.set()
            self._interrupt.set()
            self.cancel("shutdown")
            try:
                self._queue.put_nowait(None)
            except Exception:
                pass
            if self.approval is not None:
                try:
                    self.approval.close()
                except Exception:
                    pass
            with self._drain_cv:
                self._drain_cv.notify_all()
        deadline = time.monotonic() + max(0.0, float(timeout))
        dr = self._wait_drain(deadline)
        if dr.completed:
            return self._finalize()
        self._start_background_drain()
        return ShutdownResult(False, LIFECYCLE_DRAINING,
                              pending=self._pending_snapshot(),
                              reason="在途操作或持久化尚未完成，保留 Journal/资源锁/租约")

    # ── D03 / E01：统一模型外发门禁 ───────────────────────────────────
    def _egress_call(self, task_id: str, llm, payload: dict, send_fn, *,
                     provider: Optional[str] = None, endpoint: Optional[str] = None,
                     cancel_token=None, ok_predicate=None, run_id: str = "",
                     attempt: int = 0):
        """所有 Stream / 反思 / 重试 / fallback 请求必须经 EgressGuard（禁止 BYPASS）。"""
        from rivulet.stream.llm import LLMResponse
        from rivulet.effects.transport import egress_context_scope
        guard = self.egress_guard
        if guard is None:
            # E01：缺失门禁绝不调用 send_fn，结构化拒绝且发送次数为零
            return LLMResponse(content="", error="缺少外发门禁，拒绝发送",
                               stop_reason="egress_denied"), {
                "state": "FAILED", "request_id": "", "reason": "missing-egress-guard"}
        prov = str(provider or getattr(llm, "model_label", "")
                   or getattr(llm, "model", "") or "model")
        ep = str(endpoint or getattr(llm, "endpoint", "")
                 or getattr(llm, "base_url", "") or f"inproc://{prov}")
        atts = guard.sources_for(task_id) if hasattr(guard, "sources_for") else []
        req_id = f"{task_id}-{uuid.uuid4().hex[:12]}"
        run = str(run_id or task_id or "stream")
        try:
            client = getattr(llm, "client", None)
            transport_managed = (
                getattr(client, "guarded_transport", None) is not None
                or bool(getattr(llm, "_egress_transport_managed", False)))
            with egress_context_scope(
                    task_id=str(task_id), run_id=run,
                    cancel_token=cancel_token,
                    attachments=(atts if atts else None)):
                if transport_managed and getattr(client, "guarded_transport", None) is not None:
                    # 真实传输层 GuardedTransport 每次 HTTP attempt 独立准入，
                    # 此处不再重复准入同一逻辑请求，避免一次批准消耗两次凭据。
                    resp = send_fn()
                    return resp, {"state": "TRANSPORT_GUARDED", "request_id": req_id}
                return guard.guard_call(
                    task_id=str(task_id), request_id=req_id, endpoint=ep, provider=prov,
                    payload=payload, send_fn=send_fn, attachments=atts,
                    auto_authorize=True, run_id=run, attempt=int(attempt),
                    cancel_token=cancel_token, ok_predicate=ok_predicate)
        except Exception as e:
            from rivulet.effects.transport import EgressSendUnknownError
            stop_reason = ("egress_unknown" if isinstance(e, EgressSendUnknownError)
                           else "egress_denied")
            return LLMResponse(content="", error=f"外发门禁拒绝/失败: {e}",
                               stop_reason=stop_reason), {
                "state": "FAILED", "request_id": req_id, "reason": str(e)}

    # ── 任务接口 ────────────────────────────────────────────────
    def next_task_id(self) -> str:
        """预分配 task_id（供上游在入队前绑定附件与 provider 快照）。"""
        return uuid.uuid4().hex[:8]

    def submit(self, task, source: str = "user", *, task_id: Optional[str] = None) -> str:
        """提交任务（入队），返回 task_id。接受 str 或结构化 TaskRequest（B05）。

        TaskRequest 的不可变 ArtifactRef 与 mode 绑定到任务上下文，终态释放；
        模型只按 artifact_id 读取，任务 ID 由运行时绑定，不支持的模式明确拒绝。
        """
        mode = "auto"
        attachments = ()
        if hasattr(task, "attachments") and hasattr(task, "text"):
            # 结构化 TaskRequest envelope
            task_id = str(getattr(task, "task_id", "") or task_id or uuid.uuid4().hex[:8])
            mode = str(getattr(task, "mode", "auto") or "auto")
            attachments = tuple(getattr(task, "attachments", ()) or ())
            task = str(getattr(task, "text", "") or "").strip()
        else:
            task = str(task or "").strip()
            task_id = str(task_id) if task_id else uuid.uuid4().hex[:8]
        if not task and not attachments:
            raise ValueError("task 不能为空")
        # E03：停止新准入与活动计数登记使用同一同步边界（_lifecycle_lock）
        with self._admit_external("submit"):
            return self._submit_admitted(task, source, task_id, mode, attachments)

    def _submit_admitted(self, task, source, task_id, mode, attachments) -> str:
        # mode 必须在运行时实际路由；当前实现仅支持 auto / stream，其余明确拒绝
        if mode not in ("auto", "stream"):
            raise ValueError(f"不支持的任务模式: {mode}（当前仅支持 auto / stream）")
        # 由运行时注入附件清单（仅 artifact_id + 显示名，不注入内部路径，不静默上传）
        if attachments:
            desc = "、".join(f"{r.display_name}(artifact_id={r.artifact_id})" for r in attachments)
            manifest = f"[本地附件: {desc}；按 artifact_id 受控读取，未上传外部]"
            task = (task + "\n" if task else "") + manifest
        if not self._started:
            self.start()
        # B07：入队前快照真实 provider 实例，构建不可变 RunContext 统一绑定
        handles = dict(self._provider_handles)
        handles.setdefault("model", self.llm)
        handles.setdefault("vision", self._screen_source)
        handles.setdefault("tools", self._raw_executor)
        handles.setdefault("effects", self.effects)
        from rivulet.kernel.run_context import RunContext
        self._task_contexts[task_id] = RunContext(
            task_id=task_id, mode=mode, model=handles.get("model"),
            vision=handles.get("vision"), executor=self.executor,
            tools=handles.get("tools"), effects=handles.get("effects"),
            artifact_reader=self.artifact_reader, config=self.cfg,
            attachments=attachments,
        )
        if self.snapshots is not None:
            from rivulet.kernel.snapshot import ProviderHandle
            hs = tuple(ProviderHandle(name=k, version="active", instance=v)
                       for k, v in handles.items() if v is not None)
            self.snapshots.pin(task_id, config={"source": source}, handles=hs)
        self._task_handles[task_id] = handles
        self._cancel_tokens[task_id] = CancelToken()
        self._done_events[task_id] = threading.Event()
        try:
            self._queue.put({"id": task_id, "task": task, "source": source,
                             "queued_at": time.monotonic()})
        except Exception:
            # 入队失败立即回滚快照与任务上下文，避免泄漏（R10）
            self._task_handles.pop(task_id, None)
            self._cancel_tokens.pop(task_id, None)
            self._task_contexts.pop(task_id, None)
            if self.snapshots is not None:
                self.snapshots.release(task_id)
            raise
        self._emit("task.queued", task_id=task_id, task=task, source=source,
                   mode=mode, attachments=[{"artifact_id": r.artifact_id,
                                            "display_name": r.display_name,
                                            "size": r.size, "media_type": r.media_type}
                                           for r in attachments])
        if not self._busy:
            self._set_state(S_QUEUED, task_id)
        return task_id

    def wait_for(self, task_id: str, timeout: Optional[float] = None) -> bool:
        """等待某任务结束（task.done 发射后返回 True）。"""
        ev = self._done_events.get(task_id)
        if ev is None:
            return False
        return ev.wait(timeout)

    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        """等待队列清空且没有正在执行的任务。"""
        deadline = None if timeout is None else time.time() + timeout
        while True:
            if not self._busy and self._queue.empty():
                return True
            if deadline is not None and time.time() >= deadline:
                return False
            time.sleep(0.02)

    def cancel_task(self, task_id: str) -> bool:
        """Cancel only this task, including when it is still queued."""
        with self._state_lock:
            token = self._cancel_tokens.get(task_id)
            if token is None:
                return False
            token.cancel()
            if self._current and self._current.get("id") == task_id:
                self._cancel.set()
                self._interrupt.set()
        return True

    def cancel(self, reason: str = "user_stop") -> None:
        """停止当前任务并清空排队任务（流式循环在行/动作边界尽快收尾）。"""
        self._cancel.set()
        self._interrupt.set()
        if self._current_cancel_token is not None:
            self._current_cancel_token.cancel()
        for tok in self._cancel_tokens.values():
            tok.cancel()
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is not None:
                tid = item.get("id", "")
                ev = self._done_events.get(tid)
                if ev is not None:
                    ev.set()
                self._emit("task.dropped", task_id=tid, task=item.get("task", ""), reason=reason)
                # 排队中被丢弃的任务同样发布唯一终态，保证每个已提交任务都有
                # task.done（供 SSE / 控制器释放快照与终止状态），不静默无终态。
                self._emit("task.done", task_id=tid, task=item.get("task", ""),
                           status="stopped", summary=f"排队时被取消: {reason}",
                           steps=0, elapsed=0.0, error="")
                self._release_task_handles(tid)
        self._emit("stop.requested", reason=reason)

    def _release_task_handles(self, task_id: str) -> None:
        """终态幂等释放任务绑定的 provider 句柄、上下文、快照与取消令牌。"""
        self._task_handles.pop(task_id, None)
        self._task_contexts.pop(task_id, None)
        # C03：任务终态清理附件读取缓存中的原始文本
        reader = getattr(self, "artifact_reader", None)
        if reader is not None and hasattr(reader, "clear_task"):
            try:
                reader.clear_task(task_id)
            except Exception:
                pass
        store = getattr(self, "artifact_store", None)
        if store is not None:
            try:
                store.release(task_id)
            except Exception:
                pass
        # E04：任务终态回收外发门禁的任务级索引（撤销/受限/来源/未消费凭据）
        guard = getattr(self, "egress_guard", None)
        if guard is not None and hasattr(guard, "clear_task"):
            try:
                guard.clear_task(task_id)
            except Exception:
                pass
        tok = self._cancel_tokens.pop(task_id, None)
        if tok is not None:
            tok.cancel()
        if self._current_cancel_token is tok:
            self._current_cancel_token = None
        if self.snapshots is not None:
            self.snapshots.release(task_id)

    def set_watch_goal(self, goal: str) -> None:
        self._watch_goal = str(goal or "").strip()

    def update_config(self, patch: dict) -> dict:
        """运行期热更新部分参数（服务端 POST /v1/config 使用）。"""
        allowed = {"proactive_watch", "watch_diff_threshold", "watch_interval_s",
                   "settle_s", "max_steps", "fast_burst_steps", "reflect"}
        for k, v in (patch or {}).items():
            if k == "watch_goal":
                self.set_watch_goal(v)
            elif k in allowed:
                setattr(self.cfg, k, _coerce(v, getattr(self.cfg, k)))
        if "watch_interval_s" in patch:
            self.cfg.watch_interval_s = max(0.2, self.cfg.watch_interval_s)
        self.cfg.watch_diff_threshold = max(0.0, min(1.0, self.cfg.watch_diff_threshold))
        return {"proactive_watch": self.cfg.proactive_watch,
                "watch_diff_threshold": self.cfg.watch_diff_threshold,
                "watch_interval_s": self.cfg.watch_interval_s,
                "watch_goal": self._watch_goal,
                "settle_s": self.cfg.settle_s, "max_steps": self.cfg.max_steps,
                "fast_burst_steps": self.cfg.fast_burst_steps, "reflect": self.cfg.reflect}

    def task_status(self, task_id: str) -> dict | None:
        """Read the authoritative terminal event for this task, including after restart."""
        journal = self._journal
        if journal is not None:
            cursor = 0
            while True:
                page = journal.read(task_id=task_id, after_seq=cursor, limit=500)
                if not page:
                    break
                for event in page:
                    cursor = max(cursor, event.seq)
                    if event.type == "task.done":
                        return dict(event.payload)
                if len(page) < 500:
                    break
        else:
            for event in reversed(self.recent_events(200)):
                data = event.get("data") or {}
                if event.get("type") == "task.done" and data.get("task_id") == task_id:
                    return dict(data)
        with self._state_lock:
            if self._current and self._current.get("id") == task_id:
                return {"task_id": task_id, "status": "running"}
        return None

    def status(self) -> dict:
        with self._state_lock:
            frame = self._last_frame
            return {
                "state": self._state,
                "detail": dict(self._state_detail),
                "busy": self._busy,
                "current": dict(self._current) if self._current else None,
                "queue": self._queue.qsize(),
                "model": getattr(self.llm, "model_label", "unknown"),
                "tasks_done": self._tasks_done,
                "last_result": dict(self._last_result) if self._last_result else None,
                "latest_frame": frame.meta() if frame else None,
                "watch_goal": self._watch_goal,
                "proactive_watch": self.cfg.proactive_watch,
                "config": self.cfg.public_dict(),
            }

    # ── 工作线程 ────────────────────────────────────────────────
    def _worker_loop(self) -> None:
        while not self._shutdown.is_set():
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                break
            try:
                with self._activity("task"):
                    if self._shutdown.is_set():
                        # DRAINING 期间已出队但未开始的任务不再执行外部动作，发布终止态
                        self._finish(item, "stopped", "关闭期间取消未开始任务", 0, time.time())
                    else:
                        self._run_task(item)
            except Exception as e:  # 兜底：任何未捕获异常都不能杀死工作线程
                tid = item.get("id", "")
                self._emit("task.error", task_id=tid, error=f"{type(e).__name__}: {e}")
                self._finish(item, "error", f"内部错误: {e}", 0, time.time(), error=str(e))

    def _finish(self, item: dict, status: str, summary: str, steps: int,
                started: float, error: str = "", *, retry_safe: bool = False,
                dispatched: bool = False, stop_reason: str = "") -> None:
        task_id = item.get("id", "")
        authority = getattr(self.executor, "desktop_authority", None)
        if authority is not None:
            authority.finish(task_id)
        elapsed = round(time.time() - started, 2)
        result = {"task_id": task_id, "task": item.get("task", ""), "status": status,
                  "summary": summary, "steps": steps, "elapsed": elapsed, "error": error,
                  "retry_safe": bool(retry_safe), "dispatched": bool(dispatched),
                  "stop_reason": stop_reason}
        with self._state_lock:
            self._busy = False
            self._current = None
            self._last_result = result
            self._tasks_done += 1
        if status == "error" and error:
            self._emit("task.error", task_id=task_id, error=error)
        timing("任务结束", status=status, reason=stop_reason, steps=steps, dispatched=dispatched)
        self._emit("task.done", **result)
        ev = self._done_events.get(task_id)
        if ev is not None:
            ev.set()
        self._release_task_handles(task_id)
        self._set_state(S_IDLE, task_id)
        if not self._shutdown.is_set():
            self._cancel.clear()
            self._interrupt.clear()

    # ── 单任务执行 ──────────────────────────────────────────────
    @trace_stream_execution
    def _run_task(self, item: dict) -> None:
        task_id, goal = item["id"], item["task"]
        with self._state_lock:
            token = self._cancel_tokens.get(task_id)
            cancelled = token is None or token.cancelled
        if cancelled:
            self._finish(item, "stopped", "任务已取消", 0, time.time())
            return
        source = item.get("source", "user")
        # B07：从不可变 RunContext 取模型/视觉/执行器/工具/附件读取器，
        # 禁止执行期间重新读取全局 active provider（A07 / R09）
        ctx = self._task_contexts.get(task_id)
        llm = (ctx.model if ctx is not None else None) or self.llm
        executor = (ctx.executor if ctx is not None else None) or self.executor
        artifact_reader = (ctx.artifact_reader if ctx is not None else None) or self.artifact_reader
        vision = (ctx.vision if ctx is not None else None) or self._screen_source

        def grab(label: str, emit: bool = True) -> ScreenFrame:
            start = time.monotonic()
            frame = self._grab(label, emit=emit, screen_source=vision)
            timing("截图", start, label=label, frame_id=frame.seq, jpeg_bytes=len(frame.jpeg))
            return frame

        started = time.time()
        with self._state_lock:
            self._busy = True
            self._current = {"id": task_id, "task": goal, "source": source, "started": started}
            self._cancel.clear()
            self._interrupt.clear()
            self._current_cancel_token = self._cancel_tokens.get(task_id) or CancelToken()
            if self._current_cancel_token.cancelled:
                self._cancel.set()
                self._interrupt.set()
        self._emit("task.started", task_id=task_id, task=goal, source=source)

        steps = 0
        operations = 0
        operation_limit_hit = False
        denied_reason = ""
        may_have_dispatched = False
        retry_safe = False
        stop_reason = ""
        failed_completion_attempts = 0
        stale_retries = 0
        screen_unstable = False
        from rivulet.vision.act import detect_browser_task_goal
        browser_task = detect_browser_task_goal(goal)["is_browser_task"]
        launch_attempts = {}
        repeated_cycles = 0
        empty_turns = 0
        unchanged_observations = 0
        reflect_rounds = 0
        if hasattr(self, "cua_preferences"):
            self.cfg.max_steps = self.cua_preferences()["max_steps"]
        from rivulet.stream.context_compaction import resolve_context_window
        context_window = resolve_context_window(self.cfg.context_window_tokens)
        status = "max_steps"
        summary = ""
        error = ""
        claimed_done = False
        claimed_summary = ""
        action_failed = False
        step_sigs: List[str] = []
        history_lines: List[str] = []
        frame: Optional[ScreenFrame] = None
        # 行为终止标记：done / 取消 / 异常流之后禁止再执行任何动作
        terminated = False
        # 观察屏障：界面切换（GUI 动作）后需重新抓帧，过期 frame_id 的坐标拒绝执行
        barrier_seq = 0
        unverified = False

        try:
            self._set_state(S_OBSERVING, task_id, label="initial")
            frame = grab("initial")
            messages: List[dict] = [
                {"role": "system", "content": build_fast_system(
                    self.cfg.coord_space,
                    blocked_combos=self.cua_preferences().get("blocked_combos")
                    if hasattr(self, "cua_preferences") else None)
                    + ("\n当前为后台窗口模式。仅操作所选窗口。点击输入框后使用 type，"
                       "文本通过可访问控件写入。系统快捷键不可用，滚动需要可访问的滚动控件。"
                       "动作回执仅表示投递，观察下一帧确认结果。" if self.background else "")},
                {"role": "user", "content": [
                    {"type": "text", "text": task_prompt(goal, frame.width, frame.height, self.cfg.coord_space,
                                                          workspace=getattr(self, "workspace", WORKSPACE_ROOT))},
                    {"type": "image_url", "image_url": {"url": frame.data_uri()}},
                ]},
            ]

            while steps < self.cfg.max_steps and not self._cancel.is_set():
                from rivulet.stream.context_compaction import compact_cua_messages
                steps += 1
                set_trace_step(steps)
                step_start = time.monotonic()
                messages, compacted = compact_cua_messages(messages, context_window)
                timing("准备上下文", step_start, messages=len(messages), compacted=compacted,
                       frame_id=frame.seq)
                if compacted:
                    self._emit("context.compacted", task_id=task_id, step=steps)
                terminated = False  # 新一轮模型流开始，重置 done 终止标记
                self._set_state(S_THINKING, task_id, step=steps)
                before = frame
                mapper = self._mapper(before)
                parser = LineActionParser()
                results: List[dict] = []
                step_action_lines: List[str] = []
                step_sigs_this: List[str] = []
                st = {"done": False, "done_summary": "", "says": []}
                assistant_chunks: List[str] = []

                def handle(cmd: ActionCommand, _step=steps) -> None:
                    nonlocal frame, mapper, barrier_seq, terminated, action_failed
                    nonlocal operations, operation_limit_hit
                    nonlocal denied_reason, failed_completion_attempts
                    nonlocal may_have_dispatched
                    nonlocal loop_reason
                    if self._cancel.is_set() or terminated or self._lifecycle != LIFECYCLE_RUNNING:
                        return  # done / 取消 / 关闭 / 异常流后禁止后续新动作
                    if screen_unstable and cmd.name in GUI_ACTIONS:
                        results.append({"name": cmd.name, "action": cmd.raw, "ok": False,
                                        "dispatched": False, "stale": True,
                                        "detail": "屏幕仍在变化，等待稳定后重新观察"})
                        terminated = True
                        return
                    if cmd.name not in ("say", "done", "stop"):
                        if operations >= self.cfg.max_steps:
                            operation_limit_hit = True
                            terminated = True
                            return
                        operations += 1
                    if browser_task:
                        from rivulet.stream.browser_launch import launch_signature
                        launch = launch_signature(cmd)
                        if launch and launch_attempts.get(launch, 0) >= 2:
                            loop_reason = "已两次尝试相同的浏览器启动或切换操作，仍未确认目标窗口，已停止重复操作。"
                            terminated = True
                            return
                    step_action_lines.append(cmd.raw)
                    cmd.frame_id = frame.seq if frame is not None else 0
                    if cmd.name == "say":
                        text = cmd.args.get("text", "")
                        st["says"].append(text)
                        self._emit("say", task_id=task_id, step=_step, text=text)
                        results.append({"ok": True, "action": "say", "name": "say",
                                        "detail": text, "gui": False})
                        history_lines.append(f"step {_step}: say \"{text}\"")
                        return
                    if cmd.name == "stop":
                        terminated = True
                        st["stop"] = cmd.args.get("summary") or "需要用户接手"
                        self._emit("action", task_id=task_id, step=_step, name="stop",
                                   raw=cmd.raw, frame_id=cmd.frame_id)
                        return
                    if cmd.name == "done":
                        terminated = True  # 终态标记：同一流后续动作一律不再执行
                        st["done"] = True
                        st["done_summary"] = cmd.args.get("summary", "")
                        self._emit("action", task_id=task_id, step=_step, name="done",
                                   raw=cmd.raw, args=cmd.args)
                        history_lines.append(f"step {_step}: done \"{st['done_summary']}\"")
                        return
                    if cmd.name == "screenshot":
                        terminated = True
                        # 观察屏障：显式重新抓帧并刷新坐标映射
                        frame = grab(f"step{_step}-barrier")
                        mapper = self._mapper(frame)
                        barrier_seq = frame.seq
                        results.append({"ok": True, "action": "screenshot", "name": "screenshot",
                                        "detail": "重新观察", "gui": False, "frame_id": frame.seq})
                        return
                    if cmd.name == "read_artifact":
                        # B05：受控附件读取，task_id 由运行时绑定，模型仅提供 artifact_id
                        aid = cmd.args.get("artifact_id", "")
                        reader = artifact_reader
                        if reader is None:
                            out = {"ok": False, "action": "read_artifact", "name": "read_artifact",
                                   "detail": "附件读取器未配置", "gui": False,
                                   "artifact_id": aid}
                        else:
                            provider_label = (getattr(llm, "model_label", "")
                                              or getattr(llm, "model", "") or "model")
                            data = reader.read(
                                aid, task_id,
                                max_bytes=cmd.args.get("max_bytes"),
                                offset=int(cmd.args.get("offset", 0) or 0),
                                page_start=cmd.args.get("page_start"),
                                page_end=cmd.args.get("page_end"),
                                para_start=cmd.args.get("para_start"),
                                para_end=cmd.args.get("para_end"),
                                sheet=cmd.args.get("sheet"),
                                cell_range=cmd.args.get("cell_range"),
                                provider=provider_label,
                                cancel_token=self._current_cancel_token)
                            out = {"ok": bool(data.get("ok")), "action": "read_artifact",
                                   "name": "read_artifact", "gui": False,
                                   "artifact_id": aid,
                                   "detail": (data.get("text", "") if data.get("ok")
                                              else data.get("reason", "附件读取失败"))}
                            out.update({k: v for k, v in data.items()
                                        if k in ("display_name", "media_type", "size",
                                                 "bytes", "chars", "pages", "truncated")})
                        results.append(out)
                        # C03：持久化事件仅记录元数据，不保存原始附件文本
                        meta = {k: out.get(k) for k in
                                ("ok", "artifact_id", "display_name", "media_type",
                                 "size", "bytes", "chars", "pages", "truncated")
                                if out.get(k) is not None}
                        meta["reason"] = "" if out.get("ok") else str(out.get("detail", ""))[:200]
                        self._emit("artifact.read", task_id=task_id, step=_step, **meta)
                        history_lines.append(
                            f"step {_step}: read_artifact {aid} → "
                            f"{'成功' if out['ok'] else '失败'} {str(out.get('detail', ''))[:400]}")
                        return
                    # 过期坐标拒绝执行：动作显式携带旧 frame_id 时拒绝
                    explicit_fid = cmd.args.get("frame_id")
                    if (explicit_fid is not None and frame is not None
                            and int(explicit_fid) < barrier_seq):
                        action_failed = True
                        self._emit("action.rejected", task_id=task_id, step=_step, name=cmd.name,
                                   raw=cmd.raw, frame_id=int(explicit_fid), expected=barrier_seq,
                                   reason="stale_frame")
                        results.append({"ok": False, "action": cmd.name, "name": cmd.name,
                                        "detail": "过期坐标（界面已切换，需重新观察）",
                                        "gui": False, "frame_id": int(explicit_fid), "stale": True})
                        return
                    sig = cmd.signature()
                    if sig:
                        step_sigs_this.append(sig)
                    self._set_state(S_ACTING, task_id, step=_step, action=cmd.raw)
                    self._emit("action", task_id=task_id, step=_step, name=cmd.name,
                               raw=cmd.raw, args=cmd.args, frame_id=cmd.frame_id)
                    action_start = time.monotonic()
                    timing("动作开始", action=cmd.name, frame_id=cmd.frame_id)
                    # An exception from the executor may occur after input was
                    # sent. Assume dispatch until the result proves otherwise.
                    previously_dispatched = may_have_dispatched
                    may_have_dispatched = True
                    if cmd.name == "wait":
                        may_have_dispatched = previously_dispatched
                        seconds = min(30.0, max(0.0, float(cmd.args.get("seconds", 0))))
                        cancelled = self._cancel.wait(seconds)
                        res = {"ok": not cancelled, "name": "wait", "gui": False,
                               "action": f"wait({seconds:g}s)", "dispatched": False}
                        terminated = True
                    elif isinstance(executor, GuardedExecutor):
                        # C08：逻辑动作身份由 GuardedExecutor 按 (task_id, step, 动作序号)
                        # 确定性分配，不再使用运行时全局序号；锁内重验截图有效性。
                        action_frame = frame
                        diff_threshold = max(0.005, float(
                            getattr(self.cfg, "watch_diff_threshold", 0.03)))

                        def _frame_check(fid, _cmd, _af=action_frame,
                                         _thr=diff_threshold, _step=_step):
                            if _cmd.name not in GUI_ACTIONS:
                                return True, ""
                            if _af is None:
                                return True, ""
                            fresh = grab(f"step{_step}-precheck", emit=False)
                            check_start = time.monotonic()
                            diff = target_visual_diff(_af, fresh, _cmd, mapper)
                            threshold = max(_thr, 0.10) if _cmd.name in {"click", "move", "scroll", "drag"} else _thr
                            timing("画面校验", check_start, action=_cmd.name, frame_id=fresh.seq,
                                   diff=round(diff, 4), threshold=threshold, accepted=diff <= threshold)
                            if diff > threshold:
                                return False, "stale_frame"
                            return True, ""

                        res = executor.execute(
                            cmd, mapper, task_id=task_id, step=_step,
                            frame_id=cmd.frame_id,
                            cancel_token=self._current_cancel_token,
                            frame_check=_frame_check,
                            task_goal=goal,
                        )
                    else:
                        res = executor.execute(cmd, mapper)
                    # Unknown outcomes are treated as possibly dispatched. Only
                    # explicit pre-dispatch rejection (or the frame barrier)
                    # proves it is safe to consider a new task attempt.
                    if not (res.get("dispatched") is False or
                            (res.get("stale") and not res.get("grant_denied"))):
                        may_have_dispatched = True
                    else:
                        may_have_dispatched = previously_dispatched
                    res.setdefault("step", _step)
                    timing("动作结束", action_start, action=cmd.name, ok=bool(res.get("ok")),
                           stale=bool(res.get("stale")), frame_id=cmd.frame_id)
                    if cmd.name in GUI_ACTIONS:
                        action_failed = not bool(res.get("ok"))
                        if not action_failed:
                            failed_completion_attempts = 0
                    res["frame_id"] = cmd.frame_id
                    results.append(res)
                    self._emit("action.result", task_id=task_id, **res)
                    if res.get("approval_stale"):
                        self._emit("action.rejected", task_id=task_id, step=_step,
                                   name=cmd.name, raw=cmd.raw, reason="stale_frame")
                    recoverable = (res.get("recoverable") is True and
                                   res.get("dispatched") is False and
                                   not res.get("grant_denied"))
                    if res.get("grant_denied") or (res.get("denied") and
                            not res.get("stale") and not recoverable):
                        denied_reason = str(res.get("detail") or "操作未获授权")
                        terminated = True
                    if res.get("stale") or recoverable:
                        # Stop this model stream. Its remaining coordinates
                        # refer to the old screen and must never be dispatched.
                        terminated = True
                    if res.get("stale") or recoverable:
                        # C08：界面已变化，拒绝旧坐标并重新观察后再继续
                        self._emit("action.rejected", task_id=task_id, step=_step,
                                   name=cmd.name, raw=cmd.raw,
                                   reason=res.get("detail") or "stale_frame")
                    history_lines.append(
                        f"step {_step}: {cmd.raw} → {'成功' if res.get('ok') else '失败'} {res.get('detail', '')}".rstrip())
                    # 观察屏障：GUI 动作产生界面变化后重新观察，使后续动作关联新 frame_id
                    if res.get("gui") and res.get("ok") and not self._cancel.is_set():
                        if browser_task or (not self.cfg.mock and not self.cfg.reflect):
                            if browser_task and launch:
                                launch_attempts[launch] = launch_attempts.get(launch, 0) + 1
                            terminated = True
                        else:
                            frame = grab(f"step{_step}-post")
                            mapper = self._mapper(frame)
                            barrier_seq = frame.seq

                def on_token(delta: str, _step=steps) -> None:
                    nonlocal terminated
                    assistant_chunks.append(delta)
                    self._emit("token", task_id=task_id, step=_step, delta=delta)
                    if self._cancel.is_set() or terminated:
                        return
                    for cmd in parser.feed(delta):
                        handle(cmd)
                        if self._cancel.is_set() or terminated:
                            parser._buf = ""  # 异常/终止流不 flush 未确认残余命令
                            break

                loop_reason = ""
                from rivulet.stream.interruptible import visual_stream
                resp, _egress_meta = self._egress_call(
                    task_id, llm, {"messages": messages, "max_tokens": self.cfg.max_tokens},
                    lambda: visual_stream(llm, messages, on_token=on_token,
                                          interrupt_event=self._interrupt,
                                          cancel_token=self._current_cancel_token,
                                          max_tokens=self.cfg.max_tokens,
                                          timeout_s=self.cfg.visual_output_timeout_s,
                                          step_finished=lambda: terminated),
                    cancel_token=self._current_cancel_token)
                # 仅正常结束的流才解析残余未换行文本；取消/中断/失败流直接丢弃残余
                clean_stream = (not self._cancel.is_set() and not terminated
                                and not getattr(resp, "failed", False)
                                and getattr(resp, "stop_reason", "") not in {"interrupted", "length"})
                if clean_stream:
                    for cmd in parser.flush():
                        handle(cmd)
                else:
                    parser._buf = ""
                parse_errors = parser.drain_errors()
                for err in parse_errors:
                    self._emit("parse.error", task_id=task_id, step=steps, **err)
                if parse_errors:
                    # A malformed block never executed. Reject completion in
                    # this stream below, then allow a fresh observation.
                    # Keep any prior real GUI failure latched until repaired.
                    results.append({"ok": False, "gui": False, "name": "parse",
                                    "detail": "动作格式无效。请使用单行指令，例如 click 100 200 或 done \"摘要\"。"})

                if self._cancel.is_set() or getattr(resp, "stop_reason", "") == "interrupted":
                    status = "stopped"
                    stop_reason = "user_stopped" if self._cancel.is_set() else "model_interrupted"
                    summary = "任务已被停止"
                    break
                if getattr(resp, "failed", False):
                    status = "error"
                    stop_reason = getattr(resp, "stop_reason", "") or "model_error"
                    error = str(resp.error or "LLM 调用失败")
                    summary = f"模型调用失败: {error}"
                    break
                if resp.stop_reason == "length" and not terminated:
                    status, stop_reason = "incomplete", "truncated_output"
                    summary = "模型输出达到长度上限，未获得完整的下一步指令。"
                    break

                if operation_limit_hit:
                    status = "max_steps"
                    summary = f"达到最大操作步骤 {self.cfg.max_steps}，任务尚未完成"
                    break
                if denied_reason:
                    status = "incomplete"
                    stop_reason = "authorization_denied"
                    summary = f"操作已拒绝，任务已停止。{denied_reason}"
                    break
                if st.get("stop"):
                    status, stop_reason, summary = "incomplete", "agent_stopped", st["stop"]
                    break
                if loop_reason:
                    status, stop_reason, summary = "incomplete", "browser_loop", loop_reason
                    break
                content = resp.content or "".join(assistant_chunks)
                if terminated and step_action_lines:
                    content = "\n".join(step_action_lines)
                if not step_action_lines or (not st["done"] and all(r.get("name") == "say" for r in results)):
                    empty_turns += 1
                    if empty_turns >= 3:
                        status, stop_reason = "incomplete", "no_action"
                        summary = "连续三轮没有可执行动作或完成确认，已停止。"
                        break
                else:
                    empty_turns = 0
                if (st["done"] and not self.cfg.reflect and not action_failed
                        and not parse_errors and not screen_unstable):
                    status, stop_reason = "completed", "agent_done"
                    summary = st["done_summary"] or "任务已完成"
                    timing("确认完成", frame_id=before.seq)
                    break
                messages.append({"role": "assistant", "content": content})

                # 动作后 settle + 抓取新帧（观察闭环）
                any_gui = any(r.get("gui") for r in results)
                if any_gui and self.cfg.settle_s > 0 and not self._cancel.is_set():
                    settle_start = time.monotonic()
                    self._cancel.wait(self.cfg.settle_s)
                    timing("等待界面稳定", settle_start)
                    if self._cancel.is_set():
                        status, stop_reason, summary = "stopped", "user_stopped", "任务已被停止"
                        break
                self._set_state(S_OBSERVING, task_id, step=steps, label="post")
                stale = any(r.get("stale") for r in results)
                if not any_gui and results and results[-1].get("name") == "screenshot":
                    new_frame = frame
                else:
                    new_frame = grab(f"step{steps}")
                if browser_task and any_gui and "key|keys=enter" in step_sigs_this:
                    # A redirect can briefly show a login page before the inbox.
                    # Wait for the first stable pair, with a short upper bound.
                    navigation_start = time.monotonic()
                    for sample in range(5):
                        if self._cancel.wait(0.2):
                            break
                        current = grab(f"step{steps}-navigation{sample}", emit=False)
                        change = visual_diff_ratio(new_frame, current)
                        new_frame = current
                        if change <= 0.015:
                            break
                    timing("页面加载观察", navigation_start, frame_id=new_frame.seq)
                    self._emit("frame", **new_frame.meta())
                if stale or screen_unstable:
                    # A transient overlay can disappear between the model's
                    # screenshot and the dispatch check. Replan only from a
                    # settled view, never replay the rejected input.
                    stable = 0
                    for sample in range(10):
                        if self._cancel.wait(0.25):
                            break
                        current = grab(f"step{steps}-settle{sample}", emit=False)
                        change = visual_diff_ratio(new_frame, current)
                        stable = stable + 1 if change <= 0.03 else 0
                        new_frame = current
                        if stable >= 2:
                            break
                    raw_event("screen_settle", step=steps, stable=stable >= 2,
                              frame_id=new_frame.seq)
                    screen_unstable = stable < 2
                    if self._cancel.is_set():
                        status, stop_reason, summary = "stopped", "user_stopped", "任务已被停止"
                        break
                    self._emit("frame", **new_frame.meta())
                diff = visual_diff_ratio(before, new_frame)
                frame = new_frame
                timing("步骤结束", step_start, frame_id=frame.seq, change=round(diff, 4))
                if (not any_gui and not st["done"] and diff < 0.01
                        and any(r.get("name") in {"wait", "screenshot"} for r in results)):
                    unchanged_observations += 1
                    if unchanged_observations >= 4:
                        status, stop_reason = "incomplete", "no_progress"
                        summary = "连续四次等待或观察后画面仍未变化，已停止。"
                        break
                else:
                    unchanged_observations = 0

                # 循环检测（只统计有副作用的动作签名）
                sigs_this = "|".join(step_sigs_this)
                if sigs_this:
                    step_sigs.append(sigs_this)
                cycle = _detect_cycle(step_sigs)
                note = ""
                if cycle:
                    note = (f"注意：检测到最近动作出现周期为 {cycle} 的重复（疑似循环），"
                            "请换一种思路，或说明无法继续的原因。")
                    self._emit("cycle.detected", task_id=task_id, step=steps, period=cycle)

                if stale:
                    note += ("执行前画面发生变化，上一动作没有发送。请从最新画面重新定位目标。"
                             "不要重复关闭截图工具或处理无关通知。")
                    if screen_unstable:
                        note += "画面仍在变化，请只输出 wait 1 等待稳定。"
                if st["done"] and screen_unstable:
                    note += "画面仍在变化，待稳定后重新确认任务状态。"
                if st["done"] and not action_failed:
                    claimed_done = True
                    claimed_summary = st["done_summary"] or claimed_summary

                obs_text = step_observation_text(
                    steps, self.cfg.max_steps, results, diff,
                    frame.width, frame.height, self.cfg.coord_space, note)
                messages.append({"role": "user", "content": [
                    {"type": "text", "text": obs_text},
                    {"type": "image_url", "image_url": {"url": frame.data_uri()}},
                ]})
                if st["done"] and screen_unstable:
                    continue

                recoverable_results = [r for r in results if r.get("stale") or
                                       (r.get("recoverable") is True and
                                        r.get("dispatched") is False)]
                if recoverable_results:
                    stale_retries += 1
                    if stale_retries >= 3:
                        status = "incomplete"
                        stop_reason = "recoverable_retry_limit"
                        retry_safe = not may_have_dispatched
                        if stale:
                            summary = ("连续三次在执行前检测到画面变化，已停止。"
                                       "最后一项动作未发送，之前的操作可能已生效。")
                        else:
                            summary = ("连续无法执行或核验普通动作，任务已停止。" +
                                       str(recoverable_results[-1].get("detail") or "请检查目标窗口。"))
                        break
                    messages.append({"role": "user", "content":
                        "上一动作未执行。请阅读动作结果中的具体原因，根据最新截图重新观察，"
                        "在原任务授权范围内选择允许的替代动作。该动作之后的指令均未执行。"
                        "授权撤销或敏感操作不得绕过。"})
                    self._emit("action.rejected", task_id=task_id, step=steps,
                               reason="stale_frame_retry")
                    continue
                if any(r.get("gui") and r.get("ok") for r in results):
                    stale_retries = 0
                if cycle and any_gui and diff < 0.01:
                    repeated_cycles += 1
                    if repeated_cycles >= 2:
                        status, stop_reason = "incomplete", "action_loop"
                        summary = "连续检测到重复操作，已停止。请查看最后一次观察结果。"
                        break
                elif any(r.get("gui") and r.get("ok") for r in results):
                    repeated_cycles = 0

                if st["done"] and parse_errors:
                    status = "incomplete"
                    summary = "动作格式有误，无法确认任务完成"
                    break

                if st["done"] and action_failed:
                    failed_completion_attempts += 1
                    claimed_done = False
                    claimed_summary = ""
                    if failed_completion_attempts >= 2:
                        status = "incomplete"
                        summary = "动作连续失败，无法确认任务完成。"
                        break
                    messages.append({"role": "user", "content":
                        "最近的动作执行失败或格式错误。请重新观察并修复，不能将失败视为完成。"})
                    self._emit("action.rejected", task_id=task_id, step=steps,
                               reason="unresolved_action_failure")
                    continue

                # CUA 需要明确的终止动作。未解析的工具调用或散文不能证明任务完成。
                if not step_action_lines and content.strip() and not st["says"]:
                    messages.append({"role": "user", "content":
                        "本轮没有执行任何有效动作。请使用逐行 DSL 输出动作，例如 key ctrl+l、"
                        "type \"https://huggingface.co\"、key enter。每次只输出一条。"
                        "观察结果后用 done \"实际结果\" 结束。不要输出 XML 或工具调用标记。"})
                    self._emit("action.rejected", task_id=task_id, step=steps,
                               reason="invalid_action_format" if parse_errors else "no_action")
                    continue

                need_reflect = bool(st["done"] or (cycle and self.cfg.reflect))
                if not need_reflect:
                    continue

                if self.cfg.reflect and reflect_rounds < self.cfg.reflect_max_rounds:
                    reflect_rounds += 1
                    self._set_state(S_REFLECTING, task_id, step=steps)
                    decision = self._reflect(goal, history_lines, claimed_done,
                                             claimed_summary, steps, frame, note, llm=llm)
                    self._emit("reflect", task_id=task_id, step=steps, decision=decision)
                    if decision.get("unverified"):
                        status = "unverified"
                        unverified = True
                        summary = decision["summary"] or "反思失败，结果未经验证"
                        break
                    if decision["task_completed"] and not claimed_done:
                        messages.append({"role": "user", "content":
                            "请确认目标状态后明确输出 done \"实际结果\"，否则继续执行。"})
                        continue
                    if decision["task_completed"]:
                        status = "completed"
                        summary = decision["summary"] or claimed_summary or "任务完成"
                        break
                    if decision["should_continue"] and steps < self.cfg.max_steps:
                        nxt = decision["next_instruction"] or "请重新观察屏幕并继续完成任务。"
                        messages.append({"role": "user", "content":
                                         f"[慢思考指示] 任务尚未完成：{decision['summary']}。下一步：{nxt}"})
                        claimed_done = False
                        claimed_summary = ""
                        continue
                    status = "incomplete"
                    summary = decision["summary"] or "慢思考判定任务未完成且无法继续"
                    break

                # 未启用反思（或反思轮数用尽）：按执行器声明 / 循环结论收尾
                if st["done"]:
                    status = "unverified" if self.cfg.reflect else "completed"
                    unverified = bool(self.cfg.reflect)
                    summary = claimed_summary or ("任务完成（反思轮数用尽，未经慢思考验证）"
                                                  if self.cfg.reflect else "任务完成（未启用慢思考验证）")
                    break

            else:
                # while 正常退出：达到 max_steps 或 cancel
                if self._cancel.is_set():
                    status = "stopped"
                    summary = "任务已被停止"
                elif status == "max_steps":
                    summary = f"达到最大步数 {self.cfg.max_steps} 仍未完成"

            # 达到步数上限时的最终反思（若启用且还有轮数）
            if (status == "max_steps" and self.cfg.reflect
                    and reflect_rounds < self.cfg.reflect_max_rounds
                    and frame is not None and not self._cancel.is_set()):
                reflect_rounds += 1
                self._set_state(S_REFLECTING, task_id, step=steps)
                decision = self._reflect(goal, history_lines, claimed_done,
                                         claimed_summary, steps, frame, "", llm=llm)
                self._emit("reflect", task_id=task_id, step=steps, decision=decision)
                if decision.get("unverified"):
                    status = "unverified"
                    unverified = True
                    summary = decision["summary"] or "反思失败，结果未经验证"
                elif decision["task_completed"] and claimed_done and not action_failed:
                    status = "completed"
                    summary = decision["summary"] or "任务完成"
                else:
                    status = "incomplete"
                    summary = decision["summary"] or summary

        except Exception as e:
            status = "error"
            error = f"{type(e).__name__}: {e}"
            summary = f"执行异常: {error}"
            self._emit("task.error", task_id=task_id, error=error)

        if status == "max_steps":
            summary = summary or "任务结束"
        if unverified:
            self._emit("task.unverified", task_id=task_id, summary=summary)
        self._finish(item, status, summary, steps, started, error=error,
                     retry_safe=retry_safe, dispatched=may_have_dispatched,
                     stop_reason=stop_reason)

    def _reflect(self, goal: str, history_lines: List[str], claimed_done: bool,
                 claimed_summary: str, steps: int, frame: ScreenFrame, note: str,
                 llm=None) -> Dict[str, Any]:
        """慢思考：调用反思模型判定任务是否真正完成（失败时按声明降级）。"""
        hist = "\n".join(history_lines[-40:]) + (f"\n{note}" if note else "")
        msgs = [
            {"role": "system", "content": REFLECT_SYSTEM_PROMPT},
            {"role": "user", "content": [
                {"type": "text", "text": reflect_prompt(goal, hist, claimed_done, claimed_summary,
                                                        steps, self.cfg.max_steps)},
                {"type": "image_url", "image_url": {"url": frame.data_uri()}},
            ]},
        ]
        try:
            from rivulet.stream.interruptible import visual_reflect
            resp, _egress_meta = self._egress_call(
                str((self._current or {}).get("id", "")), llm, {"messages": msgs},
                lambda: visual_reflect(llm, msgs, interrupt_event=self._interrupt,
                                       cancel_token=self._current_cancel_token,
                                       timeout_s=self.cfg.visual_output_timeout_s),
                cancel_token=self._current_cancel_token)
        except Exception as e:
            return {"task_completed": False, "should_continue": False,
                    "summary": f"反思调用异常，结果未经验证: {e}", "next_instruction": "",
                    "unverified": True}
        if getattr(resp, "failed", False):
            return {"task_completed": False, "should_continue": False,
                    "summary": f"反思调用失败，结果未经验证: {str(resp.error)[:80]}",
                    "next_instruction": "", "unverified": True}
        return parse_reflect_json(resp.content or "", fallback_completed=claimed_done)

    # ── 观察线程 ────────────────────────────────────────────────
    def _watch_loop(self) -> None:
        while not self._shutdown.is_set():
            interval = max(0.2, float(self.cfg.watch_interval_s))
            if self._shutdown.wait(interval):
                break
            if self._busy or self._shutdown.is_set():
                continue
            with self._activity("watch"):
                try:
                    frame = self._grab("watch", emit=False)
                except Exception as e:
                    self._emit("watch.error", error=str(e))
                    continue
                self._emit("watch.frame", **frame.meta())
                if frame.diff >= self.cfg.watch_diff_threshold and time.time() >= self._watch_cooldown_until:
                    self._watch_cooldown_until = time.time() + max(1.0, interval * 2)
                    self._emit("watch.change", diff=frame.diff, seq=frame.seq)
                    if (self.cfg.proactive_watch and self._watch_goal and not self._busy
                            and self._queue.empty() and self._lifecycle == LIFECYCLE_RUNNING):
                        try:
                            self.submit(watch_prompt(self._watch_goal, frame.diff), source="watch")
                        except Exception:
                            pass
