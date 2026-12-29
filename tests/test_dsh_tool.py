from unittest.mock import patch

import pytest

from rivulet.integrations import dsh_tool


def test_action_requires_valid_screen_coordinates():
    frame = dict(width=100, height=50, phys_width=200, phys_height=100)
    with patch("rivulet.stream.screen.screen_size", return_value=(200, 100)):
        with pytest.raises(ValueError, match="超出"):
            dsh_tool.run(dict(action="click", x=100, y=0, frame=frame))


def test_changed_display_rejects_action():
    frame = dict(width=100, height=50, phys_width=200, phys_height=100)
    with patch("rivulet.stream.screen.screen_size", return_value=(300, 100)):
        with pytest.raises(ValueError, match="尺寸"):
            dsh_tool.run(dict(action="click", x=10, y=10, frame=frame))


def test_screenshot_has_no_input_side_effect():
    frame = type("Frame", (), dict(width=100, height=50, phys_width=200,
                                   phys_height=100, jpeg=b"image"))()
    with patch.object(dsh_tool, "capture_frame", return_value=frame), \
         patch.object(dsh_tool, "ActionExecutor") as executor:
        result = dsh_tool.run(dict(action="screenshot"))
    executor.assert_not_called()
    assert result["image"] == "aW1hZ2U="
    assert result["frame"]["phys_width"] == 200


def test_rejects_unknown_actions():
    with pytest.raises(ValueError, match="不支持"):
        dsh_tool.run(dict(action="shell"))
