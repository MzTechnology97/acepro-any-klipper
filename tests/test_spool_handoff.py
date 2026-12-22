"""SV08 spool handoff: an identical spool queued behind the tail of one that ran out."""
import unittest
from unittest.mock import Mock, patch

from ace.config import ACE_INSTANCES, SENSOR_RDM
from ace.instance import AceInstance
from ace.runout_monitor import RunoutMonitor
from ace.spool_handoff import (GEARS_PAST_SENSOR_MM, MAX_TOOLHEAD_GAP_MM, SUSPEND_MAX_MM,
                               TIGHT_JOINT_MARGIN_MM, SpoolHandoff, joint_step)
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

    def test_tight_joint_uses_the_configured_length_plus_margin(self):
        end = 630.0 + TIGHT_JOINT_MARGIN_MM + GEARS_PAST_SENSOR_MM
        self.assertIsNone(joint_step(state(), end - 1, True))
        self.assertEqual(joint_step(state(), end, True), "done")

    def test_late_gap_past_the_configured_length_is_still_the_joint(self):
        # 2026-12-15: 630 configured, the joint reached the toolhead sensor at ~713 mm
        h = state()
        self.assertIsNone(joint_step(h, 670.0, True))   # used to be "done" here
        joint_step(h, 713.0, False)
        joint_step(h, 720.0, True)
        self.assertEqual(h["sensor_at"], 713.0)
        self.assertEqual(joint_step(h, 720.0 + GEARS_PAST_SENSOR_MM, True), "done")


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
        handoff._extruded = Mock(return_value=0.0)
        handoff.reactor.monotonic = Mock(return_value=0.0)
        inst.feed_speed = 70.0
        return handoff, inst

    def test_gap_behind_the_tail_is_fed_shut_before_the_assist(self):
        handoff, inst = self.make()
        handoff._feed_attempt = Mock(return_value=True)
        handoff._extruded = Mock(side_effect=[200.0, 215.0, 216.0])   # the tail moves on
        inst._feed.side_effect = lambda slot, length, speed, callback: callback(response={"code": 0})  # as serial_manager calls it
        handoff._feed_to_rdm(0)
        self.assertEqual([c.args[1] for c in inst._feed.call_args_list], [210.0])
        inst._enable_feed_assist.assert_called_once_with(1)
        handoff.abort.assert_not_called()

    def test_small_gap_goes_straight_to_the_assist(self):
        handoff, inst = self.make()
        handoff._feed_attempt = Mock(return_value=True)
        handoff._extruded = Mock(return_value=10.0)
        handoff.resume_pin = Mock()
        handoff._feed_to_rdm(0)
        inst._feed.assert_not_called()
        inst._enable_feed_assist.assert_called_once_with(1)
        self.assertEqual(handoff.active["phase"], "assist")
        handoff.resume_pin.assert_not_called()   # _tick does it once the ACE assists

    def test_forbidden_feed_is_sent_again(self):
        handoff, inst = self.make()
        answers = iter([{"code": 0, "msg": "FORBIDDEN"}, {"code": 0, "msg": "success"}])
        inst._feed.side_effect = lambda slot, length, speed, callback: callback(response=next(answers))
        self.assertTrue(handoff._send_feed(handoff.active, 100))
        self.assertEqual(inst._feed.call_count, 2)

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


