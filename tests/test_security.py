"""阶段 1 P0 安全回归：未授权访问全部敏感端点均被拒绝。"""
from __future__ import annotations

import json
import unittest
import urllib.error
import urllib.request

from rivulet.stream.llm import MockStreamLLM
from rivulet.stream.runtime import StreamConfig, StreamRuntime
from rivulet.stream.server import StreamServer

from tests.test_stream import ScriptedScreen
from tests.offline_guard import make_offline_egress_guard


def _req(url, *, method="GET", data=None, headers=None):
    req = urllib.request.Request(url, method=method,
                                 data=json.dumps(data).encode() if data is not None else None,
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


class TestServerSecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rt = StreamRuntime(
            stream_config=StreamConfig(max_steps=2, fast_burst_steps=2, settle_s=0.01,
                                       save_frames=False, mock=True),
            llm=MockStreamLLM(), screen_source=ScriptedScreen(), auto_watch=False, egress_guard=make_offline_egress_guard())
        cls.rt.start()
        cls.srv = StreamServer(cls.rt, host="auto", port="auto", auth_token="test-secret-token").start_background()
        cls.base = cls.srv.base_url
        cls.good = {"X-Rivulet-Token": "test-secret-token"}

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.rt.close()

    def test_unauthorized_sensitive_endpoints(self):
        """任务/停止/配置/截图/SSE 未携带令牌全部 401。"""
        endpoints = [
            ("GET", "/v1/status", None),
            ("GET", "/v1/config", None),
            ("GET", "/v1/events?replay=1", None),
            ("GET", "/v1/frames/latest", None),
            ("POST", "/v1/task", {"task": "x"}),
            ("POST", "/v1/stop", {}),
            ("POST", "/v1/config", {"proactive_watch": True}),
            ("POST", "/v1/watch", {"goal": "x"}),
        ]
        for method, path, data in endpoints:
            with self.subTest(method=method, path=path):
                code, _, _ = _req(self.base + path, method=method, data=data,
                                  headers={"Content-Type": "application/json"})
                self.assertEqual(code, 401)
        # 错误令牌同样拒绝
        code, _, _ = _req(self.base + "/v1/status", headers={"X-Rivulet-Token": "wrong"})
        self.assertEqual(code, 401)
        # 查询参数携带令牌可用于 EventSource
        code, _, _ = _req(self.base + "/v1/status?token=test-secret-token")
        self.assertEqual(code, 200)

    def test_host_and_origin_validation(self):
        """伪造 Host / Origin 拒绝；响应不含任意 Origin CORS。"""
        code, hdrs, _ = _req(self.base + "/v1/status", headers={**self.good, "Host": "evil.example.com"})
        self.assertEqual(code, 403)
        code, _, _ = _req(self.base + "/v1/status", headers={**self.good, "Origin": "https://evil.example.com"})
        self.assertEqual(code, 403)
        code, hdrs, _ = _req(self.base + "/", headers={"Origin": "https://evil.example.com"})
        self.assertEqual(code, 403)
        code, hdrs, _ = _req(self.base + "/v1/status", headers=self.good)
        self.assertEqual(code, 200)
        self.assertNotIn("Access-Control-Allow-Origin", hdrs)
        # OPTIONS 预检也不返回 *
        code, hdrs, _ = _req(self.base + "/v1/task", method="OPTIONS",
                             headers={"Origin": "http://evil.example.com"})
        self.assertEqual(code, 403)
        self.assertNotIn("Access-Control-Allow-Origin", hdrs)

    def test_body_size_limit(self):
        code, _, _ = _req(self.base + "/v1/task", method="POST",
                          data={"task": "a" * (300 * 1024)},
                          headers={**self.good, "Content-Type": "application/json"})
        self.assertEqual(code, 413)

    def test_screenshot_disabled(self):
        rt = StreamRuntime(stream_config=StreamConfig(max_steps=1, save_frames=False, mock=True),
                           llm=MockStreamLLM(), screen_source=ScriptedScreen(), auto_watch=False, egress_guard=make_offline_egress_guard())
        rt.start()
        srv = StreamServer(rt, host="auto", port="auto", auth_token="t", allow_screenshots=False).start_background()
        try:
            code, _, _ = _req(srv.base_url + "/v1/frames/latest", headers={"X-Rivulet-Token": "t"})
            self.assertEqual(code, 403)
        finally:
            srv.shutdown()
            rt.close()

    def test_sse_resume_and_dedup(self):
        """SSE 带 Last-Event-ID 续传：只发更大序号，不重复。"""
        tid = self.rt.submit("续传测试任务")
        self.assertTrue(self.rt.wait_for(tid, timeout=10))
        events = self.rt.recent_events(200)
        mid = events[len(events) // 2]["seq"]
        # 用 ?since= 从中间序号续传（逐行读，遇 task.done 即停）
        req = urllib.request.Request(self.base + f"/v1/events?since={mid}", headers=self.good)
        ids, types = [], []
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual(r.status, 200)
            for _ in range(400):
                line = r.readline().decode("utf-8")
                if line.startswith("id: "):
                    ids.append(int(line[4:].strip()))
                elif line.startswith("data: "):
                    types.append(json.loads(line[6:])["type"])
                    if types[-1] == "task.done":
                        break
        self.assertTrue(ids)
        self.assertGreater(min(ids), mid)
        self.assertEqual(ids, sorted(set(ids)))
        self.assertIn("task.done", types)


if __name__ == "__main__":
    unittest.main()
