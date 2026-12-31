"""Standalone interface for recording and reviewing Rivulet Teach demonstrations."""
from __future__ import annotations

import base64
import json
import threading
import uuid
from pathlib import Path

from PySide6.QtCore import QObject, Signal, Qt, QTimer, QSize
from PySide6.QtGui import QPixmap, QIcon
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QFormLayout, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QMessageBox, QPlainTextEdit, QPushButton, QSpinBox, QSplitter, QVBoxLayout,
    QSlider, QScrollArea, QFrame, QListView, QListWidgetItem,
    QWidget,
)

from rivulet.integrations import dsh_teach as teach
from rivulet.desktop.orb import BrandOrbWidget
from rivulet.desktop.windows.skill_step_editor import SkillStepEditor
from rivulet.desktop.windows.workspace_navigation import WorkspaceNavigation


class _Completion(QObject):
    finished = Signal(object, object)


class TeachDialog(QDialog):
    """Explicit recording, evidence review, draft editing and live skill validation."""

    workspaceRequested = Signal(str)

    def __init__(self, parent=None, *, theme="light", composition=None, workspace_navigation=False):
        super().__init__(parent)
        self.setWindowTitle("Rivulet Teach")
        self.resize(1120 if workspace_navigation else 950, 760 if workspace_navigation else 710)
        self._composition = composition
        self._recording = False
        self._paused = False
        self._trajectory = None
        self._draft = None
        self._interpretation = None
        self._busy = False
        self._cancel = None
        self._buttons = {}
        from rivulet.desktop.windows.capabilities import _capabilities_style
        self.setObjectName("CapabilitiesDialog")
        self.setStyleSheet(_capabilities_style(theme))
        self._completion = _Completion(self)
        self._completion.finished.connect(self._finished)
        outer = QHBoxLayout(self)
        if workspace_navigation:
            rail = QFrame(self)
            rail.setObjectName("Panel")
            rail.setFixedWidth(172)
            rail_layout = QVBoxLayout(rail)
            brand = QHBoxLayout()
            brand.addWidget(BrandOrbWidget(size=26, theme=theme, parent=rail))
            brand.addWidget(QLabel("Rivulet"))
            brand.addStretch(1)
            rail_layout.addLayout(brand)
            self.workspace_nav = WorkspaceNavigation("teach", rail, theme=theme)
            self.workspace_nav.requested.connect(self._navigate)
            rail_layout.addWidget(self.workspace_nav)
            rail_layout.addStretch(1)
            outer.addWidget(rail)
        content = QWidget(self)
        layout = QVBoxLayout(content)
        outer.addWidget(content, 1)
        title = QLabel("示范学习")
        title.setObjectName("Title")
        layout.addWidget(title)
        layout.addWidget(QLabel("录制  /  审阅  /  编辑技能  /  注册"))
        layout.addWidget(QLabel("选择目标窗口后开始录制。录制仅收集该窗口的输入，文本值需要在技能参数中填写。"))
        form = QFormLayout()
        self.goal = QLineEdit()
        self.goal.setPlaceholderText("例如 将工作簿导出为 CSV")
        form.addRow("示范目标", self.goal)
        self.windows = QComboBox()
        refresh = QPushButton("刷新窗口")
        refresh.clicked.connect(self.refresh_windows)
        row = QHBoxLayout()
        row.addWidget(self.windows, 1)
        row.addWidget(refresh)
        form.addRow("目标窗口", row)
        layout.addLayout(form)
        buttons = QHBoxLayout()
        for label, callback in (("开始录制", self.start), ("暂停 / 继续", self.pause),
                                ("结束录制", self.stop), ("放弃录制", self.discard),
                                ("导入视频", self.import_video), ("打开历史", self.open_history)):
            button = QPushButton(label)
            button.clicked.connect(callback)
            self._buttons[label] = button
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.status = QLabel("选择窗口或导入已有示范。")
        self.status.setObjectName("CapabilityHint")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        split = QSplitter(Qt.Orientation.Horizontal)
        review = QWidget()
        review_layout = QVBoxLayout(review)
        review_layout.addWidget(QLabel("示范窗口与时间轴"))
        self.preview = QLabel("选择时间轴中的步骤查看证据")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumHeight(160)
        review_layout.addWidget(self.preview, 2)
        playback = QHBoxLayout()
        self.previous_frame = QPushButton("上一帧")
        self.play_frames = QPushButton("播放关键帧")
        self.next_frame = QPushButton("下一帧")
        self.frame_time = QLabel("00:00")
        self.frame_slider = QSlider(Qt.Orientation.Horizontal)
        self.frame_slider.setRange(0, 0)
        self.frame_slider.valueChanged.connect(lambda i: self.timeline.setCurrentRow(i))
        self.previous_frame.clicked.connect(lambda: self.timeline.setCurrentRow(
            max(0, self.timeline.currentRow() - 1)))
        self.next_frame.clicked.connect(lambda: self.timeline.setCurrentRow(
            min(self.timeline.count() - 1, self.timeline.currentRow() + 1)))
        self._play_timer = QTimer(self)
        self._play_timer.setSingleShot(True)
        self._play_timer.timeout.connect(self._advance_frame)
        self.finished.connect(self._play_timer.stop)
        self.play_frames.clicked.connect(self._toggle_playback)
        for button in (self.previous_frame, self.play_frames, self.next_frame):
            playback.addWidget(button)
        playback.addWidget(self.frame_time)
        review_layout.addLayout(playback)
        review_layout.addWidget(self.frame_slider)
        self.timeline = QListWidget(review)
        self.timeline.setViewMode(QListView.ViewMode.IconMode)
        self.timeline.setFlow(QListView.Flow.LeftToRight)
        self.timeline.setWrapping(False)
        self.timeline.setMovement(QListView.Movement.Static)
        self.timeline.setIconSize(QSize(68, 40))
        self.timeline.setGridSize(QSize(82, 68))
        self.timeline.setFixedHeight(88)
        self.timeline.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.timeline.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.timeline.setAccessibleName("示范关键帧时间轴")
        self.timeline.currentRowChanged.connect(self.show_frame)
        review_layout.addWidget(self.timeline, 1)
        split.addWidget(review)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.addWidget(QLabel("编辑技能"))
        self.editor = QPlainTextEdit()
        self.step_editor = SkillStepEditor(self.editor)
        scroll = QScrollArea(right)
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.step_editor)
        right_layout.addWidget(scroll, 1)
        split.addWidget(right)
        split.setSizes([440, 420])
        layout.addWidget(split, 1)
        draft_row = QGridLayout()
        self.skill_id = QLineEdit()
        self.skill_id.setPlaceholderText("技能 ID，例如 export_csv")
        draft_row.addWidget(self.skill_id, 0, 0, 1, 2)
        for index, (label, callback) in enumerate((("AI 理解视频", self.interpret_video),
                                ("标注视频步骤", self.annotate), ("设置步骤验证", self.set_expectation),
                                ("生成草稿", self.make_draft), ("保存草稿", self.save_draft),
                                ("试运行并验证", self.trial), ("技能版本", self.versions))):
            button = QPushButton(label)
            button.clicked.connect(callback)
            self._buttons[label] = button
            draft_row.addWidget(button, index // 4 + 1, index % 4)
        layout.addLayout(draft_row)
        close_row = QHBoxLayout()
        self.cancel_button = QPushButton("取消试运行")
        self.cancel_button.clicked.connect(self.cancel_trial)
        close_row.addWidget(self.cancel_button)
        close_row.addStretch()
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        close_row.addWidget(close)
        layout.addLayout(close_row)
        self.refresh_windows()
        self._update_buttons()
        from rivulet.desktop.windows.window_chrome import install_chrome
        install_chrome(self, "dialog", theme)

    def _navigate(self, destination):
        if destination == "teach":
            return
        if self._recording or self._busy:
            self.status.setText("请先结束录制或等待当前操作完成。")
            return
        self._play_timer.stop()
        self.workspaceRequested.emit(destination)
        self.accept()

    def _toggle_playback(self):
        if self._play_timer.isActive():
            self._play_timer.stop()
            self.play_frames.setText("播放关键帧")
        elif self.timeline.count() > 1:
            if self.timeline.currentRow() >= self.timeline.count() - 1:
                self.timeline.setCurrentRow(0)
            self.play_frames.setText("暂停播放")
            self._schedule_frame()

    def _schedule_frame(self):
        frames = (self._trajectory or {}).get("frames" if (self._trajectory or {}).get("source") == "video"
                                             else "observed_events") or []
        index = self.timeline.currentRow()
        if index < 0 or index + 1 >= len(frames):
            self.play_frames.setText("播放关键帧")
            return
        delay = max(100, int((float(frames[index + 1].get("ts", 0))
                              - float(frames[index].get("ts", 0))) * 1000))
        self._play_timer.start(min(delay, 60000))

    def _advance_frame(self):
        self.timeline.setCurrentRow(self.timeline.currentRow() + 1)
        self._schedule_frame()

    def _update_buttons(self):
        self.windows.setEnabled(not self._recording and not self._busy)
        self.goal.setEnabled(not self._recording and not self._busy)
        self._buttons["开始录制"].setEnabled(not self._recording and not self._busy)
        for name in ("暂停 / 继续", "结束录制", "放弃录制"):
            self._buttons[name].setEnabled(self._recording)
        for name in ("AI 理解视频", "导入视频", "打开历史", "标注视频步骤", "设置步骤验证",
                     "生成草稿", "保存草稿", "试运行并验证", "技能版本"):
            self._buttons[name].setEnabled(not self._recording and not self._busy)
        is_video = bool(self._trajectory) and self._trajectory.get("source") == "video"
        self._buttons["AI 理解视频"].setEnabled(
            not self._recording and not self._busy and is_video)
        self._buttons["标注视频步骤"].setEnabled(
            not self._recording and not self._busy and is_video)
        self.cancel_button.setEnabled(self._busy and self._cancel is not None)

    # ── shared Teach backend (single composition root, versioned skill library) ──
    def _composition_obj(self):
        if self._composition is None:
            from rivulet.desktop.native_composition import get_native_composition
            self._composition = get_native_composition()
        return self._composition

    def _teach_service(self):
        return self._composition_obj().teach

    def _registry(self):
        return self._composition_obj().service.registry

    def _error(self, exc):
        self.status.setText(str(exc))
        QMessageBox.warning(self, "Rivulet Teach", str(exc))

    def refresh_windows(self):
        if self._recording or self._busy:
            return
        self.windows.clear()
        self.windows.addItem("请选择目标窗口", None)
        try:
            from rivulet.vision.background import BackgroundDesktop
            for window in BackgroundDesktop().list_windows():
                title = window.get("title") or str(window["hwnd"])
                self.windows.addItem(f"{title} · {window.get('pid', '')}", window["hwnd"])
        except Exception as exc:
            self.status.setText(f"无法枚举窗口，仍可导入视频。{exc}")

    def start(self):
        if self._recording or self._busy:
            return
        hwnd = self.windows.currentData()
        if not hwnd or not self.goal.text().strip():
            self._error("请选择目标窗口并填写示范目标。")
            return
        try:
            teach.start_recording("teach-" + uuid.uuid4().hex, self.goal.text().strip(),
                                  native_window=int(hwnd))
            self._recording, self._paused = True, False
            self.status.setText(f"正在录制 {self.windows.currentText()}。切换到目标窗口演示，完成后返回此窗口结束录制。")
            self._update_buttons()
        except Exception as exc:
            self._error(exc)

    def pause(self):
        if not self._recording:
            return
        try:
            self._paused = not self._paused
            teach.pause_recording(self._paused)
            self.status.setText("录制已暂停。" if self._paused else "录制已恢复。")
        except Exception as exc:
            self._error(exc)

    def stop(self):
        if not self._recording:
            return
        try:
            recording = teach.stop_recording()
            self._recording = False
            self._show_trajectory(teach.build_trajectory(recording))
            self.status.setText(f"录制已保存至 {recording.get('path')}。")
            self._update_buttons()
        except Exception as exc:
            self._recording = False
            teach.cancel_recording()
            self._update_buttons()
            self._error(exc)

    def discard(self):
        if self._recording:
            teach.cancel_recording()
            self._recording = False
            self.status.setText("录制已放弃。")
            self._update_buttons()

    def _show_trajectory(self, trajectory):
        self._play_timer.stop()
        self.play_frames.setText("播放关键帧")
        self._trajectory = trajectory
        self._interpretation = None
        self.timeline.clear()
        self.editor.clear()
        self._draft = None
        frames = trajectory.get("frames" if trajectory.get("source") == "video" else "observed_events") or []
        for index, frame in enumerate(frames):
            label = f"{index + 1:02d} · {frame.get('ts', 0):.1f}s"
            item = QListWidgetItem(label)
            item.setToolTip(f"{frame.get('action', '视频关键帧')} · {frame.get('ts', 0):.2f}s")
            if index < 60:
                pixmap = self._frame_pixmap(frame)
                if not pixmap.isNull():
                    item.setIcon(QIcon(pixmap))
            self.timeline.addItem(item)
        if self.timeline.count():
            self.frame_slider.setRange(0, self.timeline.count() - 1)
            self.timeline.setCurrentRow(0)
        self._update_buttons()

    def show_frame(self, index):
        if index < 0 or not self._trajectory:
            return
        frames = (self._trajectory.get("frames") if self._trajectory.get("source") == "video"
                  else self._trajectory.get("observed_events")) or []
        frame = frames[index] if index < len(frames) else {}
        self.frame_slider.blockSignals(True)
        self.frame_slider.setValue(index)
        self.frame_slider.blockSignals(False)
        seconds = max(0, int(float(frame.get("ts") or 0)))
        self.frame_time.setText(f"{seconds // 60:02d}:{seconds % 60:02d}")
        pixmap = self._frame_pixmap(frame)
        if not pixmap.isNull():
            self.preview.setPixmap(pixmap.scaled(self.preview.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                                  Qt.TransformationMode.SmoothTransformation))
            return
        self.preview.clear()
        self.preview.setText("此步骤没有可用的安全截图")

    @staticmethod
    def _frame_pixmap(frame):
        evidence = frame.get("evidence") or []
        image = (frame.get("image") or frame.get("after_frame")
                 or next((e.get("image") for e in evidence
                          if isinstance(e, dict) and e.get("image")), None))
        pixmap = QPixmap()
        try:
            if image:
                pixmap.loadFromData(base64.b64decode(image, validate=True))
        except (ValueError, TypeError):
            pass
        return pixmap

    def _background(self, work):
        if self._busy:
            return
        self._busy = True
        self._update_buttons()
        def run():
            try:
                self._completion.finished.emit(work(), None)
            except Exception as exc:
                self._completion.finished.emit(None, str(exc))
        threading.Thread(target=run, daemon=True, name="teach-operation").start()

    def _finished(self, result, error):
        self._busy = False
        self._cancel = None
        self._update_buttons()
        if error:
            self._error(error)
        elif isinstance(result, tuple) and result[0] == "video":
            self._show_trajectory(teach.build_video_trajectory(result[1]))
            self.status.setText("视频已导入。可点击「AI 理解视频」生成待复核步骤，或手工标注并验证。")
        elif isinstance(result, tuple) and result[0] == "interpreted":
            self._apply_interpretation(result[1])
        else:
            self.status.setText("试运行结果 " + json.dumps(result, ensure_ascii=False, default=str)[:1200])

    def _apply_interpretation(self, result):
        result = result if isinstance(result, dict) else {}
        self._interpretation = result
        annotations = list(result.get("annotations") or [])
        if annotations and self._trajectory is not None:
            kept = [a for a in (self._trajectory.get("annotations") or [])
                    if not (isinstance(a, dict) and a.get("inferred"))]
            self._trajectory["annotations"] = kept + annotations
        status = str(result.get("status") or "")
        if status == "INTERPRETED_DRAFT" and annotations:
            self.status.setText(
                f"模型按时间批次推断了 {len(annotations)} 步（{result.get('batches', 0)} 批），"
                "全部标记为 needs_review，未包含任何真实控件 ID、输入文本或坐标；"
                "请检查并补充语义目标、参数与验证条件后生成草稿。")
        else:
            reason = str(result.get("reason") or "模型未能给出可用步骤")
            self.status.setText(f"未生成模型步骤：{reason}。可继续使用「标注视频步骤」手工标注。")

    def interpret_video(self):
        """Model-assisted video understanding (explicit per-call transfer consent)."""
        if self._recording or self._busy:
            return
        if not self._trajectory or self._trajectory.get("source") != "video":
            self._error("请先导入视频或打开视频录制历史。")
            return
        question = QMessageBox.question(
            self, "AI 理解视频",
            "将按时间顺序把所需关键帧分批发送给你配置的模型进行结构化理解，仅在本次确认后传输。继续？")
        if question != QMessageBox.StandardButton.Yes:
            return
        goal = self.goal.text().strip()
        trajectory = dict(self._trajectory)
        scope = self._composition_obj().scope_for("native-teach", "teach-" + uuid.uuid4().hex)
        self.status.setText("正在分批理解视频关键帧…")
        self._background(lambda: ("interpreted", self._teach_service().interpret_trajectory(
            trajectory, scope=scope, goal=goal, allow_model_transfer=True)))

    def import_video(self):
        if self._recording or self._busy:
            return
        path, _ = QFileDialog.getOpenFileName(self, "导入演示视频", "", "视频 (*.mp4 *.mkv *.mov *.avi *.webm);;所有文件 (*)")
        if path:
            self.status.setText("正在提取关键帧。")
            self._background(lambda: ("video", teach.import_video(
                path, output_dir=teach.default_base_dir() / "imports")))

    def open_history(self):
        if self._recording or self._busy:
            return
        path, _ = QFileDialog.getOpenFileName(self, "打开录制历史", str(teach.default_base_dir() / "recordings"),
                                             "录制记录 (*.json)")
        if path:
            try:
                recording = json.loads(Path(path).read_text(encoding="utf-8"))
                self._show_trajectory(teach.build_trajectory(recording))
                self.status.setText("已打开录制记录。")
            except Exception as exc:
                self._error(exc)

    def annotate(self):
        """Attach a user-supplied action to a selected video frame."""
        index = self.timeline.currentRow()
        if not self._trajectory or self._trajectory.get("source") != "video" or index < 0:
            return
        hwnd = self.windows.currentData()
        if not hwnd:
            self._error("请先选择执行时使用的目标窗口。")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("标注视频步骤")
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        action = QComboBox()
        action.addItems(["click", "right_click", "double_click", "type", "scroll"])
        name, automation, role = QLineEdit(), QLineEdit(), QLineEdit()
        name.setPlaceholderText("控件名称")
        automation.setPlaceholderText("可选的 UIA AutomationId")
        role.setPlaceholderText("例如 Button 或 Edit")
        clicks = QSpinBox()
        clicks.setRange(-20, 20)
        clicks.setValue(1)
        form.addRow("动作", action)
        form.addRow("控件名称", name)
        form.addRow("控件 ID", automation)
        form.addRow("控件类型", role)
        form.addRow("滚动量", clicks)
        layout.addLayout(form)
        button = QPushButton("添加标注")
        button.clicked.connect(dialog.accept)
        layout.addWidget(button)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        if not (name.text().strip() or automation.text().strip()):
            self._error("请填写控件名称或 ID。")
            return
        try:
            from rivulet.vision.background import BackgroundDesktop
            window = BackgroundDesktop().select_window(int(hwnd))
            frame = self._trajectory["frames"][index]
            operation = action.currentText()
            params = {}
            if operation == "type":
                params["text"] = "{input_value}"
            elif operation == "scroll":
                if not clicks.value():
                    raise ValueError("滚动量不能为零。")
                params["clicks"] = clicks.value()
            annotation = {
                "action": operation, "ts": frame["ts"], "params": params,
                "uia": {"name": name.text().strip(), "automation_id": automation.text().strip(),
                        "control_type": role.text().strip()},
                "window": {"window_title": window.get("title", "")},
                "observed": False, "confidence": 0.6,
                "evidence": [{"kind": "user_annotation", "ts": frame["ts"], "frame_index": index}],
            }
            self._trajectory.setdefault("annotations", []).append(annotation)
            self.status.setText(f"已标注 {frame['ts']:.2f}s 的 {operation}，请生成草稿并设置验证条件。")
        except Exception as exc:
            self._error(exc)

    def set_expectation(self):
        """Set a live, semantic postcondition on one draft step."""
        try:
            from PySide6.QtWidgets import QInputDialog
            draft = json.loads(self.editor.toPlainText())
            steps = draft.get("steps") or []
            if not steps:
                raise ValueError("请先生成技能草稿。")
            labels = [f"{i + 1} · {step.get('action', '')}" for i, step in enumerate(steps)]
            selected, ok = QInputDialog.getItem(self, "选择步骤", "步骤", labels, 0, False)
            if not ok:
                return
            index = labels.index(selected)
            kind, ok = QInputDialog.getItem(self, "验证条件", "验证方式",
                                             ["窗口标题", "控件名称", "控件启用状态", "控件焦点"], 0, False)
            if not ok:
                return
            if kind == "窗口标题":
                value, ok = QInputDialog.getText(self, "窗口标题", "执行后应出现的窗口标题")
                expectation = {"window_title": value}
            else:
                target, ok = QInputDialog.getText(self, "验证控件", "执行后应出现的控件名称")
                if not ok or not target:
                    return
                prop = {"控件名称": "name", "控件启用状态": "enabled", "控件焦点": "focused"}[kind]
                value, ok = QInputDialog.getText(self, "预期值", "输入名称或 true / false",
                                                  text=target if prop == "name" else "true")
                expected = value if prop == "name" else value.lower() == "true"
                expectation = {"target": {"name": target}, "property": prop, "equals": expected}
            if not ok or not value:
                return
            steps[index]["expectation"] = expectation
            self.editor.setPlainText(json.dumps(draft, ensure_ascii=False, indent=2))
            self.status.setText("验证条件已写入草稿，请保存。")
        except Exception as exc:
            self._error(exc)

    def make_draft(self):
        try:
            if not self._trajectory:
                raise ValueError("请先录制、导入视频或打开历史。")
            skill_id = self.skill_id.text().strip()
            registry = self._registry()
            existing = [s for s in registry.list() if s.get("skill_id") == skill_id]
            next_version = (max(int(s.get("revision") or 0) for s in existing) + 1
                            if existing else 1)
            self._draft = self._teach_service().extract(
                self._trajectory, skill_id=skill_id,
                goal=self.goal.text().strip(), version=next_version)
            self.editor.setPlainText(json.dumps(self._draft, ensure_ascii=False, indent=2))
            if self._trajectory.get("source") == "video":
                self.status.setText(
                    "视频推断步骤均标记 needs_review：请人工复核语义目标、参数和验证条件后再保存。")
            else:
                self.status.setText("请检查步骤、语义目标和参数，修改后保存草稿。")
        except Exception as exc:
            self._error(exc)

    def save_draft(self):
        try:
            draft = json.loads(self.editor.toPlainText())
            if draft.get("status") not in ("draft", "needs_review"):
                raise ValueError("编辑内容必须为草稿或待复核状态。")
            skill_id = str(draft.get("skill_id") or draft.get("id") or "")
            revision = draft.get("revision", draft.get("version"))
            expected = None
            try:
                existing = self._registry().get(skill_id, revision)
                expected = int(existing.get("revision") or revision)
            except Exception:
                expected = None
            self._draft = self._teach_service().edit(draft, expected_revision=expected)
            self.status.setText(
                f"草稿已保存 {self._draft.get('skill_id')} v{self._draft.get('revision')}"
                "（共享版本化技能库）。")
        except Exception as exc:
            self._error(exc)

    def trial(self):
        if self._busy or self._recording:
            return
        try:
            draft = json.loads(self.editor.toPlainText())
            if draft.get("status") != "draft":
                raise ValueError("试运行需要草稿版本。")
            hwnd = self.windows.currentData()
            if not hwnd:
                raise ValueError("请选择试运行窗口。")
            teach.save_skill(draft)
            self._run_skill(draft, hwnd)
        except Exception as exc:
            self._error(exc)

    def _run_skill(self, skill, hwnd):
        if not hwnd:
            raise ValueError("请选择试运行窗口。")
        dialog = QDialog(self)
        dialog.setWindowTitle("技能参数")
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        fields = {}
        declarations = skill.get("parameters") or {}
        if not isinstance(declarations, dict):
            raise ValueError("技能参数必须为对象。")
        for name, spec in declarations.items():
            spec = spec if isinstance(spec, dict) else {}
            field = QLineEdit(str(spec.get("default", "")))
            field.setPlaceholderText(str(spec.get("description") or name))
            form.addRow(str(name), field)
            fields[name] = field
        layout.addLayout(form)
        row = QHBoxLayout()
        confirm = QPushButton("继续")
        confirm.clicked.connect(dialog.accept)
        cancel_button = QPushButton("取消")
        cancel_button.clicked.connect(dialog.reject)
        row.addWidget(confirm)
        row.addWidget(cancel_button)
        layout.addLayout(row)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        values = {name: field.text() for name, field in fields.items()}
        for name, spec in declarations.items():
            if isinstance(spec, dict) and spec.get("required") and not values[name]:
                raise ValueError(f"请填写参数 {name}。")
        window_name = self.windows.currentText()
        prompt = f"将对 {window_name} 执行 {skill['id']} v{skill['version']}。继续？"
        if QMessageBox.question(self, "确认执行", prompt) != QMessageBox.StandardButton.Yes:
            return
        from rivulet.integrations.dsh_worker import run_skill_trial
        self._cancel = threading.Event()
        cancel = self._cancel
        self._background(lambda: run_skill_trial(skill["id"], skill["version"], values,
                                                  int(hwnd), cancel=cancel))

    def cancel_trial(self):
        if self._cancel:
            self._cancel.set()
            self.status.setText("已请求取消，等待当前动作结束。")

    def versions(self):
        registry = self._registry()
        skills = registry.list()
        if not skills:
            self.status.setText("暂无技能版本。")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("技能版本（共享技能库）")
        dialog.resize(500, 360)
        layout = QVBoxLayout(dialog)
        items = QListWidget()
        layout.addWidget(items)
        for skill in skills:
            items.addItem(f"{skill['skill_id']} v{skill['revision']} · {skill['status']}")
        def _next_revision(skill_id):
            revs = [int(s.get("revision") or 0) for s in registry.list()
                    if s.get("skill_id") == skill_id]
            return (max(revs) + 1) if revs else 1
        def load():
            if items.currentRow() < 0:
                return
            item = skills[items.currentRow()]
            try:
                draft = registry.get(item["skill_id"], item["revision"])
                if draft["status"] != "draft":
                    nxt = _next_revision(item["skill_id"])
                    draft["revision"] = nxt
                    draft["version"] = nxt
                    draft["status"] = "draft"
                self._draft = draft
                self.skill_id.setText(str(draft.get("skill_id") or draft.get("id") or ""))
                self.editor.setPlainText(json.dumps(draft, ensure_ascii=False, indent=2))
                dialog.accept()
            except Exception as exc:
                self._error(exc)
        def disable():
            if items.currentRow() < 0:
                return
            item = skills[items.currentRow()]
            try:
                registry.disable(item["skill_id"], revision=item["revision"])
                dialog.accept()
                self.status.setText("所选版本已禁用。")
            except Exception as exc:
                self._error(exc)
        def use():
            if items.currentRow() < 0:
                return
            item = skills[items.currentRow()]
            try:
                skill = registry.get(item["skill_id"], item["revision"])
                if skill.get("status") != "registered":
                    raise ValueError("只能执行已注册的技能版本。")
                dialog.accept()
                self._run_skill(skill, self.windows.currentData())
            except Exception as exc:
                self._error(exc)
        def register():
            if items.currentRow() < 0:
                return
            item = skills[items.currentRow()]
            try:
                registry.register(item["skill_id"], revision=item["revision"])
                self.status.setText("已将版本注册到共享技能库。")
                dialog.accept()
            except Exception as exc:
                self._error(exc)
        row = QHBoxLayout()
        for label, fn in (("打开为草稿", load), ("执行已验证版本", use),
                          ("注册技能", register), ("禁用版本", disable)):
            button = QPushButton(label)
            button.clicked.connect(fn)
            row.addWidget(button)
        layout.addLayout(row)
        dialog.exec()

    def closeEvent(self, event):
        if self._busy:
            self.cancel_trial()
            event.ignore()
            return
        self.discard()
        super().closeEvent(event)

    def reject(self):
        if self._busy:
            self.cancel_trial()
            return
        self.discard()
        super().reject()
