"""R16 / A11：统一离线防护自证测试。

证明防护并非“空跑”：故意构造真实 provider 或发起外网请求时立即失败，
且 pytest、unittest 与受控子进程使用同一实现、真实 API 请求计数保持 0。
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import unittest

from tests import offline_guard


class TestOfflineGuard(unittest.TestCase):
    def setUp(self):
        self.guard = offline_guard.ensure_session_guard()
        offline_guard.reset_counters()

    def tearDown(self):
        offline_guard.reset_counters()

    def test_env_isolated(self):
        self.assertEqual(os.environ.get("RIVULET_OFFLINE"), "1")
        self.assertFalse(any("API_KEY" in k.upper() for k in os.environ))
        self.assertFalse(any("TOKEN" in k.upper() for k in os.environ))
        cfg = os.environ.get("RIVULET_CONFIG", "")
        self.assertTrue(cfg.endswith("nonexistent-config.yaml"))
        self.assertFalse(os.path.exists(cfg))
        self.assertTrue(os.environ.get("RIVULET_WORKSPACE"))

    def test_blocks_real_stream_llm(self):
        from rivulet.stream import llm as stream_llm
        with self.assertRaises(AssertionError) as ctx:
            stream_llm.StreamLLM({"api_key": "fake", "base_url": "https://api.example.com",
                                  "model": "real-model"})
        self.assertIn("零 API 防护", str(ctx.exception))
        self.assertEqual(offline_guard.snapshot()["real_api_calls"], 1)
        offline_guard.reset_counters()

    def test_blocks_real_core_llm_client(self):
        from rivulet import core
        with self.assertRaises(AssertionError) as ctx:
            core.LLMClient({"api_key": "fake", "base_url": "https://api.example.com",
                            "model": "real-model"})
        self.assertIn("零 API 防护", str(ctx.exception))
        self.assertEqual(offline_guard.snapshot()["real_api_calls"], 1)
        offline_guard.reset_counters()

    def test_blocks_outbound_socket(self):
        with self.assertRaises(AssertionError) as ctx:
            socket.create_connection(("example.com", 443), timeout=1)
        self.assertIn("零 API 防护", str(ctx.exception))
        self.assertTrue(offline_guard.snapshot()["outbound_connections"])
        offline_guard.reset_counters()

    def test_allows_loopback(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        try:
            conn = socket.create_connection(("127.0.0.1", port), timeout=1)
            conn.close()
            acc, _ = srv.accept()
            acc.close()
        finally:
            srv.close()
        self.assertFalse(offline_guard.snapshot()["outbound_connections"])

    def test_subprocess_inherits_guard(self):
        """受控子进程同样阻止真实 provider 构造（A11 子进程隔离）。"""
        code = (
            f"{offline_guard.offline_bootstrap()}; "
            "from rivulet import core; "
            "core.LLMClient({'api_key':'fake','base_url':'https://api.example.com','model':'m'})"
        )
        env = offline_guard.offline_env()
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=30,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("零 API 防护", proc.stderr + proc.stdout)
        self.assertEqual(offline_guard.snapshot()["real_api_calls"], 0)

    def test_subprocess_utf8_output_in_gbk_parent_environment(self):
        """GBK 父进程（PYTHONUTF8=0, PYTHONIOENCODING=gbk）经 offline_env 派生 UTF-8 子进程并解码中文输出。"""
        child_code = (
            "import sys; "
            "assert sys.stdout.encoding.lower().replace('-', '') == 'utf8', sys.stdout.encoding; "
            "print('中文编码验证：零 API 防护')"
        )
        parent_code = (
            "import subprocess, sys, json\n"
            "from tests.offline_guard import offline_env\n"
            f"code = {child_code!r}\n"
            "p = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, "
            "encoding='utf-8', errors='replace', env=offline_env(), timeout=30)\n"
            "print(json.dumps({'rc': p.returncode, 'out': p.stdout, 'err': p.stderr, "
            "'parent_enc': sys.stdout.encoding}))\n"
        )
        parent_env = dict(os.environ)
        parent_env["PYTHONUTF8"] = "0"
        parent_env["PYTHONIOENCODING"] = "gbk"
        outer = subprocess.run(
            [sys.executable, "-X", "utf8=0", "-c", parent_code],
            capture_output=True, encoding="gbk", errors="strict", env=parent_env, timeout=45,
        )
        self.assertEqual(outer.returncode, 0, outer.stderr)
        result = __import__("json").loads(outer.stdout.strip().splitlines()[-1])
        self.assertEqual(result["rc"], 0, result["err"])
        self.assertIn("中文编码验证：零 API 防护", result["out"])


if __name__ == "__main__":
    unittest.main()