class TestAssistLostDuringHandoff(unittest.TestCase):
    """2026-12-16: the new spool's strand left the ACE input for 5 s and came back 20 ms
    after the ACE had stopped the assist. ace_current_index still named the empty spool,
    so the assist stayed off and the print paused."""

    def make(self, phase="assist", on_handoff=True):
        inst = AceInstance.__new__(AceInstance)
        inst.instance_num = 0
        inst._feed_assist_index = 0
        inst._feed_assist_restore_attempts = 0
        inst._feed_assist_topology_position = None
        inst._pending_feed_assist_restore = -1
        inst._device_status_seen = True
        inst._info = {"status": "ready"}
        inst._is_slot_empty = Mock(return_value=False)
        inst._manager_owns_assist_state = Mock(return_value=False)
        inst._manager_toolchange_in_progress = Mock(return_value=False)
        for name in ("capture_diagnostics", "_record_stat", "gcode", "serial_mgr", "protocol",
                     "wait_ready", "send_request", "reactor"):
            setattr(inst, name, Mock())
        inst.reactor.monotonic.return_value = 100.0
        manager = Mock()
        manager.state.get.side_effect = lambda k, d=None: 3 if k == "ace_current_index" else d
        handoff = SpoolHandoff(manager, True, 630.0)
        if on_handoff:
            handoff.active = {"inst": inst, "slot": 0, "phase": phase}
        manager.spool_handoff = handoff
        return inst, manager

    def drop(self, inst, manager):
        off = {"phase": "off", "last_stop_reason": "presence_absent"}
        with patch("ace.instance.INSTANCE_MANAGERS", {0: manager}), \
                patch("ace.instance.get_ace_instance_and_slot_for_tool", return_value=(inst, 3)):
            inst._reconcile_reported_feed_assist(0, off)
            inst._reconcile_reported_feed_assist(0, off)
            inst._maybe_restore_pending_feed_assist()

    def test_assist_restarts_on_the_incoming_spool(self):
        inst, manager = self.make()
        self.drop(inst, manager)
        inst.protocol.build_start_feed_assist_request.assert_called_once_with(0)
        inst.send_request.assert_called_once()

    def test_busy_ace_is_asked_again_without_waiting_in_the_reader(self):
        # 2026-12-17 and 12-22: wait_ready here blocked the serial reader 5 s, assist off, print paused
        inst, manager = self.make()
        inst._info = {"status": "busy"}
        self.drop(inst, manager)
        inst.wait_ready.assert_not_called()
        inst.send_request.assert_not_called()
        self.assertEqual((inst._pending_feed_assist_restore, inst._feed_assist_restore_attempts), (0, 0))
        inst._info = {"status": "ready"}
        with patch("ace.instance.INSTANCE_MANAGERS", {0: manager}), \
                patch("ace.instance.get_ace_instance_and_slot_for_tool", return_value=(inst, 3)):
            inst._maybe_restore_pending_feed_assist()
        inst.send_request.assert_called_once()

    def test_refilled_old_slot_does_not_take_the_assist_back(self):
        # ace_current_index (3) still names the spool that ran out
        inst, manager = self.make()
        manager.spool_handoff.active.update(inst_from=inst, slot_from=3)
        inst._pending_feed_assist_restore = 3
        with patch("ace.instance.INSTANCE_MANAGERS", {0: manager}), \
                patch("ace.instance.get_ace_instance_and_slot_for_tool", return_value=(inst, 3)):
            inst._maybe_restore_pending_feed_assist()
        inst.send_request.assert_not_called()
        self.assertEqual(inst._pending_feed_assist_restore, -1)

    def test_real_end_of_the_incoming_spool_is_not_pushed(self):
        inst, manager = self.make()
        inst._is_slot_empty.return_value = True
        self.drop(inst, manager)
        inst.send_request.assert_not_called()

    def test_without_a_handoff_the_other_slot_stays_off(self):
        inst, manager = self.make(on_handoff=False)
        self.drop(inst, manager)
        inst.send_request.assert_not_called()

    def test_handoff_stopped_before_the_restore_drops_it(self):
        inst, manager = self.make()
        inst._pending_feed_assist_restore = 0
        manager.spool_handoff.active = None
        with patch("ace.instance.INSTANCE_MANAGERS", {0: manager}), \
                patch("ace.instance.get_ace_instance_and_slot_for_tool", return_value=(inst, 3)):
            inst._maybe_restore_pending_feed_assist()
        inst.send_request.assert_not_called()
        self.assertEqual(inst._feed_assist_index, -1)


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



class TestAssistOffAfterPrint(unittest.TestCase):
    """An ended print frees the ACE: new spools preload, runtime settings apply."""

    def test_stops_the_assisted_slot_only(self):
        mon = RunoutMonitor.__new__(RunoutMonitor)
        mon.gcode = Mock()
        mon.reactor = Mock()
        mon.reactor.register_callback = lambda fn: fn(0.)
        busy, idle = Mock(instance_num=0, _feed_assist_index=2), Mock(instance_num=1, _feed_assist_index=-1)
        mon.manager = Mock(instances=[busy, idle])
        mon._release_feed_assist_after_print("cancelled")
        busy._send_feed_assist_stop.assert_called_once_with(2)
        idle._send_feed_assist_stop.assert_not_called()
        self.assertIn("print cancelled", mon.gcode.respond_info.call_args[0][0])


