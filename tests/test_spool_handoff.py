"""SV08 spool handoff: an identical spool queued behind the tail of one that ran out."""
import unittest
from unittest.mock import Mock, patch

from ace.config import ACE_INSTANCES, SENSOR_RDM
from ace.runout_monitor import RunoutMonitor
from ace.spool_handoff import GEARS_PAST_SENSOR_MM, MAX_TOOLHEAD_GAP_MM, SpoolHandoff, follow_step
from test_chain_stats import make_spool


def state(**kw):
    h = {"tip": 0.0, "sensor_at": None, "gap_from": None, "rdm_to_toolhead": 630.0}
    h.update(kw)
    return h


class TestFollowStep(unittest.TestCase):
    def test_catches_up_and_keeps_a_gap(self):
        self.assertEqual(follow_step(state(), 50.0, True), 48.0)
        self.assertEqual(follow_step(state(tip=47.0), 50.0, True), 0)   # 1 mm: wait

    def test_toolhead_sensor_recalibrates(self):
        h = state(tip=590.0)
        follow_step(h, 600.0, False)             # tail leaves the toolhead sensor
        self.assertEqual(h["gap_from"], 600.0)
        follow_step(h, 606.0, True)              # new tip arrives there
        self.assertEqual(h["sensor_at"], 600.0)
        self.assertEqual(h["tip"], 600.0)
        self.assertIsNone(h["gap_from"])

    def test_lost_when_the_tip_never_arrives(self):
        h = state(tip=590.0)
        follow_step(h, 600.0, False)
        self.assertEqual(follow_step(h, 600.0 + MAX_TOOLHEAD_GAP_MM + 1, False), "lost")

    def test_done_in_the_gears(self):
        h = state(tip=600.0 + GEARS_PAST_SENSOR_MM, sensor_at=600.0)
        self.assertEqual(follow_step(h, 645.0, True), "done")
        h = state(tip=600.0 + GEARS_PAST_SENSOR_MM - 1, sensor_at=600.0)
        self.assertNotEqual(follow_step(h, 645.0, True), "done")

    def test_done_without_a_visible_gap_uses_the_measured_length(self):
        h = state(tip=630.0 + GEARS_PAST_SENSOR_MM)
        self.assertEqual(follow_step(h, 675.0, True), "done")


class TestStart(unittest.TestCase):
    def tearDown(self):
        ACE_INSTANCES.clear()

    def make(self, enabled=True):
        manager, es = make_spool()
        manager.state.data["ace_endless_spool_match_mode"] = "exact"
        manager.toolhead_paths = "shared"
        manager.reactor = Mock()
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
        manager.reactor.register_callback.assert_called_once()

    def test_other_colour_or_disabled_does_not_start(self):
        manager, handoff = self.make(enabled=False)
        self.assertFalse(handoff.start(0))
        manager, handoff = self.make()
        for inv in ACE_INSTANCES[0].inventory[1:] + ACE_INSTANCES[1].inventory:
            inv["color"] = [9, 9, 9]
        self.assertFalse(handoff.start(0))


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
