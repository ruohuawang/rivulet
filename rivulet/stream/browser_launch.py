"""Open a user-requested public website in the default browser."""
from __future__ import annotations

import ntpath
import re


def browser_focus_error(cmd, goal, snapshot):
    """Check the foreground already inspected by the desktop authority."""
    if not snapshot or not isinstance(snapshot[0], tuple):
        return ""
    from rivulet.vision.act import detect_browser_task_goal
    if not detect_browser_task_goal(goal)["is_browser_task"]:
        return ""
    exe = ntpath.basename(snapshot[0][1]).lower()
    if exe in {"codex.exe", "rivulet.exe", "chatgpt.exe"}:
        if cmd.name == "type" or cmd.args.get("keys", "").lower() in {"ctrl+a", "backspace", "enter", "del"}:
            return "当前焦点在对话窗口。请重新观察，先确认浏览器或系统搜索框已获得焦点。"
    if cmd.name == "type" and cmd.args.get("text", "").lower().startswith(("https://", "http://")):
        if "firefox" in goal.lower() and exe != "firefox.exe":
            return "当前前台窗口不是 Firefox，请先确认 Firefox 地址栏已获得焦点。"
    return ""


def launch_signature(cmd):
    """Count repeated launch attempts even when clicks and waits differ."""
    if cmd.name == "key":
        from rivulet.vision.key_policy import check_combo
        key, _ = check_combo(cmd.args.get("keys"), [])
        if key in {"ctrl+esc", "win", "win+r", "alt+tab"}:
            return key
    if cmd.name == "type":
        name = str(cmd.args.get("text", "")).strip().lower().removesuffix(".exe")
        if name in {"firefox", "chrome", "brave", "msedge", "opera", "vivaldi"}:
            return name
    return None
