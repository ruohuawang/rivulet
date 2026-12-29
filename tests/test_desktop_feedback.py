import json

from rivulet.desktop.app import DesktopApp
from rivulet.desktop.windows.agent_bubble import AgentBubble, execution_status, public_status
from rivulet.desktop.windows.ambient import AmbientWindow
from rivulet.effects.desktop_authority import DesktopAuthority
from rivulet.stream.actions import ActionCommand
from rivulet.stream.llm import MockStreamLLM
from rivulet.stream.runtime import StreamConfig, StreamRuntime
from tests.fakes.desktop import FakeScreen
from tests.offline_guard import make_offline_egress_guard


def test_legacy_tk_pet_is_removed_and_cursor_uses_jade_colors():
    from rivulet.desktop import pet
    from rivulet.vision.overlay import _cursor_png, agent_cursor
    assert not hasattr(pet, "RobotPet")
    image = _cursor_png()
    assert image.mode == "RGBA" and image.getbbox()
    colors = image.getdata()
    assert any(g > r and g > b and a > 200 for r, g, b, a in colors)
    with agent_cursor(enabled=False):
        pass


def test_legacy_theme_starts_light_and_explicit_choice_survives(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    assert DesktopApp(state_file=state).theme == "light"
    state.write_text(json.dumps({"theme": "dark", "theme_preferences_version": 1}), encoding="utf-8")
    assert DesktopApp(state_file=state).theme == "dark"


def test_orb_starts_at_screen_corner_and_bubble_is_non_interactive(tmp_path):
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import Qt
    app = QApplication.instance() or QApplication([])
    state = tmp_path / "state.json"
    state.write_text('{"ambient_pos":[0,0]}', encoding="utf-8")
    orb = AmbientWindow(state_file=state, theme="light", auto_tick=False)
    bubble = AgentBubble()
    try:
        assert orb.anchor() == orb._default_pos()
        orb.show()
        app.processEvents()
        bubble.show_status(orb, "观察到浏览器地址栏")
        assert bubble.isVisible()
        assert bubble.windowFlags() & Qt.WindowType.WindowTransparentForInput
        assert bubble.y() < orb.y()
        assert orb.orb_rect().top() - bubble.geometry().bottom() == 5
        rendered = bubble.grab().toImage()
        assert rendered.pixelColor(rendered.width() // 2, 0).name() == "#72ad99"
        orb._snap_to(True)
        assert orb.orb_rect().top() - bubble.geometry().bottom() == 5
        assert abs(orb.orb_rect().center().x() - bubble.geometry().center().x()) <= 1
        assert not bubble.timer.isActive()
        bubble.show_status(orb, "任务已停止", duration_ms=8000)
        assert bubble.timer.isActive()
        assert "secret-value" not in public_status("token: secret-value")
    finally:
        bubble.close()
        orb.close()


def test_execution_status_uses_actual_events_without_exposing_input():
    assert "输入文字" in execution_status("action", {"name": "type", "args": {"text": "private"}})
    assert "private" not in execution_status("action", {"name": "type", "raw": "private"})
    assert "重新观察" in execution_status("action.result", {"stale": True})
    assert "目标链接需要单独确认" in execution_status(
        "action.result", {"ok": False, "detail": "目标链接需要单独确认"})
    assert "secret-value" not in execution_status(
        "action.result", {"ok": False, "detail": "token: secret-value"})
    assert execution_status("state", {"state": "thinking"})


def test_rejection_diagnostics_do_not_echo_sensitive_input():
    diagnostics = []
    cmd = ActionCommand("type", {"text": "password: secret-value"}, 'type "password: secret-value"')
    assert DesktopAuthority().inspect_session(cmd, None, "task", "run", diagnostics=diagnostics) is None
    assert diagnostics and "secret-value" not in diagnostics[0]


def test_stale_frame_reobserves_before_dispatching_next_action():
    class StaleOnce:
        def __init__(self):
            self.calls = []

        def execute(self, cmd, mapper):
            self.calls.append(cmd.name)
            if len(self.calls) == 1:
                return {"ok": False, "stale": True, "gui": False, "detail": "画面变化"}
            return {"ok": True, "gui": True, "name": cmd.name}

    executor = StaleOnce()
    llm = MockStreamLLM(script=["click 10 20\nclick 30 40\n",
                                "click 30 40\n", 'done "完成"\n'], chunk_delay=0)
    screen = FakeScreen(seq_to_color={2: (0, 0, 0), 3: (0, 0, 0)})
    runtime = StreamRuntime(stream_config=StreamConfig(max_steps=5, settle_s=0,
                            save_frames=False, mock=True, reflect=False),
                            llm=llm, executor=executor, screen_source=screen,
                            auto_watch=False, egress_guard=make_offline_egress_guard())
    try:
        tid = runtime.submit("检查窗口")
        assert runtime.wait_for(tid, timeout=10)
        assert executor.calls == ["click", "click"]
        frames = [e["data"] for e in runtime.recent_events() if e["type"] == "frame"]
        assert any(f["label"] == "step1-settle3" for f in frames)
        assert runtime.status()["last_result"]["status"] == "completed"
        assert any(e["type"] == "action.rejected" and
                   e["data"].get("reason") == "stale_frame_retry"
                   for e in runtime.recent_events())
    finally:
        runtime.close()
