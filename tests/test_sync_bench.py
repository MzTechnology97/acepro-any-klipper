"""SV08: ACE_SYNC_BENCH, the SyncBench1 bench test (sync_feed renewed, then stopped)."""
import unittest
from unittest.mock import Mock, patch

from ace import commands


class Reactor:
    NOW, NEVER = 0., float("inf")

    def __init__(self):
        self.now, self.timers = 100., []

    def monotonic(self):
        return self.now

    def register_timer(self, fn, when):
        self.timers.append([fn, self.now if when == self.NOW else when])

    def run(self, until):
        while True:
            due = [t for t in self.timers if t[1] <= until]
            if not due:
                self.now = until
                return
            t = min(due, key=lambda t: t[1])
            self.now = t[1]
            t[1] = t[0](self.now)
            if t[1] == self.NEVER:
                self.timers.remove(t)


def make_ace(state="standby", info=None, assist=0):
    ace = Mock()
    ace.instance_num = 0
    ace._sync_bench = None
    ace._feed_assist_index = assist
    ace.reactor = Reactor()
    ace.serial_mgr.device_info = {"fa_sync_feed_experimental": 1} if info is None else info
    ace.printer.is_shutdown.return_value = False
    ace.printer.lookup_object.return_value.get_status.return_value = {"state": state}
    ace.protocol.build_debug_request = lambda method, params: (method, params)
    ace.sent = []

    def send(request, callback):
        ace.sent.append(request)
        callback(response={"code": 0, "msg": "success"})  # the serial manager passes it by name
    ace.send_request = send
    return ace


def run(ace, **params):
    gcmd = Mock()
    gcmd.error = ValueError
    gcmd.get_int = lambda name, default=None, **kw: params.get(name, default)
    gcmd.get_float = lambda name, default=None, **kw: params.get(name, default)
    gcmd.get = lambda name, default=None: params.get(name, default)
    with patch.object(commands, "ace_get_instance_and_slot", return_value=(ace, 0)), \
            patch.object(commands, "ACE_INSTANCES", {0: ace}):
        commands.cmd_ACE_SYNC_BENCH(gcmd)


class TestSyncBench(unittest.TestCase):
    def test_renews_then_stops_and_reads(self):
        ace = make_ace()
        run(ace, SPEED=1.234, SECONDS=1.0)
        ace.reactor.run(102.5)
        syncs = [p for m, p in ace.sent if m == "sync_feed" and "read" not in p]
        self.assertEqual(len(syncs), 7)                       # every 150 ms for 1 s
        self.assertEqual(syncs[0], {"slot": 0, "speed": 1.23, "ttl_ms": 400})
        self.assertEqual([m for m, p in ace.sent[-2:]], ["stop_sync_feed", "sync_feed"])
        self.assertEqual(ace.sent[-1][1], {"read": 1})
        self.assertIsNone(ace._sync_bench)

    def test_stop0_lets_the_ttl_expire(self):
        ace = make_ace()
        run(ace, SECONDS=0.5, STOP=0)
        ace.reactor.run(102.)
        self.assertNotIn("stop_sync_feed", [m for m, p in ace.sent])

    def test_abort(self):
        ace = make_ace()
        run(ace, SECONDS=30.)
        ace.reactor.run(100.5)
        run(ace, ABORT=1)
        ace.reactor.run(102.)
        self.assertLess(len(ace.sent), 10)
        self.assertIn("stop_sync_feed", [m for m, p in ace.sent])

    def test_speed_change_while_running(self):
        ace = make_ace()
        run(ace, SPEED=2.0, SECONDS=1.0)
        ace.reactor.run(100.4)
        run(ace, SPEED=4.0)                                   # no SECONDS: changes the running speed
        ace.reactor.run(102.5)
        speeds = [p["speed"] for m, p in ace.sent if m == "sync_feed" and "read" not in p]
        self.assertEqual(speeds[0], 2.0)
        self.assertEqual(speeds[-1], 4.0)

    def test_abort_hands_back_an_expired_sync(self):
        ace = make_ace()
        run(ace, ABORT=1)                                     # no run going, assist on slot 0
        self.assertEqual(ace.sent, [("stop_sync_feed", {"slot": 0})])

    def test_reads_session_stats_when_available(self):
        ace = make_ace(info={"fa_sync_feed_experimental": 1, "fa_sync_stats": 1})
        run(ace, SECONDS=0.5)
        ace.reactor.run(102.)
        self.assertEqual(ace.sent[-1], ("get_sync_stats", {}))

    def test_refusals(self):
        for ace in (make_ace(state="printing"), make_ace(info={}), make_ace(assist=-1)):
            with self.assertRaises(ValueError):
                run(ace, SECONDS=1.)
            self.assertEqual(ace.sent, [])


if __name__ == "__main__":
    unittest.main()
