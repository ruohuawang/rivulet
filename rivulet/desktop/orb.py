"""Organic Flow 流体角色：三层 QPainterPath 闭合细线，无五官/高光/玻璃球/粒子。

纯数学与纯几何函数不依赖 Qt，可确定性单测（``geometry_at``）。
状态颜色/振幅/角速度来自 ``theme.py``；相位由单调时钟 dt 积分，状态切换保留相位，
280ms smoothstep 从当前渲染值连续插值；审批 450ms 脉冲、完成 800ms 扩散、
错误过渡后冻结并停止 timer、减少动态显示静态关键帧、隐藏/最小化停止计时。

G1.1 E 包（BrandOrb）增量：
- 几何唯一真源 = ``generated_design_tokens.py`` 的 ``flow`` 组（本模块只读）；
- 规格公式集中在 ``flow_radius()``，``orb_radius()`` / ``orb_points()`` 全部转调它；
- 新增 ``BrandOrbWidget``：IDE/工作台/助手头像用的小尺寸品牌标识
  （24–28 DIP），复用 ``FluidOrbWidget`` 的几何与状态机，不新建几何实现。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import List, Optional, Tuple

from rivulet.desktop.theme import FLOW_TOKENS, ORB_STATES, palette

B = float(FLOW_TOKENS["harmonic5Amplitude"])
SAMPLES = int(FLOW_TOKENS["sampleCount"])
LAYERS = int(FLOW_TOKENS["layerCount"])
HARMONIC_3 = int(FLOW_TOKENS["harmonic3"])
HARMONIC_5 = int(FLOW_TOKENS["harmonic5"])
HARMONIC_5_FREQUENCY = float(FLOW_TOKENS["harmonic5Frequency"])
LAYER_ALPHA = tuple(float(value) for value in FLOW_TOKENS["layerAlpha"])
LAYER_PHASE_STEP = float(FLOW_TOKENS["layerPhaseStep"])
LAYER_RADIUS_STEP = float(FLOW_TOKENS["layerRadiusStep"])
BASE_RADIUS = float(FLOW_TOKENS["baseRadius"])
BREATH_AMP = float(FLOW_TOKENS["breathAmplitude"])
BREATH_OMEGA = float(FLOW_TOKENS["breathOmega"])

TRANSITION_S = float(FLOW_TOKENS["transitionSeconds"])
APPROVAL_PULSE_S = float(FLOW_TOKENS["approvalPulseSeconds"])
APPROVAL_PULSE_AMP = float(FLOW_TOKENS["approvalPulseAmplitude"])
COMPLETED_EXPAND_S = float(FLOW_TOKENS["completedExpandSeconds"])
COMPLETED_EXPAND_AMP = float(FLOW_TOKENS["completedExpandAmplitude"])
STATIC_KEYFRAME_T = float(FLOW_TOKENS["staticKeyframeSeconds"])
STATIC_PHASE = float(ORB_STATES["idle"][2]) * STATIC_KEYFRAME_T
STATIC_BETA = BREATH_OMEGA * STATIC_KEYFRAME_T

LABEL_ALPHA = 0.12
FILL_CENTER_ALPHA = 0.14
FILL_EDGE_ALPHA = 0.10

#: 品牌标识速度倍率（G1.1 合同 5：2.2x）。
#: 优先读取 ``generated_design_tokens.py`` 的 ``flow.speedMultiplier``；该键尚未落到
#: tokens.json 时回退到合同冻结值 2.2（见「待接线事项」：请 A 包补齐该键）。
FLOW_SPEED_MULTIPLIER = float(FLOW_TOKENS.get("speedMultiplier", 2.2))

#: 品牌标识尺寸档位（DIP）。桌宠 56 DIP 保持不变；IDE/工作台与助手头像 24–28 DIP。
BRAND_ORB_SIZE_AVATAR = 24   # 助手消息头像
BRAND_ORB_SIZE_IDE = 26      # IDE / 工作台左上角（与 D 包工作台插槽 26×26 对齐）
BRAND_ORB_SIZE_ALT = 28      # IDE / 工作台品牌标识上档
BRAND_ORB_SIZE_EMPTY = 48    # 空状态插画位
BRAND_ORB_SIZE_PET = 56      # 桌宠（既有 FluidOrbWidget 尺寸）
BRAND_ORB_SIZES = (24, 26, 28, 48, 56)

#: 真实业务活动 → Organic Flow 状态映射（不伪造状态）。
_ACTIVITY_KIND_STATE = {
    "observe": "observing",
    "think": "thinking",
    "action": "acting",
    "action_result": "acting",
    "approval": "approval",
    "error": "error",
    "done": "completed",
}

# 预缓存 96 个角度的三角函数与每层相位偏移（避免每帧逐点三角函数）
_THETAS: Tuple[float, ...] = tuple(2.0 * math.pi * i / SAMPLES for i in range(SAMPLES))
_UX: Tuple[float, ...] = tuple(math.cos(th) for th in _THETAS)
_UY: Tuple[float, ...] = tuple(math.sin(th) for th in _THETAS)
_COS5: Tuple[float, ...] = tuple(math.cos(HARMONIC_5 * th) for th in _THETAS)
_SIN5: Tuple[float, ...] = tuple(math.sin(HARMONIC_5 * th) for th in _THETAS)
_SIN3_PHI: Tuple[Tuple[float, ...], ...] = tuple(
    tuple(math.sin(HARMONIC_3 * th + LAYER_PHASE_STEP * j) for th in _THETAS)
    for j in range(LAYERS)
)
_COS3_PHI: Tuple[Tuple[float, ...], ...] = tuple(
    tuple(math.cos(HARMONIC_3 * th + LAYER_PHASE_STEP * j) for th in _THETAS)
    for j in range(LAYERS)
)


def smoothstep(u: float) -> float:
    u = max(0.0, min(1.0, float(u)))
    return u * u * (3.0 - 2.0 * u)


def ease_out_cubic(u: float) -> float:
    u = max(0.0, min(1.0, float(u)))
    return 1.0 - (1.0 - u) ** 3


def orb_state_spec(state: str) -> Tuple[str, float, float, int]:
    """返回 (color_key, A, omega, fps)；未知状态回退 idle。"""
    return ORB_STATES.get(state, ORB_STATES["idle"])


def state_label(state: str) -> str:
    """状态同时显示文字，不能仅靠颜色区分。"""
    return {
        "idle": "待命",
        "observing": "观察中",
        "thinking": "思考中",
        "acting": "执行中",
        "approval": "待审批",
        "completed": "已完成",
        "error": "出错",
    }.get(state, "待命")


def state_short_label(state: str, status: str = "") -> str:
    """胶囊内短文字：待命默认显示 Rivulet，其余显示真实状态短文字。"""
    if status:
        return status
    if state == "idle":
        return "Rivulet"
    return state_label(state)


def brand_state_from_activity(kind: Optional[str] = None,
                              status: str = "running") -> str:
    """把**真实**业务活动映射为 Organic Flow 状态。

    - 无活动（``kind is None``）→ ``idle``（不伪造任何进行中状态）；
    - ``kind`` 取 D 包 ``ActivityProjection.kind``
      （observe / think / action / action_result / approval / error / done）；
    - ``status`` 取 ``running / done / failed / rejected``；
      - ``failed`` → ``error``；
      - ``rejected`` → ``idle``（被拒绝不是错误）；
      - ``done`` 且 kind == ``done`` → ``completed``；其它 kind 完成 → ``idle``。

    多任务场景下只应传入**当前选中任务**的最新活动，不得混合或臆造状态。
    """
    if not kind:
        return "idle"
    status = (status or "running").lower()
    if status == "failed":
        return "error"
    if status == "rejected":
        return "idle"
    mapped = _ACTIVITY_KIND_STATE.get(str(kind).lower())
    if mapped is None:
        return "idle"
    if status == "done":
        return "completed" if mapped == "completed" else "idle"
    return mapped


def brand_state_from_projection(projection) -> str:
    """从 D 包 ``ActivityProjection``（或任何带 kind/status 的对象）取品牌状态。

    ``projection`` 为 None 时返回 ``idle``。使用鸭子类型，避免 E 包依赖 D 包模块。
    """
    if projection is None:
        return "idle"
    return brand_state_from_activity(
        getattr(projection, "kind", None), getattr(projection, "status", "running"))


# ── 兼容保留的旧纯函数接口（V2 测试直接引用）────────────────────────────
def flow_radius(theta: float, phase: float, amplitude: float, *,
                base_radius: float = BASE_RADIUS,
                phase_offset: float = 0.0) -> float:
    """Organic Flow 规格公式（G1.1 合同 5，参数唯一真源 = tokens.json ``flow`` 组）::

        r = 18 + 2j + A*sin(3θ + phase + 1.4j) + 1.5*cos(5θ - 0.8*phase)

    参数化形式：
    - ``base_radius`` = 18 + 2j（层半径步进 ``layerRadiusStep``）；
    - ``phase_offset`` = 1.4j（层相位步进 ``layerPhaseStep``）；
    - ``phase`` = 全局累计相位（由 omega * dt 积分得到，含 2.2x 速度倍率）；
    - 呼吸项 ``0.35*sin(beta)`` 与完成扩散等附加半径不属于本公式，
      由 ``geometry_at`` 叠加（见 ``geometry_at`` 文档）。
    """
    return (
        float(base_radius)
        + float(amplitude) * math.sin(
            HARMONIC_3 * float(theta) + float(phase) + float(phase_offset))
        + B * math.cos(
            HARMONIC_5 * float(theta) - HARMONIC_5_FREQUENCY * float(phase))
    )


def orb_radius(theta: float, t: float, A: float, omega: float,
               *, R: float = BASE_RADIUS, phi: float = 0.0) -> float:
    """旧版公式：r = R + A sin(3θ + ωt + φ) + B cos(5θ - 0.8ωt)。

    等价于 ``flow_radius(theta, phase=ωt, amplitude=A, base_radius=R,
    phase_offset=phi)``；层 j 取 ``R=18+2j``、``φ=1.4j`` 即为合同公式。
    """
    return flow_radius(theta, float(omega) * float(t), A,
                       base_radius=R, phase_offset=phi)


def orb_points(t: float, A: float, omega: float, *, R: float = BASE_RADIUS,
               layer: int = 0, samples: int = SAMPLES, cx: float = 0.0,
               cy: float = 0.0) -> List[Tuple[float, float]]:
    """旧版采样接口（三层半径递增 2px、相位递增 1.4），供旧数学回归使用。"""
    r_base = R + layer * LAYER_RADIUS_STEP
    phi = layer * LAYER_PHASE_STEP
    pts = []
    for i in range(samples):
        theta = 2.0 * math.pi * i / samples
        r = flow_radius(theta, float(omega) * float(t), A,
                        base_radius=r_base, phase_offset=phi)
        pts.append((cx + r * math.cos(theta), cy + r * math.sin(theta)))
    return pts


@dataclass(frozen=True)
class OrbGeometry:
    """一帧纯几何结果：所有坐标均为绘制区域局部 DIP 坐标。"""

    state: str
    phase: float
    beta: float
    amplitude: float
    omega: float
    color_hex: str
    extra_radius: float
    scale: float
    cx: float
    cy: float
    width: float
    height: float
    pen_width: float
    layers: Tuple[Tuple[Tuple[float, float], ...], ...]

    @property
    def closed(self) -> bool:
        return len(self.layers) == LAYERS and all(len(l) == SAMPLES for l in self.layers)

    def max_point_radius(self) -> float:
        m = 0.0
        for layer in self.layers:
            for x, y in layer:
                d = math.hypot(x - self.cx, y - self.cy)
                if d > m:
                    m = d
        return m

    def layer_max_radius(self, layer: int) -> float:
        return max(math.hypot(x - self.cx, y - self.cy) for x, y in self.layers[layer])


def _parse_size(size) -> Tuple[float, float]:
    if isinstance(size, (int, float)):
        return float(size), float(size)
    if isinstance(size, (tuple, list)) and len(size) >= 2:
        return float(size[0]), float(size[1])
    if hasattr(size, "width") and hasattr(size, "height"):
        return float(size.width()), float(size.height())
    raise ValueError(f"unsupported size: {size!r}")


def _hex_rgb(color_hex: str) -> Tuple[int, int, int]:
    h = color_hex.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _rgb_hex(rgb: Tuple[float, float, float]) -> str:
    return "#{:02X}{:02X}{:02X}".format(
        int(round(max(0.0, min(255.0, rgb[0])))),
        int(round(max(0.0, min(255.0, rgb[1])))),
        int(round(max(0.0, min(255.0, rgb[2])))),
    )


def state_color_hex(state: str, theme: str = "dark") -> str:
    color_key = orb_state_spec(state)[0]
    return palette(theme).get(color_key, palette(theme)["accent"])


def geometry_at(state: str, t: float, size, *,
                phase: Optional[float] = None, beta: Optional[float] = None,
                A: Optional[float] = None, extra_radius: float = 0.0,
                theme: str = "dark", color_hex: Optional[str] = None,
                cx: Optional[float] = None, cy: Optional[float] = None,
                base_radius: float = BASE_RADIUS) -> OrbGeometry:
    """纯函数几何：返回 7 态统一模型在 (t, size) 下的三层闭合采样点。

    模型（合同 6.2）::
        r_j(theta) = R0 + layer_radius_step*j + A*sin(harmonic3*theta + phase + layer_phase_step*j)
                     + B*cos(harmonic5*theta - harmonic5_frequency*phase)
                     + breath_amplitude*sin(beta) + extra_radius

    每帧统一缩放：预留描边与完成 6 单位扩散余量；常态外缘名义直径约 44 DIP
    （56×56 绘制区，scale=1 时 2*22=44），完成扩散外径上限约 50 DIP。

    注：``phase`` 是**全局累计相位**；速度倍率（2.2x）属于相位积分环节，
    不在本函数内重复施加。显式传 ``phase`` 时 ``t`` 只用于兜底。
    """
    color_key, spec_A, spec_omega, _ = orb_state_spec(state)
    A_val = float(spec_A if A is None else A)
    ph = float(spec_omega * t if phase is None else phase)
    bt = float(BREATH_OMEGA * t if beta is None else beta)
    col_hex = color_hex or palette(theme).get(color_key, palette(theme)["accent"])

    w, h = _parse_size(size)
    cx_v = w / 2.0 if cx is None else float(cx)
    cy_v = h / 2.0 if cy is None else float(cy)
    pen_w = max(0.9, 1.2 * min(1.0, min(w, h) / 56.0))

    sin_p, cos_p = math.sin(ph), math.cos(ph)
    cos_bp, sin_bp = math.cos(HARMONIC_5_FREQUENCY * ph), math.sin(HARMONIC_5_FREQUENCY * ph)
    breath = BREATH_AMP * math.sin(bt)
    extra = float(extra_radius)

    raw: List[List[Tuple[float, float]]] = []
    r_max = 1e-6
    for j in range(LAYERS):
        rb = base_radius + LAYER_RADIUS_STEP * j
        s3phi = _SIN3_PHI[j]
        c3phi = _COS3_PHI[j]
        layer_r = []
        for i in range(SAMPLES):
            s3 = s3phi[i] * cos_p + c3phi[i] * sin_p
            c5 = _COS5[i] * cos_bp + _SIN5[i] * sin_bp
            r = rb + A_val * s3 + B * c5 + breath + extra
            if r < 0.5:
                r = 0.5
            if r > r_max:
                r_max = r
            layer_r.append(r)
        raw.append([(layer_r[i] * _UX[i], layer_r[i] * _UY[i]) for i in range(SAMPLES)])

    # 到绘制边界的最近距离，确保任意长宽比与中心偏移均不裁切
    min_edge_dist = max(1.0, min(cx_v, w - cx_v, cy_v, h - cy_v))
    avail_r = max(1.0, min_edge_dist - pen_w / 2.0 - max(1.0, min_edge_dist * 0.036))
    # 56 DIP 半宽 28 -> target_cap 25：常态 scale=1（名义 44 DIP），扩散峰值直径 ≤ 50 DIP
    target_cap = min(min_edge_dist * (25.0 / 28.0), avail_r)
    scale = min(1.0, target_cap / r_max)

    scaled_layers = tuple(
        tuple((cx_v + dx * scale, cy_v + dy * scale) for dx, dy in layer)
        for layer in raw
    )
    return OrbGeometry(
        state=state, phase=ph, beta=bt, amplitude=A_val, omega=spec_omega,
        color_hex=col_hex, extra_radius=extra, scale=scale, cx=cx_v, cy=cy_v,
        width=w, height=h, pen_width=pen_w, layers=scaled_layers,
    )


# ── Qt Widget（可选依赖）───────────────────────────────────────────────
FluidOrbWidget = None
BrandOrbWidget = None
try:
    from PySide6.QtCore import Property, QEvent, QPointF, QRectF, Qt, QTimer
    from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QRadialGradient
    from PySide6.QtWidgets import QWidget

    class FluidOrbWidget(QWidget):
        """三层流体角色控件（Organic Flow 合同 6.1 / 6.2）。"""

        def __init__(self, state: str = "idle", *, radius: float = BASE_RADIUS,
                     theme: str = "dark", show_label: bool = True, parent=None,
                     clock=None, motion_speed: float = 1.0):
            super().__init__(parent)
            self._state = state
            self._R = float(radius)
            self._theme = theme
            self._show_label = bool(show_label)
            self._reduce_motion = False
            self._closed = False
            self._press_scale = 1.0
            self._clock = clock or time.monotonic
            self._motion_speed = max(0.1, float(motion_speed))

            self._phase = 0.0
            self._beta = 0.0
            self._state_elapsed = 0.0
            self.state_enter_time = float(self._clock())
            self._error_frozen = False

            color_key, A0, w0, _ = orb_state_spec(state)
            c0 = _hex_rgb(palette(theme).get(color_key, palette(theme)["accent"]))
            self._from_rgb = self._cur_rgb = self._target_rgb = c0
            self._from_A = self._cur_A = self._target_A = float(A0)
            self._from_omega = self._cur_omega = self._target_omega = float(w0)

            self._timer = QTimer(self)
            self._timer.setObjectName("FluidOrbTimer")
            self._timer.setTimerType(Qt.TimerType.PreciseTimer)
            self._timer.timeout.connect(self._tick)
            self._last_tick = float(self._clock())
            self._desired_fps_cache = -1
            self._hooked_window = None

            # 不强制最小尺寸，允许父布局在 32×32 ~ 56×56 间连续插值 orb 子控件
            self.setMinimumSize(4, 4)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAccessibleName(f"Rivulet {state_label(state)}")
            self.setAccessibleDescription("Rivulet Organic Flow 状态角色")
            self.destroyed.connect(self._on_destroyed)

        def getPressScale(self) -> float:
            return self._press_scale

        def setPressScale(self, value: float) -> None:
            self._press_scale = float(value)
            self.update()

        pressScale = Property(float, getPressScale, setPressScale)

        # ── 公共状态接口 ────────────────────────────────────────────
        def state(self) -> str:
            return self._state

        def visual_state(self) -> str:
            """completed 扩散结束后视觉回归 idle，但业务 state()/文字保持 completed。"""
            if self._state == "completed" and self._state_elapsed >= COMPLETED_EXPAND_S:
                return "idle"
            return self._state

        def state_text(self) -> str:
            return state_label(self._state)

        def setTheme(self, theme: str) -> None:
            self._theme = theme
            target_rgb = _hex_rgb(state_color_hex(self._state, theme))
            self._target_rgb = target_rgb
            self._from_rgb = target_rgb
            self._cur_rgb = target_rgb
            self.update()

        def set_theme(self, theme: str) -> None:
            self.setTheme(theme)

        def setReduceMotion(self, enabled: bool) -> None:
            self._reduce_motion = bool(enabled)
            if self._reduce_motion:
                self._cur_A = self._target_A
                self._cur_omega = self._target_omega
                self._cur_rgb = self._target_rgb
            self._last_tick = float(self._clock())
            self._sync_timer(force=True)
            self.update()

        def reduceMotion(self) -> bool:
            return self._reduce_motion

        def setState(self, state: str) -> None:
            # 重复相同事件不得重触发脉冲/扩散，也不重置相位
            if state == self._state:
                return
            # 从当前渲染参数出发，连续插值不跳变
            self._from_rgb = self._cur_rgb
            self._from_A = self._cur_A
            self._from_omega = self._cur_omega

            self._state = state
            self.state_enter_time = float(self._clock())
            self._state_elapsed = 0.0
            self._error_frozen = False

            color_key, A1, w1, _ = orb_state_spec(state)
            self._target_rgb = _hex_rgb(palette(self._theme).get(color_key, palette(self._theme)["accent"]))
            self._target_A = float(A1)
            self._target_omega = float(w1)

            if self._reduce_motion:
                self._cur_rgb = self._target_rgb
                self._cur_A = self._target_A
                self._cur_omega = self._target_omega

            self.setAccessibleName(f"Rivulet {state_label(state)}")
            self.setToolTip(state_label(state))
            self._last_tick = float(self._clock())
            self._sync_timer(force=True)
            self.update()

        def render_params(self) -> dict:
            col = QColor(int(self._cur_rgb[0]), int(self._cur_rgb[1]), int(self._cur_rgb[2]))
            return {
                "state": self._state,
                "visual_state": self.visual_state(),
                "phase": float(self._phase),
                "beta": float(self._beta),
                "A": float(self._cur_A),
                "omega": float(self._cur_omega),
                "color_hex": col.name().upper(),
                "extra_radius": self._extra_radius(),
                "label": state_label(self._state),
                "reduce_motion": self._reduce_motion,
                "fps": self._desired_fps(),
                "timer_active": self._timer.isActive(),
                "state_enter_time": float(self.state_enter_time),
                "state_elapsed": float(self._state_elapsed),
            }

        # ── 内部模型推进 ────────────────────────────────────────────
        def _extra_radius(self) -> float:
            if self._reduce_motion:
                return 0.0
            if self._state == "approval" and self._state_elapsed < APPROVAL_PULSE_S:
                u = max(0.0, self._state_elapsed / APPROVAL_PULSE_S)
                return APPROVAL_PULSE_AMP * math.sin(math.pi * u)
            if self._state == "completed" and self._state_elapsed < COMPLETED_EXPAND_S:
                u = max(0.0, self._state_elapsed / COMPLETED_EXPAND_S)
                return COMPLETED_EXPAND_AMP * math.sin(math.pi * u)
            return 0.0

        def _interpolate_params(self) -> None:
            u = self._state_elapsed / TRANSITION_S
            s = smoothstep(u)
            self._cur_A = self._from_A + (self._target_A - self._from_A) * s
            self._cur_omega = self._from_omega + (self._target_omega - self._from_omega) * s
            self._cur_rgb = tuple(
                self._from_rgb[i] + (self._target_rgb[i] - self._from_rgb[i]) * s
                for i in range(3)
            )

        def advance(self, dt: float) -> None:
            """确定性推进 dt 秒（注入时钟/测试可直接调用）。"""
            dt = max(0.0, float(dt))
            self._state_elapsed += dt
            self._interpolate_params()

            if self._reduce_motion:
                self._cur_rgb = self._target_rgb
                self._sync_timer()
                self.update()
                return

            if self._state == "error" and self._state_elapsed >= TRANSITION_S:
                # 错误过渡结束后冻结 phase/beta 并停止 timer
                self._cur_A = self._target_A
                self._cur_omega = self._target_omega
                self._cur_rgb = self._target_rgb
                self._error_frozen = True
                self._sync_timer(force=True)
                self.update()
                return

            self._phase += self._cur_omega * dt * self._motion_speed
            self._beta += BREATH_OMEGA * dt * self._motion_speed
            self._sync_timer()
            self.update()

        def _desired_fps(self) -> int:
            if self._reduce_motion or self._closed or not self._is_effectively_visible():
                return 0
            if self._state == "error":
                # 过渡期间短暂运行以平滑减速，过渡完成后 0 FPS 停止
                return 30 if self._state_elapsed < TRANSITION_S else 0
            if self._state == "completed":
                return 30 if self._state_elapsed < COMPLETED_EXPAND_S else orb_state_spec("idle")[3]
            return int(orb_state_spec(self._state)[3])

        def _is_effectively_visible(self) -> bool:
            if self._closed or not self.isVisible():
                return False
            w = self.window()
            if w is not None and w is not self:
                if not w.isVisible() or w.isMinimized():
                    return False
            return True

        def _sync_timer(self, *, force: bool = False) -> None:
            fps = self._desired_fps()
            if fps <= 0:
                if self._timer.isActive():
                    self._timer.stop()
                self._desired_fps_cache = 0
                self._last_tick = float(self._clock())
                return
            interval = max(1, int(round(1000.0 / fps)))
            was_active = self._timer.isActive()
            if not was_active:
                # 恢复时重置时间基准，不补算隐藏期间的动画
                self._last_tick = float(self._clock())
            if force or not was_active or self._desired_fps_cache != fps or interval != self._timer.interval():
                self._timer.setInterval(interval)
                self._timer.start(interval)
            self._desired_fps_cache = fps

        def _tick(self) -> None:
            now = float(self._clock())
            dt = max(0.0, min(0.25, now - self._last_tick))
            self._last_tick = now
            self.advance(dt)

        # ── 生命周期：隐藏、祖先隐藏、最小化、关闭、销毁同步 timer ──────
        def _hook_window(self) -> None:
            w = self.window()
            if w is not self._hooked_window:
                if self._hooked_window is not None:
                    try:
                        self._hooked_window.removeEventFilter(self)
                    except RuntimeError:
                        pass
                self._hooked_window = w if w is not self else None
                if self._hooked_window is not None:
                    self._hooked_window.installEventFilter(self)

        def showEvent(self, event) -> None:  # noqa: N802
            super().showEvent(event)
            self._hook_window()
            self._last_tick = float(self._clock())
            self._sync_timer(force=True)

        def hideEvent(self, event) -> None:  # noqa: N802
            self._timer.stop()
            self._desired_fps_cache = 0
            self._last_tick = float(self._clock())
            super().hideEvent(event)

        def closeEvent(self, event) -> None:  # noqa: N802
            self._timer.stop()
            super().closeEvent(event)

        def setVisible(self, visible: bool) -> None:  # noqa: N802
            super().setVisible(visible)
            self._last_tick = float(self._clock())
            self._sync_timer(force=True)

        def eventFilter(self, watched, event):  # noqa: N802
            et = event.type()
            if et in (QEvent.Type.Hide, QEvent.Type.WindowStateChange, QEvent.Type.Close,
                      QEvent.Type.Destroy, QEvent.Type.Show):
                if et in (QEvent.Type.Hide, QEvent.Type.Close, QEvent.Type.Destroy):
                    self._timer.stop()
                else:
                    self._last_tick = float(self._clock())
                    self._sync_timer(force=True)
            return super().eventFilter(watched, event)

        def _on_destroyed(self, *args) -> None:
            self._closed = True
            try:
                self._timer.stop()
            except RuntimeError:
                pass

        # ── 绘制 ────────────────────────────────────────────────────
        def current_geometry(self) -> OrbGeometry:
            w, h = max(1, self.width()), max(1, self.height())
            label_h = max(14.0, min(22.0, h * 0.22)) if self._show_label else 0.0
            cy = (h - label_h) / 2.0 if self._show_label else h / 2.0
            col_hex = _rgb_hex(self._cur_rgb)
            if self._reduce_motion:
                return geometry_at(
                    self._state, STATIC_KEYFRAME_T, (w, h),
                    phase=STATIC_PHASE, beta=STATIC_BETA, A=1.0,
                    extra_radius=0.0, theme=self._theme, color_hex=col_hex,
                    cx=w / 2.0, cy=cy, base_radius=self._R,
                )
            return geometry_at(
                self._state, 0.0, (w, h),
                phase=self._phase, beta=self._beta, A=self._cur_A,
                extra_radius=self._extra_radius(), theme=self._theme, color_hex=col_hex,
                cx=w / 2.0, cy=cy, base_radius=self._R,
            )

        def _build_path(self, pts) -> QPainterPath:
            path = QPainterPath()
            path.moveTo(QPointF(pts[0][0], pts[0][1]))
            for x, y in pts[1:]:
                path.lineTo(QPointF(x, y))
            path.closeSubpath()
            return path

        def paintEvent(self, event) -> None:  # noqa: N802
            geo = self.current_geometry()
            base_col = QColor(geo.color_hex)
            painter = QPainter(self)
            try:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                paths = [self._build_path(layer) for layer in geo.layers]
                # 按下时轻微缩放视觉轮廓（120ms），不改变控件几何与窗口命中区
                if abs(self._press_scale - 1.0) > 1e-4:
                    painter.translate(QPointF(geo.cx, geo.cy))
                    painter.scale(self._press_scale, self._press_scale)
                    painter.translate(QPointF(-geo.cx, -geo.cy))
                # 由外到内绘制描边，内层线条清晰在上
                for j in (2, 1, 0):
                    stroke = QColor(base_col)
                    stroke.setAlphaF(LAYER_ALPHA[j])
                    pen = QPen(stroke, geo.pen_width)
                    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                    painter.setPen(pen)
                    if j == 0:
                        fill = QColor(base_col)
                        grad = QRadialGradient(QPointF(geo.cx, geo.cy), max(1.0, geo.layer_max_radius(0)))
                        c_in = QColor(base_col)
                        c_in.setAlphaF(FILL_CENTER_ALPHA)
                        c_out = QColor(base_col)
                        c_out.setAlphaF(FILL_EDGE_ALPHA)
                        grad.setColorAt(0.0, c_in)
                        grad.setColorAt(1.0, c_out)
                        painter.fillPath(paths[j], grad)
                    else:
                        painter.fillPath(paths[j], Qt.BrushStyle.NoBrush)
                    painter.drawPath(paths[j])
                painter.resetTransform()

                if self._show_label:
                    painter.setPen(QColor(palette(self._theme)["muted"]))
                    font = QFont()
                    font.setPixelSize(11)
                    painter.setFont(font)
                    label_h = max(14.0, min(22.0, geo.height * 0.22))
                    rect = QRectF(0.0, geo.height - label_h - 2.0, geo.width, label_h)
                    painter.drawText(rect, int(Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignHCenter),
                                     state_label(self._state))
            finally:
                painter.end()

    class BrandOrbWidget(FluidOrbWidget):
        """Organic Flow 品牌标识（IDE / 工作台左上角 / 助手消息头像），24–28 DIP。

        与桌宠 ``FluidOrbWidget`` **共用同一套几何与状态机**（``geometry_at``），
        不新建几何实现；只在品牌维度收敛：

        - 尺寸：24–28 DIP（``BRAND_ORB_SIZES``），桌宠 56 DIP 保持不变；
        - 速度：默认 2.2x（``FLOW_SPEED_MULTIPLIER``，与合同 5 一致）；
        - 不显示状态文字（「Rivulet」字标由并排 QLabel 承担）；
        - 非交互：``NoFocus`` + ``WA_TransparentForMouseEvents``，不抢焦点；
        - 生命周期：隐藏 / 最小化 / 关闭 / 销毁时停止 QTimer（继承实现）；
        - reduced motion → 静态关键帧；error → 过渡后静止（omega = 0）。
        """

        def __init__(self, state: str = "idle", *,
                     size: int = BRAND_ORB_SIZE_IDE,
                     theme: str = "dark", parent=None, clock=None,
                     motion_speed: float = FLOW_SPEED_MULTIPLIER,
                     reduce_motion: bool = False):
            super().__init__(state=state, radius=BASE_RADIUS, theme=theme,
                             show_label=False, parent=parent, clock=clock,
                             motion_speed=motion_speed)
            self._brand_size = int(size)
            self.setFixedSize(self._brand_size, self._brand_size)
            self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.setToolTip("")
            self.setAccessibleName(f"Rivulet 品牌标识 · {state_label(state)}")
            self.setAccessibleDescription("Rivulet Organic Flow 流动标识")
            if reduce_motion:
                self.setReduceMotion(True)

        # ── 品牌状态 API ────────────────────────────────────────────────
        def setState(self, state: str) -> None:  # noqa: N802
            super().setState(state)
            # 品牌标识是非交互装饰件：不弹 tooltip，状态写进可访问名称。
            self.setToolTip("")
            self.setAccessibleName(f"Rivulet 品牌标识 · {state_label(state)}")

        def set_state(self, state: str) -> None:
            """绑定真实业务状态（idle/observing/thinking/acting/approval/error/completed）。"""
            self.setState(state)

        def brand_size(self) -> int:
            return int(self._brand_size)

        def set_brand_size(self, size: int) -> None:
            """切换尺寸档位（24 / 26 / 28 / 48 / 56 DIP）。"""
            self._brand_size = max(8, int(size))
            self.setFixedSize(self._brand_size, self._brand_size)
            self.update()

        def set_theme(self, theme: str) -> None:
            self.setTheme(theme)

except ImportError:  # PySide6 为可选依赖
    pass
