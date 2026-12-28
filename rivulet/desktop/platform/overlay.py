"""截图覆盖层排除：采集前隐藏桌宠自身覆盖层，并在采集后恢复（指南第 6 页）。

桌面窗口标记 WA_TransparentForMouseEvents / 工具窗后，部分截图源仍会拍到常驻入口；
本辅助在截图前临时隐藏指定窗口，采集完成（无论成功或异常）后保证恢复。
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterable, List


@contextmanager
def hide_overlays(windows: Iterable):
    """隐藏给定 Qt 窗口，退出时恢复原先的可见状态。"""
    wins = [w for w in windows if w is not None]
    prev = [w.isVisible() for w in wins]
    for w, was in zip(wins, prev):
        if was:
            try:
                w.hide()
            except RuntimeError:
                pass
    try:
        yield
    finally:
        for w, was in zip(wins, prev):
            if was:
                try:
                    w.show()
                except RuntimeError:
                    pass


def overlay_geometry_exclusion(window) -> tuple:
    """返回窗口几何 (x, y, w, h)，供截图管线裁剪/遮罩自身区域。"""
    try:
        g = window.frameGeometry()
        return (g.x(), g.y(), g.width(), g.height())
    except RuntimeError:
        return (0, 0, 0, 0)
