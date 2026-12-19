"""2026-12-18 (ideas from AFC #895 / #942): the 11:57 unload failed with the filament still
at the toolhead after the extruder retract and a 1.3 m ACE pull.
- the unload retries extruder retract + ACE pull only while the filament is demonstrably
  still at the toolhead and the splitter;
- orbiter_follow: one ACE unwind, slower and shorter than the extruder retract."""
import unittest
from unittest.mock import Mock, patch

from ace import manager as manager_mod
from ace.config import SENSOR_RDM, SENSOR_TOOLHEAD
from ace.manager import AceManager, UNLOAD_RETRIES


def unload(pulls):
    """Known-tool unload of T2 with the filament at the toolhead and the splitter.
    pulls: per ACE pull, "clear" (path free), "stuck" (nothing moved) or
    "toolhead" (toolhead clear, splitter still sees filament)."""
    sensors = {SENSOR_TOOLHEAD: True, SENSOR_RDM: True}
    mgr = AceManager.__new__(AceManager)
    mgr.gcode = Mock()
    mgr.state = Mock()
    mgr.state.get = lambda k, d=None: 2 if k == "ace_current_index" else d
    mgr.route_to_tool = Mock()
    mgr.toolhead_retraction_length = 90.0
    mgr.toolhead_retraction_speed = 10.0
    mgr.transfers = {}
    mgr._get_config_for_tool = Mock(return_value=1000)
    mgr.has_rdm_sensor = Mock(return_value=True)
    mgr.set_phase = Mock()
    mgr.logic = lambda name: name == "orbiter_first"
    mgr._wait_toolhead_move_finished = Mock()
    mgr._restore_heater_if_idle = Mock()
    mgr._cycling_unload_fallback = Mock(return_value=False)
    mgr.get_instant_switch_state = lambda s: sensors[s]
    mgr.is_filament_path_free_instant = lambda: not (sensors[SENSOR_RDM] or sensors[SENSOR_TOOLHEAD])
    mgr.execute_coordinated_retraction = Mock()
    inst = Mock(instance_num=0, slot_park_state=[None] * 4, _feed_assist_index=-1, rdm_overshoot_length=200)
    inst.inventory = [{"status": "ready"}] * 4
    inst.protocol.feed_assist_causes_busy.return_value = False
    results = iter(pulls)

    def pull(*a, **kw):
        result = next(results)
        if result in ("clear", "toolhead"):
            sensors[SENSOR_TOOLHEAD] = False
        if result == "clear":
            sensors[SENSOR_RDM] = False
        return result == "clear"
    inst.rmd_triggered_unload_slot = Mock(side_effect=pull)
    mgr.instances = [inst]
    with patch.object(manager_mod, "get_instance_from_tool", return_value=0), \
            patch.object(manager_mod, "get_local_slot", return_value=2):
        try:
            done = mgr._smart_unload(2, prepare_toolhead=False)
        except Exception:
            done = False
    return bool(done), mgr.execute_coordinated_retraction.call_count, inst.rmd_triggered_unload_slot.call_count


class TestRetry(unittest.TestCase):
    def test_first_pull_ok_no_retry(self):
        self.assertEqual(unload(["clear"]), (True, 1, 1))

    def test_second_round_frees_the_toolhead(self):
        self.assertEqual(unload(["stuck", "clear"]), (True, 2, 2))

    def test_gives_up_after_the_retries(self):
        n = UNLOAD_RETRIES + 1
        self.assertEqual(unload(["stuck"] * n), (False, n, n))

    def test_no_retry_once_the_toolhead_is_clear(self):
        """Only the splitter still sees filament (stuck lever?): another 1.3 m pull
        could take the filament out of the ACE."""
        self.assertEqual(unload(["toolhead"]), (False, 1, 1))


class FakeReactor:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def pause(self, when):
        self.now = max(self.now, when)


class TestFollower(unittest.TestCase):
    def setUp(self):
        self.mgr = AceManager.__new__(AceManager)
        self.mgr.reactor = FakeReactor()
        self.ace = Mock()
        self.ace.protocol.build_unwind_filament_request = lambda slot, length, speed: ("unwind", slot, length, speed)
        self.sent, self.cbs = [], []
        self.ace.send_request = lambda req, cb: (self.sent.append(req), self.cbs.append(cb))

    def test_one_unwind_slower_and_shorter_than_the_extruder(self):
        stop = self.mgr._start_retract_follower(self.ace, 2, 90.0, 10.0)
        self.assertEqual(self.sent, [("unwind", 2, 80, 9)])
        self.cbs[0]({"code": 0, "msg": "success"})
        self.assertEqual(stop(), 80)
        self.assertAlmostEqual(self.mgr.reactor.now, 1.5 + 80 / 9)   # waits for the unwind

    def test_refused_unwind_does_not_wait(self):
        stop = self.mgr._start_retract_follower(self.ace, 2, 90.0, 10.0)
        self.cbs[0]({"code": 0, "msg": "FORBIDDEN"})
        self.assertEqual(stop(), 0)
        self.assertEqual(self.mgr.reactor.now, 0.0)

    def test_short_retract_sends_nothing(self):
        stop = self.mgr._start_retract_follower(self.ace, 2, 8.0, 10.0)
        self.assertEqual((self.sent, stop()), ([], 0))


if __name__ == "__main__":
    unittest.main()
