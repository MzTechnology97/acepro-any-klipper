"""SV08: reactions to what OpenACE firmware reports (assist phase, input loss, runtime settings)."""
import unittest
from unittest.mock import Mock, patch

from ace.assist_diag import AssistDiagnostics
from ace.instance import AceInstance

OFF = {"requested_slot": None, "active_slot": None, "armed": False, "phase": "off"}


def make():
    inst = AceInstance.__new__(AceInstance)
    inst.instance_num = 0
    inst._feed_assist_index = 1
    inst._pending_feed_assist_restore = -1
    inst._feed_assist_restore_attempts = 5
    inst._info = {"feed_assist": dict(OFF, phase="armed_wait_buffer", last_stop_reason="none")}
    inst._is_slot_empty = Mock(return_value=False)
    inst._manager_toolchange_in_progress = Mock(return_value=False)
    inst.capture_diagnostics = Mock()
    inst._record_stat = Mock()
    inst.gcode = Mock()
    inst.reactor = Mock()
    inst.reactor.monotonic = Mock(return_value=100.0)
    return inst


def beat(inst, n=1):
    for _ in range(n):
        inst._reconcile_ace1_feed_assist()


class TestReportedAssist(unittest.TestCase):
    def drop(self, inst, reason):
        inst._info["feed_assist"] = dict(OFF, last_stop_reason=reason)

    def test_host_silence_is_restored_once(self):
        inst = make()
        beat(inst)
        self.drop(inst, "host_silence")
        beat(inst)                                   # one sample is not enough
        self.assertEqual(inst._pending_feed_assist_restore, -1)
        beat(inst)
        self.assertEqual(inst._pending_feed_assist_restore, 1)
        inst._record_stat.assert_called_with("assist_drops")
        inst._pending_feed_assist_restore = -1       # the restore failed for good
        beat(inst, 5)
        self.assertEqual(inst._pending_feed_assist_restore, -1)   # no loop

    def test_input_loss_is_not_restored(self):
        inst = make()
        self.drop(inst, "presence_absent")
        beat(inst, 3)
        self.assertEqual(inst._pending_feed_assist_restore, -1)
        self.assertIn("lost the filament", inst.gcode.respond_info.call_args[0][0])

    def test_stale_reason_right_after_enable_is_not_a_drop(self):
        inst = make()
        inst._fa_enabled_at = 100.0                  # T1 just enabled after T0's spool end
        self.drop(inst, "presence_absent")
        beat(inst, 3)
        inst.gcode.respond_info.assert_not_called()
        inst._record_stat.assert_not_called()
        inst.reactor.monotonic.return_value = 116.0  # never armed: then it is a drop
        beat(inst, 2)
        inst._record_stat.assert_called_with("assist_drops")

    def test_drop_after_arming_counts_at_once(self):
        inst = make()
        inst._fa_enabled_at = 100.0
        beat(inst)                                   # seen armed
        self.drop(inst, "host_silence")
        beat(inst, 2)
        self.assertEqual(inst._pending_feed_assist_restore, 1)

    def test_toolchange_is_left_alone(self):
        inst = make()
        inst._manager_toolchange_in_progress.return_value = True
        self.drop(inst, "host_stop_requested")
        beat(inst, 3)
        self.assertEqual(inst._pending_feed_assist_restore, -1)

    def test_three_drops_in_two_minutes_stop_restoring(self):
        inst = make()
        for i in range(4):
            inst._pending_feed_assist_restore = -1
            inst._info["feed_assist"] = dict(OFF, phase="commanded_push", last_stop_reason="none")
            beat(inst)                               # assist came back
            self.drop(inst, "communication_not_ready")
            beat(inst, 2)
            self.assertEqual(inst._pending_feed_assist_restore, 1 if i < 3 else -1)
        inst.reactor.monotonic.return_value = 300.0  # later on it may restore again
        inst._info["feed_assist"]["phase"] = "commanded_push"
        beat(inst)
        self.drop(inst, "communication_not_ready")
        beat(inst, 2)
        self.assertEqual(inst._pending_feed_assist_restore, 1)