class TestAssistDuringHandoff(unittest.TestCase):
    """2026-12-22: PAUSE and RESUME name the current tool, still the empty slot 3. RESUME moved
    the assist there, slot 4 stood still and the 31 h print was lost."""

    def make(self, phase):
        old, new = Mock(), Mock()
        handoff = SpoolHandoff(Mock(), True, 630.0)
        handoff.active = {"from": 2, "to": 3, "inst_from": old, "slot_from": 2,
                          "inst": new, "slot": 3, "phase": phase}
        old.manager.spool_handoff = handoff
        return handoff, old, new

    def command(self, cmd, old):
        from ace import commands
        with patch.object(commands, "ace_get_instance_and_slot", return_value=(old, 2)):
            old.SLOT_COUNT = 4
            cmd(Mock())

    def test_resume_and_pause_reach_the_incoming_spool(self):
        from ace import commands
        handoff, old, new = self.make("assist")
        self.command(commands.cmd_ACE_ENABLE_FEED_ASSIST, old)
        self.command(commands.cmd_ACE_DISABLE_FEED_ASSIST, old)
        new._enable_feed_assist.assert_called_once_with(3)
        new._disable_feed_assist.assert_called_once_with(3)
        old._enable_feed_assist.assert_not_called()

    def test_no_assist_while_the_new_spool_is_still_fed(self):
        from ace import commands
        handoff, old, new = self.make("feed")
        self.command(commands.cmd_ACE_ENABLE_FEED_ASSIST, old)
        old._enable_feed_assist.assert_not_called()
        new._enable_feed_assist.assert_not_called()

    def test_other_slots_and_no_handoff_are_left_alone(self):
        handoff, old, new = self.make("assist")
        self.assertEqual(handoff.assist_target(old, 1), (old, 1))
        handoff.active = None
        self.assertEqual(handoff.assist_target(old, 2), (old, 2))

    def finish(self, index, pending=-1, fa=None):
        handoff, old, new = self.make("finish")
        new._feed_assist_index, new._pending_feed_assist_restore = index, pending
        new._info, new.ARMED_PHASES = {"feed_assist": fa}, AceInstance.ARMED_PHASES
        handoff._finish(0)
        return new

    def test_finish_believes_the_ace_not_the_driver(self):
        off = {"phase": "off", "active_slot": None}
        other = {"phase": "armed_wait_buffer", "active_slot": 2}
        on = {"phase": "armed_wait_buffer", "active_slot": 3}
        self.finish(3, fa=off)._enable_feed_assist.assert_called_once_with(3)
        self.finish(3, fa=other)._enable_feed_assist.assert_called_once_with(3)
        self.finish(3, fa=on)._enable_feed_assist.assert_not_called()

    def test_tangle_switch_waits_until_the_ace_really_assists(self):
        handoff, old, new = self.make("assist")
        handoff.active.update(e0=0.0, sensor_at=None, gap_from=None, arrived_at=0.0, rdm_to_toolhead=630.0)
        handoff._print_state = Mock(return_value="printing")
        handoff._extruded = Mock(return_value=100.0)
        handoff.manager.get_switch_state.return_value = True
        handoff.resume_pin = Mock()
        handoff._suspend = {"prev": 1}
        new.ARMED_PHASES = AceInstance.ARMED_PHASES
        new._info = {"feed_assist": {"phase": "arming", "active_slot": 3}}
        handoff._tick(0.0)
        handoff.resume_pin.assert_not_called()
        new._info = {"feed_assist": {"phase": "armed_wait_buffer", "active_slot": 3}}
        handoff._tick(0.0)
        handoff.resume_pin.assert_called_once()

    def test_resume_check_looks_at_the_incoming_spool(self):
        from ace.manager import AceManager
        handoff, old, new = self.make("assist")
        mgr = AceManager.__new__(AceManager)
        mgr.gcode, mgr.spool_handoff, mgr.toolchange_in_progress = Mock(), handoff, False
        mgr.state = Mock()
        mgr.state.get.side_effect = lambda k, d=None: "nozzle" if k == "ace_filament_pos" else d
        mgr.get_switch_state = Mock(return_value=True)
        new._get_current_feed_assist_index.return_value = 2
        with patch("ace.manager.get_ace_instance_and_slot_for_tool", return_value=(old, 2)):
            mgr.verify_feed_assist_for_tool(2)
            new._enable_feed_assist.assert_called_once_with(3)
            handoff.active["phase"] = "feed"
            self.assertFalse(mgr.verify_feed_assist_for_tool(2))
        old._enable_feed_assist.assert_not_called()

    def test_finish_turns_a_missing_assist_on(self):
        self.finish(2)._enable_feed_assist.assert_called_once_with(3)
        self.finish(3)._enable_feed_assist.assert_not_called()
        self.finish(-1, pending=3)._enable_feed_assist.assert_not_called()

    def test_tangle_switch_goes_off_at_the_start(self):
        # the input sensor of slot 3 never read empty: nothing had switched it off
        handoff, old, new = self.make("feed")
        handoff.active = None
        handoff.suspend_pin = "tangle_detect"
        handoff.reactor.monotonic.return_value = 0.0
        handoff._extruded = Mock(return_value=0.0)
        handoff._print_state = Mock(return_value="printing")
        handoff.printer.lookup_object.return_value.get_status.return_value = {"value": 1}
        handoff.manager.state.get.side_effect = lambda k, d=None: {
            "ace_current_index": 2, "ace_endless_spool_enabled": True}.get(k, d)
        handoff.manager.toolhead_paths = "shared"
        handoff.manager.endless_spool.find_exact_match.return_value = 3
        new.toolhead_load_retries = 4
        with patch("ace.spool_handoff.get_ace_instance_and_slot_for_tool",
                   side_effect=lambda t: {2: (old, 2), 3: (new, 3)}[t]):
            self.assertTrue(handoff.start(2))
        self.assertEqual(handoff.status()["pin_suspended"], "tangle_detect")


