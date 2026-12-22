"""SV08: ACE1 feed assist watchdog - feed_assist_count must grow while the extruder pulls."""
import unittest
from unittest.mock import Mock, patch

from ace.instance import AceInstance


def make(state="printing"):
    inst = AceInstance.__new__(AceInstance)
    inst.instance_num = 0
    inst._feed_assist_index = 0
    inst._pending_feed_assist_restore = -1
    inst._feed_assist_restore_attempts = 5
    inst._info = {"feed_assist_count": 10}
    inst._is_slot_empty = Mock(return_value=False)
    inst._manager_toolchange_in_progress = Mock(return_value=False)
    inst.gcode = Mock()
    inst.reactor = Mock()
    inst.e_pos = 0.0
    extruder = Mock()
    extruder.find_past_position = lambda t: inst.e_pos
    toolhead = Mock()
    toolhead.get_extruder = Mock(return_value=extruder)
    print_stats = Mock()
    print_stats.get_status = Mock(return_value={"state": state})
    inst.printer = Mock()
    inst.printer.lookup_object = lambda name: {
        "print_stats": print_stats, "toolhead": toolhead, "mcu": Mock()}[name]
    return inst


class TestAce1Watchdog(unittest.TestCase):
    def test_stalled_count_queues_restore(self):
        inst = make()
        inst._reconcile_ace1_feed_assist()      # baseline
        inst.e_pos = 299.0
        inst._reconcile_ace1_feed_assist()
        self.assertEqual(inst._pending_feed_assist_restore, -1)
        inst.e_pos = 301.0
        inst._reconcile_ace1_feed_assist()
        self.assertEqual(inst._pending_feed_assist_restore, 0)
        self.assertEqual(inst._feed_assist_restore_attempts, 0)

    def test_growing_count_is_fine(self):
        inst = make()
        inst._reconcile_ace1_feed_assist()
        for step in range(1, 8):
            inst.e_pos = step * 100.0
            inst._info["feed_assist_count"] += 1
            inst._reconcile_ace1_feed_assist()
        self.assertEqual(inst._pending_feed_assist_restore, -1)

    def test_not_printing_resets(self):
        inst = make(state="paused")
        inst._reconcile_ace1_feed_assist()
        inst.e_pos = 1000.0
        inst._reconcile_ace1_feed_assist()
        self.assertEqual(inst._pending_feed_assist_restore, -1)
        self.assertIsNone(inst._ace1_fa_base)


class TestFilamentStall(unittest.TestCase):
    """OpenACE: assist armed but no push while the extruder pushes -> pause."""

    def make_openace(self, phase="armed_wait_buffer"):
        inst = make()
        inst._info["feed_assist"] = {"phase": phase, "last_stop_reason": "none"}
        inst._reconcile_reported_feed_assist = Mock()
        inst._pause_filament_stalled = Mock()
        return inst

    def test_stalled_filament_pauses(self):
        inst = self.make_openace()
        with patch("ace.instance.INSTANCE_MANAGERS", {}):
            inst._reconcile_ace1_feed_assist()      # baseline
            inst.e_pos = 149.0
            inst._reconcile_ace1_feed_assist()
            inst._pause_filament_stalled.assert_not_called()
            inst.e_pos = 151.0
            inst._reconcile_ace1_feed_assist()
        inst._pause_filament_stalled.assert_called_once()
        self.assertEqual(inst._pending_feed_assist_restore, -1)

    def test_pushes_keep_it_running(self):
        inst = self.make_openace()
        with patch("ace.instance.INSTANCE_MANAGERS", {}):
            inst._reconcile_ace1_feed_assist()
            for step in range(1, 20):
                inst.e_pos = step * 100.0
                inst._info["feed_assist_count"] += 1
                inst._reconcile_ace1_feed_assist()
        inst._pause_filament_stalled.assert_not_called()

    def test_assist_off_is_not_a_stall(self):
        inst = self.make_openace(phase="off")
        with patch("ace.instance.INSTANCE_MANAGERS", {}):
            inst._reconcile_ace1_feed_assist()
            inst.e_pos = 1000.0
            inst._reconcile_ace1_feed_assist()
        inst._pause_filament_stalled.assert_not_called()

    def test_spool_handoff_suspends_the_check(self):
        inst = self.make_openace()
        manager = Mock()
        manager.spool_handoff.is_active = Mock(return_value=True)
        with patch("ace.instance.INSTANCE_MANAGERS", {0: manager}):
            inst._reconcile_ace1_feed_assist()
            inst.e_pos = 1000.0
            inst._reconcile_ace1_feed_assist()
        inst._pause_filament_stalled.assert_not_called()