class TestInputLoss(unittest.TestCase):
    def test_only_new_losses_are_reported(self):
        inst = make()
        inst._info = {"last_input_loss": {"slot": 2, "tick": 4200}}
        inst._check_input_loss()                     # history at connect
        inst._check_input_loss()
        inst._record_stat.assert_not_called()
        inst._info = {"last_input_loss": {"slot": 1, "tick": 9000}}
        inst._check_input_loss()
        inst._record_stat.assert_called_once_with("input_losses")
        self.assertIn("T1", inst.gcode.respond_info.call_args[0][0])
        inst._info = {}                              # long reply without the field
        inst._check_input_loss()
        inst._info = {"last_input_loss": {"slot": 1, "tick": 9000}}
        inst._check_input_loss()
        self.assertEqual(inst._record_stat.call_count, 1)


class TestRuntimeKeys(unittest.TestCase):
    def test_host_stop_rewind_only_with_unwind1a(self):
        from ace.assist_diag import runtime_keys
        self.assertNotIn("host_stop_rewind_mm", runtime_keys({"fa_runtime_config": 1}))
        keys = runtime_keys({"fa_runtime_config": 1, "fa_host_stop_rewind": 1})
        self.assertEqual(keys["host_stop_rewind_mm"], (5, 13, 0, 13))
        self.assertIn("assist_speed", keys)
        self.assertNotIn("auto_preload_mode", keys)
        keys = runtime_keys({"fa_runtime_config": 1, "fa_auto_preload_mode": 1})
        self.assertEqual(keys["auto_preload_mode"], (6, 1, 0, 3))
        self.assertNotIn("input_loss_rewind_mm", keys)

    def test_preloadmode2a_keys(self):
        from ace.assist_diag import preload_mode_supported, runtime_keys
        keys = runtime_keys({"fa_runtime_config": 1, "fa_input_loss_rewind": 1})
        self.assertEqual(keys["input_loss_rewind_mm"], (7, 0, 0, 13))
        self.assertFalse(preload_mode_supported(3, {"fa_auto_preload_mode": 1}))
        self.assertTrue(preload_mode_supported(3, {"fa_preload_insert_only": 1}))
        self.assertTrue(preload_mode_supported(2, {}))

    def test_rfid_spi_speed_only_with_reader_build(self):
        from ace.assist_diag import runtime_keys
        self.assertNotIn("rfid_spi_speed", runtime_keys({"fa_rfid_listen": 3}))   # pre-sweep build
        self.assertNotIn("rfid_spi_speed", runtime_keys({}))
        self.assertEqual(runtime_keys({"fa_rfid_listen": 15})["rfid_spi_speed"], (20, 0, 0, 6))
        self.assertIn("rfid_spi_speed", runtime_keys({"fa_rfid_spi_steps": 7}))   # uidmove build


