"""SV08: a ~1 s "slot empty" blip mid-retract must not stop the unload (seen live 2026-12-01)."""
import unittest
from unittest.mock import Mock, patch

from ace import instance as instance_mod
from ace.instance import AceInstance


def run_retract(empty_between, replies=None):
    """_retract(10 mm at 1 mm/s) with the slot reporting empty while empty_between(t)."""
    replies = list(replies or [{"code": 0, "msg": "success"}])
    clock = [0.0]
    inst = AceInstance.__new__(AceInstance)
    inst.instance_num = 0
    inst.gcode = Mock()
    inst._info = {"status": "busy"}
    for name in ("_ensure_feed_assist_off_for_motion", "set_slot_park_state", "wait_ready",
                 "_stop_retract", "protocol"):
        setattr(inst, name, Mock())
    inst.send_request = lambda request, callback: callback(replies.pop(0) if len(replies) > 1 else replies[0])
    inst.reactor = Mock()
    inst.reactor.monotonic = lambda: clock[0]
    inst.reactor.pause = lambda until: clock.__setitem__(0, clock[0] + 0.2)
    inst._is_slot_empty = lambda slot: clock[0] > 0 and empty_between(clock[0])
    with patch.object(instance_mod.time, "time", lambda: clock[0]):
        result = inst._retract(1, 10, 1)
    return inst, result


class TestEmptyBlip(unittest.TestCase):
    def test_blip_does_not_stop(self):
        inst, result = run_retract(lambda t: 2.0 <= t < 3.0)
        inst._stop_retract.assert_not_called()
        self.assertFalse(inst._last_retract_early_stopped)
        self.assertNotIn("stopped early", result.get("msg", ""))

    def test_lasting_empty_stops(self):
        inst, result = run_retract(lambda t: t >= 2.0)
        inst._stop_retract.assert_called_once_with(1)
        self.assertTrue(inst._last_retract_early_stopped)
        self.assertEqual(result["msg"], "Retract stopped early: slot empty")


class TestForbiddenWhileBusy(unittest.TestCase):
    def test_retry_waits_for_ready(self):
        # live 2026-12-01: FORBIDDEN for ~20 s while the ACE re-parks after the tip forming retract
        replies = [{"code": 0, "msg": "FORBIDDEN"}] * 2 + [{"code": 0, "msg": "success"}]
        inst, result = run_retract(lambda t: False, replies)
        self.assertEqual(result["msg"], "success")
        self.assertGreaterEqual(inst.wait_ready.call_count, 3)    # before, and after each refusal


if __name__ == "__main__":
    unittest.main()
