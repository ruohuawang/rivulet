"""V3 Sources：Source 接口与首版五类来源（第05章）。

接口：start(ctx) / stop() / poll(cursor)->(events, next_cursor) / health()。
默认禁止联网；GitHub 仅只读权限且须显式配置仓库与凭证；观察默认关闭。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from rivulet.always_on import contracts as c

TEMP_SUFFIXES = (".tmp", ".temp", ".part", ".crdownload", ".swp", "~")
IGNORE_DIRS = {"__pycache__", ".git", "node_modules", "$RECYCLE.BIN"}


class Source:
    kind = "base"

    def __init__(self, source_id: str, config: Optional[dict] = None):
        self.source_id = source_id
        self.config = dict(config or {})
        self._started = False
        self._health = "ok"

    def start(self, ctx=None) -> None:
        self._started = True

    def stop(self) -> None:
        self._started = False

    def poll(self, cursor: str = "") -> Tuple[List[dict], str]:
        return [], cursor

    def health(self) -> str:
        return self._health

    def event(self, external_id: str, payload: Optional[dict] = None,
              priority: int = c.PRIORITY_OBSERVATION,
              kind: str = "event") -> dict:
        return {"source_id": self.source_id, "external_id": str(external_id),
                "kind": kind, "payload": dict(payload or {}), "priority": priority}


class UserCommandSource(Source):
    """用户命令/审批响应：不过期，最高优先级，直接投递（不依赖 poll）。"""
    kind = "user.command"

    def submit(self, text: str, *, external_id: str = "",
               payload: Optional[dict] = None) -> dict:
        return self.event(external_id or c.new_id(),
                          {"text": text, **(payload or {})},
                          priority=c.PRIORITY_USER, kind="user.command")


class TimerFireSource(Source):
    """由 TimerService 触发并写入 Inbox；poll 仅透传健康状态。"""
    kind = "timer.fire"


class DesktopChangeSource(Source):
    """桌面变化：窗口标识+帧摘要+时间桶去重；原始屏幕仅内存；观察默认关闭。

    合并同一窗口 2s 内变化；本地像素差过滤；开启后每秒最多 1 帧；模型评估默认关闭。
    """
    kind = "desktop.change"
    TTL_S = 15.0
    MERGE_WINDOW_S = 2.0
    MAX_FPS = 1.0

    def __init__(self, source_id: str, config: Optional[dict] = None,
                 *, frame_provider: Optional[Callable[[], dict]] = None):
        super().__init__(source_id, config)
        self.frame_provider = frame_provider
        self._last_by_window: Dict[str, Tuple[float, str]] = {}
        self._last_emit = 0.0

    def observe(self, *, now: Optional[float] = None,
                window_id: str = "", frame: Optional[bytes] = None) -> Optional[dict]:
        if not self.config.get("observe_enabled", False):
            return None
        now = now if now is not None else time.monotonic()
        if now - self._last_emit < 1.0 / self.MAX_FPS:
            return None
        data = self.frame_provider() if self.frame_provider else {}
        wid = window_id or str(data.get("window_id", "unknown"))
        raw = frame if frame is not None else bytes(data.get("frame", b""))
        digest = c.sha256_bytes(raw)
        prev = self._last_by_window.get(wid)
        if prev and prev[1] == digest:
            return None  # 本地像素差过滤
        if prev and (now - prev[0]) < self.MERGE_WINDOW_S:
            return None  # 合并同一窗口 2s 内变化
        self._last_by_window[wid] = (now, digest)
        self._last_emit = now
        bucket = int(now // self.MERGE_WINDOW_S)
        return self.event(f"{wid}:{digest[:16]}:{bucket}",
                          {"window_id": wid, "frame_digest": digest,
                           "bucket": bucket, "expires_in_s": self.TTL_S},
                          priority=c.PRIORITY_OBSERVATION, kind="desktop.change")


class LocalFileChangedSource(Source):
    """用户指定目录；轮询 5s，忽略临时文件，规范路径+内容摘要去重。"""
    kind = "local.file_changed"
    POLL_S = 5.0

    def poll(self, cursor: str = "") -> Tuple[List[dict], str]:
        root = self.config.get("directory", "")
        if not root or not Path(root).is_dir():
            self._health = "unavailable"
            return [], cursor
        self._health = "ok"
        events: List[dict] = []
        seen = set(json.loads(cursor)) if cursor else set()
        for path in sorted(Path(root).rglob("*")):
            if not path.is_file():
                continue
            if any(part in IGNORE_DIRS for part in path.parts):
                continue
            name = path.name
            if name.endswith(TEMP_SUFFIXES) or name.startswith("~$"):
                continue
            try:
                digest = c.sha256_bytes(path.read_bytes())
            except OSError:
                continue
            key = f"{path.resolve().as_posix()}:{digest}"
            if key not in seen:
                seen.add(key)
                events.append(self.event(key, {"path": path.resolve().as_posix(),
                                               "sha256": digest, "size": path.stat().st_size},
                                         priority=c.PRIORITY_OBSERVATION,
                                         kind="local.file_changed"))
        return events, json.dumps(sorted(seen)[-10000:])


class GitHubCommitSource(Source):
    """用户显式配置仓库及凭证，只读权限，轮询 300s；禁止默认联网。"""
    kind = "github.commit"
    POLL_S = 300.0

    def __init__(self, source_id: str, config: Optional[dict] = None,
                 *, http_get: Optional[Callable[[str, dict], Any]] = None):
        super().__init__(source_id, config)
        self.http_get = http_get

    def poll(self, cursor: str = "") -> Tuple[List[dict], str]:
        if not self.config.get("enabled", False) or not self.config.get("repo"):
            self._health = "disabled"
            return [], cursor
        if self.http_get is None:
            self._health = "unavailable"
            return [], cursor
        try:
            data = self.http_get(
                f"https://api.github.com/repos/{self.config['repo']}/commits",
                {"per_page": "30", "sha": cursor} if cursor else {"per_page": "30"})
        except Exception as e:
            self._health = f"error:{type(e).__name__}"
            return [], cursor
        events: List[dict] = []
        new_cursor = cursor
        for item in (data or []):
            sha = str(item.get("sha") or "")
            if not sha:
                continue
            if sha == cursor:
                break
            events.append(self.event(sha, {"sha": sha,
                                           "message": str(item.get("commit", {}).get("message", ""))[:512]},
                                     priority=c.PRIORITY_OBSERVATION, kind="github.commit"))
            if not new_cursor:
                new_cursor = sha
        self._health = "ok"
        return events, new_cursor or cursor


SOURCE_KINDS = {
    "user.command": UserCommandSource,
    "timer.fire": TimerFireSource,
    "desktop.change": DesktopChangeSource,
    "github.commit": GitHubCommitSource,
    "local.file_changed": LocalFileChangedSource,
}


def build_source(source_id: str, kind: str, config: Optional[dict] = None, **kw) -> Source:
    cls = SOURCE_KINDS.get(kind)
    if cls is None:
        raise c.ValidationError(f"未知 source kind: {kind}")
    return cls(source_id, config, **kw)
