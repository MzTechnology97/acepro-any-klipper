"""SV08 2026-12-09: a filament jammed between the splitter and the external sensor was never
freed by the same 30 mm pull-back on every attempt: each attempt now pulls further back."""
import unittest
from unittest.mock import Mock, patch

from ace import instance as instance_mod
from ace.instance import AceInstance


class TestLoadRetryRetract(unittest.TestCase):
    def test_pull_back_grows_with_each_attempt(self):
        inst = AceInstance.__new__(AceInstance)
        inst.instance_num = 0
        inst.SLOT_COUNT = 4
        inst.toolhead_load_retries = 4
        inst.transfer = None
        inst.load_retry_retract_length = 30.0
        inst.retract_speed = 50.0
        inst.gcode = Mock()
        inst.wait_ready = Mock()
        steps = Mock()
        inst._retract, inst._stop_feed = steps._retract, steps._stop_feed
        inst._feed_to_toolhead_with_extruder_assist = Mock(side_effect=ValueError("jammed"))
        for name in ("toolchange_load_length", "feed_speed", "extruder_feeding_length",
                     "extruder_feeding_speed"):
            setattr(inst, name, 1.0)
        with patch.dict(instance_mod.INSTANCE_MANAGERS, {0: Mock()}):
            with self.assertRaises(ValueError):
                inst._feed_filament_into_toolhead(3, check_pre_condition=False)
        self.assertEqual([c.args[1] for c in inst._retract.call_args_list],
                         [30.0, 60.0, 90.0, 120.0, 150.0])
        # the feed runs its whole length whatever stopped the load: stopped before each pull-back
        self.assertEqual([c[0] for c in steps.mock_calls], ["_stop_feed", "_retract"] * 5)


if __name__ == "__main__":
    unittest.main()
