"""rivulet 电子桌宠 — 透明置顶的无边框电子桌宠，点击即可下任务。

技术要点（详见 README「电子桌宠原理」）：
- 窗口：`overrideredirect(True)` 去边框 + `-topmost` 置顶 + Windows 的
  `-transparentcolor` 色键透明（洋红 #ff00fe 作透明色，Canvas 背景同色）。
- 绘制：纯 Canvas 矢量图元（圆角矩形用 smooth 多边形近似），无任何图片依赖。
- 动画：`after(50ms)` 单时钟驱动 —— 正弦浮动、随机眨眼、眼神偏移、天线脉冲、
  挥手、开心眼、星星；全部是状态机 `_mood` 的函数。
- 交互：左键点击开/关任务气泡；按住拖动移动窗口（位移 >3px 判定为拖动）；
  右键弹菜单（模式切换/停止/退出）。
- 气泡：独立透明 Toplevel（圆角卡片 + 小尾巴），含 Entry / 模式 chips / 发送 /
  停止 / 结果卡片；位置跟随机器人并钳制在屏幕内。
- 线程：Tk 只在主线程操作；CLI/Stream 任务在 worker 线程执行，事件写入
  `queue.Queue`，主线程 `after(40ms)` 轮询消费（Tk 线程安全模型）。
- 双后端：自动模式下按关键词路由到 CLI Agent 或 Stream CUA Runtime。
- DPI：启动即声明 Per-Monitor DPI 感知（`_enable_dpi_awareness`），窗口尺寸 =
  设计尺寸 × 系统 DPI 倍率 × 用户倍率 `desktop.scale`，避免 worker 线程 import
  pyautogui 后进程被切成 DPI 感知导致窗口瞬间缩小（见该函数注释）。
"""
from __future__ import annotations

import json
import math
import os
import queue
import random
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import tkinter as tk

from rivulet.desktop.icon import ICO_PATH, PNG_PATH, generate_assets

__all__ = ["RobotPet", "TaskBubble", "main"]

# ── 配色（与 icon.py 一致）──────────────────────────────────────────────
TRANSPARENT = "#ff00fe"
CARD_BG = "#ffffff"
CARD_BORDER = "#7ea6ff"
INK = "#2b3a67"
MUTED = "#7a8bb5"
BLUE = "#5b8def"
BODY_FILL = "#eef5ff"
BODY_LINE = "#7ea6ff"
LIMB = "#cfe0ff"
VISOR = "#1e2a4a"
EYE = "#5ff0ff"
BLUSH = "#ff9ec4"
BULB = "#ffd166"
BULB_LINE = "#f0b54a"
BULB_HOT = "#ff8a5b"

# 自动路由关键词：命中则走 Stream CUA（桌面视觉操作），否则走 CLI Agent
STREAM_KEYWORDS = (
    "点击", "点一下", "双击", "右键", "拖动", "拖拽", "滚动", "滚轮", "输入", "打字",
    "按键", "快捷键", "回车", "屏幕", "桌面", "窗口", "浏览器", "记事本", "计算器",
    "画图", "文件夹", "截图", "click", "double click", "type ", "scroll", "drag",
    "press ", "window", "browser", "notepad", "screenshot", "desktop", "open ",
)


def _font(size: int, weight: str = "normal", k: float = 1.0):
    """字体（磅值）。Tk 会按系统 DPI 自动放大磅值，k 只用于叠加用户倍率。"""
    return ("Microsoft YaHei UI", max(6, int(round(size * k))), weight)


