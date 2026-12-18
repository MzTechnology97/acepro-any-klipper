"""SV08: the unload retract moves extruder and ACE together (2026-12-01: run one after the
other, the ACE pulled against the Orbiter's gears and tripped its tangle switch)."""
import unittest
from unittest.mock import Mock, patch

from ace import manager as manager_mod
from ace.manager import AceManager


def run(retract, ace_follows=True):
    log = []
    mgr = AceManager.__new__(AceManager)
    mgr.gcode = Mock()
    mgr.gcode.run_script_from_command = lambda s: log.append(s)
    mgr._start_queued_toolhead_moves = lambda: log.append("start moves")
    mgr._wait_toolhead_move_finished = lambda: log.append("wait moves")
    mgr.reactor = Mock()
    mgr.reactor.monotonic = Mock(return_value=0.0)
    mgr.logic = lambda name: False
    mgr.get_instant_switch_state = lambda sensor: False
    ace = Mock()
    ace._feed_assist_index = -1
    ace.inventory = [{"status": "ready"}] * 4
    ace._retract = lambda slot, length, speed, on_retract_started=None: retract(log, on_retract_started)
    mgr.instances = [ace]
    with patch.object(manager_mod, "get_instance_from_tool", return_value=0), \
            patch.object(manager_mod, "get_local_slot", return_value=1):
        mgr.execute_coordinated_retraction(60.0, 10.0, 600.0, 1, ace_follows=ace_follows)
    return log


class TestTogether(unittest.TestCase):
    def test_extruder_moves_while_ace_pulls(self):
        def retract(log, started):
            log.append("ace accepted")
            started()
            log.append("ace done")
        log = run(retract)
        self.assertEqual(log[:5], ["ace accepted", "M83", "G1 E-60.0 F600.0", "start moves", "ace done"])
        self.assertEqual(log.count("G1 E-60.0 F600.0"), 1)
        self.assertLess(log.index("ace done"), log.index("wait moves"))

    def test_extruder_still_retracts_when_ace_has_nothing_to_pull(self):
        log = run(lambda log, started: log.append("ace skipped (slot empty)"))
        self.assertEqual(log.count("G1 E-60.0 F600.0"), 1)


    def test_orbiter_first_leaves_the_ace_still(self):
        """2026-12-02: the tangle switch kept tripping; the Orbiter retracts alone."""
        log = run(lambda log, started: log.append("ace pulled"), ace_follows=False)
        self.assertNotIn("ace pulled", log)
        self.assertEqual(log.count("G1 E-60.0 F600.0"), 1)
        self.assertLess(log.index("G1 E-60.0 F600.0"), log.index("wait moves"))


class TestSplitterAlreadyClear(unittest.TestCase):
    """2026-12-01: a stuck Orbiter lever kept the toolhead sensor on; each retry pulled
    ~1.3 m more until the spool left the ACE. With the splitter sensor clear, at most
    the short splitter retract."""

    def mgr(self):
        mgr = AceManager.__new__(AceManager)
        mgr.gcode = Mock()
        mgr._get_config_for_tool = Mock(return_value=200)
        inst = Mock(retract_speed=50)
        return mgr, inst

    def test_parked_slot_is_not_pulled(self):
        mgr, inst = self.mgr()
        self.assertTrue(mgr._rdm_already_clear(inst, 2, 2, was_parked=True))
        inst._retract.assert_not_called()

    def test_unparked_slot_gets_only_the_splitter_retract(self):
        mgr, inst = self.mgr()
        self.assertTrue(mgr._rdm_already_clear(inst, 2, 2, was_parked=False))
        inst._retract.assert_called_once_with(2, 200, 50)
        mgr._get_config_for_tool.assert_called_once_with(2, "parkposition_to_rdm_length")
        inst.set_slot_park_state.assert_called_once_with(2, manager_mod.SLOT_PARK_STATE_PARKED)


if __name__ == "__main__":
    unittest.main()
