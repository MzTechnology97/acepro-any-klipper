"""SV08 spool handoff: an identical spool queued behind the tail of one that ran out."""
import unittest
from unittest.mock import Mock, patch

from ace.config import ACE_INSTANCES, SENSOR_RDM
from ace.runout_monitor import RunoutMonitor
from ace.spool_handoff import GEARS_PAST_SENSOR_MM, MAX_TOOLHEAD_GAP_MM, SpoolHandoff, joint_step
from test_chain_stats import make_spool


def state(**kw):
    h = {"sensor_at": None, "gap_from": None, "arrived_at": 0.0, "rdm_to_toolhead": 630.0}
    h.update(kw)
    return h


class TestJointStep(unittest.TestCase):
    def test_waits_while_the_old_tail_is_before_the_toolhead(self):
        self.assertIsNone(joint_step(state(), 300.0, True))

    def test_gap_at_the_toolhead_sensor_recalibrates(self):
        h = state()
        joint_step(h, 600.0, False)              # tail leaves the toolhead sensor
        self.assertEqual(h["gap_from"], 600.0)
        joint_step(h, 606.0, True)               # new tip arrives there
        self.assertEqual((h["sensor_at"], h["arrived_at"], h["gap_from"]), (600.0, 606.0, None))
        self.assertIsNone(joint_step(h, 606.0 + GEARS_PAST_SENSOR_MM - 1, True))
        self.assertEqual(joint_step(h, 606.0 + GEARS_PAST_SENSOR_MM, True), "done")

    def test_lost_when_the_tip_never_arrives(self):
        h = state()
        joint_step(h, 600.0, False)
        self.assertIsNone(joint_step(h, 600.0 + MAX_TOOLHEAD_GAP_MM, False))
        self.assertEqual(joint_step(h, 600.0 + MAX_TOOLHEAD_GAP_MM + 1, False), "lost")

    def test_tight_joint_uses_the_measured_length(self):
        self.assertIsNone(joint_step(state(), 630.0 + GEARS_PAST_SENSOR_MM - 1, True))
        self.assertEqual(joint_step(state(), 630.0 + GEARS_PAST_SENSOR_MM, True), "done")


