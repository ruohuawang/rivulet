"""rivulet 测试包（pytest / stdlib unittest 共用）。

运行：
    python -m pytest -q
    python -m unittest discover -s tests -q

导入本包即安装会话级离线防护（与 pytest autouse fixture 同一实现），
因此直接运行 unittest 或受控子进程同样满足零 API 约束。
"""
from tests import offline_guard as _offline_guard

_offline_guard.ensure_session_guard()
