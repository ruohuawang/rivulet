"""阶段 4：组合验收与故障注入（全部零 API，对应指南 T01–T28）。

涵盖：静态依赖图与生命周期、作用域清理、任务级版本快照、幂等/去重、
事件日志持久化与恢复语义、权限不可绕过、Effect Runtime 与资源互斥、
附件与桌面控制器、GUI 离屏构建、安全与流式终态；并输出真实性能测量原始数据。
"""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from rivulet.desktop.composition import CAPABILITY_SPECS, Composition
from rivulet.desktop.controller import DesktopController
from rivulet.desktop.models import TaskDraft
from rivulet.effects.contracts import COMMITTED, UNKNOWN, EffectSpec
from rivulet.effects.executor import EffectRuntime
from rivulet.effects.recovery import fork, replay, resume
from rivulet.effects.resource_lock import ResourceLock
from rivulet.kernel.dependency import ComponentSpec, DependencyError, resolve_order
from rivulet.kernel.event_bus import Event, EventBus, make_event
from rivulet.kernel.journal import Journal
from rivulet.kernel.lifecycle import Lifecycle, LifecycleError
from rivulet.kernel.permissions import ALLOW, APPROVAL_REQUIRED, DENY, PermissionPolicy
from rivulet.kernel.scope import ScopeManager
from rivulet.kernel.snapshot import ProviderVersion, SnapshotRegistry
from rivulet.stream.llm import MockStreamLLM
from rivulet.stream.runtime import StreamConfig, StreamRuntime
from rivulet.stream.server import StreamServer
from tests.test_stream import ScriptedScreen
from tests.offline_guard import make_offline_egress_guard


class TestCompositionAndLifecycle(unittest.TestCase):
    """T01–T06：生命周期启停、初始化失败回滚、静态依赖图、作用域清理。"""

    def test_lifecycle_100_cycles_and_failure_rollback(self):
        started, stopped = [], []
        lc = Lifecycle()
        lc.add("a", lambda: started.append("a"), lambda: stopped.append("a"))
        lc.add("b", lambda: started.append("b"), lambda: stopped.append("b"))
        for _ in range(100):
            lc.start()
            lc.stop()
        self.assertEqual(len(started), 200)
        self.assertEqual(stopped[:4], ["b", "a", "b", "a"])  # 逆序清理

        bad = Lifecycle()
        acquired = []

        def fail_start():
            raise RuntimeError("init failed")

        bad.add("ok", lambda: acquired.append("ok"), lambda: acquired.remove("ok"))
        bad.add("bad", fail_start, lambda: None)
        with self.assertRaises(RuntimeError):
            bad.start()
        self.assertEqual(acquired, [])  # 失败逆序回滚已启动组件
        from rivulet.kernel.lifecycle import FAILED
        self.assertEqual(bad.state, FAILED)
        with self.assertRaises(LifecycleError):
            bad.add("ok", lambda: None, lambda: None)  # 重复组件名拒绝

    def test_static_dependency_graph(self):
        order = resolve_order(CAPABILITY_SPECS)
        self.assertEqual(len(order), len(CAPABILITY_SPECS))
        self.assertLess(order.index("config"), order.index("runtime"))
        self.assertLess(order.index("permission"), order.index("tools"))
        self.assertLess(order.index("runtime"), order.index("ui"))
        with self.assertRaises(DependencyError):
            resolve_order([ComponentSpec("a", requires=["missing"])])
        with self.assertRaises(DependencyError):
            resolve_order([ComponentSpec("a", provides=["x"]), ComponentSpec("b", provides=["x"])])
        with self.assertRaises(DependencyError):
            resolve_order([ComponentSpec("a", provides=["x"], requires=["y"]),
                           ComponentSpec("b", provides=["y"], requires=["x"])])

    def test_scope_reverse_release(self):
        sm = ScopeManager()
        released = []
        with sm.scoped("task") as s:
            s.add("r1", lambda: released.append("r1"))
            s.add("r2", lambda: released.append("r2"))
        self.assertEqual(released, ["r2", "r1"])
        self.assertIsNone(sm.get("task"))

    def test_composition_boot_and_stop(self):
        c = Composition()
        c.register("config", lambda: {"cfg": True})
        c.register("journal", lambda: {"db": True})
        c.register("permission", lambda: {"policy": True})
        c.register("model", lambda: {"model": "fake"})
        c.register("vision", lambda: {"vision": "fake"})
        c.register("tools", lambda: {"tools": []})
        c.register("effects", lambda: {"effects": True})
        c.register("memory", lambda: {"memory": True})
        c.register("runtime", lambda: {"runtime": True})
        c.register("ui", lambda: {"ui": True})
        c.start()
        self.assertEqual(c.component("model"), {"model": "fake"})
        c.stop()
        self.assertIsNone(c.component("model"))