class TestApplyAtConnect(unittest.TestCase):
    """unwind1a host_stop_rewind_mm lives in the ACE's RAM: the driver writes it again."""

    def inst(self, value, info, preload=-1, preload_mm=-1):
        inst = AceInstance.__new__(AceInstance)
        inst.instance_num = 0
        inst.gcode = Mock()
        inst.runtime_host_stop_rewind_mm = value
        inst.runtime_auto_preload_mode = preload
        inst.runtime_preload_mm = preload_mm
        inst.serial_mgr = Mock(device_info=info)
        inst._assist_diag = Mock()
        return inst

    def test_written_when_configured(self):
        inst = self.inst(3, {"fa_host_stop_rewind": 1})
        self.assertTrue(inst.apply_runtime_settings())
        self.assertEqual(inst._assist_diag.runtime_config.call_args[0][0], [("host_stop_rewind_mm", 3)])

    def test_cdc_tx_written_when_configured(self):
        inst = self.inst(-1, {})
        inst.runtime_cdc_tx = 1
        self.assertTrue(inst.apply_runtime_settings())
        self.assertEqual(inst._assist_diag.runtime_config.call_args[0][0], [("cdc_tx", 1)])

    def test_preload_mode_written_with_preloadmode1a(self):
        inst = self.inst(3, {"fa_host_stop_rewind": 1, "fa_auto_preload_mode": 1}, preload=0)
        self.assertTrue(inst.apply_runtime_settings())
        self.assertEqual(inst._assist_diag.runtime_config.call_args[0][0],
                         [("host_stop_rewind_mm", 3), ("auto_preload_mode", 0)])
        inst = self.inst(3, {"fa_host_stop_rewind": 1}, preload=0)   # unwind1a: no key 6
        inst.apply_runtime_settings()
        self.assertEqual(inst._assist_diag.runtime_config.call_args[0][0], [("host_stop_rewind_mm", 3)])

    def test_preload_mode_on_only_after_the_length(self):
        inst = self.inst(3, {"fa_host_stop_rewind": 1, "fa_auto_preload_mode": 1}, preload=2, preload_mm=350)
        inst.reactor = Mock()
        inst.reactor.monotonic.return_value = 0.0
        sent = []
        inst._assist_diag.runtime_config = lambda writes, done: sent.append((writes, done))
        inst.apply_runtime_settings()
        self.assertEqual(sent[0][0], [("auto_preload_mode", 0), ("preload_mm", 350), ("host_stop_rewind_mm", 3)])
        # insertion pending: the length is refused, preload stays off and a retry is scheduled
        sent[0][1](["auto_preload_mode=0: ok", "preload_mm=350: busy (insertion pending)",
                    "host_stop_rewind_mm=3: busy (insertion pending)"])
        self.assertEqual(len(sent), 1)
        inst.reactor.register_callback.assert_called_once()
        self.assertIn("left off", inst.gcode.respond_info.call_args[0][0])
        # the retry gets the length through, then mode 2
        inst.reactor.register_callback.call_args[0][0](0.0)
        sent[1][1](["auto_preload_mode=0: ok", "preload_mm=350: ok", "host_stop_rewind_mm=3: ok"])
        self.assertEqual(sent[2][0], [("auto_preload_mode", 2)])
        sent[2][1](["auto_preload_mode=2: ok"])
        self.assertIn("auto_preload_mode=2: ok", inst.gcode.respond_info.call_args[0][0])

    def test_mode_0_needs_no_gate(self):
        inst = self.inst(3, {"fa_host_stop_rewind": 1, "fa_auto_preload_mode": 1}, preload=0, preload_mm=350)
        inst.apply_runtime_settings()
        self.assertEqual(inst._assist_diag.runtime_config.call_args[0][0],
                         [("preload_mm", 350), ("host_stop_rewind_mm", 3), ("auto_preload_mode", 0)])

    PM2A = {"fa_host_stop_rewind": 1, "fa_auto_preload_mode": 1,
            "fa_input_loss_rewind": 1, "fa_preload_insert_only": 1}

    def test_preloadmode2a_loss_rewind_and_mode_3(self):
        inst = self.inst(3, self.PM2A, preload=3)
        inst.runtime_input_loss_rewind_mm = 0
        inst.apply_runtime_settings()
        self.assertEqual(inst._assist_diag.runtime_config.call_args[0][0],
                         [("host_stop_rewind_mm", 3), ("input_loss_rewind_mm", 0),
                          ("auto_preload_mode", 3)])

    def test_mode_3_without_preloadmode2a_falls_back_to_2(self):
        info = {"fa_host_stop_rewind": 1, "fa_auto_preload_mode": 1}
        inst = self.inst(3, info, preload=3)
        inst.runtime_input_loss_rewind_mm = 0          # no key 7 either: not written
        inst.apply_runtime_settings()
        writes, done = inst._assist_diag.runtime_config.call_args[0]
        self.assertEqual(writes, [("host_stop_rewind_mm", 3), ("auto_preload_mode", 2)])
        done(["host_stop_rewind_mm=3: ok", "auto_preload_mode=2: ok"])
        self.assertIn("needs preloadmode2a, using 2", inst.gcode.respond_info.call_args[0][0])

    def test_refused_mode_is_retried(self):
        inst = self.inst(3, self.PM2A, preload=3)
        inst.reactor = Mock()
        inst.reactor.monotonic.return_value = 0.0
        inst.apply_runtime_settings()
        done = inst._assist_diag.runtime_config.call_args[0][1]
        done(["host_stop_rewind_mm=3: ok", "auto_preload_mode=3: busy (preload queued)"])
        inst.reactor.register_callback.assert_called_once()
        self.assertIn("not accepted, retrying", inst.gcode.respond_info.call_args[0][0])

    def test_left_alone(self):
        for value, info in ((-1, {"fa_host_stop_rewind": 1}), (3, {"fa_runtime_config": 1})):
            inst = self.inst(value, info)
            self.assertFalse(inst.apply_runtime_settings())
            inst._assist_diag.runtime_config.assert_not_called()