class TestStartReply(unittest.TestCase):
    """ACE1 answers start_feed_assist with code 0 even when it refuses."""

    def make(self, ace2=False):
        inst = AceInstance.__new__(AceInstance)
        inst.instance_num = 0
        inst._feed_assist_index = -1
        inst._pending_feed_assist_restore = -1
        inst._feed_assist_restore_attempts = 3
        inst.protocol = Mock()
        inst.protocol.feed_assist_causes_busy = Mock(return_value=ace2)
        inst.gcode = Mock()
        inst.serial_mgr = Mock()
        inst.reactor = Mock()
        inst.wait_ready = Mock()
        inst.sent = []
        inst.send_request = lambda request, callback: inst.sent.append(callback)
        return inst

    def test_accepted_only_on_success(self):
        inst = self.make()
        ok = inst._feed_assist_start_accepted
        self.assertTrue(ok({"code": 0, "msg": "success"}))
        self.assertFalse(ok({"code": 0, "msg": "FORBIDDEN"}))
        self.assertFalse(ok({"code": 0, "msg": "empty"}))   # real reply, empty slot
        self.assertFalse(ok({"code": 0, "msg": ""}))
        self.assertFalse(ok({"code": 1, "msg": "success"}))
        self.assertFalse(ok(None))
        self.assertTrue(self.make(ace2=True)._feed_assist_start_accepted({"code": 0, "msg": ""}))

    def test_refused_start_queues_a_retry(self):
        inst = self.make()
        with patch.object(AceInstance, "state", new=Mock()):
            inst._enable_feed_assist(0)
            self.assertEqual(inst._feed_assist_index, 0)
            inst.sent[0]({"code": 0, "msg": "FORBIDDEN"})
        self.assertEqual(inst._feed_assist_index, -1)
        self.assertEqual(inst._pending_feed_assist_restore, 0)
        self.assertEqual(inst._feed_assist_restore_attempts, 0)

    def test_accepted_start_is_kept(self):
        inst = self.make()
        with patch.object(AceInstance, "state", new=Mock()):
            inst._enable_feed_assist(2)
            inst.sent[0]({"code": 0, "msg": "success"})
        self.assertEqual(inst._feed_assist_index, 2)
        self.assertEqual(inst._pending_feed_assist_restore, -1)


if __name__ == "__main__":
    unittest.main()


class TestRestoreWaitsForRuntimeSettings(unittest.TestCase):
    """Outside a print the reconnect restore waits for apply_runtime_settings:
    the ACE refuses runtime settings while assist owns the unit."""

    def test_hold_defers_then_releases(self):
        inst = make(state="standby")
        inst._pending_feed_assist_restore = 3
        inst._manager_owns_assist_state = Mock(return_value=False)
        inst.reactor.monotonic = Mock(return_value=100.0)
        inst._runtime_apply_until = 120.0
        inst._maybe_restore_pending_feed_assist()
        self.assertEqual(inst._pending_feed_assist_restore, 3)   # still queued
        inst._runtime_apply_until = 0.                           # settings applied
        inst._is_slot_empty = Mock(return_value=True)            # stop right after the hold check
        inst._device_status_seen = True
        inst._maybe_restore_pending_feed_assist()
        self.assertEqual(inst._pending_feed_assist_restore, -1)  # restore went ahead


