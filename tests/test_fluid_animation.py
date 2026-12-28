"""Organic Flow VIS-02 / VIS-04：七态几何纯函数、相位连续插值、脉冲/扩散/冻结与生命周期。"""
from __future__ import annotations

import math
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rivulet.desktop.orb import (
    COMPLETED_EXPAND_S,
    TRANSITION_S,
    geometry_at,
    state_label,
)
from rivulet.desktop.theme import ORB_STATES, palette

SEVEN_STATES = ("idle", "observing", "thinking", "acting", "approval", "completed", "error")


class TestGeometryPureFunction(unittest.TestCase):
    def test_seven_states_100_samples_sizes_and_dpi_no_nan_no_clip(self):
        """7 态 × >=100 时间采样 × 28/56 DIP × 100/125/150/200% 缩放：无 NaN、闭合、无裁切。"""
        expected_colors = {
            "idle": ("accent", "#85CBBB"), "observing": ("observing", "#76B5D8"),
            "thinking": ("thinking", "#A090E6"), "acting": ("acting", "#5DDCAC"),
            "approval": ("warning", "#ECB669"), "completed": ("accent", "#85CBBB"),
            "error": ("error", "#E49B96"),
        }
        for dpr in (1.0, 1.25, 1.5, 2.0):
            for base_dip in (28, 56):
                size_px = base_dip * dpr
                for state in SEVEN_STATES:
                    expected_hex = palette("dark")[ORB_STATES[state][0]].upper()
                    for i in range(110):
                        t = i * 0.037
                        geo = geometry_at(state, t, size_px)
                        self.assertTrue(geo.closed)
                        self.assertEqual(len(geo.layers), 3)
                        self.assertEqual(geo.color_hex.upper(), expected_hex)
                        self.assertTrue(math.isfinite(geo.scale) and geo.scale > 0)
                        cx, cy = geo.cx, geo.cy
                        # 所有采样点到中心距离 + 半描边不得超过到四边的最小距离
                        edge_limit = min(cx, geo.width - cx, cy, geo.height - cy)
                        for layer in geo.layers:
                            self.assertEqual(len(layer), 96)
                            for x, y in layer:
                                self.assertTrue(math.isfinite(x) and math.isfinite(y))
                                r = math.hypot(x - cx, y - cy)
                                self.assertLessEqual(r + geo.pen_width / 2.0, edge_limit + 1e-6)
                                self.assertGreaterEqual(x, 0.0)
                                self.assertLessEqual(x, geo.width)
                                self.assertGreaterEqual(y, 0.0)
                                self.assertLessEqual(y, geo.height)
                    # 浅色主题对应浅色 token
                    light_geo = geometry_at(state, 0.3, 56, theme="light")
                    self.assertEqual(light_geo.color_hex.upper(), palette("light")[ORB_STATES[state][0]].upper())

    def test_normal_44_dip_and_expansion_max_50_dip(self):
        # 56×56 绘制区：idle 常态外层平均直径约 44 DIP
        idle_diams = []
        for i in range(100):
            geo = geometry_at("idle", i * 0.05, 56)
            self.assertAlmostEqual(geo.scale, 1.0, places=6)
            rs = [math.hypot(x - geo.cx, y - geo.cy) for x, y in geo.layers[2]]
            idle_diams.append(2.0 * (sum(rs) / len(rs)))
        avg_d = sum(idle_diams) / len(idle_diams)
        self.assertAlmostEqual(avg_d, 44.0, delta=1.5)

        # 完成态 800ms 扩散期间：最大外缘直径不超过 50 DIP，且全部落在 56 区域内
        max_diam = 0.0
        for i in range(41):
            u = i / 40.0
            extra = 6.0 * math.sin(math.pi * u)
            geo = geometry_at("completed", 0.0, 56, extra_radius=extra)
            max_diam = max(max_diam, 2.0 * geo.max_point_radius())
            self.assertLessEqual(geo.max_point_radius() + geo.pen_width / 2.0, 28.0)
        self.assertLessEqual(max_diam, 50.5)
        self.assertGreater(max_diam, 45.0)  # 确实发生了一次可感知扩散

    def test_time_samples_change_geometry(self):
        sigs = []
        for t in (0.0, 0.25, 0.5, 1.0):
            geo = geometry_at("idle", t, 56)
            sigs.append(tuple(round(v, 4) for pt in geo.layers[0] for v in pt))
        for i in range(len(sigs)):
            for j in range(i + 1, len(sigs)):
                self.assertNotEqual(sigs[i], sigs[j], f"t={i}, {j} 图形未变化")

    def test_rectangular_draw_box_center_offset_no_clip(self):
        geo = geometry_at("acting", 1.3, (144, 56), cx=50, cy=28)
        limit = min(50, 144 - 50, 28, 56 - 28)
        self.assertLessEqual(geo.max_point_radius() + geo.pen_width / 2.0, limit + 1e-6)


class TestOrbStateClockAndLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication(sys.argv)

    def tearDown(self):
        self.app.processEvents()

    def _make_orb(self, **kw):
        from rivulet.desktop.orb import FluidOrbWidget
        kw.setdefault("show_label", True)
        w = FluidOrbWidget(**kw)
        self.addCleanup(self._safe_close, w)
        return w

    @staticmethod
    def _safe_close(w):
        try:
            w.close()
            w.deleteLater()
        except RuntimeError:
            pass

    def test_phase_integration_and_280ms_smoothstep_from_current_no_phase_reset(self):
        w = self._make_orb(state="idle")
        w.show()
        self.app.processEvents()
        self.assertTrue(w._timer.isActive())
        w.advance(0.2)
        ph1 = w.current_geometry().phase
        self.assertAlmostEqual(ph1, 0.7 * 0.2, places=5)
        A_before = w.render_params()["A"]

        w.setState("thinking")
        p = w.render_params()
        self.assertEqual(p["phase"], ph1)  # 相位保留不重置
        self.assertAlmostEqual(p["A"], A_before, places=6)
        # 0.14s 一半时间 smoothstep(0.5)=0.5 → A 中点 2.0
        w.advance(0.14)
        self.assertAlmostEqual(w.render_params()["A"], (1.0 + 3.0) / 2.0, delta=1e-6)
        # 中途切换到 acting：从当前渲染值连续起步，不跳变、不重置相位
        w.setState("acting")
        p_mid = w.render_params()
        self.assertAlmostEqual(p_mid["A"], 2.0, places=6)
        w.advance(0.2)
        self.assertTrue(2.0 < w.render_params()["A"] < 4.0)
        w.advance(0.2)
        self.assertAlmostEqual(w.render_params()["A"], 4.0, places=6)
        self.assertAlmostEqual(w.render_params()["omega"], 4.0, places=6)
        self.assertEqual(w.render_params()["color_hex"], "#5DDCAC")

        # 颜色平滑插值：thinking 中间时刻不是跳变后的目标色
        w2 = self._make_orb(state="idle")
        w2.setState("thinking")
        w2.advance(0.05)
        col_mid = w2.render_params()["color_hex"]
        self.assertNotIn(col_mid, ("#85CBBB", "#A090E6"))

    def test_state_specs_colors_and_labels(self):
        w = self._make_orb(state="idle")
        expected = {
            "idle": ("#85CBBB", 1.0, 0.7), "observing": ("#76B5D8", 2.0, 1.4),
            "thinking": ("#A090E6", 3.0, 2.5), "acting": ("#5DDCAC", 4.0, 4.0),
            "approval": (palette("dark")["warning"].upper(), 2.0, 2.0), "error": ("#E49B96", 0.0, 0.0),
        }
        for st, (col, a_val, om) in expected.items():
            w.setState(st)
            w.advance(0.3)  # 完成 280ms 插值
            p = w.render_params()
            self.assertEqual(p["color_hex"], col, st)
            self.assertAlmostEqual(p["A"], a_val, places=6)
            self.assertAlmostEqual(p["omega"], om, places=6)
            self.assertTrue(p["label"])
            self.assertEqual(w.accessibleName(), f"Rivulet {state_label(st)}")

    def test_approval_pulse_450ms_and_state_persists_no_retrigger(self):
        w = self._make_orb(state="idle")
        w.show()
        self.app.processEvents()
        w.setState("approval")
        w.advance(0.225)  # sin(pi/2)=1 → 附加半径峰值 1.2
        self.assertAlmostEqual(w.render_params()["extra_radius"], 1.2, places=5)
        w.advance(0.24)   # 0.465s > 450ms 脉冲结束
        self.assertEqual(w.render_params()["extra_radius"], 0.0)
        # 脉冲结束后审批外观/状态不消失
        self.assertEqual(w.state(), "approval")
        self.assertEqual(w.render_params()["color_hex"], palette("dark")["warning"].upper())
        self.assertEqual(w.state_text(), "待审批")
        self.assertTrue(w.render_params()["timer_active"])
        self.assertEqual(w.render_params()["fps"], 24)

        # 重复相同事件不重触发脉冲
        w.setState("approval")
        self.assertAlmostEqual(w.render_params()["state_elapsed"], 0.465, places=6)
        self.assertEqual(w.render_params()["extra_radius"], 0.0)

    def test_completed_800ms_expansion_then_idle_visual_business_text_kept(self):
        w = self._make_orb(state="acting")
        w.show()
        self.app.processEvents()
        w.setState("completed")
        self.assertEqual(w.render_params()["fps"], 30)
        w.advance(0.4)  # 扩散峰值 6
        self.assertAlmostEqual(w.render_params()["extra_radius"], 6.0, places=5)
        w.advance(0.41)  # >0.8s 扩散结束
        self.assertEqual(w.render_params()["extra_radius"], 0.0)
        self.assertEqual(w.visual_state(), "idle")
        self.assertEqual(w.state(), "completed")           # 业务状态保留
        self.assertEqual(w.state_text(), "已完成")          # 完成文字保留至真实状态变化
        self.assertEqual(w.render_params()["fps"], 12)     # 30 → 12 FPS
        # 重复 completed 不重触发扩散
        w.setState("completed")
        self.assertEqual(w.render_params()["extra_radius"], 0.0)

    def test_error_transition_freezes_phase_beta_and_stops_timer(self):
        w = self._make_orb(state="acting")
        w.show()
        self.app.processEvents()
        w.advance(0.3)
        w.setState("error")
        self.assertTrue(w._timer.isActive())  # 过渡期间短暂运行平滑减速
        w.advance(0.1)
        w.advance(0.2)  # 累计 0.3s >= 280ms
        self.assertFalse(w._timer.isActive())
        ph, bt = w.render_params()["phase"], w.render_params()["beta"]
        w.advance(1.0)
        self.assertEqual(w.render_params()["phase"], ph)
        self.assertEqual(w.render_params()["beta"], bt)
        self.assertEqual(w.render_params()["fps"], 0)
        self.assertEqual(w.state_text(), "出错")

    def test_reduce_motion_static_keyframe_not_just_lower_fps(self):
        w = self._make_orb(state="idle")
        w.show()
        self.app.processEvents()
        w.setReduceMotion(True)
        self.assertFalse(w._timer.isActive())
        g0 = w.current_geometry()
        w.advance(1.0)
        g1 = w.current_geometry()
        self.assertEqual(g0.layers, g1.layers)  # 完全静态关键帧
        w.setState("thinking")
        self.assertFalse(w._timer.isActive())
        self.assertEqual(w.render_params()["color_hex"], "#A090E6")  # 状态颜色仍更新
        self.assertEqual(w.state_text(), "思考中")
        self.assertEqual(w.current_geometry().layers, g0.layers)     # 轮廓保持静态
        w.setReduceMotion(False)
        self.assertTrue(w._timer.isActive())

    def test_visibility_ancestor_minimize_close_and_destroy_stop_timer(self):
        from PySide6.QtWidgets import QWidget
        from PySide6.QtCore import QObject

        parent = QWidget()
        parent.resize(200, 200)
        w = self._make_orb(state="idle", show_label=False)
        # 通过独立顶层 parent 验证祖先隐藏
        w.setParent(parent)
        self.addCleanup(self._safe_close, parent)
        parent.show()
        w.show()
        self.app.processEvents()
        self.assertTrue(w._timer.isActive())

        # 隐藏时状态更新不得重启 timer
        w.setVisible(False)
        self.assertFalse(w._timer.isActive())
        ph_hidden = w.render_params()["phase"]
        w.setState("thinking")
        self.assertFalse(w._timer.isActive())
        w.setVisible(True)
        self.app.processEvents()
        self.assertTrue(w._timer.isActive())

        # 祖先隐藏
        parent.setVisible(False)
        self.app.processEvents()
        self.assertFalse(w._timer.isActive())
        parent.setVisible(True)
        self.app.processEvents()
        self.assertTrue(w._timer.isActive())
        # 隐藏期间未补算相位
        self.assertAlmostEqual(w.render_params()["phase"], ph_hidden, delta=0.05)

        # 最小化
        parent.showMinimized()
        self.app.processEvents()
        self.assertFalse(w._timer.isActive(), "最小化时 timer 必须停止")
        parent.showNormal()
        self.app.processEvents()
        self.assertTrue(w._timer.isActive(), "恢复窗口后 timer 必须恢复")

        # 关闭与销毁停止（QWidget.destroy() 只销毁原生句柄、不触发 close/hide/destroyed；
        # 控件生命周期关闭走 close()，QObject 销毁走 deleteLater + DeferredDelete）
        w.close()
        self.app.processEvents()
        self.assertFalse(w._timer.isActive())
        from PySide6.QtCore import QEvent, QCoreApplication
        orb2 = self._make_orb(state="thinking", show_label=False)
        orb2.setParent(parent)
        parent.show()
        orb2.show()
        self.app.processEvents()
        self.assertTrue(orb2._timer.isActive())
        timer_ref = orb2._timer
        orb2.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        # QObject 销毁后子 QTimer 被一并析构，不存在残留活动定时器
        with self.assertRaises(RuntimeError):
            timer_ref.isActive()
        parent.close()

    def test_theme_switch_updates_orb_color_without_restart(self):
        w = self._make_orb(state="idle")
        self.assertEqual(w.render_params()["color_hex"], "#85CBBB")
        w.setTheme("light")
        self.assertEqual(w.render_params()["color_hex"], "#16786D")
        w.setState("approval")
        w.advance(0.3)
        self.assertEqual(w.render_params()["color_hex"], palette("light")["warning"].upper())
        w.setTheme("dark")
        self.assertEqual(w.render_params()["color_hex"], palette("dark")["warning"].upper())


if __name__ == "__main__":
    unittest.main()
