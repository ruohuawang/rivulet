"""Rivulet Organic Flow 品牌图标生成 — 三层流体静态关键帧（t=0.65s 待命）。

输出透明背景 PNG 与多尺寸 ICO（256/128/64/48/32/24/16）：
- 常规尺寸：三条细轮廓 alpha 0.80/0.50/0.25，内层同色径向填充 0.14→0.10；
- 16px：简化双轮廓、1px 描边，保证小尺寸识别度；
- 旧文件名 ``robot.ico`` / ``robot.png`` 作为兼容别名同步更新为相同流体内容；
- 不使用截图裁切，不含眼睛/四肢/爱心等卡通元素。
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Tuple

from PIL import Image, ImageChops, ImageDraw

from rivulet.desktop.orb import (
    LAYER_ALPHA,
    LAYER_PHASE_STEP,
    LAYER_RADIUS_STEP,
    SAMPLES,
    STATIC_KEYFRAME_T,
    state_color_hex,
)

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
ICO_PATH = ASSETS_DIR / "rivulet.ico"
PNG_PATH = ASSETS_DIR / "rivulet.png"
LEGACY_ICO_PATH = ASSETS_DIR / "robot.ico"
LEGACY_PNG_PATH = ASSETS_DIR / "robot.png"

ICO_SIZES = (256, 128, 64, 48, 32, 24, 16)


def _keyframe_layers(size: float) -> Tuple[list, float]:
    """返回 t=0.65s 待命关键帧各层半径序列与统一缩放。"""
    phase = 0.7 * STATIC_KEYFRAME_T
    beta = 0.8 * STATIC_KEYFRAME_T
    A = 1.0
    breath = 0.35 * math.sin(beta)
    r_layers = []
    max_r = 0.0
    for j in range(3):
        rb = 18.0 + LAYER_RADIUS_STEP * j
        rs = []
        for i in range(SAMPLES):
            th = 2.0 * math.pi * i / SAMPLES
            r = (rb + A * math.sin(3.0 * th + phase + LAYER_PHASE_STEP * j)
                 + 1.5 * math.cos(5.0 * th - 0.8 * phase) + breath)
            rs.append(r)
            if r > max_r:
                max_r = r
        r_layers.append(rs)
    # 目标外接圆半径约占图标边长 42%（留边距容纳描边与小尺寸识别）
    target_max = size * 0.42
    scale = target_max / max_r
    return r_layers, scale


def render_orb(size: int = 256, supersample: int = 4, theme: str = "dark") -> Image.Image:
    """用纯矢量数学绘制待命流体关键帧 RGBA 图标（默认 256×256，透明背景）。"""
    size = int(size)
    ss = max(1, int(supersample))
    canvas_px = size * ss
    img = Image.new("RGBA", (canvas_px, canvas_px), (0, 0, 0, 0))

    # 在逻辑 size 坐标系中计算几何，再映射到超采样画布
    r_layers, scale = _keyframe_layers(float(size))
    cx = cy = size / 2.0
    color_hex = state_color_hex("idle", theme)
    cr, cg, cb = (int(color_hex.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))

    def to_px(i: int, r: float) -> Tuple[float, float]:
        th = 2.0 * math.pi * i / SAMPLES
        return ((cx + r * math.cos(th)) * ss, (cy + r * math.sin(th)) * ss)

    # 16px 简化双轮廓、1px 描边；其它尺寸三条细线
    inner_outline_shrink = 1.0
    if size == 16:
        inner_outline_shrink = 0.76
        scale = (size * 0.44) / max(r_layers[2])
        layer_indices = (0, 2)
        alphas = (0.90, 0.65)
        stroke_px = 1.0 * ss
    else:
        layer_indices = (2, 1, 0)
        alphas = (LAYER_ALPHA[2], LAYER_ALPHA[1], LAYER_ALPHA[0])
        stroke_px = max(1.0, size * 0.0135) * ss

    # 内层填充：同色径向渐变中心 0.14 → 边缘 0.10（16px 用 0.14 轻填充）
    inner_idx = 0
    inner_poly = [to_px(i, r_layers[inner_idx][i] * scale) for i in range(SAMPLES)]
    if size >= 24:
        # 内层闭合区域填充：径向 alpha 从中心 0.14 线性过渡到边缘 0.10（不叠加累积）
        max_inner_r_px = max(r_layers[inner_idx]) * scale * ss
        d = max(4, int(round(2.0 * max_inner_r_px)))
        rad = Image.radial_gradient("L").resize((d, d), Image.Resampling.BILINEAR)
        lut = [int(round((0.14 - 0.04 * (v / 255.0)) * 255)) for v in range(256)]
        rad_alpha = rad.point(lut)
        full_alpha = Image.new("L", (canvas_px, canvas_px), 0)
        full_alpha.paste(rad_alpha, (int(round(cx * ss - d / 2)), int(round(cy * ss - d / 2))))
        poly_mask = Image.new("L", (canvas_px, canvas_px), 0)
        ImageDraw.Draw(poly_mask).polygon(inner_poly, fill=255)
        alpha_mask = ImageChops.multiply(full_alpha, poly_mask)
        fill_img = Image.new("RGBA", (canvas_px, canvas_px), (cr, cg, cb, 255))
        fill_img.putalpha(alpha_mask)
        img.alpha_composite(fill_img)

    # 绘制闭合细线轮廓
    for j, alpha in zip(layer_indices, alphas):
        pts = []
        for i in range(SAMPLES):
            r = r_layers[j][i] * scale * (inner_outline_shrink if j == 0 else 1.0)
            th = 2.0 * math.pi * i / SAMPLES
            pts.append(((cx + r * math.cos(th)) * ss, (cy + r * math.sin(th)) * ss))
        closed = pts + [pts[0]]
        d = ImageDraw.Draw(img, "RGBA")
        d.line(closed, fill=(cr, cg, cb, int(round(alpha * 255))),
               width=max(1, int(round(stroke_px))), joint="curve")

    return img.resize((size, size), Image.Resampling.LANCZOS)


def render_robot(size: int = 256, supersample: int = 4) -> Image.Image:
    """兼容别名：旧 ``render_robot`` 调用现在返回 Organic Flow 流体图标（不再是卡通机器人）。"""
    return render_orb(size, supersample)


def render_fluid_orb(size: int = 256, supersample: int = 4) -> Image.Image:
    return render_orb(size, supersample)


def generate_assets(force: bool = True) -> Tuple[Path, Path]:
    """生成品牌 ``rivulet.png/rivulet.ico``，并同步覆盖旧 ``robot.*`` 兼容文件。"""
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    outputs = ((ICO_PATH, PNG_PATH), (LEGACY_ICO_PATH, LEGACY_PNG_PATH))
    if not force and all(ico.exists() and png.exists() for ico, png in outputs):
        return ICO_PATH, PNG_PATH

    base = render_orb(256, supersample=4)
    base.save(PNG_PATH, format="PNG")

    # 逐尺寸单独超采样渲染，确保 16px 使用双轮廓 1px 描边而非简单缩小大图
    icon_images = [render_orb(sz, supersample=4 if sz != 16 else 4) for sz in ICO_SIZES]
    # 每个 ICO 尺寸嵌入独立绘制（非由 256 下采样）的图像，确保 16px 双轮廓生效
    _write_custom_ico(ICO_PATH, icon_images, ICO_SIZES)

    LEGACY_PNG_PATH.write_bytes(PNG_PATH.read_bytes())
    LEGACY_ICO_PATH.write_bytes(ICO_PATH.read_bytes())
    return ICO_PATH, PNG_PATH


def _write_custom_ico(path: Path, images: list, sizes: Tuple[int, ...]) -> None:
    """写入多尺寸 ICO，每尺寸嵌入独立绘制（非由 256 下采样）的位图。"""
    import io
    import struct

    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    entries = []
    payloads = []
    for size, im in zip(sizes, images):
        # ICO PNG 压缩数据（Vista+ 支持 256 及以下 PNG 帧，现代 Windows 原生支持）
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        data = buf.getvalue()
        w_byte = 0 if size >= 256 else size
        h_byte = 0 if size >= 256 else size
        entries.append(struct.pack(
            "<BBBBHHII", w_byte, h_byte, 0, 0, 1, 32, len(data), offset
        ))
        payloads.append(data)
        offset += len(data)
    path.write_bytes(header + b"".join(entries) + b"".join(payloads))


def main() -> None:
    ico, png = generate_assets(force=True)
    print(f"[icon] 已生成 Organic Flow 图标: {png}")
    print(f"[icon] 已生成 Organic Flow 图标: {ico}")
    print(f"[icon] 已同步兼容别名: {LEGACY_ICO_PATH}, {LEGACY_PNG_PATH}")


if __name__ == "__main__":
    main()