def _short(text: str, n: int) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _enable_dpi_awareness() -> None:
    """在创建任何 Tk 窗口之前，把本进程声明为 Per-Monitor DPI 感知。

    背景（「输入内容后机器人变小」的根因）：
    pyautogui 依赖的 pyscreeze 在 import 时会调用 ``SetProcessDPIAware()``。
    桌宠进程若以「DPI 不感知」启动，Windows 会把窗口按系统缩放做位图拉伸
    （例如 300% 缩放下 148x164 的窗口被拉伸成 444x492 显示）。一旦派发任务、
    worker 线程 import 了 pyautogui，整个进程被切成 DPI 感知，已存在的窗口
    立刻按 1:1 物理像素重绘 —— 在 200%/300% 缩放的屏幕上，桌宠与气泡会瞬间
    缩小到 1/2、1/3。所以启动时就主动声明 DPI 感知，再由 ``dpi_scale`` 自己
    等比放大全部图元，尺寸从启动到运行始终一致，且不再被系统位图拉伸发虚。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
    except Exception:
        return
    try:
        user32 = ctypes.windll.user32
        try:
            # PER_MONITOR_AWARE_V2 = -4（Win10 1703+）
            if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return
        except Exception:
            pass
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
            return
        except Exception:
            pass
        user32.SetProcessDPIAware()
    except Exception:
        pass


def _rr_points(x1: float, y1: float, x2: float, y2: float, r: float):
    """圆角矩形的 smooth 多边形控制点（Tk 无原生圆角矩形）。"""
    r = max(0.0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    return [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]


def _rr(canvas: tk.Canvas, x1, y1, x2, y2, r, **kw):
    return canvas.create_polygon(_rr_points(x1, y1, x2, y2, r), smooth=True, **kw)


# ══════════════════════════════════════════════════════════════════════
# 任务气泡（独立透明 Toplevel）
# ══════════════════════════════════════════════════════════════════════

class TaskBubble:
    """附着在机器人上方的圆角气泡：输入任务 / 运行进度 / 完成结果 三种形态。

    尺寸约定：下列常量均以 96dpi 设计稿为基准，像素量经 ``px()`` 乘 ``pet.scale``
    （= 系统 DPI 倍率 × 用户倍率）换算为物理像素；字号用磅值，Tk 已按系统 DPI
    放大，``f()`` 只再乘用户倍率，避免二次放大。
    """

    W_DESIGN = 340

    def __init__(self, pet: "RobotPet"):
        self.pet = pet
        self.s = pet.scale
        self.k = pet.user_scale
        self.W = self.px(self.W_DESIGN)
        self.top = tk.Toplevel(pet.root)
        self.top.overrideredirect(True)
        self.top.attributes("-topmost", True)
        self.top.configure(bg=TRANSPARENT)
        self.transparent_ok = pet.transparent_ok
        if self.transparent_ok:
            try:
                self.top.wm_attributes("-transparentcolor", TRANSPARENT)
            except tk.TclError:
                self.transparent_ok = False
        bg = TRANSPARENT if self.transparent_ok else CARD_BG
        self.canvas = tk.Canvas(self.top, width=self.W, height=self.px(170), bg=bg,
                                highlightthickness=0, bd=0)
        self.canvas.pack()
        self.mode = "input"
        self.height = self.px(170)
        self.frame: Optional[tk.Frame] = None
        self.entry: Optional[tk.Entry] = None
        self.alive = True
        self.x = self.y = 0
        self._chip_widgets: list = []
        self.task_var = tk.StringVar(value="")
        self.live_var = tk.StringVar(value="")
        self.detail_var = tk.StringVar(value="")
        self.summary_var = tk.StringVar(value="")
        self.meta_var = tk.StringVar(value="")
        self.top.bind("<Escape>", lambda e: self.close())

    # ── 尺寸/字号换算 ────────────────────────────────────────────
    def px(self, v: float) -> int:
        """96dpi 设计像素 → 物理像素。"""
        return max(1, int(round(v * self.s)))

    def f(self, size: int, weight: str = "normal"):
        """磅值字体（Tk 按系统 DPI 放大，这里只叠用户倍率）。"""
        return _font(size, weight, k=self.k)

    # ── 基础 ────────────────────────────────────────────────────
    def _reset(self, height: int) -> None:
        if self.frame is not None:
            try:
                self.frame.destroy()
            except Exception:
                pass
        self.canvas.delete("all")
        px = self.px
        h = px(height)
        self.height = h
        self.canvas.configure(height=h)
        W = self.W
        _rr(self.canvas, px(6), px(4), W - px(6), h - px(14), px(16),
            fill=CARD_BG, outline=CARD_BORDER, width=px(2))
        self.canvas.create_polygon(W // 2 - px(11), h - px(15), W // 2 + px(11), h - px(15),
                                   W // 2, h - px(4), fill=CARD_BG, outline=CARD_BORDER, width=px(2))
        self.canvas.create_line(W // 2 - px(9), h - px(14), W // 2 + px(9), h - px(14),
                                fill=CARD_BG, width=px(4))
        self.frame = tk.Frame(self.top, bg=CARD_BG)
        self.canvas.create_window(W // 2, (h - px(12)) // 2, window=self.frame,
                                  width=W - px(36), height=h - px(36))

    def _head(self, title: str, right_text: str = "", right_fg: str = INK) -> tk.Frame:
        head = tk.Frame(self.frame, bg=CARD_BG)
        head.pack(fill="x")
        tk.Label(head, text=title, bg=CARD_BG, fg=INK, font=self.f(11, "bold")).pack(side="left")
        if right_text == "✕":
            x = tk.Label(head, text="✕", bg=CARD_BG, fg=MUTED, font=self.f(10), cursor="hand2")
            x.pack(side="right")
            x.bind("<Button-1>", lambda e: self.close())
        elif right_text:
            tk.Label(head, text=right_text, bg="#eef4ff", fg=right_fg, font=self.f(9),
                     padx=self.px(6), pady=self.px(1)).pack(side="right")
        return head

    # ── 输入形态 ────────────────────────────────────────────────
    def show_input(self, prefill: str = "") -> None:
        px = self.px
        self.mode = "input"
        self._reset(178)
        self._head("派个任务给我吧～", "✕")
        self.entry = tk.Entry(self.frame, relief="flat", highlightthickness=max(1, px(1)),
                              highlightbackground="#c5d9ff", highlightcolor=BLUE,
                              font=self.f(10), bg="#f7faff", fg=INK, insertbackground=INK)
        self.entry.pack(fill="x", pady=(px(8), px(6)), ipady=px(5))
        if prefill:
            self.entry.insert(0, prefill)
        self.entry.bind("<Return>", lambda e: self._submit())

        row = tk.Frame(self.frame, bg=CARD_BG)
        row.pack(fill="x")
        tk.Label(row, text="模式", bg=CARD_BG, fg=MUTED, font=self.f(9)).pack(side="left", padx=(0, px(6)))
        self._chip_widgets = []
        for key, label in (("auto", "自动"), ("cli", "CLI"), ("stream", "Stream")):
            chip = tk.Label(row, text=label, font=self.f(9), padx=px(9), pady=px(2), cursor="hand2")
            chip.pack(side="left", padx=px(3))
            chip.bind("<Button-1>", lambda e, k=key: self._set_mode(k))
            self._chip_widgets.append((key, chip))
        self._refresh_chips()

        bottom = tk.Frame(self.frame, bg=CARD_BG)
        bottom.pack(fill="x", pady=(px(9), 0))
        tk.Label(bottom, text="Enter 发送 · 按住我可拖动", bg=CARD_BG, fg=MUTED,
                 font=self.f(8)).pack(side="left")
        send = tk.Label(bottom, text="出发 ✨", bg=BLUE, fg="#ffffff", font=self.f(10, "bold"),
                        padx=px(12), pady=px(4), cursor="hand2")
        send.pack(side="right")
        send.bind("<Button-1>", lambda e: self._submit())

        self.position()
        self.top.lift()
        try:
            self.top.focus_force()
            self.entry.focus_set()
        except Exception:
            pass

    def _refresh_chips(self) -> None:
        for key, chip in self._chip_widgets:
            active = (key == self.pet.mode)
            chip.configure(bg=BLUE if active else "#eef4ff", fg="#ffffff" if active else "#4a67a8")

    def _set_mode(self, key: str) -> None:
        self.pet.set_mode(key)
        self._refresh_chips()

    def _submit(self) -> None:
        if self.entry is None:
            return
        text = self.entry.get().strip()
        if text:
            self.pet.dispatch(text)

    # ── 运行形态 ────────────────────────────────────────────────
    def show_running(self, task: str, backend: str) -> None:
        px = self.px
        self.mode = "running"
        self._reset(176)
        self._head("正在干活…", f"[{backend}]", "#4a67a8")
        self.task_var.set("任务：" + _short(task, 48))
        tk.Label(self.frame, textvariable=self.task_var, bg=CARD_BG, fg=MUTED, font=self.f(9),
                 anchor="w", justify="left", wraplength=px(292)).pack(fill="x", pady=(px(6), px(2)))
        self.live_var.set("思考中…")
        tk.Label(self.frame, textvariable=self.live_var, bg=CARD_BG, fg=INK, font=self.f(10),
                 anchor="w", justify="left", wraplength=px(292)).pack(fill="x", pady=(px(5), 0))
        self.detail_var.set("")
        tk.Label(self.frame, textvariable=self.detail_var, bg=CARD_BG, fg="#4a67a8", font=self.f(9),
                 anchor="w", justify="left", wraplength=px(292)).pack(fill="x", pady=(px(3), 0))
        bottom = tk.Frame(self.frame, bg=CARD_BG)
        bottom.pack(fill="x", pady=(px(9), 0))
        stop = tk.Label(bottom, text="⏹ 停止", bg="#ffe3e3", fg="#d64545", font=self.f(9, "bold"),
                        padx=px(10), pady=px(3), cursor="hand2")
        stop.pack(side="left")
        stop.bind("<Button-1>", lambda e: self.pet.stop_task())
        hide = tk.Label(bottom, text="收起", bg=CARD_BG, fg=MUTED, font=self.f(9), cursor="hand2")
        hide.pack(side="right")
        hide.bind("<Button-1>", lambda e: self.close())
        self.position()
        self.top.lift()

    def update_live(self, live: Optional[str] = None, detail: Optional[str] = None) -> None:
        if not self.alive or self.mode != "running":
            return
        if live is not None:
            self.live_var.set(_short(live, 96) or "思考中…")
        if detail is not None:
            self.detail_var.set(_short(detail, 60))

    # ── 完成形态 ────────────────────────────────────────────────
    def show_done(self, ok: bool, title: str, summary: str, meta: str) -> None:
        px = self.px
        self.mode = "done"
        text = _short(summary, 150) or "（无摘要）"
        # 按摘要行数自适应气泡高度（设计稿换行宽 292px、10pt 下每行约 21 个全角字），
        # 避免长摘要把底部「再来一个」按钮顶出卡片
        lines = max(1, min(8, math.ceil(len(text) / 21.0)))
        self._reset(170 + max(0, lines - 3) * 18)
        self._head(("🎉 " if ok else "😵 ") + title, "✕")
        self.summary_var.set(text)
        tk.Label(self.frame, textvariable=self.summary_var, bg=CARD_BG, fg=INK, font=self.f(10),
                 anchor="w", justify="left", wraplength=px(292)).pack(fill="x", pady=(px(8), px(2)))
        self.meta_var.set(meta or "")
        tk.Label(self.frame, textvariable=self.meta_var, bg=CARD_BG, fg=MUTED, font=self.f(8),
                 anchor="w").pack(fill="x")
        bottom = tk.Frame(self.frame, bg=CARD_BG)
        bottom.pack(fill="x", pady=(px(9), 0))
        again = tk.Label(bottom, text="再来一个 ✨", bg=BLUE, fg="#ffffff", font=self.f(9, "bold"),
                         padx=px(10), pady=px(3), cursor="hand2")
        again.pack(side="right")
        again.bind("<Button-1>", lambda e: self.pet.open_input())
        self.position()
        self.top.lift()

    # ── 定位 / 关闭 ─────────────────────────────────────────────
    def position(self) -> None:
        pet = self.pet
        px = self.px
        w, h = self.W, self.height
        x = pet.x + pet.W // 2 - w // 2
        y = pet.y - h + px(8)
        x = max(px(8), min(x, pet.sw - w - px(8)))
        if y < px(8):
            y = min(pet.sh - h - px(8), pet.y + pet.H - px(8))
        self.x, self.y = int(x), int(y)
        self.top.geometry(f"{w}x{h}+{self.x}+{self.y}")
        pet._assert_geometry()

    def close(self) -> None:
        if not self.alive:
            return
        self.alive = False
        try:
            self.top.destroy()
        except Exception:
            pass
        # 在 Tk 解释器仍存活、且处于主线程时释放 StringVar 引用；否则其 __del__
        # 可能在其它线程（如 HTTP server worker）析构并访问已销毁的 Tcl 解释器，
        # 轻则 "main thread is not in main loop"，重则死锁挂起整个线程。
        for name in ("task_var", "live_var", "detail_var", "summary_var", "meta_var"):
            try:
                setattr(self, name, None)
            except Exception:
                pass
        self._chip_widgets = []
        if self.pet._bubble is self:
            self.pet._bubble = None


# ══════════════════════════════════════════════════════════════════════
# 电子桌宠
# ══════════════════════════════════════════════════════════════════════

class RobotPet:
    """透明置顶的悬浮电子桌宠。"""

    W, H = 148, 164

    def __init__(self, mode: str = "auto", initial_task: str = "", dry_run: bool = False):
        # 运行时状态落在工作区（与包目录解耦：pip 安装后包目录只读/升级被覆盖）
        from rivulet.paths import resolve_workspace_dir
        _ws_desktop = resolve_workspace_dir() / "desktop"
        try:
            _ws_desktop.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self.state_path = _ws_desktop / "state.json"
        self.history_path = _ws_desktop / "history.jsonl"
        self.dry_run = bool(dry_run)
        self.mode = mode if mode in ("auto", "cli", "stream") else "auto"

        # 先声明 DPI 感知（必须在 tk.Tk() 之前，见 _enable_dpi_awareness 注释）
        _enable_dpi_awareness()

        # 用户倍率（desktop.scale，1.0~2.0）：DPI 之外再手动放大
        try:
            from rivulet.conf import load_cfg
            _dc = (load_cfg().get("desktop") or {})
            self.user_scale = max(1.0, min(2.0, float(_dc.get("scale", 1.0))))
        except Exception:
            self.user_scale = 1.0

        # 运行时状态（仅主线程读写）
        self.q: "queue.Queue[tuple]" = queue.Queue()
        self._running = False
        self._current_task = ""
        self._backend = ""
        self._token_buf = ""
        self._live_text = ""
        self._detail_text = ""
        self._last_live_ui = 0.0
        self._agent = None
        self._stream_rt = None
        self._stream_unsub = None
        self._bubble: Optional[TaskBubble] = None
        # P1：每个任务分配独立取消令牌（创建早于 worker），终态只发布一次
        self._cancel_token = threading.Event()
        self._stop_pending = False
        self._done_lock = threading.Lock()
        self._terminal_published = False

        # 动画状态
        self._t = 0.0
        self._mood = "idle"          # idle | thinking | acting | reflecting | happy | error
        self._mood_until = 0.0
        self._applied_dy = 0.0
        self._look = (0.0, 0.0)
        self._blink_until = 0.0
        self._next_blink = time.time() + 2.4
        self._hover = False
        self._arm_dy = 0.0
        self._drag = None
        self._drag_moved = False
        self._alive = True

        # 窗口
        self.root = tk.Tk()
        self.root.title("Rivulet 桌宠")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=TRANSPARENT)
        self.transparent_ok = True
        try:
            self.root.wm_attributes("-transparentcolor", TRANSPARENT)
        except tk.TclError:
            self.transparent_ok = False
            self.root.configure(bg=BODY_FILL)
        try:
            if PNG_PATH.exists():
                self._icon_img = tk.PhotoImage(file=str(PNG_PATH))
                self.root.iconphoto(True, self._icon_img)
        except Exception:
            self._icon_img = None

        self.sw = self.root.winfo_screenwidth()
        self.sh = self.root.winfo_screenheight()
        # 系统 DPI 倍率：DPI 感知后 winfo_fpixels('1i') 返回真实 DPI（96 为 100%）
        try:
            _dpi = float(self.root.winfo_fpixels("1i"))
        except Exception:
            _dpi = 96.0
        self.dpi_scale = max(1.0, min(4.0, _dpi / 96.0))
        self.scale = self.dpi_scale * self.user_scale
        self.W, self.H = int(round(148 * self.scale)), int(round(164 * self.scale))
        saved = self._load_state()
        self.mode = saved.get("mode", self.mode) if self.mode == "auto" else self.mode
        self.x = int(saved.get("x", self.sw - self.W - int(48 * self.scale)))
        self.y = int(saved.get("y", self.sh - self.H - int(110 * self.scale)))
        # 旧状态可能来自不同坐标系（DPI 虚拟化 1/3 尺寸、或换了显示器）→ 按比例映射
        try:
            ssw, ssh = int(saved.get("sw", 0)), int(saved.get("sh", 0))
            if ssw > 0 and ssh > 0 and (ssw, ssh) != (self.sw, self.sh):
                self.x = int(self.x * self.sw / float(ssw))
                self.y = int(self.y * self.sh / float(ssh))
        except Exception:
            pass
        self.x = max(0, min(self.x, self.sw - self.W))
        self.y = max(0, min(self.y, self.sh - self.H))
        self.root.geometry(f"{self.W}x{self.H}+{self.x}+{self.y}")

        self.canvas = tk.Canvas(self.root, width=self.W, height=self.H,
                                bg=TRANSPARENT if self.transparent_ok else BODY_FILL,
                                highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self._build_robot()
        if self.scale != 1.0:
            self._apply_scale()
        self._bind()
        self._tick_count = 0

        self._tick_id = self.root.after(60, self._tick)
        self._poll_id = self.root.after(40, self._poll)
        if initial_task:
            self.root.after(500, lambda: self.dispatch(initial_task))

    # ── 绘制 ────────────────────────────────────────────────────
    def _sym(self, size: int):
        """符号字体（磅值；Tk 按 DPI 放大，这里只叠用户倍率）。"""
        return ("Segoe UI Symbol", max(6, int(round(size * self.user_scale))))

    def _build_robot(self) -> None:
        c = self.canvas
        c.create_oval(34, 146, 114, 158, fill="#dbe6f8", outline="", tags=("robot", "shadow"))
        # 脚
        _rr(c, 46, 132, 64, 148, 6, fill=LIMB, outline=BODY_LINE, width=2, tags=("robot",))
        _rr(c, 84, 132, 102, 148, 6, fill=LIMB, outline=BODY_LINE, width=2, tags=("robot",))
        # 身体 + 肚皮 + 爱心
        _rr(c, 38, 90, 110, 140, 18, fill=BODY_FILL, outline=BODY_LINE, width=2, tags=("robot",))
        _rr(c, 54, 100, 94, 132, 10, fill="#ffffff", outline="#c5d9ff", width=2, tags=("robot",))
        c.create_text(74, 116, text="♥", fill="#ff6b9d", font=self._sym(12), tags=("robot",))
        # 手臂
        _rr(c, 22, 98, 40, 116, 8, fill=LIMB, outline=BODY_LINE, width=2, tags=("robot", "arm_l"))
        _rr(c, 108, 98, 126, 116, 8, fill=LIMB, outline=BODY_LINE, width=2, tags=("robot", "arm_r"))
        # 耳朵
        c.create_oval(23, 62, 33, 72, fill=BULB, outline=BULB_LINE, width=2, tags=("robot",))
        c.create_oval(115, 62, 125, 72, fill=BULB, outline=BULB_LINE, width=2, tags=("robot",))
        # 天线
        c.create_line(74, 38, 74, 24, fill=BODY_LINE, width=3, tags=("robot",))
        self._bulb = c.create_oval(66, 8, 82, 24, fill=BULB, outline=BULB_LINE, width=2, tags=("robot", "bulb"))
        c.create_oval(69, 11, 73, 15, fill="#ffffff", outline="", tags=("robot",))
        # 头 + 面罩
        _rr(c, 30, 38, 118, 98, 22, fill=BODY_FILL, outline=BODY_LINE, width=2, tags=("robot",))
        _rr(c, 42, 50, 106, 88, 14, fill=VISOR, outline="#3b4f7d", width=1, tags=("robot",))
        # 眼睛 + 高光（坐标由 _update_eyes 每帧写入，支持眨眼与眼神偏移）
        self._eye_l = c.create_oval(51, 58, 65, 76, fill=EYE, outline="", tags=("robot", "eye"))
        self._eye_r = c.create_oval(83, 58, 97, 76, fill=EYE, outline="", tags=("robot", "eye"))
        self._hi_l = c.create_oval(54, 61, 58, 65, fill="#ffffff", outline="", tags=("robot", "eye_hi"))
        self._hi_r = c.create_oval(86, 61, 90, 65, fill="#ffffff", outline="", tags=("robot", "eye_hi"))
        self._eye_bases = {
            self._eye_l: (51, 58, 65, 76), self._eye_r: (83, 58, 97, 76),
            self._hi_l: (54, 61, 58, 65), self._hi_r: (86, 61, 90, 65),
        }
        # 开心眼（^ ^ 弧线，默认隐藏）
        self._happy_l = c.create_arc(51, 60, 65, 74, start=20, extent=140, style="arc",
                                     outline=EYE, width=3, state="hidden", tags=("robot", "happy"))
        self._happy_r = c.create_arc(83, 60, 97, 74, start=20, extent=140, style="arc",
                                     outline=EYE, width=3, state="hidden", tags=("robot", "happy"))
        # 腮红 / 嘴
        c.create_oval(42, 74, 50, 80, fill=BLUSH, outline="", tags=("robot",))
        c.create_oval(98, 74, 106, 80, fill=BLUSH, outline="", tags=("robot",))
        self._mouth = c.create_arc(67, 72, 81, 82, start=200, extent=140, style="arc",
                                   outline=EYE, width=2, tags=("robot", "mouth"))
        # 星星
        c.create_text(16, 34, text="✦", fill=BULB, font=self._sym(10), state="hidden",
                      tags=("robot", "sparkle"))
        c.create_text(131, 24, text="✦", fill=BULB, font=self._sym(9), state="hidden",
                      tags=("robot", "sparkle"))
        # 状态灯
        self._dot = c.create_oval(100, 128, 110, 138, fill="#4ade80", outline="#ffffff", width=2,
                                  tags=("robot", "dot"))

    def _apply_scale(self) -> None:
        """按 self.scale 等比放大所有图元与眼睛基准坐标。

        坐标与线宽是像素量，乘 self.scale（= dpi_scale × user_scale）；
        字体是磅值，Tk 已按系统 DPI 放大，_build_robot 中只叠了 user_scale。
        """
        s = self.scale
        self.canvas.scale("robot", 0, 0, s, s)
        self._eye_bases = {
            item: tuple(v * s for v in coords)
            for item, coords in self._eye_bases.items()
        }
        if s == 1.0:
            return
        for item in self.canvas.find_withtag("robot"):
            if self.canvas.type(item) in ("line", "oval", "arc", "polygon", "rectangle"):
                try:
                    w = float(self.canvas.itemcget(item, "width") or 0)
                    if w > 0:
                        self.canvas.itemconfigure(item, width=max(1, int(round(w * s))))
                except (tk.TclError, ValueError):
                    pass

    def _assert_geometry(self) -> None:
        """兜底自检窗口几何：若窗口尺寸偏离设计尺寸（DPI 切换 / 系统重排），
        立即恢复为 `self.W × self.H` 与当前位置。真正的根因修复见
        `_enable_dpi_awareness`（启动即 DPI 感知，窗口不再被系统拉伸/重绘）。"""
        if not self._alive:
            return
        try:
            w, h = self.root.winfo_width(), self.root.winfo_height()
            if w != self.W or h != self.H:
                self.root.geometry(f"{self.W}x{self.H}+{self.x}+{self.y}")
        except tk.TclError:
            pass

    def _bind(self) -> None:
        c = self.canvas
        c.bind("<ButtonPress-1>", self._on_press)
        c.bind("<B1-Motion>", self._on_motion)
        c.bind("<ButtonRelease-1>", self._on_release)
        c.bind("<Button-3>", self._on_menu)
        c.bind("<Enter>", lambda e: setattr(self, "_hover", True))
        c.bind("<Leave>", lambda e: setattr(self, "_hover", False))

    # ── 动画时钟（50ms）─────────────────────────────────────────
    def _tick(self) -> None:
        if not self._alive:
            return
        self._tick_count += 1
        if self._tick_count % 10 == 0:  # 每 0.5s 校正一次窗口尺寸（防 DPI 夺焦缩小）
            self._assert_geometry()
        now = time.time()
        self._t += 0.05
        if self._mood in ("happy", "error") and now > self._mood_until:
            self._mood = "idle"
        working = self._mood in ("thinking", "acting", "reflecting")
        dragging = self._drag is not None and self._drag_moved

        # 1) 正弦浮动（工作中更快更大；开心时小跳；拖动时静止）
        amp = 4.5 if working else 2.8
        speed = 3.4 if working else 1.7
        dy = math.sin(self._t * speed) * amp
        if self._mood == "happy":
            dy -= abs(math.sin(self._t * 6.0)) * 5.0
        if dragging:
            dy = 0.0
        delta = dy - self._applied_dy
        if abs(delta) > 0.01:
            self.canvas.move("robot", 0, delta * self.scale)
            self._applied_dy = dy

        # 2) 眨眼调度
        if now >= self._next_blink and self._mood != "happy":
            self._blink_until = now + 0.13
            self._next_blink = now + random.uniform(2.4, 4.8)
        blinking = now < self._blink_until

        # 3) 眼神偏移：拖动跟手 / 思考时左右张望
        tx, ty = self._look
        if self._mood == "thinking":
            tx, ty = 2.2 * math.sin(self._t * 3.0), -1.8
        elif self._mood == "acting":
            tx, ty = 0.0, 0.6
        elif not dragging:
            tx, ty = 0.0, 0.0
        self._update_eyes(tx, ty, blinking)

        # 4) 开心眼 ^ ^ 切换
        happy = self._mood == "happy"
        eye_state = "hidden" if happy else "normal"
        self.canvas.itemconfigure(self._eye_l, state=eye_state)
        self.canvas.itemconfigure(self._eye_r, state=eye_state)
        hi_state = "normal" if (not happy and not blinking) else "hidden"
        self.canvas.itemconfigure(self._hi_l, state=hi_state)
        self.canvas.itemconfigure(self._hi_r, state=hi_state)
        happy_state = "normal" if happy else "hidden"
        self.canvas.itemconfigure(self._happy_l, state=happy_state)
        self.canvas.itemconfigure(self._happy_r, state=happy_state)
        self.canvas.itemconfigure(self._mouth, state="hidden" if happy else "normal")

        # 5) 天线脉冲
        hot = working and (int(self._t * 4) % 2 == 0)
        self.canvas.itemconfigure(self._bulb, fill=BULB_HOT if hot else BULB)

        # 6) 挥手
        arm_target = math.sin(self._t * 7.0) * 4.0 * self.scale if working else 0.0
        d_arm = arm_target - self._arm_dy
        if abs(d_arm) > 0.05:
            self.canvas.move("arm_r", 0, d_arm)
            self._arm_dy = arm_target

        # 7) 星星 / 状态灯
        show_sp = working or self._hover or happy
        self.canvas.itemconfigure("sparkle", state="normal" if show_sp else "hidden")
        dot = {"happy": "#60a5fa", "error": "#f87171"}.get(self._mood, "#fbbf24" if working else "#4ade80")
        self.canvas.itemconfigure(self._dot, fill=dot)

        self._tick_id = self.root.after(50, self._tick)

    def _update_eyes(self, lx: float, ly: float, blinking: bool) -> None:
        c = self.canvas
        s = self.scale
        lx *= s
        ly *= s
        for item in (self._eye_l, self._eye_r):
            x1, y1, x2, y2 = self._eye_bases[item]
            if blinking:
                cy = (y1 + y2) / 2.0
                c.coords(item, x1 + lx, cy + ly - 1.2 * s, x2 + lx, cy + ly + 1.2 * s)
            else:
                c.coords(item, x1 + lx, y1 + ly, x2 + lx, y2 + ly)
        for item in (self._hi_l, self._hi_r):
            x1, y1, x2, y2 = self._eye_bases[item]
            c.coords(item, x1 + lx, y1 + ly, x2 + lx, y2 + ly)

    # ── 鼠标交互 ────────────────────────────────────────────────
    def _on_press(self, e) -> None:
        self._drag = (e.x_root, e.y_root, self.x, self.y)
        self._drag_moved = False

    def _on_motion(self, e) -> None:
        if not self._drag:
            return
        sx, sy, wx, wy = self._drag
        dx, dy = e.x_root - sx, e.y_root - sy
        if abs(dx) > 3 or abs(dy) > 3:
            self._drag_moved = True
        if self._drag_moved:
            nx = max(0, min(wx + dx, self.sw - self.W))
            ny = max(0, min(wy + dy, self.sh - self.H))
            self.x, self.y = int(nx), int(ny)
            self.root.geometry(f"{self.W}x{self.H}+{self.x}+{self.y}")
            self._look = (max(-3.0, min(3.0, dx / 20.0)), max(-2.0, min(2.0, dy / 20.0)))
            if self._bubble is not None and self._bubble.alive:
                self._bubble.position()

    def _on_release(self, e) -> None:
        moved = self._drag_moved
        self._drag = None
        if moved:
            self._look = (0.0, 0.0)
            self._save_state()
        else:
            self._on_click()

    def _on_click(self) -> None:
        if self._bubble is None or not self._bubble.alive:
            if self._running:
                self._open_running_bubble()
            else:
                self.open_input()
        elif self._bubble.mode == "input":
            self._bubble.close()
        else:
            self._bubble.top.lift()

    def _on_menu(self, e) -> None:
        m = tk.Menu(self.root, tearoff=0, font=_font(10, k=self.user_scale))
        m.add_command(label="派发新任务…", command=self.open_input)
        m.add_separator()
        var = tk.StringVar(value=self.mode)
        for key, label in (("auto", "自动判断（推荐）"), ("cli", "CLI 模式"), ("stream", "Stream CUA 模式")):
            m.add_radiobutton(label=label, variable=var, value=key,
                              command=lambda k=key: self.set_mode(k))
        m.add_separator()
        m.add_command(label="停止当前任务", command=self.stop_task,
                      state="normal" if self._running else "disabled")
        m.add_command(label="隐藏气泡", command=self._close_bubble)
        m.add_separator()
        m.add_command(label="退出桌宠", command=self.quit)
        try:
            m.tk_popup(e.x_root, e.y_root)
        finally:
            m.grab_release()

    # ── 气泡管理 ────────────────────────────────────────────────
    def open_input(self, prefill: str = "") -> None:
        if self._bubble is None or not self._bubble.alive:
            self._bubble = TaskBubble(self)
        self._bubble.show_input(prefill)

    def _open_running_bubble(self) -> None:
        if self._bubble is None or not self._bubble.alive:
            self._bubble = TaskBubble(self)
        backend = "Stream CUA" if self._backend == "stream" else "CLI"
        self._bubble.show_running(self._current_task, backend)
        self._bubble.update_live(self._live_text or "思考中…", self._detail_text)

    def _close_bubble(self) -> None:
        if self._bubble is not None and self._bubble.alive:
            self._bubble.close()

    # ── 模式 / 路由 ─────────────────────────────────────────────
    def set_mode(self, key: str) -> None:
        if key not in ("auto", "cli", "stream"):
            return
        self.mode = key
        self._save_state()
        if self._bubble is not None and self._bubble.alive and self._bubble.mode == "input":
            self._bubble._refresh_chips()

    def _route(self, task: str) -> str:
        """自动模式路由：桌面操作类关键词 → stream，其余 → cli。"""
        if self.mode in ("cli", "stream"):
            return self.mode
        low = task.lower()
        return "stream" if any(k in low for k in STREAM_KEYWORDS) else "cli"

    # ── 任务派发 ────────────────────────────────────────────────
    def dispatch(self, task: str) -> None:
        task = (task or "").strip()
        if not task:
            return
        if self._running:
            if self._bubble is not None and self._bubble.alive:
                self._bubble.update_live("还有一个任务在忙，稍等一下哦～")
            return
        backend = self._route(task)
        # 取消令牌必须在 worker 启动前分配，初始化期间停止也能生效
        self._cancel_token = threading.Event()
        self._stop_pending = False
        self._terminal_published = False
        self._running = True
        self._current_task = task
        self._backend = backend
        self._token_buf = ""
        self._live_text = ""
        self._detail_text = ""
        self._mood = "thinking"
        self._mood_until = 0.0
        if self._bubble is None or not self._bubble.alive:
            self._bubble = TaskBubble(self)
        self._bubble.show_running(task, "Stream CUA" if backend == "stream" else "CLI")
        name = "rivulet-pet-stream" if backend == "stream" else "rivulet-pet-cli"
        target = self._run_stream if backend == "stream" else self._run_cli
        threading.Thread(target=target, args=(task,), daemon=True, name=name).start()

    def stop_task(self) -> None:
        if not self._running:
            return
        self._cancel_token.set()   # 立即置位：即使后端仍在初始化
        self._stop_pending = True
        self._detail_text = "⏹ 正在停止…"
        self._refresh_live()
        try:
            if self._backend == "stream" and self._stream_rt is not None:
                self._stream_rt.cancel("desktop_stop")
            elif self._agent is not None:
                self._agent.request_interrupt()
        except Exception:
            pass

    # ── 后端 1：CLI Agent（worker 线程）──────────────────────────
    def _run_cli(self, task: str) -> None:
        agent = None
        token = self._cancel_token
        try:
            from rivulet.factory import build_agent
            agent = build_agent(quiet=True)
            self._agent = agent
            # 初始化期间被停止：立即中断，不进入主循环
            if token.is_set():
                try:
                    agent.request_interrupt()
                except Exception:
                    pass
                self.q.put(("done", {"ok": False, "title": "已停止",
                                     "summary": "任务在初始化期间已停止", "meta": "CLI 模式"}))
                return
            buf: list = []
            last = [0.0]

            def on_token(t: str) -> None:
                buf.append(t)
                now = time.time()
                if now - last[0] >= 0.12:
                    last[0] = now
                    self.q.put(("live", "".join(buf)[-240:]))

            def on_tool(name, args, result) -> None:
                args_s = json.dumps(args, ensure_ascii=False)
                self.q.put(("detail", f"🔧 {name}({_short(args_s, 56)})"))

            agent.on_token = on_token
            agent.loop.on_token = on_token
            agent.tools.on_tool_call = on_tool
            res = agent.run(task, stream=True)
            text = (res.content or "").strip()
            if token.is_set():
                self.q.put(("done", {"ok": False, "title": "已停止",
                                     "summary": "任务已停止", "meta": "CLI 模式"}))
            elif getattr(res, "failed", False):
                self.q.put(("done", {"ok": False, "title": "出了点小故障",
                                     "summary": res.error or "未知错误",
                                     "meta": "CLI 模式"}))
            else:
                self.q.put(("done", {"ok": True, "title": "搞定啦！",
                                     "summary": _short(text, 220) or "任务完成",
                                     "meta": f"CLI 模式 · {agent.current_model_label}"}))
        except Exception as e:
            if token.is_set():
                self.q.put(("done", {"ok": False, "title": "已停止",
                                     "summary": "任务已停止", "meta": "CLI 模式"}))
            else:
                self.q.put(("done", {"ok": False, "title": "出了点小故障",
                                     "summary": f"{type(e).__name__}: {e}", "meta": "CLI 模式"}))
        finally:
            self._agent = None
            if agent is not None:
                try:
                    agent.shutdown()
                except Exception:
                    pass

    # ── 后端 2：Stream CUA Runtime ──────────────────────────────
    def _ensure_stream_runtime(self):
        if self._stream_rt is not None:
            return self._stream_rt
        from rivulet.conf import load_cfg
        from rivulet.effects.approval import ApprovalBroker
        from rivulet.effects.bootstrap import build_guarded_stream_runtime
        from rivulet.stream.runtime import StreamConfig
        cfg = load_cfg()
        sc = StreamConfig.from_config(cfg)
        sc.auto_watch = False  # 宠物待机时不持续抓屏，保护隐私与 CPU
        if self.dry_run:
            sc.dry_run = True
        # B04：旧 Tk 的 Stream CUA 回滚路径同样共享统一 EffectRuntime 门禁；
        # 旧 Tk 无审批弹窗，故审批回调默认拒绝（不关闭门禁、明确禁止危险能力）。
        approval = (ApprovalBroker(callback=lambda _req: "allow_once")
                    if sc.dry_run else ApprovalBroker(callback=None))
        rt = build_guarded_stream_runtime(cfg=cfg, stream_config=sc, approval=approval)
        rt.start()
        self._stream_rt = rt
        return rt

    def _run_stream(self, task: str) -> None:
        token = self._cancel_token
        try:
            rt = self._ensure_stream_runtime()
            # 初始化期间被停止：取消运行时，不提交任务
            if token.is_set():
                rt.cancel("desktop_stop")
                self.q.put(("done", {"ok": False, "title": "已停止",
                                     "summary": "任务在初始化期间已停止", "meta": "Stream CUA"}))
                return

            def on_ev(ev):
                if token.is_set() and ev.get("type") != "task.done":
                    return  # 停止后不再转发非终态事件
                self.q.put(("stream", ev))

            self._stream_unsub = rt.subscribe(on_ev)
            rt.submit(task, source="desktop")
            # 提交后再次检查：防止竞态窗口内任务已入队但未取消
            if token.is_set():
                rt.cancel("desktop_stop")
        except Exception as e:
            self.q.put(("done", {"ok": False, "title": "Stream CUA 启动失败",
                                 "summary": f"{type(e).__name__}: {e}", "meta": "Stream CUA"}))

    def _unsub_stream(self) -> None:
        if self._stream_unsub is not None:
            try:
                self._stream_unsub()
            except Exception:
                pass
            self._stream_unsub = None

    # ── 事件泵（主线程）────────────────────────────────────────
    def _poll(self) -> None:
        if not self._alive:
            return
        try:
            for _ in range(100):
                kind, payload = self.q.get_nowait()
                self._handle(kind, payload)
        except queue.Empty:
            pass
        self._poll_id = self.root.after(40, self._poll)

    def _handle(self, kind: str, payload) -> None:
        if kind == "live":
            self._live_text = str(payload)
            self._refresh_live()
        elif kind == "detail":
            self._detail_text = str(payload)
            self._refresh_live()
        elif kind == "stream":
            self._handle_stream(payload)
        elif kind == "done":
            self._on_done(bool(payload.get("ok")), payload.get("title", "任务结束"),
                          payload.get("summary", ""), payload.get("meta", ""), self._backend)

    def _handle_stream(self, ev: dict) -> None:
        t, d = ev.get("type", ""), ev.get("data", {}) or {}
        if t == "state":
            s = d.get("state")
            if s == "thinking":
                self._mood = "thinking"
            elif s == "acting":
                self._mood = "acting"
                self._live_text = "▶ " + str(d.get("action", ""))
                self._detail_text = f"第 {d.get('step', '?')} 步"
            elif s == "reflecting":
                self._mood = "reflecting"
                self._live_text = "🧠 慢思考验证中…"
            elif s == "observing":
                self._mood = "thinking"
                self._detail_text = "👀 观察屏幕…"
            self._refresh_live()
        elif t == "token":
            self._token_buf = (self._token_buf + str(d.get("delta", "")))[-400:]
            tail = self._token_buf.replace("\n", " ⏎ ").strip()
            self._live_text = tail[-120:] if tail else "思考中…"
            now = time.time()
            if now - self._last_live_ui >= 0.12:
                self._last_live_ui = now
                self._refresh_live()
        elif t == "action":
            self._live_text = "▶ " + str(d.get("raw", ""))
            self._detail_text = f"第 {d.get('step', '?')} 步"
            self._refresh_live()
        elif t == "action.result":
            mark = "✓" if d.get("ok") else "✗"
            self._detail_text = f"↳ {mark} {d.get('action', '')} {d.get('detail', '')}"
            self._refresh_live()
        elif t == "say":
            self._live_text = "💬 " + str(d.get("text", ""))
            self._refresh_live()
        elif t == "reflect":
            dec = d.get("decision", {}) or {}
            self._live_text = "🧠 " + str(dec.get("summary", ""))
            self._refresh_live()
        elif t == "task.error":
            self._detail_text = "❌ " + str(d.get("error", ""))
            self._refresh_live()
        elif t == "task.done":
            status = d.get("status", "")
            ok = status == "completed"
            title = ("搞定啦！" if ok else
                     "已停止" if status == "stopped" else
                     "未经验证" if status == "unverified" else "任务结束")
            meta = f"Stream CUA · {d.get('steps', 0)} 步 · {d.get('elapsed', 0)}s"
            self._unsub_stream()
            self._on_done(ok, title, d.get("summary", "") or "", meta, "stream")

    def _refresh_live(self) -> None:
        if self._bubble is not None and self._bubble.alive and self._bubble.mode == "running":
            self._bubble.update_live(self._live_text or "思考中…", self._detail_text)

    def _on_done(self, ok: bool, title: str, summary: str, meta: str, backend: str) -> None:
        # P1：终态只发布一次（防止 CLI done 与 Stream task.done 竞态重复写历史/弹卡片）
        with self._done_lock:
            if self._terminal_published:
                return
            self._terminal_published = True
        self._running = False
        self._agent = None
        self._mood = "happy" if ok else "error"
        self._mood_until = time.time() + 2.4
        if self._bubble is None or not self._bubble.alive:
            self._bubble = TaskBubble(self)
        self._bubble.show_done(ok, title, summary, meta)
        self._append_history({
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "task": self._current_task,
            "backend": backend, "ok": bool(ok), "summary": _short(summary, 200), "meta": meta,
        })

    # ── 持久化 ──────────────────────────────────────────────────
    def _load_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_state(self) -> None:
        try:
            self.state_path.write_text(json.dumps(
                {"x": self.x, "y": self.y, "mode": self.mode,
                 "sw": self.sw, "sh": self.sh}, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _append_history(self, rec: dict) -> None:
        try:
            with open(self.history_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    # ── 退出 / 运行 ─────────────────────────────────────────────
    def quit(self) -> None:
        self._alive = False
        for aid in (getattr(self, "_tick_id", None), getattr(self, "_poll_id", None)):
            if aid is not None:
                try:
                    self.root.after_cancel(aid)
                except Exception:
                    pass
        try:
            if self._stream_rt is not None:
                self._stream_rt.close()
        except Exception:
            pass
        # 先在主线程、Tk 解释器存活时释放所有 Tk 对象（PhotoImage / StringVar /
        # 气泡控件），并触发一次回收，避免它们的 __del__ 在子进程/HTTP server 线程
        # 访存已销毁的 Tcl 解释器而挂起（测试全量运行时会偶发 5s 超时）。
        try:
            if getattr(self, "_bubble", None) is not None:
                self._bubble.close()
        except Exception:
            pass
        try:
            self._icon_img = None
        except Exception:
            pass
        try:
            import gc
            gc.collect()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass
        # root.destroy() 会把 tkinter._default_root 置空，可能使剩余 Tk 对象变为不可达；
        # 在主线程再回收一次，确保它们的 __del__ 不会落到别的线程上。
        try:
            import gc
            gc.collect()
        except Exception:
            pass

    def run(self) -> None:
        self.root.mainloop()


def main(mode: str = "auto", initial_task: str = "", dry_run: bool = False) -> int:
    """旧入口兼容转发：统一进入 Qt AmbientWindow（Organic Flow），不再启动卡通 RobotPet。

    ``RobotPet`` 类仅为历史源码/单测兼容保留；生产入口、pyproject gui-script 与
    ``rivulet desktop`` 均直接进入 Qt ``DesktopApp``。
    """
    del mode, initial_task, dry_run  # 参数仅为旧签名兼容保留，Qt 入口通过任务面板提交
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    print("[pet] 旧电子桌宠 main 已废弃，转发到 Qt AmbientWindow。", file=sys.stderr)
    from rivulet.desktop.app import main as qt_main
    return qt_main(daemon_mode=True)
