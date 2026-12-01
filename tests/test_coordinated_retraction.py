"""SV08: the unload retract moves extruder and ACE together (2026-12-01: run one after the
other, the ACE pulled against the Orbiter's gears and tripped its tangle switch)."""
import unittest
from unittest.mock import Mock, patch

from ace import manager as manager_mod
from ace.manager import AceManager


def run(retract):
    log = []
    mgr = AceManager.__new__(AceManager)
    mgr.gcode = Mock()
    mgr.gcode.run_script_from_command = lambda s: log.append(s)
    mgr._start_queued_toolhead_moves = lambda: log.append("start moves")
    mgr._wait_toolhead_move_finished = lambda: log.append("wait moves")
    mgr.reactor = Mock()
    mgr.reactor.monotonic = Mock(return_value=0.0)
    ace = Mock()
    ace._feed_assist_index = -1
    ace.inventory = [{"status": "ready"}] * 4
    ace._retract = lambda slot, length, speed, on_retract_started=None: retract(log, on_retract_started)
    mgr.instances = [ace]
    with patch.object(manager_mod, "get_instance_from_tool", return_value=0), \
            patch.object(manager_mod, "get_local_slot", return_value=1):
        mgr.execute_coordinated_retraction(60.0, 10.0, 600.0, 1)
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


if __name__ == "__main__":
    unittest.main()