class TestRuntimeSettingsPauseAssist(unittest.TestCase):
    """The ACE refuses runtime settings while it assists the loaded slot: outside
    a print the driver stops assist once, writes again and queues the restore."""

    def _run(self, state, attempt=0):
        inst = make(state=state)
        inst._feed_assist_index = 3
        inst._is_printing_or_paused = Mock(return_value=state in ("printing", "paused"))
        inst.runtime_setting = lambda name: {"preload_mm": 600, "auto_preload_mode": 0}.get(name, -1)
        inst.serial_mgr = Mock(device_info={})
        inst._send_feed_assist_stop = Mock(return_value=True)
        inst.reactor.monotonic = Mock(return_value=50.0)
        diag = Mock()
        diag.runtime_config = lambda writes, cb: cb([f"{n}={v}: busy (feed assist owns the unit, feed assist active)"
                                                     for n, v in writes])
        inst._assist_diag = diag
        with patch("ace.assist_diag.runtime_keys", return_value={"preload_mm": 0, "auto_preload_mode": 0}), \
                patch("ace.assist_diag.preload_mode_supported", return_value=True):
            inst.apply_runtime_settings(attempt)
        return inst

    def test_standby_pauses_assist_and_retries(self):
        inst = self._run("standby")
        inst._send_feed_assist_stop.assert_called_once_with(3)
        self.assertEqual(inst._pending_feed_assist_restore, 3)
        self.assertGreater(inst._runtime_apply_until, 50.0)
        inst.reactor.register_callback.assert_called_once()

    def test_printing_never_touches_assist(self):
        inst = self._run("printing")
        inst._send_feed_assist_stop.assert_not_called()
        self.assertEqual(inst._pending_feed_assist_restore, -1)

    def test_retry_does_not_pause_again(self):
        inst = self._run("standby", attempt=1)
        inst._send_feed_assist_stop.assert_not_called()


