"""FakeClock — 可控时钟，用于长周期/冷却/超时逻辑的确定性测试。"""
from __future__ import annotations

import time


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0):
        self.now = float(start)
        self.sleeps: list = []

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(float(seconds))
        self.now += float(seconds)

    def reset(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)
        self.sleeps.clear()


def real_clock():
    return time
