"""SV08 2026-12-02: the tip forming must wait until the ACE has finished its feed
assist stop (rewind) and lets the filament go; a stale 'ready' is not enough."""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from ace.instance import AceInstance


def status(state="ready", slot="ready", phase="off"):
    return {"status": state, "feed_assist": {"phase": phase},
            "slots": [{"status": "ready"}, {"status": slot}, {"status": "ready"}, {"status": "ready"}]}


def snap(selector, fresh=True, **extra):
    return dict({"selector": selector, "time": time.time() + (100 if fresh else -100)}, **extra)


def run(replies, timeout_s=10.0, snaps=None):
    """replies (and snaps, the live selector snapshot): what each heartbeat brings, one per 1 s."""
    inst = AceInstance.__new__(AceInstance)
    inst.instance_num = 0
    inst.gcode = Mock()
    clock = {"t": 0.0}
    queue = list(replies)
    snap_queue = list(snaps) if snaps is not None else None
    inst._info = queue.pop(0)
    if snap_queue is not None:
        inst._assist_diag = SimpleNamespace(snapshot=snap_queue.pop(0))
    inst.reactor = Mock()
    inst.reactor.monotonic = lambda: clock["t"]

    def pause(until):
        before = clock["t"]
        clock["t"] = until
        if int(until) > int(before):  # a heartbeat each second
            if queue:
                inst._info = queue.pop(0)
            if snap_queue:
                inst._assist_diag.snapshot = snap_queue.pop(0)
    inst.reactor.pause = pause
    return inst._await_filament_released(1, timeout_s=timeout_s), clock["t"], inst


class TestReleased(unittest.TestCase):
    def test_waits_out_the_rewind(self):
        ok, t, _ = run([status(), status("busy", "unwinding", "stopping"),
                        status("busy", "unwinding"), status(), status()])
        self.assertTrue(ok)
        self.assertGreaterEqual(t, 4.0)  # not on the stale first 'ready'

    def test_two_fresh_idle_reports(self):
        ok, t, _ = run([status(), status(), status()])
        self.assertTrue(ok)
        self.assertLess(t, 3.0)

    def test_times_out_and_goes_on(self):
        ok, _, inst = run([status("busy", "unwinding") for _ in range(30)], timeout_s=3.0)
        self.assertFalse(ok)
        inst.gcode.respond_info.assert_called_once()


class TestSelector(unittest.TestCase):
    def test_waits_for_the_selector_in_neutral(self):
        ok, t, _ = run([status() for _ in range(10)],
                       snaps=[snap([0, 0], fresh=False), snap([2, 0]), snap([2, 0]), snap([2, 0]), snap([0, 0])])
        self.assertTrue(ok)
        self.assertGreaterEqual(t, 4.0)

    def test_stale_neutral_snapshot_does_not_count(self):
        ok, _, _ = run([status() for _ in range(10)], timeout_s=4.0, snaps=[snap([0, 0], fresh=False)] * 10)
        self.assertFalse(ok)

    def test_waits_for_the_rewind_after_neutral(self):
        # selector already in Z0 while the cleanup rewind runs
        ok, t, _ = run([status() for _ in range(10)],
                       snaps=[snap([0, 0], fresh=False), snap([0, 0], assist_stop_complete=False),
                              snap([0, 0], assist_stop_complete=False), snap([0, 0], assist_stop_complete=True)])
        self.assertTrue(ok)
        self.assertGreaterEqual(t, 3.0)


if __name__ == "__main__":
    unittest.main()
