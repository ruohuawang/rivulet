"""路径解析 — 用户配置目录 / 工作区目录 / 包内资源（仅标准库，无重依赖）。

优先级：
  配置文件: 显式参数 > ``RIVULET_CONFIG`` 环境变量 > 用户配置目录/config.yaml
  工作区:   ``RIVULET_WORKSPACE`` 环境变量 > ``~/rivulet-workspace``

用户配置目录：
  Windows  %APPDATA%/rivulet
  macOS    ~/Library/Application Support/rivulet
  Linux    $XDG_CONFIG_HOME/rivulet 或 ~/.config/rivulet
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "rivulet"

# 包目录（rivulet/）与包内资源
PACKAGE_DIR = Path(__file__).resolve().parent
REPO_DIR = PACKAGE_DIR.parent
EXAMPLE_CONFIG = PACKAGE_DIR / "config.example.yaml"

__all__ = [
    "APP_NAME", "PACKAGE_DIR", "REPO_DIR", "EXAMPLE_CONFIG",
    "user_config_dir", "user_config_path", "resolve_config_path",
    "resolve_workspace_dir",
]


def user_config_dir() -> Path:
    """当前平台的用户级配置目录（不保证存在）。"""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(base) / APP_NAME


def user_config_path() -> Path:
    """用户级配置文件默认路径。"""
    return user_config_dir() / "config.yaml"


def resolve_config_path(explicit: str | Path | None = None) -> Path:
    """解析应使用的配置文件路径（不检查存在性）。"""
    if explicit:
        return Path(explicit).expanduser()
    env = (os.environ.get("RIVULET_CONFIG") or "").strip()
    if env:
        return Path(env).expanduser()
    return user_config_path()


def resolve_workspace_dir() -> Path:
    """解析工作区目录（plan/history/memory/output 等运行时数据根）。"""
    env = (os.environ.get("RIVULET_WORKSPACE") or "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / "rivulet-workspace"
