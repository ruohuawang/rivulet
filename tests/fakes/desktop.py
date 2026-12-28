"""FakeDesktop — 合成屏幕 + 记录型执行器，用于零 API 的 CUA 软件路径测试。

不会触碰真实键鼠或真实屏幕；所有操作被记录为不可变字典供验收断言。
"""
from __future__ import annotations

from PIL import Image, ImageDraw

from rivulet.stream.screen import frame_from_image
from rivulet.stream.actions import CoordMapper
from rivulet.effects.desktop_authority import DesktopAuthority, DesktopEvidence


class FakeDesktopAuthority(DesktopAuthority):
    """Synthetic evidence for offline tests using FakeExecutor only."""

    def task_evidence(self, task_id, run_id):
        if not task_id or not run_id:
            return None
        return DesktopEvidence(str(task_id), str(run_id), (), '', 'Windows 桌面', None, True)

    def inspect_session(self, cmd, mapper, task_id, run_id, *, diagnostics=None):
        if not task_id or not run_id:
            return None
        window = (42, 'fake.exe', 1.0, 10)
        return DesktopEvidence(str(task_id), str(run_id), window, 'fake', 'fake.exe',
                               (window, window, ('fake',)), True)

    def record_dispatch(self, evidence, cmd, succeeded):
        pass


def build_fake_guarded_stream_runtime(**kwargs):
    """Install synthetic desktop evidence for a runtime with a fake executor."""
    from rivulet.effects.bootstrap import build_guarded_stream_runtime
    runtime = build_guarded_stream_runtime(**kwargs)
    if not isinstance(kwargs.get('executor'), FakeExecutor):
        raise ValueError('A FakeExecutor is required')
    runtime.executor.desktop_authority = FakeDesktopAuthority()
    return runtime


class FakeScreen:
    """按脚本产生合成 ScreenFrame；可控制每帧颜色/标签/变化幅度。"""

    def __init__(self, w: int = 1280, h: int = 720, *, change: bool = False,
                 seq_to_color=None):
        self.w, self.h = w, h
        self.change = change
        self.seq_to_color = seq_to_color or {}
        self.calls = 0

    def __call__(self, seq: int = 0, label: str = ""):
        self.calls += 1
        color = self.seq_to_color.get(seq, (200, 220, 250) if (self.change and seq > 1) else (240, 244, 250))
        im = Image.new("RGB", (self.w, self.h), color)
        d = ImageDraw.Draw(im)
        d.rectangle([16, 16, self.w - 16, 64], fill=(30, 42, 74))
        d.text((32, 34), f"{label} #{seq}", fill=(255, 255, 255))
        return frame_from_image(im, max_edge=1280, quality=60, seq=seq, label=label)


class FakeExecutor:
    """记录型动作执行器；不执行任何真实 GUI 操作。"""

    def __init__(self, *, fail_on: set | None = None):
        self.records: list = []
        self.fail_on = set(fail_on or ())

    def execute(self, cmd, mapper: CoordMapper) -> dict:
        gui = cmd.name not in ("say", "done", "screenshot")
        rec = {"name": cmd.name, "raw": cmd.raw, "args": dict(cmd.args), "gui": gui, "ok": True}
        if gui and hasattr(cmd.args, "get"):
            if "x" in cmd.args and "y" in cmd.args:
                rec["phys"] = list(mapper.to_phys(cmd.args["x"], cmd.args["y"]))
        if cmd.name in self.fail_on:
            rec["ok"] = False
            rec["detail"] = "fake failure"
        self.records.append(rec)
        return rec