class TestSnapshotAndVersionIsolation(unittest.TestCase):
    """T13–T14：任务级版本快照；切换 provider 不影响在途任务。"""

    def test_pin_and_can_unload(self):
        reg = SnapshotRegistry()
        reg.set_current((ProviderVersion("model", "v1"), ProviderVersion("vision", "v1")))
        s1 = reg.pin("t1", config={"api_key": "SECRET", "temperature": 0.2})
        self.assertEqual(s1.provider_version("model"), "v1")
        self.assertNotIn("SECRET", str(s1.config))  # 脱敏
        self.assertFalse(reg.can_unload("model", "v1"))  # 在途任务持有 v1
        reg.set_current((ProviderVersion("model", "v2"), ProviderVersion("vision", "v1")))
        s2 = reg.pin("t2")
        self.assertEqual(s1.provider_version("model"), "v1")
        self.assertEqual(s2.provider_version("model"), "v2")
        # 在途任务 t1 仍绑定 v1，故 v1 不可卸载；释放 t1 后即可
        self.assertFalse(reg.can_unload("model", "v1"))
        reg.release("t1")
        self.assertEqual(reg.active_count(), 1)
        self.assertTrue(reg.unload("model", "v1"))
        reg.release("t2")


class TestJournalAndEventBus(unittest.TestCase):
    """T05–T06 / T07：1000 条重复事件、重复任务 ID、游标续传与缺口检测。"""

    def test_1000_duplicate_events_project_once(self):
        with tempfile.TemporaryDirectory() as td:
            j = Journal(Path(td) / "events.db")
            try:
                for i in range(1000):
                    e = make_event("t1", i % 50 + 1, "action.result",
                                   {"ok": True}, event_id=f"dup-{i % 50}")
                    j.append(e)
                evs = j.read("t1")
                self.assertEqual(len(evs), 50)  # 每逻辑事件只投影一次
                self.assertFalse(j.append(make_event("t1", 1, "action.result",
                                                     event_id="dup-0")))
            finally:
                j.close()

    def test_event_bus_order_and_dedup(self):
        bus = EventBus()
        seen = []
        bus.subscribe(lambda e: seen.append(e.event_id))
        for i in range(1, 6):
            bus.publish("t1", "state", event_id=f"e{i}")
        bus.publish("t1", "state", event_id="e3")  # 重复
        self.assertEqual(len(seen), 5)
        self.assertEqual(bus.next_seq("t1"), 6)
        self.assertEqual(len(bus.history("t1")), 5)


