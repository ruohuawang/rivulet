from __future__ import annotations

import ctypes

from rivulet.desktop.windows.native_titlebar import apply_windows_titlebar_theme


class _FakeDwm:
    def __init__(self, fail_attributes=()):
        self.calls = []
        self.fail_attributes = set(fail_attributes)

    def DwmSetWindowAttribute(self, hwnd, attribute, value_ptr, size):
        value = ctypes.cast(value_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value
        self.calls.append((hwnd.value, attribute, value, size))
        return -1 if attribute in self.fail_attributes else 0


def test_dark_titlebar_sets_dwm_colors_as_windows_colorrefs():
    dwm = _FakeDwm()

    result = apply_windows_titlebar_theme(1234, "dark", dwm_api=dwm)

    assert result["supported"] is True
    assert [call[1] for call in dwm.calls] == [20, 35, 36, 34]
    assert dwm.calls[0][2] == 1
    assert dwm.calls[1][2] == 0x1C1915  # #15191C encoded as COLORREF
    assert dwm.calls[2][2] == 0xF1F3EE  # #EEF3F1 encoded as COLORREF
    assert all(call[0] == 1234 and call[3] == ctypes.sizeof(ctypes.c_uint32)
               for call in dwm.calls)


def test_light_titlebar_disables_dark_mode_and_reports_unsupported_color_attributes():
    dwm = _FakeDwm(fail_attributes=(34, 35, 36))

    result = apply_windows_titlebar_theme(7, "light", dwm_api=dwm)

    assert result["supported"] is True
    assert dwm.calls[0][2] == 0
    assert dwm.calls[1][2] == 0xF6F7F5  # #F5F7F6 encoded as COLORREF
    assert result["attributes"]["caption"]["ok"] is False
    assert result["attributes"]["border"]["hresult"] == -1


def test_titlebar_helper_handles_missing_window_handle_without_calling_dwm():
    dwm = _FakeDwm()

    result = apply_windows_titlebar_theme(0, "dark", dwm_api=dwm)

    assert result["supported"] is False
    assert result["attributes"] == {}
    assert dwm.calls == []
