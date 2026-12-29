"""A lightweight Rivulet orb attached to a running DSH host."""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse


def main():
    from PySide6.QtCore import QObject, QLockFile, QTimer, Signal
    from PySide6.QtWidgets import QApplication, QComboBox, QMenu
    from rivulet.desktop.windows.ambient import AmbientWindow

    endpoint = os.environ.get("RIVULET_DSH_ORB_URL", "")
    token = os.environ.get("RIVULET_DSH_ORB_TOKEN", "")
    url = urlparse(endpoint)
    if url.scheme != "http" or url.hostname != "127.0.0.1" or not token:
        print("DSH orb requires a local bridge", file=sys.stderr)
        return 2
    app = QApplication.instance() or QApplication([sys.argv[0]])
    app.setQuitOnLastWindowClosed(False)
    lock_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Rivulet"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(lock_dir / "dsh-orb.lock"))
    if not lock.tryLock(0):
        return 3

    class Bridge(QObject):
        response = Signal(str, object)

        def request(self, route, data=None):
            def work():
                try:
                    payload = None if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
                    req = urllib.request.Request(endpoint + route, data=payload, headers={
                        "Authorization": "Bearer " + token, "Content-Type": "application/json"})
                    with urllib.request.urlopen(req, timeout=8) as response:
                        result = json.load(response)
                except Exception as exc:
                    result = {"error": str(exc)}
                self.response.emit(route, result)
            threading.Thread(target=work, daemon=True).start()

    class Orb(AmbientWindow):
        def _show_menu(self, pos):
            menu = QMenu(self)
            menu.addAction("打开 DSH 输入框", self.toggle_quick_command)
            menu.addAction("退出 DSH 悬浮球", app.quit)
            menu.exec(pos)

    orb = Orb(theme="light")
    quick = orb.quick
    quick._brand.setText("DSH 输入")
    quick._input.setPlaceholderText("发送到 DSH 对话…")
    quick._desktop.hide()
    quick._composer.hide()
    sessions = QComboBox(quick)
    sessions.setAccessibleName("目标 DSH 对话")
    quick.layout().insertWidget(1, sessions)
    bridge = Bridge()
    busy = False

    def receive(route, result):
        nonlocal busy
        if route == "/orb/sessions":
            busy = False
            if "error" in result:
                quick.set_status("DSH 连接失败")
                return
            previous = sessions.currentData()
            items = result.get("sessions", [])
            sessions.blockSignals(True)
            sessions.clear()
            for item in items:
                sessions.addItem(item["label"], item["id"])
            chosen = previous if previous and any(i["id"] == previous for i in items) else result.get("selected")
            index = sessions.findData(chosen) if chosen else -1
            sessions.setCurrentIndex(index)
            sessions.blockSignals(False)
            quick.set_status("选择对话" if index < 0 else "已连接 DSH")
        elif route == "/orb/send":
            if "error" in result:
                quick.set_status("发送失败：" + str(result["error"])[:80])
                return
            quick.clear_draft()
            quick.set_status("已发送到 DSH")
            quick._close_panel()

    bridge.response.connect(receive)

    def refresh():
        nonlocal busy
        if not busy:
            busy = True
            bridge.request("/orb/sessions")

    def send(draft):
        target = sessions.currentData()
        if not target:
            quick.set_status("请先选择 DSH 对话")
            return
        if draft.attachments:
            quick.set_status("此入口仅支持文字")
            return
        quick.set_status("正在发送")
        bridge.request("/orb/send", {"session": target, "text": draft.text})

    quick.submitted.connect(send)
    timer = QTimer(orb)
    timer.setInterval(4000)
    timer.timeout.connect(lambda: refresh() if quick.isVisible() else None)
    timer.start()
    orb.set_state("idle", "DSH 已连接")
    orb.show()
    refresh()
    try:
        return app.exec()
    finally:
        lock.unlock()