class TestRuntimeConfig(unittest.TestCase):
    def test_preload_policy_fields(self):
        inst = Mock()
        sent = []
        inst.send_request = lambda request, callback: sent.append(callback)
        diag = AssistDiagnostics(inst)
        diag.runtime_config([("auto_preload_mode", 0)])
        self.assertEqual(inst.protocol.build_debug_request.call_args[0], ("runtime_config", {"key": 6, "value": 0}))
        # example reply from OpenACE docs/assist-preload-mode.md
        sent[0](response={"code": 0, "msg": "success", "result": {
            "schema": 1, "available": True, "preload_mm": 650, "insertion_filter_ms": 500,
            "assist_segment_mm": 17, "assist_speed": 28, "host_stop_rewind_mm": 3,
            "auto_preload_mode": 0, "loaded_slot_mask": 2, "preload_hold_reason": 1,
            "preload_queue_raw": [255, 1, 255, 255, 255], "idle_blockers": 8192}})
        r = diag.status()["runtime_config"]
        self.assertEqual((r["auto_preload_mode"], r["loaded_slot_mask"], r["preload_hold"]),
                         (0, 2, "automatic preload disabled"))
        self.assertEqual(r["preload_queue_raw"], [255, 1, 255, 255, 255])

    def test_preloadmode2a_fields(self):
        inst = Mock()
        sent = []
        inst.send_request = lambda request, callback: sent.append(callback)
        diag = AssistDiagnostics(inst)
        diag.runtime_config()
        sent[0](response={"code": 0, "result": {
            "schema": 1, "available": True, "auto_preload_mode": 3,
            "input_loss_rewind_mm": 0, "insertion_eligible_mask": 4}})
        r = diag.status()["runtime_config"]
        self.assertEqual((r["auto_preload_mode"], r["input_loss_rewind_mm"],
                          r["insertion_eligible_mask"]), (3, 0, 4))

    def test_writes_go_one_at_a_time(self):
        inst = Mock()
        inst.serial_mgr.device_info = {"fa_runtime_config": 1}
        sent = []
        inst.send_request = lambda request, callback: sent.append(callback)
        diag = AssistDiagnostics(inst)
        self.assertTrue(diag.runtime_supported())
        lines = []
        diag.runtime_config([("preload_mm", 400), ("assist_speed", 20)], lines.extend)
        self.assertEqual(inst.protocol.build_debug_request.call_args[0], ("runtime_config", {"key": 1, "value": 400}))
        values = {"schema": 1, "available": True, "preload_mm": 650, "insertion_filter_ms": 500,
                  "assist_segment_mm": 17, "assist_speed": 28}
        sent[0](response={"code": 1, "msg": "busy", "result": values})   # real idle reply
        self.assertEqual(inst.protocol.build_debug_request.call_args[0], ("runtime_config", {"key": 4, "value": 20}))
        sent[1](response={"code": 0, "msg": "success", "result": dict(values, assist_speed=20)})
        self.assertEqual(lines, ["preload_mm=400: busy", "assist_speed=20: ok"])
        self.assertEqual(diag.status()["runtime_config"]["assist_speed"], 20)

    def test_busy_write_names_the_blocker(self):
        inst = Mock()
        sent = []
        inst.send_request = lambda request, callback: sent.append(callback)
        diag = AssistDiagnostics(inst)
        lines = []
        diag.runtime_config([("preload_mm", 650)], lines.extend)
        # runtime_config2 reply recorded on the SV08's ACE right after the flash
        sent[0](response={"code": 1, "msg": "busy", "result": {
            "schema": 1, "available": True, "preload_mm": 650, "insertion_filter_ms": 500,
            "assist_segment_mm": 17, "assist_speed": 28, "idle_blockers": 4,
            "selector_saved_residual_pulses": 8583, "presence_cache_raw": [0, 1, 1, 0]}})
        self.assertEqual(lines, ["preload_mm=650: busy (fault observed)"])
        self.assertEqual(diag.status()["runtime_config"]["blocked_by"], ["fault observed"])