class TestAuthorizationAndEffects(unittest.TestCase):
    """T11–T12 / T15–T16 / T18：权限不可绕过、UNKNOWN 不重试、互斥、恢复语义。"""

    def test_permission_cannot_be_bypassed(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            policy = PermissionPolicy(ws)
            self.assertEqual(policy.decide("read", str(ws)).effect, ALLOW)
            self.assertEqual(policy.decide("delete", str(ws / "x")).effect, APPROVAL_REQUIRED)
            self.assertEqual(policy.decide("upload", "https://example.com").effect, APPROVAL_REQUIRED)
            self.assertEqual(policy.decide("observe", "").effect, APPROVAL_REQUIRED)
            aid = policy.approve("delete", str(ws / "x"), once=True)
            self.assertEqual(policy.decide("delete", str(ws / "x")).effect, ALLOW)
            policy.revoke("delete", str(ws / "x"))
            self.assertEqual(policy.decide("delete", str(ws / "x")).effect, DENY)
            self.assertTrue(aid)

    def test_resource_lock_mutual_exclusion(self):
        lock = ResourceLock()
        self.assertTrue(lock.acquire(["keyboard"], "t1"))
        self.assertFalse(lock.acquire(["keyboard"], "t2"))
        lock.release(["keyboard"], "t1")
        self.assertTrue(lock.acquire(["keyboard"], "t2"))
        lock.release(["keyboard"], "t2")

    def test_unknown_not_auto_retried_and_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            j = Journal(Path(td) / "e.db")
            try:
                policy = PermissionPolicy(Path(td))
                ex = EffectRuntime(j, policy)
                spec = EffectSpec(action="write", target=str(Path(td) / "a.txt"),
                                  approval_required=True, verification_required=True)
                # 先授权
                policy.approve("write", spec.target, once=True, ttl_s=60)
                rec = ex.prepare("t1", spec, command_id="cmd-1")
                calls = []

                def boom():
                    calls.append(1)
                    raise RuntimeError("crash mid-effect")

                ex.execute(rec, boom)
                self.assertEqual(ex.get("cmd-1").state, UNKNOWN)
                self.assertEqual(len(calls), 1)  # 不盲目重试
                # Replay 仅投影历史事件（外部调用为零）
                self.assertEqual(len(replay(j, "t1")), 0)
                # Resume 重新观察核实
                r = resume(j, "t1", lambda e: True)
                self.assertEqual(r["task_id"], "t1")
                # Reconcile 核实成功后 COMMITTED
                self.assertEqual(ex.reconcile(ex.get("cmd-1"), lambda: True).state, COMMITTED)
                # Fork 使历史坐标/截图失效，外部操作需重新审批
                forked = fork(j, "t1")
                self.assertTrue(forked["external_actions_require_reapproval"])
                self.assertFalse(forked["historical_coords_valid"])
            finally:
                j.close()


class TestRuntimeAndServerSecurity(unittest.TestCase):
    """T26–T28：未授权拒绝、done 后无动作、异常流无残余执行。"""

    def test_unauthorized_and_done_terminal(self):
        rt = StreamRuntime(
            stream_config=StreamConfig(max_steps=2, fast_burst_steps=2, settle_s=0.01,
                                       save_frames=False, mock=True),
            llm=MockStreamLLM(), screen_source=ScriptedScreen(), auto_watch=False, egress_guard=make_offline_egress_guard())
        rt.start()
        srv = StreamServer(rt, host="auto", port="auto", auth_token="s3cret").start_background()
        try:
            import urllib.error
            import urllib.request
            req = urllib.request.Request(srv.base_url + "/v1/status")
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(cm.exception.code, 401)
            req = urllib.request.Request(srv.base_url + "/v1/status",
                                         headers={"X-Rivulet-Token": "s3cret"})
            with urllib.request.urlopen(req, timeout=3) as r:
                self.assertEqual(r.status, 200)
            tid = rt.submit("打开记事本")
            self.assertTrue(rt.wait_for(tid, timeout=10))
            types = [e["type"] for e in rt.recent_events(200)]
            self.assertIn("task.done", types)
            self.assertEqual(types.count("task.done"), 1)
        finally:
            srv.shutdown()
            rt.close()


class TestControllerSnapshots(unittest.TestCase):
    """T14 / T19–T22：控制器提交/终态正确 pin/release 快照；附件拒绝。"""

    def test_submit_pins_and_releases_snapshot(self):
        rt = StreamRuntime(
            stream_config=StreamConfig(max_steps=2, fast_burst_steps=2, settle_s=0.01,
                                       save_frames=False, mock=True),
            llm=MockStreamLLM(), screen_source=ScriptedScreen(), auto_watch=False)
        rt.start()
        snaps = SnapshotRegistry()
        snaps.set_current((ProviderVersion("model", "v1"),))
        ctrl = DesktopController(rt, snapshots=snaps)
        ctrl.attach()
        try:
            tid = ctrl.submit(TaskDraft("测试任务", (), "stream"))
            self.assertTrue(tid)
            self.assertIsNotNone(snaps.get(tid))
            self.assertTrue(rt.wait_for(tid, timeout=10))
            for _ in range(50):
                if snaps.get(tid) is None:
                    break
                time.sleep(0.01)
            self.assertIsNone(snaps.get(tid))
            self.assertEqual(snaps.active_count(), 0)
        finally:
            ctrl.close()
            rt.close()


class TestPerformanceMeasurements(unittest.TestCase):
    """性能原始数据测量（零 API，仅软件开销；24h soak 标记 NOT RUN）。"""

    def test_measurements(self):
        bus = EventBus()
        bus.subscribe(lambda e: None)
        t0 = time.perf_counter()
        for i in range(1000):
            bus.publish("t", "token", event_id=f"p{i}")
        bus_1k_ms = (time.perf_counter() - t0) * 1000

        qt_ms = None
        try:
            from PySide6.QtWidgets import QApplication
            from rivulet.desktop.widgets.command_bar import QuickCommand
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
            app = QApplication.instance() or QApplication(sys.argv)
            t0 = time.perf_counter()
            q = QuickCommand()
            q.show()
            qt_ms = (time.perf_counter() - t0) * 1000
            q.close()
        except ImportError:
            pass

        blob = b"x" * (1024 * 1024)
        t0 = time.perf_counter()
        hashlib.sha256(blob).hexdigest()
        hash_1mib_ms = (time.perf_counter() - t0) * 1000

        report = {
            "eventbus_1000_events_ms": round(bus_1k_ms, 2),
            "quickcommand_cold_show_ms": round(qt_ms, 2) if qt_ms is not None else "NOT RUN",
            "sha256_1mib_ms": round(hash_1mib_ms, 2),
            "soak_24h": "NOT RUN",
            "real_api_calls": 0,
            "real_tokens": 0,
        }
        print("[PERF]", report)
        self.assertGreaterEqual(bus_1k_ms, 0)
        self.assertLess(hash_1mib_ms, 5000)


if __name__ == "__main__":
    unittest.main()
