"""Compatibility entry point for the Qt desktop. The retired Tk pet has been removed."""
from __future__ import annotations

__all__ = ["main"]


def main(mode: str = "auto", initial_task: str = "", dry_run: bool = False) -> int:
    """Forward historical entry point calls to the Qt desktop."""
    from rivulet.desktop.app import main as qt_main
    return qt_main(daemon_mode=True)
