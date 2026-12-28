"""控制中心与设置（指南第 6 页）。

- 持续观察和主动执行默认关闭；任何观察状态都应在常驻入口可见；
- 权限策略：工作区内读取可允许；工作区外写/删/发送/上传/危险命令需审批；
- 授权记录可撤销并清空历史；主动观察单独授权，可按应用或时间范围限制；
- 截图默认仅在任务期间采集；提供清除历史入口；
- 全局快捷键冲突时在此改绑并立即生效。
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QVBoxLayout, QWidget,
)

from rivulet.desktop.platform.hotkey import parse_hotkey
from rivulet.desktop.theme import palette
from rivulet.desktop.materials import QuietModelSelector
from rivulet.kernel.permissions import PermissionPolicy
from rivulet.paths import resolve_workspace_dir


class SettingsWindow(QWidget):
    """控制中心：观察开关、主题、置顶、热键改绑、授权撤销与历史清除。"""

    cuaPreferencesChanged = Signal(bool, object)
    observationToggled = Signal(bool)
    themeChanged = Signal(str)
    alwaysOnTopToggled = Signal(bool)
    hotkeyChanged = Signal(str)
    reduceMotionChanged = Signal(bool)
    clearHistoryRequested = Signal()
    revokeGrantsRequested = Signal()

    def __init__(self, *, theme: str = "dark", always_on_top: bool = True,
                 hotkey: str = "ctrl+space", policy: PermissionPolicy | None = None,
                 parent=None):
        super().__init__(parent)
        self.setWindowTitle("Rivulet 控制中心")
        self.setObjectName("SettingsWindow")
        self.resize(580, 700)
        self._policy = policy or PermissionPolicy(resolve_workspace_dir())
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 20)
        root.setSpacing(12)

        def section(title):
            card = QFrame(self)
            card.setObjectName("SettingsSection")
            layout = QVBoxLayout(card)
            layout.setContentsMargins(16, 14, 16, 14)
            layout.setSpacing(10)
            heading = QLabel(title, card)
            heading.setObjectName("SettingsHeading")
            layout.addWidget(heading)
            root.addWidget(card)
            return layout

        appearance = section("外观与动效")

        self._observe = QCheckBox("允许主动观察（默认关闭，需单独授权）")
        self._observe.setChecked(False)
        self._observe.toggled.connect(self.observationToggled.emit)

        self._top = QCheckBox("常驻入口置顶")
        self._top.setChecked(always_on_top)
        self._top.toggled.connect(self.alwaysOnTopToggled.emit)
        appearance.addWidget(self._top)

        form = QFormLayout()
        self._theme = QuietModelSelector(self)
        self._theme.set_theme_colors(palette(theme))
        self._theme.addItems(["深色", "浅色"])
        if theme == "light":
            self._theme.setCurrentIndex(1)
        self._theme.currentIndexChanged.connect(
            lambda i: self.themeChanged.emit("light" if i == 1 else "dark")
        )
        self._reduce_motion = QCheckBox("减少动画")
        self._reduce_motion.toggled.connect(self.reduceMotionChanged.emit)
        form.addRow("主题", self._theme)
        form.addRow("动效", self._reduce_motion)

        hotkey_row = QHBoxLayout()
        self._hotkey_edit = QLineEdit(hotkey, self)
        self._hotkey_edit.setPlaceholderText("例如 ctrl+space")
        btn_hotkey = QPushButton("应用快捷键")
        btn_hotkey.setFixedHeight(32)
        btn_hotkey.clicked.connect(self._apply_hotkey)
        self._hotkey_edit.returnPressed.connect(self._apply_hotkey)
        hotkey_row.addWidget(self._hotkey_edit, 1)
        hotkey_row.addWidget(btn_hotkey)
        appearance.addLayout(form)
        shortcut = section("全局唤起")
        shortcut.addLayout(hotkey_row)
        permissions = section("权限与数据")
        permissions.addWidget(self._observe)
        self._auto_cua = QCheckBox("同意任何 CUA 操作（免逐次审批）")
        self._auto_cua.toggled.connect(self._emit_cua_preferences)
        permissions.addWidget(self._auto_cua)
        step_row = QHBoxLayout()
        step_row.addWidget(QLabel("CUA 最大操作步骤"))
        self._cua_steps = QLineEdit("9999", self)
        self._cua_steps.setPlaceholderText("正整数")
        self._cua_steps.editingFinished.connect(self._emit_cua_preferences)
        step_row.addWidget(self._cua_steps, 1)
        permissions.addLayout(step_row)
        self._cua_last_steps = 9999

        note = QLabel(
            "权限：工作区内读取放行；工作区外写入/删除/发送消息/上传/危险命令需逐次审批。\n"
            "截图仅在任务期间采集，不默认长期保存原始屏幕帧；日志自动脱敏密钥与凭证。"
        )
        note.setObjectName("Muted")
        note.setWordWrap(True)
        permissions.addWidget(note)

        self._status = QLabel("")
        self._status.setObjectName("Muted")
        self._status.setWordWrap(True)
        root.addWidget(self._status)

        row = QHBoxLayout()
        btn_revoke = QPushButton("撤销授权")
        btn_revoke.clicked.connect(self.revokeGrantsRequested.emit)
        btn_clear = QPushButton("清除历史")
        btn_clear.setObjectName("Danger")
        btn_clear.clicked.connect(self.clearHistoryRequested.emit)
        row.addWidget(btn_revoke)
        row.addWidget(btn_clear)
        row.addStretch(1)
        permissions.addLayout(row)
        root.addStretch(1)
        self._apply_style(theme)
        from rivulet.desktop.windows.window_chrome import install_chrome
        install_chrome(self, "settings", theme)

    def _apply_style(self, theme: str) -> None:
        c = palette(theme)
        assets = Path(__file__).resolve().parent.parent / "assets"
        chevron = (assets / "chevron-down.svg").as_posix()
        check = (assets / "check-mark.svg").as_posix()
        self.setStyleSheet(f"""
            QWidget#SettingsWindow {{ background: {c['background']}; color: {c['text']}; }}
            QLabel {{ background: transparent; border: none; color: {c['text']}; }}
            QLabel#SettingsHeading {{ font-size: 16px; font-weight: 600; }}
            QLabel#Muted {{ color: {c['muted']}; font-size: 12px; }}
            QFrame#SettingsSection {{ background: {c['surface']};
                border: 1px solid {c['decorative_border']}; border-radius: 16px; }}
            QComboBox, QLineEdit {{ background: {c['background']}; color: {c['text']};
                border: 1px solid {c['decorative_border']}; border-radius: 10px; padding: 6px 10px; }}
            QComboBox:focus, QLineEdit:focus {{ border: 1px solid {c['focus_ring']}; }}
            QComboBox::drop-down {{ width: 28px; border: none; }}
            QComboBox::down-arrow {{ image: url("{chevron}"); width: 20px; height: 20px; }}
            QCheckBox {{ background: transparent; color: {c['text']}; spacing: 8px; }}
            QCheckBox:focus {{ border: none; }}
            QCheckBox::indicator {{ width: 18px; height: 18px; border-radius: 5px;
                border: 1px solid {c['control_border']}; background: {c['background']}; }}
            QCheckBox::indicator:checked {{ background: #A5D9C4; border-color: #83BDA6;
                image: url("{check}"); }}
            QCheckBox::indicator:focus {{ border-color: {c['focus_ring']}; }}
            QPushButton {{ background: transparent; color: {c['text']}; border: 1px solid transparent;
                border-radius: 10px; padding: 5px 10px; }}
            QPushButton:hover {{ background: {c['surface_hover']}; }}
            QPushButton#Danger {{ color: {c['danger']}; }}
        """)

    def set_cua_preferences(self, prefs: dict) -> None:
        from PySide6.QtCore import QSignalBlocker
        with QSignalBlocker(self._auto_cua):
            self._auto_cua.setChecked(bool(prefs.get("auto_approve", False)))
        self._cua_last_steps = int(prefs.get("max_steps", 9999)
        )
        self._cua_steps.setText(str(self._cua_last_steps))

    def _emit_cua_preferences(self, *_args) -> None:
        try:
            steps = int(self._cua_steps.text().strip())
            if steps < 1:
                raise ValueError
        except ValueError:
            self._cua_steps.setText(str(self._cua_last_steps))
            self.set_status("CUA 最大操作步骤必须为正整数")
            return
        self._cua_last_steps = steps
        self.cuaPreferencesChanged.emit(self._auto_cua.isChecked(), steps)

    def _apply_hotkey(self) -> None:
        combo = self._hotkey_edit.text().strip().lower()
        try:
            parse_hotkey(combo)
        except ValueError as e:
            self.set_status(f"快捷键无效：{e}")
            return
        self.hotkeyChanged.emit(combo)

    def set_hotkey(self, combo: str) -> None:
        self._hotkey_edit.setText(combo)

    def set_status(self, text: str) -> None:
        self._status.setText(text)

    @property
    def observing(self) -> bool:
        return self._observe.isChecked()

    def set_observing(self, enabled: bool) -> None:
        self._observe.setChecked(bool(enabled))

    def set_theme(self, theme: str) -> None:
        """主题变更后同步本窗口内联色（QSS 由 QApplication 统一更新）。"""
        c = palette(theme)
        self._theme.set_theme_colors(c)
        self._apply_style(theme)
        self._status.setStyleSheet(f"color: {c['muted']};")
