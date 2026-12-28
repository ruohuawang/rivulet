"""屏幕截图与模型帧 — 落盘 screenshots/（时间戳文件名），view 时生成模型帧。

坐标协议 v2（对齐 computer-use-demo 双帧缩放协议）：
- screenshot: 物理全尺寸 PNG 落盘（保留原图，供 zoom/精确定位/人工查看）
- make_frame: 把原图（或 region 裁剪）等比缩放到 model_width 宽的"模型帧"，
  并返回物理区域 rect —— 模型只观察模型帧，坐标基于帧，换算回物理像素
"""
import json
import time
from pathlib import Path

from PIL import Image

from rivulet.core import WORKSPACE_ROOT


def default_screenshots_dir() -> Path:
    """默认截图目录 WORKSPACE_ROOT/screenshots（不存在则创建）。"""
    d = WORKSPACE_ROOT / "screenshots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def states_dir(save_dir=None) -> Path:
    """状态快照目录（capture_state/verify_state 使用）。"""
    d = (Path(save_dir) if save_dir else default_screenshots_dir()) / "states"
    d.mkdir(parents=True, exist_ok=True)
    return d


def timestamp_name() -> str:
    """时间戳文件名（毫秒级，天然唯一）: 20260901_143512_123"""
    return time.strftime("%Y%m%d_%H%M%S_") + f"{time.time() % 1:.3f}"[2:]


def _grab_img(region=None):
    """抓屏返回 PIL Image（截图/make_frame/verify 共用；region 语义 [l,t,w,h]）。"""
    from PIL import ImageGrab
    try:
        bbox = None
        if region and len(region) == 4:
            l, t, w, h = (int(v) for v in region)
            bbox = (l, t, l + w, t + h)
        return ImageGrab.grab(bbox=bbox)
    except Exception:
        import pyautogui
        return pyautogui.screenshot(region=region)


def screenshot(save_dir=None, region=None) -> str:
    """截取当前屏幕，PNG 落盘，返回 JSON 字符串（物理全尺寸）。

    - 落盘: save_dir 或 WORKSPACE_ROOT/screenshots/{时间戳}.png
    - region: [left, top, width, height] 可选截取区域
    - 返回: {"ok":true,"path":...,"width":...,"height":...} 或 {"error":...}
    - 注意：模型看图请走 view（生成缩放模型帧），screenshot 只负责落盘
    - 失败原因含无桌面会话诊断（远程/服务会话下 Win32 抓屏不可用）
    """
    d = Path(save_dir) if save_dir else default_screenshots_dir()
    try:
        # 自定义目录（config vision.screenshots_dir）可能尚不存在——先创建，
        # 否则 img.save 抛 FileNotFoundError 每次必失败
        d.mkdir(parents=True, exist_ok=True)
        img = _grab_img(region)
        p = d / f"{timestamp_name()}.png"
        img.save(p, format="PNG")
        w, h = img.size
        return json.dumps(
            {"ok": True, "path": str(p.resolve()), "width": w, "height": h},
            ensure_ascii=False,
        )
    except Exception as e:
        return json.dumps(
            {"error": f"screenshot 失败: {e}（当前会话可能无交互桌面，请在真实桌面会话运行）"},
            ensure_ascii=False,
        )


def make_frame(src_path, region=None, save_dir=None, model_width=1280):
    """原截图 → 模型帧：等比缩放到 model_width 宽，PNG 落盘。

    - region=None: 全屏帧（缩小适配，宽 = min(原宽, model_width)）
    - region=[l,t,w,h]: zoom 帧（裁剪后放大/缩小到 model_width 宽，细节查看）
    - 返回: (frame_path: str, phys_rect: [l,t,r,b], fw: int, fh: int)
      物理坐标 = rect.left + 帧坐标 × (rect.width / fw)
    - 失败抛异常（由调用方转 JSON error）
    """
    img = Image.open(src_path).convert("RGB")
    region_ok = bool(region) and len(region) == 4
    if region_ok:
        l, t, w, h = (int(v) for v in region)
        if w <= 0 or h <= 0:
            raise ValueError(f"region 宽高必须为正: {region}")
        # 与图像取交集：region 出界时 crop 会补黑边、phys_rect 超出屏幕，
        # 之后坐标换算全落屏外；完全在图外则显式报错
        x1, y1 = max(0, l), max(0, t)
        x2, y2 = min(img.width, l + w), min(img.height, t + h)
        if x1 >= x2 or y1 >= y2:
            raise ValueError(f"region [{l},{t},{w}x{h}] 在原图范围之外")
        img = img.crop((x1, y1, x2, y2))
        phys_rect = [x1, y1, x2, y2]
    else:
        phys_rect = [0, 0, img.width, img.height]
    if region_ok:
        # zoom 帧：裁剪区域放大到 model_width 宽（细节查看，物理放大采样）
        target_w = max(1, int(model_width) or 1280)
    else:
        # 全屏帧：等比缩小适配（防超采样浪费 token）
        target_w = min(img.width, int(model_width) or 1280)
    if img.width != target_w:
        ratio = target_w / img.width
        img = img.resize((target_w, max(1, int(img.height * ratio))), Image.LANCZOS)
    d = Path(save_dir) if save_dir else Path(src_path).parent
    d.mkdir(parents=True, exist_ok=True)
    stem = Path(src_path).stem
    fp = d / f"{stem}_frame_{timestamp_name()}.png"
    img.save(fp, format="PNG")
    return str(fp.resolve()), phys_rect, img.width, img.height