class TestStart(unittest.TestCase):
    def tearDown(self):
        ACE_INSTANCES.clear()

    def make(self, enabled=True):
        manager, es = make_spool()
        manager.state.data["ace_endless_spool_match_mode"] = "exact"
        manager.toolhead_paths = "shared"
        manager.reactor = Mock()
        for inst in ACE_INSTANCES.values():
            inst.toolhead_load_retries = 4
        handoff = SpoolHandoff(manager, enabled, 630.0)
        handoff._extruded = Mock(return_value=1000.0)
        return manager, handoff

    def test_identical_spool_starts(self):
        manager, handoff = self.make()
        with patch("ace.spool_handoff.get_ace_instance_and_slot_for_tool",
                   side_effect=lambda t: (ACE_INSTANCES[t // 4], t % 4)):
            self.assertTrue(handoff.start(0))
        self.assertEqual(handoff.active["to"], 1)
        self.assertEqual(handoff.active["e0"], 1000.0)
        self.assertEqual(handoff.active["attempts"], 5)    # 1 + toolhead_load_retries
        manager.reactor.register_callback.assert_called_once()

    def test_other_colour_or_disabled_does_not_start(self):
        manager, handoff = self.make(enabled=False)
        self.assertFalse(handoff.start(0))
        manager, handoff = self.make()
        for inv in ACE_INSTANCES[0].inventory[1:] + ACE_INSTANCES[1].inventory:
            inv["color"] = [9, 9, 9]
        self.assertFalse(handoff.start(0))


class TestFeedAttempts(unittest.TestCase):
    """Not at the external sensor: pull back and push again, 5 times at most;
    no filament at the toolhead meanwhile: pause."""

    def make(self):
        manager = Mock()
        manager.reactor = Mock()
        handoff = SpoolHandoff(manager, True, 630.0)
        inst = Mock()
        inst.retract_speed = 50.0
        inst.load_retry_retract_length = 30.0
        handoff.active = {"from": 0, "to": 1, "inst_from": None, "slot_from": 0,
                          "inst": inst, "slot": 1, "phase": "feed", "attempt": 0,
                          "attempts": 5, "e0": 0.0, "rdm_to_toolhead": 630.0}
        handoff.abort = Mock(side_effect=lambda *a, **k: setattr(handoff, "active", None))
        return handoff, inst

    def test_fifth_attempt_gets_there(self):
        handoff, inst = self.make()
        handoff._feed_attempt = Mock(side_effect=[False] * 4 + [True])
        handoff._feed_to_rdm(0)
        self.assertEqual(inst._retract.call_count, 4)
        inst._retract.assert_called_with(1, 30.0, 50.0)
        inst._enable_feed_assist.assert_called_once_with(1)
        handoff.abort.assert_not_called()

    def test_gives_up_after_five(self):
        handoff, inst = self.make()
        handoff._feed_attempt = Mock(return_value=False)
        handoff._feed_to_rdm(0)
        self.assertEqual(handoff._feed_attempt.call_count, 5)
        self.assertEqual(inst._retract.call_count, 4)
        inst._enable_feed_assist.assert_not_called()
        self.assertEqual(handoff.abort.call_args.kwargs, {"retract_new": True})

    def test_toolhead_empty_while_feeding_pauses(self):
        handoff, inst = self.make()
        handoff._print_state = Mock(return_value="printing")
        handoff._extruded = Mock(return_value=500.0)
        handoff.manager.get_switch_state = Mock(return_value=False)
        handoff._tick(0)
        self.assertEqual(handoff.abort.call_args.kwargs, {"retract_new": True, "pause": True})


class TestStuckToolheadSensor(unittest.TestCase):
    """The spool end passed the external sensor; past the path length the
    toolhead sensor must be clear - if not, it is stuck: pause."""

    def make(self):
        manager = Mock()
        manager.spool_handoff.rdm_to_toolhead = 630.0
        mon = RunoutMonitor(Mock(), Mock(), Mock(), Mock(), manager)
        mon._queue_event = Mock()
        mon.e = 1000.0
        mon._extruder_pos = lambda: mon.e
        mon._rdm_empty_e = 1000.0
        return mon

    def test_pauses_past_the_path(self):
        mon = self.make()
        mon.e = 1000.0 + 630 + mon.STUCK_MARGIN_MM
        self.assertFalse(mon._check_toolhead_sensor_stuck(0, True))
        mon.e += 1
        self.assertTrue(mon._check_toolhead_sensor_stuck(0, True))
        mon._queue_event.assert_called_once_with("sensor_stuck", 0)
        self.assertFalse(mon._check_toolhead_sensor_stuck(0, True))   # once

    def test_clear_sensor_or_no_spool_end_is_fine(self):
        mon = self.make()
        mon.e = 5000.0
        self.assertFalse(mon._check_toolhead_sensor_stuck(0, False))
        mon._rdm_empty_e = None
        self.assertFalse(mon._check_toolhead_sensor_stuck(0, True))
        mon._queue_event.assert_not_called()


class TestAssistOffOnEmpty(unittest.TestCase):
    def test_stop_sent_and_index_cleared(self):
        from ace.instance import AceInstance
        inst = AceInstance.__new__(AceInstance)
        inst.instance_num = 0
        inst._feed_assist_index = 0
        inst.gcode = Mock()
        inst.reactor = Mock()
        inst.protocol = Mock()
        inst.send_request = Mock()
        with patch.object(AceInstance, "state", new=Mock()):
            inst._stop_assist_on_empty(0)
        self.assertEqual(inst._feed_assist_index, -1)
        self.assertEqual(inst._assist_off_empty, 0)
        inst.protocol.build_stop_feed_assist_request.assert_called_once_with(0)
        inst.send_request.assert_called_once()


class TestMonitorEdge(unittest.TestCase):
    def test_external_sensor_edge_starts_after_debounce(self):
        manager = Mock()
        manager.sensors = {SENSOR_RDM: object()}
        manager.state.get = lambda k, d=None: True if k == "ace_endless_spool_enabled" else d
        manager.spool_handoff.is_active = Mock(return_value=False)
        readings = iter([True, False, False])
        manager.get_switch_state = lambda name: next(readings)
        mon = RunoutMonitor(Mock(), Mock(), Mock(), Mock(), manager, runout_debounce_count=2)
        mon._check_spool_handoff(0)      # present
        mon._check_spool_handoff(0)      # absent 1/2
        manager.spool_handoff.start.assert_not_called()
        mon._check_spool_handoff(0)      # absent 2/2
        manager.spool_handoff.start.assert_called_once_with(0)


if __name__ == "__main__":
    unittest.main()
