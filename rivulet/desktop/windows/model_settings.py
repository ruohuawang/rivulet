"""Local model profile editor; never displays saved secrets."""
from __future__ import annotations

import json
import hashlib
import re
from urllib.parse import urlsplit

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel,
    QLineEdit, QPlainTextEdit, QVBoxLayout, QScrollArea, QWidget, QLayout,
)
from rivulet.desktop.windows.surface_dialogs import confirm, warning

from rivulet.conf import config_digest, config_source, ensure_user_config, env_overrides, read_cfg_file
from rivulet.desktop.model_profiles import (
    canonical_origin_key, endpoint_origin, origin_key, save_model_profile,
    validate_api_endpoint,
)
from rivulet.desktop.theme import build_qss
from rivulet.desktop.theme import palette
from rivulet.desktop.materials import QuietModelSelector


class ModelSettingsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("管理对话模型")
        self.setObjectName("ModelSettingsDialog")
        self.setMinimumWidth(460)
        self.setMaximumWidth(640)
        self.resize(620, 640)
        self.setMinimumHeight(440)
        from rivulet.desktop.windows.window_chrome import default_chrome_controller
        theme = default_chrome_controller().current_theme()
        self.setStyleSheet(build_qss(theme) + """
            QDialog#ModelSettingsDialog { background: transparent; border: none; }
            QLabel, QCheckBox, QWidget#RivuletContentHost, QWidget#ModelFormHost,
            QScrollArea#ModelFormScroll, QWidget#qt_scrollarea_viewport { background: transparent; }
            QLabel { font-size: 13px; }
            QLineEdit, QComboBox { min-height: 22px; padding: 5px 10px; font-size: 13px; }
            QComboBox { padding-right: 30px; }
        """)
        source, _ = config_source()
        self._path = source or ensure_user_config()
        self._digest = config_digest(self._path)
        self._cfg = read_cfg_file(self._path)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 22, 22, 22)
        intro = QLabel("编辑本机模型配置。已保存的 API Key 不会显示。同来源留空保留原值，"
                       "更换来源时请重新输入密钥或明确清除。")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self._saved_origin = None
        self._saved_spec = {}
        self._headers_confirmed_origin = None
        self._origin_notice = QLabel("")
        self._origin_notice.setWordWrap(True)
        self._origin_notice.setVisible(False)
        layout.addWidget(self._origin_notice)
        form_host = QWidget()
        form_host.setObjectName("ModelFormHost")
        form = self._form = QFormLayout(form_host)
        form.setContentsMargins(2, 4, 8, 4)
        form.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        form.setVerticalSpacing(9)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self._profile = QuietModelSelector(self)
        self._profile.set_theme_colors(palette(theme))
        self._profile.addItem("新模型", None)
        for mode, section in (("default", "llm"), ("inner", "llm-inner")):
            for alias in ((self._cfg.get(section) or {}).get("models") or {}):
                if alias != "env":
                    spec = ((self._cfg.get(section) or {}).get("models") or {}).get(alias) or {}
                    name = spec.get("display_name") or spec.get("model") or spec.get("model_name") or alias
                    self._profile.addItem(str(name), (mode, alias))
        if any(env_overrides().values()):
            self._profile.addItem("环境变量模型 · 只读", ("default", "env"))
        self._profile.currentIndexChanged.connect(self._profile_changed)
        form.addRow("配置", self._profile)
        # Retain the storage mode for existing profiles without exposing
        # legacy transport settings in the editor.
        self._mode = QComboBox(self)
        self._mode.addItem("默认 / OpenAI 兼容", "default")
        self._mode.addItem("Inner / 内网网关", "inner")
        self._mode.currentIndexChanged.connect(self._mode_changed)
        self._mode.hide()
        self._alias = QLineEdit(self)
        self._alias.hide()
        self._name = QLineEdit()
        form.addRow("模型 ID", self._name)
        self._display_name = QLineEdit()
        self._display_name.setPlaceholderText("可选，留空时显示模型 ID")
        form.addRow("展示名称", self._display_name)
        self._endpoint = QLineEdit()
        self._endpoint.setPlaceholderText("https://api.example.com/v1")
        self._endpoint.textChanged.connect(self._update_origin_notice)
        form.addRow("API 地址", self._endpoint)
        self._key = QLineEdit()
        self._key.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("API Key", self._key)
        self._clear_key = QCheckBox("明确清除已保存的密钥")
        form.addRow("", self._clear_key)
        self._token = QCheckBox("使用 Token 鉴权")
        self._verify_ssl = QCheckBox("验证 TLS 证书")
        self._headers = QPlainTextEdit()
        self._headers.setPlaceholderText('{"X-Header": "value"}')
        self._headers.setFixedHeight(70)
        self._headers_confirm = QCheckBox("确认请求头发送至当前来源")
        self._headers_confirm.setToolTip("目标来源变更后需重新确认")
        self._headers_confirm.toggled.connect(self._on_headers_confirm_toggled)
        form.addRow("鉴权方式", self._token)
        form.addRow("验证 TLS", self._verify_ssl)
        form.addRow("请求头 JSON", self._headers)
        form.addRow("请求头确认", self._headers_confirm)
        scroll = QScrollArea(self)
        scroll.setObjectName("ModelFormScroll")
        scroll.setWidgetResizable(True)
        from PySide6.QtWidgets import QSizePolicy
        scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        scroll.setMinimumHeight(240)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(form_host)
        layout.addWidget(scroll, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        self._save_button = buttons.button(QDialogButtonBox.StandardButton.Save)
        layout.addWidget(buttons)
        self._profile_changed()

    def _mode_changed(self, *_):
        for widget in (self._token, self._verify_ssl, self._headers, self._headers_confirm):
            self._form.setRowVisible(widget, False)

    def _profile_changed(self, *_):
        selected = self._profile.currentData()
        mode, alias = selected if selected else ("default", "")
        self._mode.setCurrentIndex(0 if mode == "default" else 1)
        self._mode.setEnabled(not bool(selected))
        section = "llm" if mode == "default" else "llm-inner"
        spec = (((self._cfg.get(section) or {}).get("models") or {}).get(alias) or {})
        self._saved_spec = dict(spec) if isinstance(spec, dict) else {}
        self._alias.setText(alias)
        self._alias.setReadOnly(bool(selected))
        self._name.setText(str(spec.get("model" if mode == "default" else "model_name") or ""))
        self._display_name.setText(str(spec.get("display_name") or ""))
        self._endpoint.setText(str(spec.get("base_url" if mode == "default" else "api_base") or ""))
        self._saved_origin = endpoint_origin(self._endpoint.text())
        self._key.clear()
        self._clear_key.setChecked(False)
        self._token.setChecked(bool(spec.get("token", False)))
        self._verify_ssl.setChecked(bool(spec.get("verify_ssl", False)))
        self._headers.setPlainText(json.dumps(spec.get("headers") or {}, ensure_ascii=False, indent=2))
        self._headers_confirm.blockSignals(True)
        self._headers_confirm.setChecked(False)
        self._headers_confirm.blockSignals(False)
        self._headers_confirmed_origin = None
        readonly = alias == "env"
        for widget in (self._name, self._display_name, self._endpoint, self._key, self._clear_key,
                       self._token, self._verify_ssl, self._headers, self._headers_confirm):
            widget.setEnabled(not readonly)
        self._save_button.setEnabled(not readonly)
        self._mode_changed()
        self._update_origin_notice()

    def _on_headers_confirm_toggled(self, checked: bool):
        if checked:
            self._headers_confirmed_origin = canonical_origin_key(self._endpoint.text())
        else:
            self._headers_confirmed_origin = None

    def _old_credentials_present(self) -> bool:
        ep_key = "base_url" if self._mode.currentData() == "default" else "api_base"
        secret_key = "api_key" if self._mode.currentData() == "default" else "api-key"
        spec = self._saved_spec or {}
        return bool(spec.get(ep_key) or spec.get(secret_key) or spec.get("api-key")
                    or spec.get("headers") or spec.get("token"))

    def _update_origin_notice(self) -> bool:
        current = endpoint_origin(self._endpoint.text())
        # 确认绑定目标 origin：目标 origin 变化后原确认立即失效并取消勾选
        if (self._headers_confirmed_origin is not None
                and self._headers_confirmed_origin != origin_key(current)):
            self._headers_confirm.blockSignals(True)
            self._headers_confirm.setChecked(False)
            self._headers_confirm.blockSignals(False)
            self._headers_confirmed_origin = None
        changed = (self._saved_origin is not None and current is not None
                   and current != self._saved_origin)
        old_unverified = (self._saved_origin is None and self._profile.currentData() is not None
                          and self._old_credentials_present())
        if changed or old_unverified:
            self._origin_notice.setText(
                "目标地址已变更到不同来源（或旧来源无法解析）：旧密钥不会自动带往新地址，"
                "旧请求头（含自定义认证名）默认将被清除。"
                "使用自定义请求头的旧配置可在本机配置文件中调整。")
            self._origin_notice.setStyleSheet("color: #ECB669; background: transparent;")
        else:
            self._origin_notice.setText("")
            self._origin_notice.setStyleSheet("")
        self._origin_notice.setVisible(changed or old_unverified)
        return changed

    def _save(self):
        mode = self._mode.currentData()
        alias = self._alias.text().strip()
        if self._profile.currentData() is None and not alias:
            model = self._name.text().strip()
            stem = re.sub(r"[^A-Za-z0-9_.-]+", "-", model).strip("-._")[:45] or "model"
            existing = ((self._cfg.get("llm") or {}).get("models") or {})
            alias = stem
            if alias in existing or alias == "env":
                suffix = hashlib.sha256((model + self._endpoint.text()).encode()).hexdigest()[:8]
                alias = f"{stem}-{suffix}"
                counter = 2
                while alias in existing:
                    alias = f"{stem}-{suffix}-{counter}"
                    counter += 1
        # R05：urlsplit / hostname / port 访问全部纳入异常处理，任何畸形地址只提示不抛异常
        try:
            endpoint = validate_api_endpoint(self._endpoint.text())
            parsed = urlsplit(endpoint)
            hostname = parsed.hostname
            port = parsed.port  # noqa: F841 - 显式访问以在 GUI 侧捕获端口解析异常
            scheme = parsed.scheme
        except (ValueError, TypeError) as exc:
            _warn(self, "模型配置", f"API 地址无效：{exc}")
            return
        if scheme == "http" and hostname not in ("127.0.0.1", "localhost", "::1"):
            if not confirm(self, "非加密连接", "远程 HTTP 地址没有传输加密。确认保存？", action="保存"):
                return
        origin_changed = self._update_origin_notice()
        if (origin_changed and not self._key.text().strip()
                and not self._clear_key.isChecked()):
            _warn(
                self, "目标地址已变更",
                "API 地址已变更到不同来源（协议/主机/端口）。为避免旧凭据外泄，"
                "请重新输入目标密钥，或勾选「明确清除已保存的密钥」后再保存。")
            return
        values = {
            "model" if mode == "default" else "model_name": self._name.text().strip(),
            "display_name": self._display_name.text().strip(),
            "base_url" if mode == "default" else "api_base": endpoint,
            "api_key" if mode == "default" else "api-key": self._key.text(),
        }
        if mode == "inner":
            try:
                headers_val = json.loads(self._headers.toPlainText() or "{}")
            except (json.JSONDecodeError, ValueError):
                _warn(self, "模型配置", "请求头 JSON 格式无效")
                return
            if (not isinstance(headers_val, dict)
                    or not all(isinstance(k, str) and isinstance(v, str) for k, v in headers_val.items())):
                _warn(self, "模型配置", "请求头 JSON 必须是字符串键值对映射")
                return
            # GUI 始终传入文本框内容（可能是未编辑自动提交的旧值）；跨 origin 是否采用由底层规则裁决
            values["headers"] = headers_val
            values.update(token=self._token.isChecked(), verify_ssl=self._verify_ssl.isChecked())
        confirm_origin = None
        if mode == "inner" and self._headers_confirm.isChecked() and self._headers_confirmed_origin:
            if self._headers_confirmed_origin == canonical_origin_key(endpoint):
                confirm_origin = self._headers_confirmed_origin
        try:
            save_model_profile(self._path, mode, alias, values,
                expected_digest=self._digest, create=self._profile.currentData() is None,
                clear_key=self._clear_key.isChecked(),
                confirm_headers_origin=confirm_origin)
        except (ValueError, OSError) as exc:
            _warn(self, "模型配置", str(exc))
            return
        self.accept()


# ── G1.1 U06：统一主题化的消息框（G1 Jade Glass）────────────────────
def _warn(parent, title: str, text: str) -> None:
    warning(parent, title, text)
