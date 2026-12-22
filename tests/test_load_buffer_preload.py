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
                 "_stop_feed", "wait_ready", "_enable_feed_assist", "_await_feed_assist_armed"):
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


class TestApproachSlowdown(unittest.TestCase):
    """live 2026-12-21: at 70 mm/s the tip reached the still Orbiter before the slowdown and
    the ACE ground against it. The slowdown now comes 60 mm early, timed from the external sensor."""

    def run_load(self, approach, rdm_at=1.0, path=630.0):
        clock = [0.0]
        inst = AceInstance.__new__(AceInstance)
        inst.instance_num = 0
        inst.timeout_multiplier = 2
        inst.load_buffer_preload_length = 0.0
        inst.extruder_feeding_length = 80.0
        inst.load_approach_length = approach
        inst.load_rdm_to_toolhead = path
        inst._info = {}
        inst.gcode = Mock()
        inst._get_slot_feed_error = Mock(return_value=None)
        speeds = []
        inst._change_feed_speed = Mock(side_effect=lambda slot, s: speeds.append((clock[0], s)) or True)
        steps = Mock()
        for name in ("_disable_feed_assist", "execute_feed_with_retries", "_extruder_move", "_stop_feed",
                     "wait_ready", "_enable_feed_assist", "_await_feed_assist_armed"):
            setattr(inst, name, getattr(steps, name))

        def dwell(delay=0.1):
            clock[0] += delay
        inst.dwell = dwell
        fast_mm = path - approach

        def sensor(name):
            t = clock[0]
            if name == instance_mod.SENSOR_RDM:
                return t >= rdm_at
            slowed = next((at for at, s in speeds if s == 10.0), None)
            at_sensor = rdm_at + path / 70.0 if slowed is None else slowed + approach / 10.0
            return t >= at_sensor
        manager = Mock()
        manager.has_rdm_sensor = Mock(return_value=True)
        manager.get_switch_state = Mock(side_effect=sensor)
        with patch.dict(instance_mod.INSTANCE_MANAGERS, {0: manager}), \
                patch.object(instance_mod.time, "time", side_effect=lambda: clock[0]):
            inst._feed_to_toolhead_with_extruder_assist(1, 1700.0, 70.0, 80.0, 10.0)
        said = " ".join(c[0][0] for c in inst.gcode.respond_info.call_args_list)
        return speeds, said, fast_mm

    def test_slows_down_before_the_toolhead_sensor(self):
        speeds, said, fast_mm = self.run_load(60.0)
        first_at, first_speed = speeds[0]
        self.assertEqual(first_speed, 10.0)
        self.assertAlmostEqual(first_at, 1.0 + fast_mm / 70.0, delta=0.25)  # 0.1 s polls: ~14 mm late at most
        self.assertIn("60 mm before the toolhead sensor", said)
        self.assertRegex(said, r"about (6[23]\d) mm \(6\.\d s slow\)")

    def test_tip_already_past_the_external_sensor_is_not_timed(self):
        # a retry pulls back less than the way to the external sensor
        speeds, said, _ = self.run_load(60.0, rdm_at=0.0)
        self.assertNotIn("before the toolhead sensor", said)

    def test_feed_is_stopped_before_the_assist_takes_over(self):
        inst = AceInstance.__new__(AceInstance)
        inst.instance_num = 0
        inst.timeout_multiplier = 0
        inst._info = {}
        inst.gcode = Mock()
        inst._get_slot_feed_error = Mock(return_value=None)
        steps = Mock()
        for name in ("_disable_feed_assist", "execute_feed_with_retries", "_stop_feed", "dwell"):
            setattr(inst, name, getattr(steps, name))
        inst._enable_feed_assist = Mock(side_effect=TimeoutError)
        manager = Mock()
        manager.get_switch_state = Mock(return_value=False)
        with patch.dict(instance_mod.INSTANCE_MANAGERS, {0: manager}):
            with self.assertRaises(TimeoutError):
                inst._feed_to_toolhead_with_extruder_assist(1, 1700.0, 70.0, 80.0, 10.0)
        self.assertEqual(steps.mock_calls[-1][0], "_stop_feed")

    def test_off_keeps_full_speed_to_the_sensor(self):
        speeds, said, _ = self.run_load(0.0)
        self.assertAlmostEqual(speeds[0][0], 1.0 + 630.0 / 70.0, delta=0.15)  # only after the sensor
        self.assertNotIn("before the toolhead sensor", said)


class TestAwaitArmed(unittest.TestCase):
    """live 2026-12-01: the Orbiter tangle switch tripped while the extruder pulled the
    sensor -> nozzle stretch alone, the ACE assist accepted but not armed yet."""

    def inst(self, phases):
        inst = AceInstance.__new__(AceInstance)
        inst.instance_num = 0
        inst.gcode = Mock()
        seq = iter(phases)
        inst._info = {"feed_assist": {"phase": next(seq), "armed": False}}

        def dwell(_s):
            inst._info = {"feed_assist": {"phase": next(seq, "arming"), "armed": False}}
        inst.dwell = dwell
        return inst

    def test_waits_until_armed(self):
        inst = self.inst(["off", "arming", "arming", "armed_wait_buffer"])
        self.assertTrue(inst._await_feed_assist_armed(1))
        self.assertEqual(inst._info["feed_assist"]["phase"], "armed_wait_buffer")

    def test_old_firmware_does_not_wait(self):
        inst = self.inst(["off"])
        inst._info = {}
        self.assertTrue(inst._await_feed_assist_armed(1))

    def test_gives_up_after_the_timeout(self):
        inst = self.inst(["arming"])
        with patch.object(instance_mod.time, "time", side_effect=[0.0, 0.0, 20.0]):
            self.assertFalse(inst._await_feed_assist_armed(1, timeout_s=15.0))
        self.assertIn("not armed", inst.gcode.respond_info.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
