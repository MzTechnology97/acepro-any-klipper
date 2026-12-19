"""2026-12-18 (ideas from AFC #895 / #942): the 11:57 unload failed with the filament still
at the toolhead after the extruder retract and a 1.3 m ACE pull.
- the unload retries extruder retract + ACE pull only while the filament is demonstrably
  still at the toolhead and the splitter;
- orbiter_follow: the ACE unwinds only what the extruder has already retracted."""
import unittest
from unittest.mock import Mock, patch

from ace import manager as manager_mod
from ace.config import SENSOR_RDM, SENSOR_TOOLHEAD
from ace.manager import AceManager, FOLLOW_STEP_MM, UNLOAD_RETRIES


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
        self.now, self.timers = 0.0, []

    def monotonic(self):
        return self.now

    def register_timer(self, cb, when):
        self.timers.append(cb)
        return cb

    def unregister_timer(self, timer):
        self.timers.remove(timer)

    def pause(self, when):
        self.now = max(self.now, when)


class TestFollower(unittest.TestCase):
    def setUp(self):
        self.mgr = AceManager.__new__(AceManager)
        self.mgr.reactor = FakeReactor()
        self.pos = 0.0
        self.mgr._extruder_pos = lambda: self.pos
        self.ace = Mock(retract_speed=70)
        self.ace.is_ready.return_value = True
        self.ace.protocol.build_unwind_filament_request = lambda slot, length, speed: ("unwind", slot, length)
        self.sent = []
        self.reply = {"code": 0, "msg": "success"}
        self.ace.send_request = lambda req, cb: (self.sent.append(req), cb(self.reply))
        self.stop = self.mgr._start_retract_follower(self.ace, 2)
        self.poll = self.mgr.reactor.timers[0]

    def tick(self, pos, dt=1.0):
        self.pos = pos
        self.mgr.reactor.now += dt
        self.poll(self.mgr.reactor.now)

    def test_unwinds_only_what_the_extruder_retracted(self):
        self.tick(-(FOLLOW_STEP_MM - 1))
        self.assertEqual(self.sent, [])          # below one step: the ACE stays still
        self.tick(-12.7)
        self.tick(-30.0)
        self.assertEqual(self.sent, [("unwind", 2, 12), ("unwind", 2, 18)])
        self.assertEqual(self.stop(), 30)
        self.assertEqual(self.mgr.reactor.timers, [])

    def test_refused_step_is_sent_again(self):
        self.reply = {"code": 0, "msg": "FORBIDDEN"}
        self.tick(-10.0)
        self.reply = {"code": 0, "msg": "success"}
        self.tick(-20.0)
        self.assertEqual(self.sent, [("unwind", 2, 10), ("unwind", 2, 20)])
        self.assertEqual(self.stop(), 20)

    def test_no_new_step_while_the_last_one_runs(self):
        self.tick(-10.0)
        self.tick(-20.0, dt=0.05)                # 10 mm at 70 mm/s + 0.3 s not over yet
        self.ace.is_ready.return_value = False
        self.tick(-30.0)
        self.assertEqual(len(self.sent), 1)
        self.ace.is_ready.return_value = True
        self.tick(-30.0)
        self.assertEqual(self.sent[-1], ("unwind", 2, 20))
        self.assertEqual(self.stop(), 30)        # never more than the extruder retracted

    def test_stop_waits_for_the_last_unwind(self):
        self.tick(-35.0)                         # 35 mm at 70 mm/s: busy for 0.8 s
        self.stop()
        self.assertAlmostEqual(self.mgr.reactor.now, 1.8)


if __name__ == "__main__":
    unittest.main()
