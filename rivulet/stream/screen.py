"""Stream CUA 屏幕帧管线 — 抓屏 / 下采样 / JPEG 编码 / 视觉差分 / data URI。

管线（每帧）::

    ImageGrab.grab()  →  PIL RGB 物理全尺寸 (phys_w × phys_h)
        │  长边约束: scale = min(1, max_edge / max(W,H))
        ▼
    LANCZOS 重采样 → 模型帧 (frame_w × frame_h)
        │  JPEG(quality) 编码（体积小、上传快）
        ▼
    ScreenFrame{jpeg, frame_w, frame_h, phys_w, phys_h, seq, ts}
        ├─ to_data_uri()  →  "data:image/jpeg;base64,..." 作为 image_url 发送
        ├─ save_frame()   →  rivulet/screenshots/stream/<ts>_<label>.jpg 落盘存档
        └─ visual_diff_ratio(prev, curr) → 0..1 变化强度（驱动观察线程）

坐标语义：模型只看到模型帧，动作坐标属于帧空间；CoordMapper 用
(frame_w, frame_h, phys_w, phys_h) 把帧坐标还原为物理像素。
"""
from __future__ import annotations

import base64
import io
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Union

from PIL import Image, ImageChops, ImageStat

__all__ = [
    "ScreenFrame", "capture_frame", "frame_from_image", "visual_diff_ratio",
    "to_data_uri", "save_frame", "screen_size",
]

_DIFF_THUMB = (64, 36)  # 视觉差分缩略图尺寸：64×36 灰度，2304 像素足够感知布局变化


@dataclass
class ScreenFrame:
    """一帧屏幕观察。jpeg 为模型实际看到的字节；phys_* 为抓屏时的物理像素尺寸。"""
    jpeg: bytes
    width: int
    height: int
    phys_width: int
    phys_height: int
    seq: int = 0
    ts: float = field(default_factory=time.time)
    label: str = ""
    path: str = ""
    diff: float = 0.0  # 与上一帧的视觉差分（由运行时/观察线程回填）

    def data_uri(self) -> str:
        return "data:image/jpeg;base64," + base64.b64encode(self.jpeg).decode("ascii")

    def meta(self) -> dict:
        return {"seq": self.seq, "width": self.width, "height": self.height,
                "phys_width": self.phys_width, "phys_height": self.phys_height,
                "label": self.label, "ts": self.ts, "path": self.path, "diff": self.diff}


def screen_size() -> tuple[int, int]:
    """主屏物理像素尺寸（Pillow 抓屏尺寸兜底）。"""
    try:
        from PIL import ImageGrab
        img = ImageGrab.grab()
        return img.size
    except Exception:
        pass
    try:
        import pyautogui
        return tuple(pyautogui.size())  # type: ignore[return-value]
    except Exception:
        return 0, 0


def frame_from_image(img: "Image.Image", *, max_edge: int = 1280, quality: int = 60,
                     seq: int = 0, label: str = "") -> ScreenFrame:
    """PIL Image → ScreenFrame（物理尺寸取原图尺寸，模型帧按长边下采样）。"""
    phys_w, phys_h = img.size
    if img.mode != "RGB":
        img = img.convert("RGB")
    scale = min(1.0, float(max_edge) / max(1, max(phys_w, phys_h)))
    if scale < 1.0:
        fw = max(1, int(round(phys_w * scale)))
        fh = max(1, int(round(phys_h * scale)))
        img = img.resize((fw, fh), Image.LANCZOS)
    else:
        fw, fh = phys_w, phys_h
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=int(quality))
    return ScreenFrame(jpeg=buf.getvalue(), width=fw, height=fh,
                       phys_width=phys_w, phys_height=phys_h, seq=seq, label=label)


def capture_frame(*, max_edge: int = 1280, quality: int = 60,
                  seq: int = 0, label: str = "") -> ScreenFrame:
    """抓取当前主屏 → 模型帧。无交互桌面时抛出带诊断的 RuntimeError。"""
    try:
        from PIL import ImageGrab
        img = ImageGrab.grab()
    except Exception as e:  # pragma: no cover - 依赖真实桌面会话
        raise RuntimeError(f"抓屏失败（当前会话可能无交互桌面）: {e}") from e
    return frame_from_image(img, max_edge=max_edge, quality=quality, seq=seq, label=label)


