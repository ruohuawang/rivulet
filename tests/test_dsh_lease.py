"""Headless tests for the cross-session desktop lease."""
from rivulet.integrations.dsh_lease import DesktopLease


def make_clock(start=1000.0):
    state = {"now": start, "input": start, "emergency": False}

    def clock():
        return state["now"]

    def sleep(seconds):
        state["now"] += float(seconds)

    return clock, sleep, state


def make_lease(tmp_path, clock, sleep, state, *, name="dsh_lease.json"):
    released = []
    return DesktopLease(
        tmp_path / name, clock=clock, sleep=sleep,
        physical_input_probe=lambda: state["input"],
        emergency_paused=lambda: state["emergency"],
        act_release=lambda: released.append("keys"),
        mouse_cleanup=lambda button: released.append(f"mouse:{button}"),
    ), released


def test_two_sessions_contend_for_lease(tmp_path):
    clock, sleep, state = make_clock()
    a, _ = make_lease(tmp_path, clock, sleep, state)
    b, _ = make_lease(tmp_path, clock, sleep, state)

    assert a.acquire("owner-a", "session-a", "run-a")["acquired"] is True
    denied = b.acquire("owner-b", "session-b", "run-b")
    assert denied["acquired"] is False and denied["code"] == "LEASE_HELD"
    assert b.held_by_other("owner-b") is True
    assert a.held_by_other("owner-a") is False
    assert a.renew("owner-a", ttl_s=30)["renewed"] is True
    assert b.acquire("owner-b")["acquired"] is False
    assert a.release("owner-a")["released"] is True
    assert b.acquire("owner-b", "session-b", "run-b")["acquired"] is True
    assert b.status()["owner"] == "owner-b"
    assert b.release("owner-b")["released"] is True


def test_expired_lease_is_reclaimable(tmp_path):
    clock, sleep, state = make_clock()
    a, _ = make_lease(tmp_path, clock, sleep, state)
    b, _ = make_lease(tmp_path, clock, sleep, state)
    assert a.acquire("owner-a", ttl_s=5)["acquired"] is True
    state["now"] += 10
    assert b.acquire("owner-b", ttl_s=5)["acquired"] is True
    assert a.renew("owner-a")["code"] == "LEASE_HELD"
    assert b.status()["owner"] == "owner-b"


def test_physical_input_pauses_but_synthetic_input_does_not(tmp_path):
    clock, sleep, state = make_clock()
    lease, _ = make_lease(tmp_path, clock, sleep, state)
    assert lease.acquire("owner-a")["acquired"] is True
    lease.mark_synthetic_input()
    state["input"] = state["now"] + 0.08  # Win32 input caused by our synthetic event
    assert lease.is_paused() is False
    assert lease.held_by_other("owner-b") is True

    state["input"] = state["now"] + 5.0   # real user keyboard/mouse input
    assert lease.is_paused() is True
    assert lease.status()["pause_reason"] == "PHYSICAL_INPUT"
    assert lease.resume("owner-a")["resumed"] is True
    assert lease.is_paused() is False

    state["emergency"] = True
    assert lease.is_paused() is True
    assert lease.status()["pause_reason"] == "EMERGENCY_HOTKEY"
    state["emergency"] = False
    assert lease.resume("owner-a")["resumed"] is True


def test_explicit_pause_and_resume(tmp_path):
    clock, sleep, state = make_clock()
    lease, _ = make_lease(tmp_path, clock, sleep, state)
    assert lease.acquire("owner-a")["acquired"] is True
    assert lease.pause("owner-a", "USER_REQUEST")["paused"] is True
    assert lease.is_paused() is True
    assert lease.status()["pause_reason"] == "USER_REQUEST"
    assert lease.pause("owner-b")["code"] == "LEASE_HELD"
    assert lease.resume("owner-a")["resumed"] is True
    assert lease.is_paused() is False


def test_cleanup_releases_keys_and_synthetic_mouse(tmp_path):
    clock, sleep, state = make_clock()
    lease, released = make_lease(tmp_path, clock, sleep, state)
    lease.mark_synthetic_button("left")
    lease.mark_synthetic_button("right")
    lease.cleanup_input_state()
    assert released[0] == "keys"
    assert set(released[1:]) == {"mouse:left", "mouse:right"}
