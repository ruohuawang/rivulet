"""V2 视觉系统：设计 Token 与 QSS（纯 Python，无 Qt 依赖，便于离线单测）。

G1.1「Jade Glass 玉玻璃设计系统」增量扩展：
- 语义 Token 扩展（canvas/surface/elevated/accent-fill/border-strong 等）；
- G1.1-R 边框语义拆分：decorativeBorder（装饰线）/ controlBorder（控件边界，
  ≥3:1）/ focusRing（焦点环）；旧 `border` 键映射到 controlBorder 保持兼容；
- 新增 Jade Glass 材质层级（L0 渐变背景 / L1 面板 / L2 侧栏工具栏 / L3 弹层）；
- QSS 体现浅青玉质感：柔和渐变背景、局部半透明面板、细白边光、无密集深绿描边；
  Win10 仅使用应用内合成材质，不宣称桌面模糊；
- 主题默认策略：浅色为新安装推荐默认（DEFAULT_THEME），存量用户显式偏好原样保留。

依据《Rivulet 桌面产品重构指南 V2》第 2 页：
- 所有尺寸为逻辑像素（Qt DIP），按系统 DPI 缩放；
- 禁止大面积高饱和渐变、Emoji 充当操作图标、每区域套卡片、粗重阴影。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, asdict

from rivulet.desktop.generated_design_tokens import (
    DESIGN_TOKENS, FLOW_TOKENS, FONT_TOKENS, MATERIAL_TOKENS, METRIC_TOKENS,
    MOTION_TOKENS, STATE_TOKENS, TYPOGRAPHY_TOKENS,
)

# 新安装推荐默认主题（浅色）；存量 state 中的显式 theme 由调用方原样回填。
DEFAULT_THEME = "light"
THEMES = ("light", "dark")
MATERIAL_LEVELS = (0, 1, 2, 3)


def _legacy_palette(theme: str) -> dict:
    """Project shared design tokens into the stable legacy Qt palette keys."""
    tokens = DESIGN_TOKENS[theme]
    states = STATE_TOKENS[theme]
    return {
        # 旧键名（保持兼容）
        "background": tokens["canvas"],
        "orb_background": tokens["canvas"],
        "surface": tokens["surface"],
        "surface_hover": tokens["surface-hover"],
        "surface_pressed": tokens["surface-pressed"],
        # 旧键兼容：border 映射到高对比 controlBorder，focus 映射到 focusRing。
        "border": tokens["controlBorder"],
        "border_strong": tokens["border-strong"],
        "decorative_border": tokens["decorativeBorder"],
        "control_border": tokens["controlBorder"],
        "focus_ring": tokens["focusRing"],
        "text": tokens["text-primary"],
        "muted": tokens["text-muted"],
        "accent": tokens["accent"],
        "idle": states["idle"],
        "accent_hover": tokens["accent-hover"],
        "on_accent": tokens["accent-on"],
        "warning": tokens["warning"],
        "error": states["error"],
        "observing": states["observe"],
        "thinking": states["think"],
        "acting": states["act"],
        # 新增语义键（Jade Glass）
        "canvas": tokens["canvas"],
        "surface_secondary": tokens["surface-secondary"],
        "elevated": tokens["elevated"],
        "text_primary": tokens["text-primary"],
        "text_secondary": tokens["text-secondary"],
        "text_muted": tokens["text-muted"],
        "accent_fill": tokens["accent-fill"],
        "accent_fill_hover": tokens["accent-fill-hover"],
        "accent_on": tokens["accent-on"],
        "accent_soft": tokens["accent-soft"],
        "focus": tokens["focusRing"],
        "danger": tokens["danger"],
        "success": tokens["success"],
    }


DARK = _legacy_palette("dark")
LIGHT = _legacy_palette("light")

# ── 流体角色状态参数（Organic Flow 合同 6.2；共享源为 generated_design_tokens.py）──
# name -> (color_key, A 振幅, omega 角速度 rad/s, fps)
ORB_STATES = {
    name: (spec["colorToken"], float(spec["amplitude"]),
           float(spec["omega"]), int(spec["fps"]))
    for name, spec in FLOW_TOKENS["stateMotion"].items()
}

# ── 尺寸 / 间距 / 圆角（4px 网格）───────────────────────────────────────
@dataclass(frozen=True)
class Metrics:
    space_unit: int = METRIC_TOKENS["space-unit"]
    radius_panel: int = METRIC_TOKENS["radius-card"]
    radius_glass_panel: int = METRIC_TOKENS["radius-panel"]
    radius_input: int = METRIC_TOKENS["radius-input"]
    radius_button: int = METRIC_TOKENS["radius-button"]
    radius_chip: int = METRIC_TOKENS["radius-chip"]
    focus_width: int = METRIC_TOKENS["focus-width"]
    icon_size: int = METRIC_TOKENS["icon-size"]
    toolbar_icon_size: int = METRIC_TOKENS["toolbar-icon-size"]
    toolbar_hit_area: int = METRIC_TOKENS["toolbar-hit-area"]
    min_click: int = METRIC_TOKENS["min-click"]
    button_height: int = METRIC_TOKENS["button-height"]
    control_height: int = METRIC_TOKENS["control-height"]
    scrollbar_width: int = METRIC_TOKENS["scrollbar-width"]
    scrollbar_handle_radius: int = METRIC_TOKENS["scrollbar-handle-radius"]
    ambient_capsule_w: int = METRIC_TOKENS["ambient-capsule-width"]
    ambient_capsule_h: int = METRIC_TOKENS["ambient-capsule-height"]
    ambient_orb_only: int = METRIC_TOKENS["ambient-orb-size"]
    ambient_margin: int = METRIC_TOKENS["ambient-margin"]
    ambient_hover_ms: int = METRIC_TOKENS["ambient-hover-ms"]
    ambient_leave_ms: int = METRIC_TOKENS["ambient-leave-ms"]
    ambient_expand_ms: int = METRIC_TOKENS["ambient-expand-ms"]
    ambient_collapse_ms: int = METRIC_TOKENS["ambient-collapse-ms"]
    workbench_detail_w: int = METRIC_TOKENS["workbench-detail-width"]
    workbench_row_h: int = METRIC_TOKENS["workbench-row-height"]
    page_margin: int = METRIC_TOKENS["page-margin"]
    group_spacing: int = METRIC_TOKENS["group-spacing"]
    sidebar_min_w: int = METRIC_TOKENS["sidebar-min-width"]
    sidebar_max_w: int = METRIC_TOKENS["sidebar-max-width"]
    composer_input_min_h: int = METRIC_TOKENS["composer-input-min-height"]
    composer_input_max_h: int = METRIC_TOKENS["composer-input-max-height"]
    reading_w: int = METRIC_TOKENS["reading-width"]
    quickcommand_w: int = METRIC_TOKENS["quickcommand-width"]
    quickcommand_min_w: int = METRIC_TOKENS["quickcommand-min-width"]
    quickcommand_input_min_h: int = METRIC_TOKENS["quickcommand-input-min-height"]
    quickcommand_margin: int = METRIC_TOKENS["quickcommand-margin"]
    workbench_w: int = METRIC_TOKENS["workbench-width"]
    workbench_h: int = METRIC_TOKENS["workbench-height"]
    workbench_min_w: int = METRIC_TOKENS["workbench-min-width"]
    workbench_min_h: int = METRIC_TOKENS["workbench-min-height"]
    workbench_nav_w: int = METRIC_TOKENS["workbench-nav-width"]
    attachment_h: int = METRIC_TOKENS["attachment-height"]
    attachment_max: int = METRIC_TOKENS["attachment-max-count"]
    attachment_single_max: int = METRIC_TOKENS["attachment-single-max-bytes"]
    attachment_total_max: int = METRIC_TOKENS["attachment-total-max-bytes"]


METRICS = Metrics()

# 字体优先顺序来自共享 Token；Qt 会按系统字体回退策略补足中文字形。
FONT_FAMILY = ", ".join(f'"{part.strip()}"' if " " in part.strip() else part.strip()
                         for part in FONT_TOKENS["ui"].split(","))
FONT_BODY = TYPOGRAPHY_TOKENS["uiBody"]["size"]
FONT_AUX = TYPOGRAPHY_TOKENS["auxiliary"]["size"]
FONT_TITLE = TYPOGRAPHY_TOKENS["pageTitle"]["size"]
FONT_BUTTON = TYPOGRAPHY_TOKENS["button"]["size"]

# 动效时长（毫秒）
MOTION = dict(MOTION_TOKENS)


# ── Jade Glass 材质层 ──────────────────────────────────────────────────
def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    value = color.strip().lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))


def rgba(color: str, alpha: float) -> str:
    """把 #RRGGBB 与 0~1 透明度渲染成 CSS/QSS 通用的 rgba() 字符串。

    透明度使用 0~1 小数形式：CSS 与 Qt QSS（QCss）都按比例解释该写法。
    """
    r, g, b = _hex_to_rgb(color)
    a = max(0.0, min(1.0, float(alpha)))
    return f"rgba({r}, {g}, {b}, {a:.3f})"


def qt_gradient(angle: float, color_from: str, color_to: str) -> str:
    """按 CSS 角度语义（0=向上、90=向右）生成 Qt QSS 的 qlineargradient。"""
    rad = math.radians(float(angle))
    dx, dy = math.sin(rad), -math.cos(rad)
    x1, y1 = 0.5 - 0.5 * dx, 0.5 - 0.5 * dy
    x2, y2 = 0.5 + 0.5 * dx, 0.5 + 0.5 * dy
    return (f"qlineargradient(x1: {x1:.4f}, y1: {y1:.4f}, "
            f"x2: {x2:.4f}, y2: {y2:.4f}, stop: 0 {color_from}, stop: 1 {color_to})")


def _theme_name(theme: str) -> str:
    name = str(theme or "").strip().lower()
    if name == "auto":
        # auto 保持现状行为：按系统近似返回深色
        return "dark"
    if name not in THEMES:
        raise ValueError(f"unknown theme: {theme!r}")
    return name


def material(level: int, theme: str = "dark") -> dict:
    """返回该材质层的 fill/alpha/border/radius/shadow（含 blur、level、theme）。

    level: 0=背景渐变、1=普通内容面板、2=侧栏/工具栏、3=弹层。
    """
    name = _theme_name(theme)
    try:
        index = int(level)
    except (TypeError, ValueError):
        raise ValueError(f"unknown material level: {level!r}") from None
    if index not in MATERIAL_LEVELS:
        raise ValueError(f"unknown material level: {level!r}")
    key = f"l{index}"
    spec = MATERIAL_TOKENS[name][key]
    return {
        "level": index,
        "theme": name,
        "fill": spec["fill"],
        "alpha": spec["alpha"],
        "border": spec["border"],
        "radius": spec["radius"],
        "shadow": spec["shadow"],
        "blur": spec["blur"],
    }


def materials(theme: str = "dark") -> dict:
    """返回该主题全部材质层（键为 l0/l1/l2/l3）。"""
    name = _theme_name(theme)
    return {f"l{level}": material(level, name) for level in MATERIAL_LEVELS}


def material_fill_css(level: int, theme: str = "dark") -> str:
    """材质 fill 的 CSS 表达（渐变为 linear-gradient，实色为色值）。"""
    spec = material(level, theme)
    fill = spec["fill"]
    if isinstance(fill, dict):
        angle = int(fill.get("angle", 180))
        return (f"linear-gradient({angle}deg, {fill.get('from')} 0%, "
                f"{fill.get('to')} 100%)")
    return str(fill)


def material_qss_background(level: int, theme: str = "dark") -> str:
    """材质 fill 的 QSS 表达（L0 用 qlineargradient，其余用 rgba 半透明）。"""
    spec = material(level, theme)
    fill = spec["fill"]
    if isinstance(fill, dict):
        return qt_gradient(fill.get("angle", 180), fill["from"], fill["to"])
    alpha = spec["alpha"]
    if alpha >= 1:
        return str(fill)
    return rgba(str(fill), alpha)


def material_qss_border(level: int, theme: str = "dark") -> str:
    """材质边缘光颜色的 QSS 表达（仅取 decorativeBorder 装饰色）。"""
    return str(material(level, theme)["border"])


def edge_highlight(theme: str = "dark") -> str:
    """卡片/面板的细白边光；浅色更明显，深色克制。"""
    return ("rgba(255, 255, 255, 0.85)" if _theme_name(theme) == "light"
            else "rgba(220, 238, 229, 0.18)")


def panel_gradient(theme: str = "dark", level: int = 1) -> str:
    """局部半透明渐变面板（应用内合成，Win10 不冒称桌面模糊）。"""
    name = _theme_name(theme)
    spec = material(level, name)
    fill = spec["fill"]
    if isinstance(fill, dict):
        return qt_gradient(fill.get("angle", 165), fill["from"], fill["to"])
    alpha = float(spec["alpha"])
    secondary = DESIGN_TOKENS[name]["surface-secondary"]
    return qt_gradient(165, rgba(str(fill), alpha),
                       rgba(secondary, max(0.35, alpha - 0.24)))


def parse_shadow(shadow: str) -> dict:
    """把材质的 CSS 阴影描述解析为 {dx, dy, blur, color}，供 Qt 柔和阴影使用。"""
    match = re.match(
        r"^\s*(-?\d+(?:\.\d+)?)px\s+(-?\d+(?:\.\d+)?)px\s+"
        r"(\d+(?:\.\d+)?)px\s+(.+?)\s*$", str(shadow or ""))
    if not match:
        return {"dx": 0.0, "dy": 1.0, "blur": 4.0,
                "color": "rgba(32, 61, 48, 0.08)"}
    return {"dx": float(match.group(1)), "dy": float(match.group(2)),
            "blur": float(match.group(3)), "color": match.group(4)}


def selector_min_width(font_metrics, sample: str = "默认项目", *,
                       arrow: int = 24, padding: int = 12) -> int:
    """按 QFontMetrics 计算选择器不裁切所需最小宽度（DIP）。

    公式：``horizontalAdvance(sample) + 箭头 24 + 左右各 12``。
    """
    advance = int(font_metrics.horizontalAdvance(sample))
    return advance + int(arrow) + 2 * int(padding)


def resolve_theme(stored: str | None = None, *, default: str = DEFAULT_THEME) -> str:
    """解析主题偏好：存量 state 里的显式值原样保留；缺省（新安装）用默认主题。

    - stored 为 'dark'/'light' 时原样返回（存量用户显式偏好不变）；
    - stored 为 None/空/非法值时返回 default（新安装推荐浅色）。
    """
    name = str(stored or "").strip().lower()
    if name in ("dark", "light"):
        return name
    return _theme_name(default)


def palette(theme: str = "dark") -> dict:
    """返回色板；theme 支持 dark / light / auto（auto 按系统近似返回深色）。"""
    if theme == "light":
        return dict(LIGHT)
    return dict(DARK)


def build_qss(theme: str = "dark") -> str:
    """生成 Jade Glass 基础 QSS：柔和渐变背景、半透明面板、轻阴影、焦点可见。"""
    c = palette(theme)
    m = METRICS
    # 与 palette() 保持一致的宽松语义：auto/未知主题按深色处理
    name = "light" if theme == "light" else "dark"
    l1 = material(1, name)
    l2 = material(2, name)
    l3 = material(3, name)
    canvas_bg = material_qss_background(0, name)
    panel_bg = material_qss_background(1, name)
    rail_bg = material_qss_background(2, name)
    pop_bg = material_qss_background(3, name)
    # G1.1-R：装饰线只用 decorativeBorder；控件边界用 controlBorder；焦点用 focusRing。
    # 卡片靠间距 + 浅色差 + 局部半透明渐变 + 细白边光 + 柔和阴影分层，
    # 全局 QSS 禁止密集的深绿 1px 描边（阴影由 materials.ShadowBackdrop 提供）。
    deco = c["decorative_border"]
    control = c["control_border"]
    ring = c["focus_ring"]
    panel_fill = panel_gradient(name, 1)
    rail_fill = panel_gradient(name, 2)
    pop_fill = panel_gradient(name, 3)
    return f"""
    QWidget {{
        background: transparent;
        color: {c['text']};
        font-family: {FONT_FAMILY};
        font-size: {FONT_BODY}px;
    }}
    QMainWindow, QDialog {{ background: {canvas_bg}; }}
    QMainWindow[rivuletChrome="true"], QDialog[rivuletChrome="true"] {{
        background: transparent; border: none;
    }}
    QLabel {{ background: transparent; border: none; }}
    QFrame#Card, QFrame#Panel {{
        background: {panel_fill};
        border: 1px solid {deco};
        border-radius: {l1['radius']}px;
    }}
    QFrame#Sidebar {{
        background: {rail_fill};
        border: 1px solid {deco};
        border-radius: {l2['radius']}px;
    }}
    QFrame#Toolbar {{
        background: {rail_fill};
        border: 1px solid {deco};
        border-radius: {l2['radius']}px;
    }}
    QFrame#Overlay, QFrame#Popover, QFrame#Modal {{
        background: {pop_fill};
        border: 1px solid {deco};
        border-radius: {l3['radius']}px;
    }}
    QLineEdit, QTextEdit, QPlainTextEdit, QComboBox {{
        background: {rgba(c['surface'], 0.92)};
        color: {c['text']};
        border: 1px solid {control};
        border-radius: {m.radius_input}px;
        padding: 8px 12px;
        selection-background-color: {c['accent_fill']};
        selection-color: {c['accent_on']};
    }}
    QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QComboBox:focus {{
        border: {m.focus_width}px solid {ring};
    }}
    QComboBox::drop-down {{
        subcontrol-origin: padding;
        subcontrol-position: top right;
        width: 24px;
        border: 0;
        background: transparent;
    }}
    QLineEdit:disabled, QTextEdit:disabled {{
        color: {c['muted']};
        background: {rgba(c['surface_pressed'], 0.9)};
    }}
    QComboBox QAbstractItemView {{
        background: {pop_bg};
        color: {c['text']};
        border: 1px solid {deco};
        selection-background-color: {rgba(c['surface_hover'], 0.9)};
        selection-color: {c['text']};
    }}
    QCheckBox {{ spacing: 8px; background: transparent; }}
    QCheckBox:focus {{ outline: none; border: {m.focus_width}px solid {ring}; border-radius: {m.radius_chip}px; }}
    QPushButton {{
        background: transparent;
        color: {c['text']};
        border: 1px solid transparent;
        border-radius: {m.radius_button}px;
        min-height: {m.button_height}px;
        padding: 0 14px;
        font-size: {FONT_BUTTON}px;
    }}
    QPushButton:hover {{ background: {rgba(c['surface_hover'], 0.85)}; }}
    QPushButton:pressed {{ background: {rgba(c['surface_pressed'], 0.9)}; }}
    QPushButton:focus {{ border: {m.focus_width}px solid {ring}; }}
    QPushButton:disabled {{ color: {c['muted']}; background: transparent; }}
    QPushButton#Primary {{
        background: {c['accent_fill']};
        color: {c['accent_on']};
        border: 1px solid {c['accent_fill']};
        font-weight: 600;
    }}
    QPushButton#Primary:hover {{ background: {c['accent_fill_hover']}; color: {c['accent_on']}; border-color: {c['accent_fill_hover']}; }}
    QPushButton#Primary:pressed {{ background: {c['accent_fill_hover']}; color: {c['accent_on']}; }}
    QPushButton#Primary:focus {{ border: {m.focus_width}px solid {ring}; }}
    QPushButton#Primary:disabled {{ background: {rgba(c['surface_pressed'], 0.9)}; color: {c['muted']}; border-color: transparent; }}
    QPushButton#Danger {{ color: {c['error']}; }}
    QToolButton {{
        background: transparent;
        border: 1px solid transparent;
        border-radius: {m.radius_button}px;
        min-width: {m.toolbar_hit_area}px;
        min-height: {m.toolbar_hit_area}px;
    }}
    QToolButton:hover {{ background: {rgba(c['surface_hover'], 0.85)}; }}
    QToolButton:focus {{ border: {m.focus_width}px solid {ring}; }}
    QListWidget::item {{ min-height: {m.workbench_row_h}px; padding: 0 8px; border-radius: {m.radius_chip}px; }}
    QListWidget::item:selected {{ background: {rgba(c['surface_hover'], 0.9)}; }}
    QLabel#Muted {{ color: {c['muted']}; font-size: {FONT_AUX}px; }}
    QLabel#Title {{ font-size: {FONT_TITLE}px; font-weight: 600; }}
    QScrollBar:vertical {{
        background: transparent; width: {m.scrollbar_width}px; margin: 0;
    }}
    QScrollBar::handle:vertical {{
        background: {rgba(control, 0.55)}; border-radius: {m.scrollbar_handle_radius}px; min-height: 24px;
    }}
    QScrollBar:horizontal {{
        background: transparent; height: {m.scrollbar_width}px; margin: 0;
    }}
    QScrollBar::handle:horizontal {{
        background: {rgba(control, 0.55)}; border-radius: {m.scrollbar_handle_radius}px; min-width: 24px;
    }}
    QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QMenu {{
        background: {pop_bg};
        color: {c['text']};
        border: 1px solid {deco};
        border-radius: {l3['radius']}px;
        padding: 6px;
    }}
    QMenu::item {{ padding: 7px 24px; border-radius: {m.radius_button}px; }}
    QMenu::item:selected {{ background: {rgba(c['surface_hover'], 0.9)}; }}
    QToolTip {{
        background: {pop_bg};
        color: {c['text']};
        border: 1px solid {deco};
        padding: 6px;
    }}
    QMessageBox {{
        background: {pop_bg};
        color: {c['text']};
        border: 1px solid {deco};
    }}
    QMessageBox QLabel {{
        background: transparent;
        color: {c['text']};
        font-size: {FONT_BODY}px;
    }}
    QMessageBox QPushButton {{
        background: {rgba(c['surface'], 0.92)};
        color: {c['text']};
        border: 1px solid {control};
        border-radius: {m.radius_button}px;
        min-height: {m.button_height}px;
        padding: 0 16px;
    }}
    QMessageBox QPushButton:hover {{ background: {rgba(c['surface_hover'], 0.95)}; }}
    QMessageBox QPushButton:default {{ border: {m.focus_width}px solid {ring}; }}
    QMessageBox QPushButton:focus {{ border: {m.focus_width}px solid {ring}; }}
    """


SOURCE_FONT = "Source Han Sans SC"


def resolve_font() -> dict:
    """检查思源黑体 / Noto Sans CJK SC 实际解析与字形覆盖（A13 / R18 / E07）。

    优先应用内 QFontDatabase 注册打包的合法字体；缺失或仅回退微软雅黑时明确
    报告 ok=False，不将回退截图标记为字体验收通过。
    """
    try:
        from rivulet.desktop.app_fonts import PRIMARY_FAMILY, register_app_fonts
        reg = register_app_fonts()
        from PySide6.QtGui import QFont, QFontDatabase, QFontInfo
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        families = [str(x) for x in QFontDatabase.families()]
        resolved = str(QFontInfo(QFont(PRIMARY_FAMILY)).family())
        good = ("source han" in resolved.lower() or "思源" in resolved
                or "noto sans cjk" in resolved.lower())
        ok = bool(reg.get("ok") and good and not reg.get("glyph_missing"))
        return {"requested": PRIMARY_FAMILY, "resolved": resolved,
                "available": bool(reg.get("ok")), "ok": ok,
                "registered_families": len(families),
                "app_font": reg, "glyph_missing": reg.get("glyph_missing", []),
                "system_modified": False}
    except Exception as e:
        return {"requested": SOURCE_FONT, "resolved": "", "available": False,
                "ok": False, "error": f"{type(e).__name__}: {e}"}


@dataclass(frozen=True)
class _PaletteView:
    background: str
    orb_background: str
    surface: str
    surface_hover: str
    surface_pressed: str
    border: str
    border_strong: str
    text: str
    muted: str
    accent: str
    accent_hover: str
    on_accent: str
    warning: str
    error: str
    observing: str
    thinking: str
    acting: str
    canvas: str = ""
    surface_secondary: str = ""
    elevated: str = ""
    text_primary: str = ""
    text_secondary: str = ""
    text_muted: str = ""
    accent_fill: str = ""
    accent_fill_hover: str = ""
    accent_on: str = ""
    accent_soft: str = ""
    focus: str = ""
    danger: str = ""
    success: str = ""
    decorative_border: str = ""
    control_border: str = ""
    focus_ring: str = ""


def theme_summary(theme: str = "dark") -> dict:
    """便于测试/自检的色彩 Token 快照。"""
    values = palette(theme)
    known = _PaletteView.__dataclass_fields__.keys()
    view = _PaletteView(**{k: v for k, v in values.items() if k in known})
    return {
        "theme": theme,
        "palette": asdict(view),
        "metrics": asdict(METRICS),
        "materials": materials(theme),
        "motion": dict(MOTION),
    }
