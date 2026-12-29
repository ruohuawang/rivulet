import io
from unittest.mock import Mock

from PIL import Image, ImageDraw

from rivulet.effects.desktop_authority import VisualDesktopAuthority
from rivulet.stream.actions import ActionCommand, CoordMapper
from rivulet.stream.screen import ScreenFrame, target_visual_diff
from tests.fakes.desktop_session import _Env


def frame(image, seq=1):
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=95)
    return ScreenFrame(buf.getvalue(), image.width, image.height,
                       image.width, image.height, seq=seq)


def test_visual_click_does_not_query_accessibility_or_foreground(tmp_path):
    authority = VisualDesktopAuthority(verifier=Mock(side_effect=AssertionError("UIA used")))
    prompts = []
    env = _Env(tmp_path, approval_cb=lambda req: prompts.append(req) or "allow_task")
    env.executor.desktop_authority = authority
    cmd = ActionCommand("click", {"x": 10, "y": 20}, "click 10 20")
    try:
        assert env.run(cmd, step=1)["ok"]
        assert env.run(cmd, step=2)["ok"]
        assert len(prompts) == 1
        assert len(env.inner.records) == 2
        authority.revoke(authority.list_active()[0]["grant_id"])
        assert not env.run(cmd, step=3)["ok"]
    finally:
        env.close()


def test_pointer_check_ignores_unrelated_animation_and_detects_moved_target():
    image = Image.new("RGB", (400, 300), "white")
    unrelated = image.copy()
    ImageDraw.Draw(unrelated).rectangle((250, 150, 399, 299), fill="black")
    changed = image.copy()
    ImageDraw.Draw(changed).rectangle((10, 10, 95, 95), fill="black")
    cmd = ActionCommand("click", {"x": 50, "y": 50}, "click 50 50")
    mapper = CoordMapper(400, 300, 400, 300)
    assert target_visual_diff(frame(image), frame(unrelated), cmd, mapper) < .02
    assert target_visual_diff(frame(image), frame(changed), cmd, mapper) > .1


def test_normalized_pointer_coordinates_use_same_region():
    image = Image.new("RGB", (400, 300), "white")
    changed = image.copy()
    ImageDraw.Draw(changed).rectangle((0, 0, 80, 80), fill="black")
    cmd = ActionCommand("click", {"x": 100, "y": 100}, "click 100 100")
    mapper = CoordMapper(400, 300, 400, 300, "norm1000")
    assert target_visual_diff(frame(image), frame(changed), cmd, mapper) > .1