if __name__ == "__main__":
    unittest.main()


class TestSavedRuntimeSettings(unittest.TestCase):
    """Settings saved from Mainsail win over the config and survive restarts."""

    def inst(self, saved):
        inst = AceInstance.__new__(AceInstance)
        inst.instance_num = 0
        inst.gcode = Mock()
        inst.runtime_host_stop_rewind_mm = 3
        inst.runtime_auto_preload_mode = 2
        inst.runtime_preload_mm = -1
        inst.runtime_input_loss_rewind_mm = 0
        store = {"ace_runtime_overrides": saved}
        manager = Mock()
        manager.state.get = lambda k, d=None: store.get(k, d)
        manager.state.set_and_save = lambda k, v: store.__setitem__(k, v)
        patcher = patch.dict("ace.instance.INSTANCE_MANAGERS", {0: manager})
        patcher.start()
        self.addCleanup(patcher.stop)
        inst.serial_mgr = Mock(device_info={"fa_runtime_config": 1, "fa_host_stop_rewind": 1,
                                            "fa_auto_preload_mode": 1, "fa_input_loss_rewind": 1,
                                            "fa_preload_insert_only": 1})
        inst._assist_diag = Mock()
        return inst, store

    def test_saved_values_win_and_add_keys_without_config(self):
        inst, _ = self.inst({"0": {"assist_speed": 20, "auto_preload_mode": 3}})
        self.assertEqual(inst.runtime_setting("assist_speed"), 20)
        self.assertEqual(inst.runtime_setting("auto_preload_mode"), 3)
        self.assertEqual(inst.runtime_setting("host_stop_rewind_mm"), 3)   # from the config
        self.assertEqual(inst.runtime_setting("assist_segment_mm"), -1)    # neither: left alone
        inst.apply_runtime_settings()
        self.assertEqual(inst._assist_diag.runtime_config.call_args[0][0],
                         [("assist_speed", 20), ("host_stop_rewind_mm", 3),
                          ("input_loss_rewind_mm", 0), ("auto_preload_mode", 3)])

    def test_save_and_drop(self):
        inst, store = self.inst({})
        inst.save_runtime_overrides({"assist_speed": 18})
        self.assertEqual(store["ace_runtime_overrides"], {"0": {"assist_speed": 18}})
        inst.save_runtime_overrides({"assist_speed": None})
        self.assertEqual(inst.runtime_overrides(), {})
