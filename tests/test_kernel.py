"""阶段 2 契约与故障注入：生命周期、事件持久化、权限、Effect Runtime、恢复语义。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from rivulet.core import LLMResponse
from rivulet.effects.contracts import COMMITTED, FAILED, UNKNOWN, EffectSpec
from rivulet.effects.executor import EffectDenied, EffectRuntime
from rivulet.effects.results import SUCCESS, ToolResult
from rivulet.effects.recovery import fork, replay, resume
from rivulet.effects.resource_lock import ResourceLock
from rivulet.effects.target_tools import ensure_checkbox
from rivulet.kernel.dependency import ComponentSpec, DependencyError, resolve_order
from rivulet.kernel.event_bus import EventBus
from rivulet.kernel.journal import Journal, redact
from rivulet.kernel.lifecycle import FAILED as LC_FAILED, RUNNING, STOPPED, Lifecycle, LifecycleError
from rivulet.kernel.permissions import ALLOW, APPROVAL_REQUIRED, DENY, PermissionPolicy
from rivulet.kernel.registry import Registry, RegistryConflictError
from rivulet.kernel.scope import ScopeManager


class TestLifecycle(unittest.TestCase):
    def test_idempotent_start_stop(self):
        events = []
        lc = Lifecycle()
        lc.add("a", lambda: events.append("start:a"), lambda: events.append("stop:a"))
        lc.add("b", lambda: events.append("start:b"), lambda: events.append("stop:b"))
        for _ in range(3):
            lc.start()
        self.assertEqual(lc.state, RUNNING)
        for _ in range(3):
            lc.stop()
        self.assertEqual(lc.state, STOPPED)
        self.assertEqual(events, ["start:a", "start:b", "stop:b", "stop:a"])

    def test_failure_rolls_back_acquired_resources(self):
        released = []
        lc = Lifecycle()
        lc.add("a", lambda: None, lambda: released.append("a"))
        lc.add("b", lambda: None, lambda: released.append("b"))
        def boom():
            raise RuntimeError("init failed")
        lc.add("c", boom, lambda: released.append("c"))
        with self.assertRaises(RuntimeError):
            lc.start()
        self.assertEqual(lc.state, LC_FAILED)
        self.assertEqual(released, ["b", "a"])  # 逆序清理，未启动的 c 不释放


class TestScopeRegistryDependency(unittest.TestCase):
    def test_scope_reverse_release_and_idempotent(self):
        sm = ScopeManager()
        order = []
        with sm.scoped("s") as s:
            s.add("r1", lambda: order.append("r1"))
            s.add("r2", lambda: order.append("r2"))
            self.assertIs(sm.get("s"), s)
        self.assertEqual(order, ["r2", "r1"])
        self.assertTrue(s.closed)
        self.assertIsNone(sm.get("s"))

    def test_registry_idempotent_and_conflict(self):
        r = Registry("tools")
        impl = object()
        r.register("core", "read", impl)
        r.register("core", "read", impl)  # 幂等
        self.assertEqual(r.version, 1)
        with self.assertRaises(RegistryConflictError):
            r.register("core", "read", object())
        self.assertTrue(r.unregister("core", "read"))
        self.assertFalse(r.unregister("core", "read"))

    def test_dependency_order_missing_and_cycle(self):
        specs = [ComponentSpec("ui", ["ui"], ["kernel"]),
                 ComponentSpec("kernel", ["kernel"], ["journal"]),
                 ComponentSpec("journal", ["journal"], [])]
        self.assertEqual(resolve_order(specs), ["journal", "kernel", "ui"])
        with self.assertRaises(DependencyError):
            resolve_order([ComponentSpec("a", [], ["missing"])])
        with self.assertRaises(DependencyError):
            resolve_order([ComponentSpec("a", ["A"], ["B"]), ComponentSpec("b", ["B"], ["A"])])
        with self.assertRaises(DependencyError):
            resolve_order([ComponentSpec("a", ["X"], []), ComponentSpec("b", ["X"], [])])


class TestJournal(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.j = Journal(Path(self.tmp.name) / "j.sqlite")
        self.bus = EventBus()

    def tearDown(self):
        self.j.close()
        self.tmp.cleanup()

    def test_unique_event_and_dedup_projection(self):
        e1 = self.bus.publish("t1", "a", {"x": 1})
        e2 = self.bus.publish("t1", "b", {"api_key": "sk-secret"})
        self.assertEqual((e1.seq, e2.seq), (1, 2))
        self.assertTrue(self.j.append(e1, state_updates={"state": "running"}))
        self.assertFalse(self.j.append(e1))  # 重复 event_id 幂等
        self.assertTrue(self.j.append(e2))
        self.assertEqual(self.j.get_state("state"), "running")
        rows = self.j.read("t1")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1].payload["api_key"], "[REDACTED]")  # 日志脱敏
        self.assertEqual(self.j.projection_seq("view", "t1"), 0)
        self.j.advance_projection("view", "t1", 2)
        self.assertEqual(self.j.projection_seq("view", "t1"), 2)

    def test_resume_cursor_and_gap_detection(self):
        for i in range(1, 6):
            self.j.append(self.bus.publish("t2", "e"))
        evs, gap = self.j.resume_cursor("t2", 2)
        self.assertEqual([e.seq for e in evs], [3, 4, 5])
        self.assertFalse(gap)
        # 缺口：手动插入跳跃 seq 的事件
        from rivulet.kernel.event_bus import make_event
        self.j.append(make_event("t2", 9, "jump"))
        evs, gap = self.j.resume_cursor("t2", 5)
        self.assertTrue(gap)
        self.assertEqual([e.seq for e in evs], [9])

    def test_command_idempotency(self):
        self.assertTrue(self.j.record_command("c1", "t1", "hashA"))
        self.assertTrue(self.j.record_command("c1", "t1", "hashA"))  # 相同参数幂等
        self.assertFalse(self.j.record_command("c1", "t1", "hashB"))  # 同 ID 不同参数拒绝


class TestPermissions(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.p = PermissionPolicy(Path(self.tmp.name) / "ws")

    def tearDown(self):
        self.tmp.cleanup()

    def test_policy(self):
        ws = str(self.p.workspace / "a.txt")
        self.assertEqual(self.p.decide("read", ws).effect, ALLOW)
        self.assertEqual(self.p.decide("delete", ws).effect, APPROVAL_REQUIRED)
        self.assertEqual(self.p.decide("send", "https://x").effect, APPROVAL_REQUIRED)
        self.assertEqual(self.p.decide("observe", "chrome").effect, APPROVAL_REQUIRED)
        self.p.approve("observe", "", app="chrome", duration_s=60)
        self.assertEqual(self.p.decide("observe", "chrome").effect, ALLOW)
        self.assertEqual(self.p.decide("observe", "notepad").effect, APPROVAL_REQUIRED)
        # A03 / R03：check/decide 纯查询不消耗一次性授权；reserve+consume 原子消费
        self.p.approve("delete", ws, once=True)
        for _ in range(100):
            self.assertEqual(self.p.check("delete", ws).effect, ALLOW)
        r = self.p.reserve("delete", ws)
        self.assertIsNotNone(r)
        self.assertTrue(self.p.consume(r))
        self.assertEqual(self.p.decide("delete", ws).effect, APPROVAL_REQUIRED)  # 一次性已消费
        self.p.approve("delete", ws, once=False)
        self.p.revoke("delete", ws)
        self.assertEqual(self.p.decide("delete", ws).effect, DENY)


class TestEffectRuntime(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.j = Journal(Path(self.tmp.name) / "j.sqlite")
        self.p = PermissionPolicy(Path(self.tmp.name) / "ws")
        self.rt = EffectRuntime(self.j, self.p)

    def tearDown(self):
        self.j.close()
        self.tmp.cleanup()

    def test_approval_and_execute(self):
        spec = EffectSpec(action="write", target="out.txt", resource_keys=["file:out.txt"])
        with self.assertRaises(EffectDenied):
            self.rt.prepare("t1", spec)
        self.p.approve("write", "out.txt", once=False)
        rec = self.rt.prepare("t1", spec)
        state = {"done": False}
        rec = self.rt.execute(rec, lambda: (state.update(done=True), ToolResult(SUCCESS))[1],
                              verify=lambda: state["done"])
        self.assertEqual(rec.state, COMMITTED)
        # 同命令幂等
        with self.assertRaises(EffectDenied):
            self.rt.prepare("t1", spec, command_id=rec.command_id, payload={"different": True})

    def test_unknown_not_auto_retried_and_reconcile(self):
        spec = EffectSpec(action="send", target="team", approval_required=True)
        self.p.approve("send", "team", once=False)
        rec = self.rt.prepare("t1", spec)
        calls = []
        def flaky():
            calls.append(1)
            raise RuntimeError("network unclear")
        rec = self.rt.execute(rec, flaky)
        self.assertEqual(rec.state, UNKNOWN)
        self.assertEqual(len(calls), 1)
        # 重新观察确认已生效 → COMMITTED，不重复执行
        rec = self.rt.reconcile(rec, lambda: True)
        self.assertEqual(rec.state, COMMITTED)
        self.assertEqual(len(calls), 1)

    def test_resource_lock_mutual_exclusion(self):
        lock = ResourceLock()
        seen = []
        import threading, time
        def worker(name):
            with lock.guard(["keyboard"], name):
                seen.append(name)
                time.sleep(0.05)
        t1 = threading.Thread(target=worker, args=("t1",))
        t2 = threading.Thread(target=worker, args=("t2",))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(len(seen), 2)
        self.assertEqual(lock.owners(), {})

    def test_ensure_checkbox_skips_when_satisfied(self):
        cur = [True]
        out = ensure_checkbox(self.rt, "t1", target="opt", checked=True,
                              observe=lambda: cur[0], set_state=lambda: cur.__setitem__(0, True))
        self.assertTrue(out["skipped"])
        self.assertTrue(out["ok"])
        low = ensure_checkbox(self.rt, "t1", target="opt", checked=True,
                              observe=lambda: False, set_state=lambda: None, confidence=0.3)
        self.assertFalse(low["ok"])
        self.assertIn("置信度", low["reason"])

    def test_recovery_semantics(self):
        self.p.approve("write", "f", once=False)
        rec = self.rt.prepare("t1", EffectSpec(action="write", target="f"))
        self.rt.execute(rec, lambda: ToolResult(SUCCESS), verify=lambda: True)
        self.bus = EventBus()
        self.j.append(self.bus.publish("t1", "effect.prepared", {"target": "f"}))
        rep = replay(self.j, "t1")
        self.assertEqual(len(rep), 1)
        r = resume(self.j, "t1", lambda e: True)
        self.assertEqual(r["pending"][0]["ok"], True)
        f = fork(self.j, "t1")
        self.assertNotEqual(f["task_id"], "t1")
        self.assertTrue(f["external_actions_require_reapproval"])
        self.assertFalse(f["historical_coords_valid"])


if __name__ == "__main__":
    unittest.main()
