"""SV08: after the extruder grips on a load, the ACE pushes alone to fill its buffer, so a
pull-back right after the load empties the buffer spring instead of tripping the Orbiter
tangle switch (2026-12-01)."""
import unittest
from unittest.mock import Mock, patch

from ace import instance as instance_mod
from ace.instance import AceInstance


def load(preload):
    inst = AceInstance.__new__(AceInstance)
    inst.instance_num = 0
    inst.timeout_multiplier = 2
    inst.extruder_feeding_length = 80.0
    inst.load_buffer_preload_length = preload
    inst.gcode = Mock()
    manager = Mock()
    manager.get_switch_state = Mock(return_value=True)        # toolhead sensor already triggered
    steps = Mock()
    for name in ("_disable_feed_assist", "execute_feed_with_retries", "dwell", "_extruder_move",
                 "_stop_feed", "wait_ready", "_enable_feed_assist"):
        setattr(inst, name, getattr(steps, name))
    inst._change_feed_speed = Mock(return_value=True)
    with patch.dict(instance_mod.INSTANCE_MANAGERS, {0: manager}):
        inst._feed_to_toolhead_with_extruder_assist(1, 1700.0, 30.0, 80.0, 10.0)
    return steps.mock_calls


def names(calls):
    return [c[0] for c in calls]


class TestBufferPreload(unittest.TestCase):
    def test_ace_pushes_alone_before_the_extruder_takes_over(self):
        # live 2026-12-01: the tangle switch tripped 3 s into the 80 mm extruder move
        calls = load(20.0)
        n = names(calls)
        i = n.index("_extruder_move")
        self.assertEqual(n[i - 1], "dwell")
        self.assertEqual(calls[i - 1][1], (2.0,))                # 20 mm at 10 mm/s
        self.assertEqual(n[i + 1], "_stop_feed")

    def test_off_by_default(self):
        calls = load(0.0)
        i = names(calls).index("_extruder_move")
        self.assertEqual(calls[i - 1][1], (), "only the speed-change pause (delay=0.2) before the move")


if __name__ == "__main__":
    unittest.main()
