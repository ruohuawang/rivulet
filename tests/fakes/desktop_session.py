"""Synthetic Windows desktop fixtures."""
import sys
import types

from rivulet.stream.actions import CoordMapper
from rivulet.vision import uia_context
from rivulet.vision.uia_context import UIAElementInfo, WindowsUIAProvider, ERR_CONTEXT_UNKNOWN

MAIN_HWND = 1001
MAIN_CHILD = 1002
MAIN_GRANDCHILD = 1003
OTHER_HWND = 2001
OTHER_CHILD = 2002
MAIN_PID = 4242
MAIN_EXE = r"C:\Windows\System32\notepad.exe"
MAIN_CREATED = 1_700_000_000.0
RECT = (0, 0, 800, 600)


class FakeWin32:
    """Win32 只读查询替身（可模拟遮挡、焦点切换、弹窗与进程替换）。"""

    def __init__(self, *, hwnd=MAIN_HWND, pid=MAIN_PID, exe=MAIN_EXE,
                 created=MAIN_CREATED, rect=RECT, dpi=96,
                 focus_hwnd=MAIN_CHILD, point_hwnd=MAIN_GRANDCHILD,
                 title="Untitled - Notepad", extra_pid=None,
                 extra_exe=None, extra_created=None, on_point=None):
        self.hwnd = hwnd
        self.pid = pid
        self.exe = exe
        self.created = created
        self.rect = rect
        self.dpi = dpi
        self.focus_hwnd = focus_hwnd
        self.point_hwnd = point_hwnd
        self.title = title
        self.extra_pid = extra_pid
        self.extra_exe = extra_exe
        self.extra_created = extra_created
        self.on_point = on_point
        self.calls = {"foreground": 0, "point": 0, "gui_thread": 0}

    def foreground_hwnd(self) -> int:
        self.calls["foreground"] += 1
        return self.hwnd

    def window_pid(self, hwnd: int) -> tuple[int, int]:
        if self.extra_pid is not None and hwnd == MAIN_HWND:
            return (77, self.extra_pid)
        return (11, self.pid)

    def process_identity(self, pid: int) -> tuple[str, float]:
        if self.extra_pid is not None and pid == self.extra_pid:
            return (self.extra_exe or r"C:\Temp\replaced.exe",
                    self.extra_created or (MAIN_CREATED + 999.0))
        return (self.exe, self.created)

    def window_rect(self, hwnd: int) -> tuple[int, int, int, int]:
        return self.rect

    def window_dpi(self, hwnd: int) -> int:
        return self.dpi

    def window_title(self, hwnd: int) -> str:
        return self.title

    def window_from_point(self, px: int, py: int) -> int:
        self.calls["point"] += 1
        if self.on_point is not None:
            self.on_point()
        return self.point_hwnd

    def ancestor_root(self, hwnd: int) -> int:
        if hwnd in (MAIN_HWND, MAIN_CHILD, MAIN_GRANDCHILD):
            return MAIN_HWND
        if hwnd in (OTHER_HWND, OTHER_CHILD):
            return OTHER_HWND
        return hwnd

    def ancestor_chain(self, hwnd: int) -> tuple[int, ...]:
        if hwnd == MAIN_GRANDCHILD:
            return (MAIN_GRANDCHILD, MAIN_CHILD, MAIN_HWND)
        if hwnd == MAIN_CHILD:
            return (MAIN_CHILD, MAIN_HWND)
        if hwnd == OTHER_CHILD:
            return (OTHER_CHILD, OTHER_HWND)
        return (hwnd,)

    def is_window(self, hwnd: int) -> bool:
        return hwnd in (MAIN_HWND, MAIN_CHILD, MAIN_GRANDCHILD,
                        OTHER_HWND, OTHER_CHILD)

    def gui_thread_info(self, tid: int) -> tuple[int, int]:
        self.calls["gui_thread"] += 1
        return (self.focus_hwnd, self.hwnd)


class FakeUIA:
    """UIA 后端替身：记录真实查询调用并返回受控控件元数据。"""

    name = "fake-uia"

    def __init__(self, *, element=None, focus_element=None,
                 point_element=None):
        default_el = UIAElementInfo(
            control_type="Edit", automation_id="Edit1",
            is_password=False, patterns=("ValuePattern",),
            name="Editor", pid=MAIN_PID, hwnd=MAIN_CHILD,
        )
        self.element = element or default_el
        self.focus_element = focus_element or self.element
        self.point_element = point_element or self.element
        self.calls: list[tuple] = []

    def element_for_handle(self, hwnd: int):
        self.calls.append(("handle", int(hwnd)))
        return self.focus_element if hwnd == MAIN_CHILD else self.element

    def element_for_point(self, px: int, py: int):
        self.calls.append(("point", int(px), int(py)))
        return self.point_element


def _mapper():
    return CoordMapper(frame_w=400, frame_h=300, phys_w=800, phys_h=600)



from rivulet.effects.approval import ApprovalBroker
from rivulet.effects.executor import EffectRuntime
from rivulet.effects.guard import GuardedExecutor
from rivulet.kernel.journal import Journal
from rivulet.kernel.permissions import PermissionPolicy
from rivulet.stream.actions import ActionCommand
from tests.fakes.desktop import FakeExecutor
from pathlib import Path

TASK = "task-grant-1"
RUN = "run-1"

class _Env:
    """生产链路的最小装配（真实策略 / 审批 / EffectRuntime / dispatch）。"""

    def __init__(self, ws: Path, *, trusted=None, approval_cb=None,
                 grants=None, store=None, clock=None):
        self.ws = Path(ws)
        self.ws.mkdir(parents=True, exist_ok=True)
        self.journal = Journal(self.ws / "effects.db")
        self.policy = PermissionPolicy(self.ws)
        self.effects = EffectRuntime(self.journal, self.policy, recover=False)
        self.broker = ApprovalBroker(callback=approval_cb, timeout_s=2.0)
        self.inner = FakeExecutor()
        self.executor = GuardedExecutor(self.inner, self.effects, self.policy, self.broker)
        self.mapper = CoordMapper(1280, 720, 1280, 720)
        self.prompts = 0
        self.choices = []

    def approve_cb(self, choice="allow_once"):
        def _cb(_req):
            self.prompts += 1
            self.choices.append(choice)
            return choice
        return _cb

    def run(self, cmd: ActionCommand, *, task_id=TASK, step=0, run_id=RUN,
            cancel_token=None, effect_index=None):
        return self.executor.execute(cmd, self.mapper, task_id=task_id, step=step,
                                     run_id=run_id, cancel_token=cancel_token,
                                     effect_index=effect_index)

    def close(self):
        try:
            self.journal.close()
        except Exception:
            pass