def _as_jpeg_bytes(x: Union[ScreenFrame, bytes, bytearray]) -> bytes:
    return x.jpeg if isinstance(x, ScreenFrame) else bytes(x)


def _thumb_gray(jpeg: bytes) -> "Image.Image":
    img = Image.open(io.BytesIO(jpeg)).convert("L")
    return img.resize(_DIFF_THUMB, Image.BILINEAR)


def visual_diff_ratio(prev: Union[ScreenFrame, bytes, None],
                      curr: Union[ScreenFrame, bytes]) -> float:
    """两帧视觉差分强度 ∈ [0,1]。

    算法：两帧各自转灰度并缩到 64×36 缩略图 a、b，计算逐像素平均绝对差再归一化::

        D = (1/N) · Σ_i |a_i − b_i| / 255

    只反映整体亮度/布局变化，对光标闪烁、时钟秒数等小面积变化不敏感（正是观察线程
    想要的"显著变化"）；解码失败或无上一帧时返回 1.0（视为完全变化）。
    """
    if prev is None:
        return 1.0
    try:
        a = _thumb_gray(_as_jpeg_bytes(prev))
        b = _thumb_gray(_as_jpeg_bytes(curr))
        stat = ImageStat.Stat(ImageChops.difference(a, b))
        return max(0.0, min(1.0, float(stat.mean[0]) / 255.0))
    except Exception:
        return 1.0



def target_visual_diff(prev: ScreenFrame, curr: ScreenFrame, cmd, mapper) -> float:
    """Compare the visible area around a pointer target in model-frame pixels.

    Unrelated animation, clocks and other windows do not invalidate a click.
    Keyboard actions use the full-frame comparison because they have no point.
    """
    if (prev.width, prev.height, prev.phys_width, prev.phys_height) != (
            curr.width, curr.height, curr.phys_width, curr.phys_height):
        return 1.0
    args = getattr(cmd, "args", {}) or {}
    x, y = args.get("x"), args.get("y")
    if getattr(cmd, "name", "") == "drag":
        x, y = args.get("x1"), args.get("y1")
    if x is None or y is None or getattr(cmd, "name", "") not in {"click", "move", "scroll", "drag"}:
        return visual_diff_ratio(prev, curr)
    try:
        import io
        if mapper.space == "norm1000":
            fx, fy = float(x) * prev.width / 1000, float(y) * prev.height / 1000
        else:
            fx, fy = float(x), float(y)
        radius = 48
        box = (max(0, int(fx) - radius), max(0, int(fy) - radius),
               min(prev.width, int(fx) + radius), min(prev.height, int(fy) + radius))
        if box[0] >= box[2] or box[1] >= box[3]:
            return 1.0
        with Image.open(io.BytesIO(prev.jpeg)) as a, Image.open(io.BytesIO(curr.jpeg)) as b:
            a = a.crop(box).convert("RGB")
            b = b.crop(box).convert("RGB")
            diff = ImageChops.difference(a, b)
            return sum(ImageStat.Stat(diff).mean) / (3 * 255.0)
    except Exception:
        return 1.0

def to_data_uri(frame: ScreenFrame) -> str:
    """JPEG 字节 → OpenAI 多模态 image_url 可用的 data URI。"""
    return frame.data_uri()


def save_frame(frame: ScreenFrame, directory: Union[str, Path]) -> str:
    """帧落盘为 <时间戳>_<seq>_<label>.jpg，回填 frame.path 并返回路径。"""
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
    safe_label = "".join(c for c in (frame.label or "frame") if c.isalnum() or c in "_-")[:24] or "frame"
    p = d / f"{stamp}_{frame.seq:04d}_{safe_label}.jpg"
    p.write_bytes(frame.jpeg)
    frame.path = str(p.resolve())
    return frame.path