class TestSettingsBeforeAssistInAPrint(unittest.TestCase):
    """2026-12-22: after an ACE reset in a print the assist came first, the ACE refused the
    settings and the print ran on the stock 13 mm rewind."""

    def test_restore_is_held_until_the_settings_are_written(self):
        inst = make(state="printing")
        inst.feed_assist_active_after_ace_connect = True
        inst._feed_assist_index = 3
        inst._info = {"status": "ready"}                         # from before the reset
        inst._is_printing_or_paused = Mock(return_value=True)
        manager = Mock()
        manager.state.get.return_value = 3
        inst.serial_mgr = Mock(device_info={})
        inst.reactor.monotonic = Mock(return_value=50.0)
        inst.apply_runtime_settings = Mock()
        with patch("ace.instance.INSTANCE_MANAGERS", {0: manager}), \
                patch("ace.instance.get_ace_instance_and_slot_for_tool", return_value=(inst, 3)):
            inst._on_ace_connect()
        self.assertEqual(inst._runtime_apply_until, 50.0 + inst.RUNTIME_PRINT_HOLD_S)
        apply, at = inst.reactor.register_callback.call_args_list[0].args
        self.assertEqual(at, 51.0)
        inst.serial_mgr.device_info = {"fa_runtime_config": 1}
        apply(51.0)                                              # no status since the reset
        inst._info = {"status": "busy"}
        apply(51.25)                                             # still homing
        inst.apply_runtime_settings.assert_not_called()
        inst._info = {"status": "ready"}
        apply(51.5)
        inst.apply_runtime_settings.assert_called_once_with()
        later, at = inst.reactor.register_callback.call_args_list[1].args
        self.assertEqual(at, 55.0)
        inst.capture_diagnostics = Mock()
        later(55.0)                                              # not written a second time
        inst.apply_runtime_settings.assert_called_once_with()

    def test_held_restore_sends_nothing(self):
        inst = make(state="printing")
        inst._pending_feed_assist_restore = 3
        inst._info = {"status": "ready"}
        inst._manager_owns_assist_state = Mock(return_value=False)
        inst.send_request = Mock()
        inst.reactor.monotonic = Mock(return_value=50.0)
        inst._runtime_apply_until = 56.0
        with patch("ace.instance.INSTANCE_MANAGERS", {}):
            inst._maybe_restore_pending_feed_assist()
        inst.send_request.assert_not_called()
        self.assertEqual(inst._pending_feed_assist_restore, 3)

    def refused(self, now, why="ACE busy, selector not in position", status="ready"):
        inst = make(state="printing")
        inst._info = {"status": status}
        inst._runtime_apply_latest = 90.0
        inst._is_printing_or_paused = Mock(return_value=True)
        inst._runtime_apply_until = 56.0
        inst.runtime_setting = lambda name: {"host_stop_rewind_mm": 0}.get(name, -1)
        inst.serial_mgr = Mock(device_info={})
        inst.reactor.monotonic = Mock(return_value=now)
        inst._assist_diag = Mock()
        inst._assist_diag.runtime_config = lambda writes, cb: cb([f"{n}={v}: busy ({why})" for n, v in writes])
        with patch("ace.assist_diag.runtime_keys", return_value={"host_stop_rewind_mm": 0}):
            inst.apply_runtime_settings()
        return inst

    def test_refusal_while_homing_is_repeated_and_keeps_the_hold(self):
        inst = self.refused(52.0)
        self.assertEqual(inst.reactor.register_callback.call_args.args[1], 52.5)
        self.assertEqual(inst._runtime_apply_until, 56.0)

    def test_long_homing_extends_the_hold_up_to_a_limit(self):
        inst = self.refused(58.0, status="busy")
        inst.reactor.register_callback.assert_called_once()
        self.assertEqual(inst._runtime_apply_until, 59.0)
        inst = self.refused(91.0, status="busy")
        inst.reactor.register_callback.assert_not_called()
        self.assertEqual(inst._runtime_apply_until, 0.)

    def test_the_hold_ends(self):
        for now, why in ((56.5, "ACE busy"), (52.0, "feed assist owns the unit")):
            inst = self.refused(now, why)
            inst.reactor.register_callback.assert_not_called()
            self.assertEqual(inst._runtime_apply_until, 0.)


class TestRuntimeSettingsPauseAfterHostRestart(TestRuntimeSettingsPauseAssist):
    """After a host restart the driver's index is -1 while the ACE still assists
    the slot queued for restore: that slot is the one paused."""

    def test_uses_pending_restore_slot(self):
        inst = make(state="standby")
        inst._feed_assist_index = -1
        inst._pending_feed_assist_restore = 3
        inst._is_printing_or_paused = Mock(return_value=False)
        inst.runtime_setting = lambda name: {"preload_mm": 600, "auto_preload_mode": 0}.get(name, -1)
        inst.serial_mgr = Mock(device_info={})
        inst._send_feed_assist_stop = Mock(return_value=True)
        inst.reactor.monotonic = Mock(return_value=50.0)
        diag = Mock()
        diag.runtime_config = lambda writes, cb: cb([f"{n}={v}: busy (feed assist owns the unit)" for n, v in writes])
        inst._assist_diag = diag
        with patch("ace.assist_diag.runtime_keys", return_value={"preload_mm": 0, "auto_preload_mode": 0}), \
                patch("ace.assist_diag.preload_mode_supported", return_value=True):
            inst.apply_runtime_settings()
        inst._send_feed_assist_stop.assert_called_once_with(3)
        self.assertEqual(inst._pending_feed_assist_restore, 3)


class TestRestoreWaitsForRfidScan(unittest.TestCase):
    def test_scan_defers_restore(self):
        inst = make(state="standby")
        inst._pending_feed_assist_restore = 3
        inst._manager_owns_assist_state = Mock(return_value=False)
        inst.reactor.monotonic = Mock(return_value=100.0)
        inst._rfid_job_token = object()
        inst._maybe_restore_pending_feed_assist()
        self.assertEqual(inst._pending_feed_assist_restore, 3)
