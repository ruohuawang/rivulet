"""verify_state 确定性验证 — 屏幕状态快照与像素级比对（参考 cua verify_state）。

用法（模型视角）：
1. capture_state("login_form")    → 当前屏幕存为状态快照
2. click(...)/type_text(...)      → 执行操作（会自动截图回填）
3. verify_state("login_form")     → 断言屏幕是否已变化（登录成功？弹窗出现？）

diff 实现：两图转灰度 → 裁剪同 region → 缩至 96x60 小图逐像素比较
（>12 灰度差计为变化像素），返回差异比例。缩略比较对窗口移动/边缘抗噪。
"""
import json
import re
from pathlib import Path

from PIL import Image

from rivulet.vision import capture

_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")


def _snapshot_path(name: str, save_dir=None) -> Path:
    if not _NAME_RE.match(name or ""):
        raise ValueError(f"name 只能含字母/数字/_-（1~64 字符）: {name!r}")
    return capture.states_dir(save_dir) / f"{name}.png"


def capture_state(name, region=None, save_dir=None) -> str:
    """把当前屏幕（或 region 区域）存为命名状态快照，返回 JSON。

    - name: 快照名（字母/数字/_-，如 'login_form'、'home'）
    - region: [left, top, width, height] 可选只快照指定区域
    - 后续用 verify_state(name) 断言屏幕与快照是否一致
    """
    try:
        p = _snapshot_path(name, save_dir)
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)
    try:
        img = capture._grab_img(region)
        img.save(p, format="PNG")
        w, h = img.size
        return json.dumps({"ok": True, "state": name, "path": str(p.resolve()),
                           "region": [0, 0, w, h] if not region else [int(v) for v in region],
                           "width": w, "height": h}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"capture_state 失败: {e}"}, ensure_ascii=False)


def _diff_ratio(img_a: Image.Image, img_b: Image.Image, region=None) -> float:
    """两图差异像素比例 0~1（region 裁剪后比较；自动缩略抗噪）。"""
    a = img_a.convert("L")
    b = img_b.convert("L")
    if region and len(region) == 4:
        l, t, w, h = (int(v) for v in region)
        if w <= 0 or h <= 0:
            raise ValueError(f"region 宽高必须为正: {region}")
        # 越界 region 会让 crop 补黑边、显著抬高差异比例造成误报
        # （如 region 快照 vs 全屏、屏幕分辨率变化）——收敛到两图交集再裁剪
        aw, ah = a.size
        bw, bh = b.size
        right = min(l + w, aw, bw)
        bottom = min(t + h, ah, bh)
        l = max(0, l)
        t = max(0, t)
        if l >= right or t >= bottom:
            raise ValueError(f"region [{l},{t},{w}x{h}] 超出两图比较范围")
        a = a.crop((l, t, right, bottom))
        b = b.crop((l, t, right, bottom))
    if a.size != b.size:
        b = b.resize(a.size)
    # 缩略到 ~96 宽比较：单像素差异（光标闪烁/边框抗锯齿）不误报
    tw = min(a.width, 96)
    a = a.resize((max(1, tw), max(1, int(a.height * tw / max(1, a.width)))))
    b = b.resize(a.size)
    pa, pb = a.load(), b.load()
    total = a.width * a.height
    if total == 0:
        return 0.0
    changed = 0
    for y in range(a.height):
        for x in range(a.width):
            if abs(pa[x, y] - pb[x, y]) > 12:
                changed += 1
    return changed / total


def verify_state(name, region=None, threshold=0.02, save_dir=None) -> str:
    """断言当前屏幕与命名快照的状态差异，返回 JSON。

    - name: capture_state 时用的快照名
    - region: 可选只比较屏幕指定区域 [l,t,w,h]（快照也是全屏时才有意义）
    - threshold: 变化判定阈值（差异像素比例，默认 0.02 = 2%）
    - 返回: {"ok":true,"changed":true/false,"diff_ratio":0.001,"threshold":0.02}
      changed=true 表示屏幕已与快照不同（操作生效/界面跳转）
    - 快照不存在返回 error（先 capture_state 再 verify）
    """
    try:
        p = _snapshot_path(name, save_dir)
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)
    if not p.is_file():
        return json.dumps({"error": f"快照不存在: {name}（请先 capture_state('{name}')）",
                           "states": [f.stem for f in p.parent.glob("*.png")][:20]},
                          ensure_ascii=False)
    try:
        img = capture._grab_img()
        baseline = Image.open(p).convert("RGB")
        ratio = _diff_ratio(img, baseline, region)
        thr = float(threshold)
        return json.dumps({"ok": True, "state": name, "changed": ratio >= thr,
                           "diff_ratio": round(ratio, 4), "threshold": thr},
                          ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"verify_state 失败: {e}"}, ensure_ascii=False)
