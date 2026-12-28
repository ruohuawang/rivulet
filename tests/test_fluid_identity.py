"""Organic Flow VIS-01 / OF-1：品牌资源、生产入口与主题 token 验收（零 API）。"""
from __future__ import annotations

import io
import os
import struct
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _wcag_lum(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    vals = [int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in vals]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a: str, b: str) -> float:
    la, lb = _wcag_lum(a), _wcag_lum(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


class TestBrandAssets(unittest.TestCase):
    def test_ico_seven_sizes_rgba_transparent_and_independent_16px(self):
        from PIL import Image
        from rivulet.desktop.icon import ICO_PATH, PNG_PATH, ICO_SIZES, generate_assets
        ico, png = generate_assets(force=True)
        self.assertEqual((ico, png), (ICO_PATH, PNG_PATH))
        self.assertTrue(ico.exists() and png.exists())

        with Image.open(png) as im:
            self.assertEqual(im.size, (256, 256))
            self.assertEqual(im.mode, "RGBA")
            self.assertEqual(im.getpixel((0, 0))[3], 0)  # 透明背景

        data = ico.read_bytes()
        reserved, kind, count = struct.unpack("<HHH", data[:6])
        self.assertEqual((reserved, kind), (0, 1))
        self.assertEqual(count, 7)
        seen = []
        for k in range(count):
            w_b, h_b, _, _, planes, bpp, length, off = struct.unpack(
                "<BBBBHHII", data[6 + 16 * k:22 + 16 * k])
            size = (w_b or 256, h_b or 256)
            seen.append(size[0])
            with Image.open(io.BytesIO(data[off:off + length])) as frame:
                self.assertEqual(frame.size, size)
                self.assertEqual(frame.mode, "RGBA")
                # 四角透明、非实心方块、有可见轮廓
                self.assertEqual(frame.getpixel((0, 0))[3], 0)
                alphas = list(frame.getchannel("A").tobytes())
                self.assertGreater(max(alphas), 120)
                mean_a = sum(alphas) / len(alphas)
                self.assertLess(mean_a, 150.0)
        self.assertEqual(seen, list(ICO_SIZES))

    def test_legacy_aliases_updated_and_render_robot_is_fluid(self):
        from PIL import Image
        from rivulet.desktop.icon import (
            ICO_PATH, PNG_PATH, LEGACY_ICO_PATH, LEGACY_PNG_PATH,
            generate_assets, render_orb, render_robot,
        )
        generate_assets(force=True)
        # 旧文件名内容必须已更新为流体图标（二进制一致）
        self.assertEqual(LEGACY_ICO_PATH.read_bytes(), ICO_PATH.read_bytes())
        self.assertEqual(LEGACY_PNG_PATH.read_bytes(), PNG_PATH.read_bytes())
        a = render_orb(64)
        b = render_robot(64)
        self.assertEqual(a.size, (64, 64))
        self.assertEqual(a.tobytes(), b.tobytes())
        # 中心区域不应是实心机器人身体（内部填充 alpha 很低）
        center_a = a.getpixel((32, 32))[3]
        self.assertLess(center_a, 45)

    def test_16px_double_outline_hollow_profile(self):
        from rivulet.desktop.icon import render_orb
        im = render_orb(16)
        self.assertEqual(im.size, (16, 16))
        self.assertEqual(im.getpixel((0, 0))[3], 0)
        row = [im.getpixel((x, 8))[3] for x in range(16)]
        # 中心镂空、两侧各有内外轮廓峰值（双轮廓而非单圈或实心块）
        self.assertLess(row[7], 50)
        self.assertLess(row[8], 50)
        peaks = sum(
            1 for i in range(1, 15)
            if row[i] > 50 and row[i] >= row[i - 1] and row[i] >= row[i + 1]
            and (row[i] > row[i - 1] or row[i] > row[i + 1])
        )
        self.assertGreaterEqual(peaks, 3, f"16px 横向轮廓峰值不足: {row}")


class TestEntryMigration(unittest.TestCase):
    def test_pyproject_gui_script_and_script_entry(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["scripts"]["rivulet"], "rivulet.entry:main")
        self.assertEqual(data["project"]["gui-scripts"]["rivulet-desktop"],
                         "rivulet.desktop.app:main")

    def test_config_template_default_qt_true(self):
        text = (ROOT / "rivulet" / "config.example.yaml").read_text(encoding="utf-8")
        import yaml
        cfg = yaml.safe_load(text)
        self.assertIs(cfg["desktop"]["qt"], True)

    def test_qt_enabled_default_true_env_override_kept(self):
        from rivulet.desktop.app import qt_enabled
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RIVULET_DESKTOP_QT", None)
            self.assertTrue(qt_enabled({}))
            self.assertTrue(qt_enabled({"desktop": {}}))
            self.assertTrue(qt_enabled(None))
        with mock.patch.dict(os.environ, {"RIVULET_DESKTOP_QT": "0"}):
            self.assertFalse(qt_enabled({"desktop": {"qt": True}}))
        with mock.patch.dict(os.environ, {"RIVULET_DESKTOP_QT": "1"}):
            self.assertTrue(qt_enabled({"desktop": {"qt": False}}))

    def test_entry_desktop_and_legacy_route_to_qt_never_cartoon_pet(self):
        from rivulet import entry
        with mock.patch("rivulet.desktop.app.qt_available", return_value=True), \
             mock.patch("rivulet.desktop.app.main", return_value=0) as m_qt, \
             mock.patch("rivulet.desktop.daemon_bridge.DaemonConnector") as m_conn:
            self.assertEqual(entry.main(["desktop"]), 0)
            self.assertEqual(m_qt.call_count, 1)
            self.assertEqual(m_qt.call_args.kwargs.get("daemon_mode"), True)

        with mock.patch("rivulet.desktop.app.qt_available", return_value=True), \
             mock.patch("rivulet.desktop.app.main", return_value=0) as m_qt2, \
             mock.patch("rivulet.desktop.daemon_bridge.DaemonConnector"), \
             mock.patch("rivulet.desktop.pet.RobotPet") as m_pet:
            self.assertEqual(entry.main(["desktop", "--legacy"]), 0)
            self.assertEqual(m_qt2.call_count, 1)
            self.assertEqual(m_pet.call_count, 0)

    def test_entry_desktop_without_pyside_never_falls_back_to_tk(self):
        from rivulet import entry
        with mock.patch("rivulet.desktop.app.qt_available", return_value=False), \
             mock.patch("rivulet.desktop.pet.main") as m_pet:
            self.assertEqual(entry.main(["desktop"]), 2)
            self.assertEqual(m_pet.call_count, 0)

    def test_pet_main_forwards_to_qt(self):
        from rivulet.desktop import pet
        with mock.patch("rivulet.desktop.app.main", return_value=0) as m_qt, \
             mock.patch("rivulet.desktop.pet.RobotPet") as m_pet:
            self.assertEqual(pet.main(mode="auto"), 0)
            self.assertEqual(m_qt.call_count, 1)
            self.assertEqual(m_pet.call_count, 0)

    def test_no_cartoon_icon_symbols_in_production_generators(self):
        icon_src = (ROOT / "rivulet" / "desktop" / "icon.py").read_text(encoding="utf-8")
        for banned in ("C_EYE", "C_BLUSH", "C_HEART", "C_BULB", "draw_robot"):
            self.assertNotIn(banned, icon_src)


class TestShortcutAndWindowIconArtifacts(unittest.TestCase):
    def test_shortcut_default_name_and_real_lnk_in_temp_dir(self):
        import inspect
        from rivulet.desktop.shortcut import install_shortcut
        self.assertEqual(inspect.signature(install_shortcut).parameters["name"].default, "Rivulet")

        with tempfile.TemporaryDirectory(prefix="rivulet-lnk-test-") as td:
            d = Path(td)
            with mock.patch("rivulet.desktop.shortcut.desktop_dir", return_value=d):
                lnk = install_shortcut()
            self.assertEqual(lnk, d / "Rivulet.lnk")
            self.assertTrue(lnk.exists())
            # 真实读取 Windows Shell COM 生成的 .lnk 字段（仅临时目录，不改用户桌面）
            q = str(lnk).replace("'", "''")
            ps = (
                "$ws = New-Object -ComObject WScript.Shell; "
                f"$s = $ws.CreateShortcut('{q}'); "
                "Write-Output $s.TargetPath; Write-Output $s.Arguments; Write-Output $s.IconLocation"
            )
            r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            lines = [x.strip() for x in r.stdout.splitlines() if x.strip()]
            self.assertTrue(any("python" in x.lower() for x in lines))
            self.assertIn("-m rivulet desktop", " ".join(lines))
            self.assertIn("rivulet.ico", " ".join(lines))


class TestThemeTokensAndContrast(unittest.TestCase):
    def test_primary_hover_green_and_qss_tokens(self):
        from rivulet.desktop.theme import palette, build_qss, METRICS
        from rivulet.desktop.generated_design_tokens import DESIGN_TOKENS
        dark = palette("dark")
        self.assertEqual(dark["background"], DESIGN_TOKENS["dark"]["canvas"])
        self.assertEqual(dark["surface"], DESIGN_TOKENS["dark"]["surface"])
        self.assertEqual(dark["accent"], DESIGN_TOKENS["dark"]["accent"])
        self.assertEqual(palette("light")["accent"], DESIGN_TOKENS["light"]["accent"])

        qss = build_qss("dark")
        hover_block = qss.split("QPushButton#Primary:hover {")[1].split("}")[0]
        self.assertIn(dark["accent_fill_hover"], hover_block)
        self.assertNotIn(dark["surface_hover"], hover_block)
        # Jade Glass：L0 柔和渐变背景是设计要求（不再是纯色/无渐变）
        self.assertIn("qlineargradient(", qss)
        self.assertEqual(METRICS.workbench_nav_w, 180)
        self.assertEqual(METRICS.quickcommand_w, 560)
        self.assertEqual(METRICS.quickcommand_input_min_h, 88)

    def test_wcag_contrast_text_and_control_boundaries(self):
        from rivulet.desktop.theme import palette
        for theme_name in ("dark", "light"):
            c = palette(theme_name)
            for bg_key in ("background", "surface"):
                self.assertGreaterEqual(_contrast(c["text"], c[bg_key]), 4.5, (theme_name, bg_key))
                self.assertGreaterEqual(_contrast(c["muted"], c[bg_key]), 4.5, (theme_name, "muted", bg_key))
            self.assertGreaterEqual(_contrast(c["accent"], c["background"]), 4.5)
            # 必要控件边界 3:1
            for bg_key in ("background", "surface"):
                self.assertGreaterEqual(_contrast(c["border_strong"], c[bg_key]), 3.0,
                                        (theme_name, "border_strong", bg_key))
            # Primary 按钮文字对比度（填充色为 accent-fill，文字为 accent-on）
            self.assertGreaterEqual(_contrast(c["on_accent"], c["accent_fill"]), 4.5)
            self.assertGreaterEqual(_contrast(c["on_accent"], c["accent_fill_hover"]), 4.5)


class TestTrayAndWindowIconQt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 未安装")
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication(sys.argv)

    def test_tray_icon_non_null_from_brand_png(self):
        from rivulet.desktop.platform.tray import TrayIcon
        tray = TrayIcon()
        self.assertFalse(tray.icon().isNull())
        tray.hide()


if __name__ == "__main__":
    unittest.main()