if __name__ == "__main__":
    unittest.main()


class TestSuspendPin(unittest.TestCase):
    """The ACE confirmed a spool end at its input: the Orbiter tangle switch is
    off until the next spool reaches the external sensor, and always comes back."""

    def make(self, pin_value=1.0, state="printing", current=1, endless=True):
        manager = Mock()
        manager.reactor = Mock()
        manager.reactor.monotonic.return_value = 0.0
        manager.reactor.NEVER = 9e99
        manager.reactor.register_callback = lambda cb, *a: cb(0.0)
        manager.state.get = lambda k, d=None: {
            "ace_current_index": current, "ace_endless_spool_enabled": endless}.get(k, d)
        pin = Mock()
        pin.get_status.return_value = {"value": pin_value}
        manager.printer.lookup_object = lambda name, default=None: (
            pin if name == "output_pin tangle_detect" else default)
        handoff = SpoolHandoff(manager, True, 630.0, "tangle_detect")
        handoff._print_state = Mock(return_value=state)
        handoff._extruded = Mock(return_value=100.0)
        self.inst = Mock()
        self.inst._info = {"input_presence": [1, 0, 0, 1]}
        return handoff, manager

    def pins(self, manager):
        return [c.args[0] for c in manager.gcode.run_script.call_args_list]

    def test_off_on_loss_back_when_the_new_spool_reaches_the_sensor(self):
        handoff, manager = self.make()
        self.assertTrue(handoff.on_input_loss(1, self.inst, 1))
        self.assertEqual(self.pins(manager), ["SET_PIN PIN=tangle_detect VALUE=0"])
        self.assertEqual(handoff.status()["pin_suspended"], "tangle_detect")
        # the tail is on its way: still off
        handoff._extruded.return_value = 900.0
        self.assertNotEqual(handoff._suspend_tick(1.0), manager.reactor.NEVER)
        handoff.resume_pin("T0 reached the external sensor")
        self.assertEqual(self.pins(manager)[-1], "SET_PIN PIN=tangle_detect VALUE=1")
        self.assertEqual(handoff.status()["pin_suspended"], "")

    def test_left_alone(self):
        for kw in ({"pin_value": 0.0}, {"state": "paused"}, {"current": 0}, {"endless": False}):
            handoff, manager = self.make(**kw)
            self.assertFalse(handoff.on_input_loss(1, self.inst, 1), kw)
            manager.gcode.run_script.assert_not_called()

    def test_back_on_print_end_false_loss_or_too_far(self):
        cases = (
            ({"state": "cancelled"}, None, None),
            ({"state": "paused"}, None, None),                  # no handoff: user takes over
            ({}, [1, 1, 0, 1], None),                           # filament at the input again
            ({}, None, 100.0 + SUSPEND_MAX_MM + 1),             # tail never got to the sensor
        )
        for kw, presence, extruded in cases:
            handoff, manager = self.make()
            handoff.on_input_loss(1, self.inst, 1)
            if kw:
                handoff._print_state.return_value = kw["state"]
            if presence:
                self.inst._info["input_presence"] = presence
            if extruded:
                handoff._extruded.return_value = extruded
            self.assertEqual(handoff._suspend_tick(1.0), manager.reactor.NEVER, kw)
            self.assertEqual(self.pins(manager)[-1], "SET_PIN PIN=tangle_detect VALUE=1", kw)

    def test_handoff_abort_puts_it_back(self):
        handoff, manager = self.make()
        handoff.on_input_loss(1, self.inst, 1)
        handoff.active = {"from": 1, "to": 0, "inst": self.inst, "slot": 0, "phase": "feed"}
        manager.capture_ace_diagnostics = None
        handoff.abort("test")
        self.assertEqual(self.pins(manager)[-1], "SET_PIN PIN=tangle_detect VALUE=1")
