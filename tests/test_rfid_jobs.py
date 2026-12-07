"""Jobs1e driver: no motion on unsupported/busy paths; terminal results only."""
import unittest
from unittest.mock import Mock, patch
from ace import commands


class RfidJobsTests(unittest.TestCase):
    def setUp(self):
        self.ace = Mock(instance_num=0, firmware_update_active=False,
                        _feed_assist_index=-1, rfid_inventory_sync_enabled=True)
        self.ace.serial_mgr.device_info = {"fa_rfid_scan_jobs": 1}
        self.ace.serial_mgr.is_connected.return_value = True
        self.ace._is_printing_or_paused.return_value = False
        self.ace.protocol.build_debug_request.side_effect = lambda method, params: (method, params)
        self.ace._rfid_job_token = None
        self.ace._rfid_assist_restore = None
        self.manager = Mock()
        self.manager.sensors = {commands.SENSOR_TOOLHEAD: Mock(), commands.SENSOR_RDM: Mock()}
        self.manager.state.get.side_effect = lambda key, default: default
        self.manager.get_switch_state.return_value = False
        self.manager.get_instant_switch_state.return_value = False
        for name, value in (("ace_get_instance", self.ace), ("ace_get_manager", self.manager)):
            p = patch.object(commands, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def gcmd(self, **params):
        g = Mock(error=ValueError)
        g.get_command_parameters.return_value = params
        g.get_int.side_effect = lambda key, **kw: params[key]
        return g

    def test_single_and_all(self):
        for params, wire in (({"SLOT": 2}, {"index": 2}), ({"ALL": 1}, {"all": 1})):
            commands.cmd_ACE_SCAN_RFID(self.gcmd(**params))
            self.assertEqual(self.ace.send_request.call_args.args[0],
                             ("scan_rfid", dict(wire, loaded_mask=0)))

    def test_unsupported_printing_and_unknown_path(self):
        self.ace.serial_mgr.device_info = {}
        with self.assertRaises(ValueError):
            commands.cmd_ACE_SCAN_RFID(self.gcmd(ALL=1))
        self.ace.serial_mgr.device_info = {"fa_rfid_scan_jobs": 1}
        self.ace._is_printing_or_paused.return_value = True
        with self.assertRaises(ValueError):
            commands.cmd_ACE_SCAN_RFID(self.gcmd(ALL=1))
        self.ace._is_printing_or_paused.return_value = False
        self.manager.get_switch_state.return_value = True
        with self.assertRaises(ValueError):
            commands.cmd_ACE_SCAN_RFID(self.gcmd(ALL=1))
        self.ace.send_request.assert_not_called()

    def test_loaded_mask(self):
        self.manager.state.get.side_effect = lambda key, default: 2 if key == "ace_current_index" else default
        with patch.object(commands, "get_instance_from_tool", return_value=0), patch.object(commands, "get_local_slot", return_value=2):
            commands.cmd_ACE_SCAN_RFID(self.gcmd(ALL=1))
        self.assertEqual(self.ace.send_request.call_args.args[0], ("scan_rfid", {"all":1,"loaded_mask":4}))

    def test_status_only_and_complete_slots(self):
        commands.cmd_ACE_RFID_STATUS(self.gcmd())
        request, cb = self.ace.send_request.call_args.args
        self.assertEqual(request, ("scan_rfid", {}))
        result = dict(available=True, scan_id=1, pending_mask=2, active_slot_plus1=0,
                      done_mask=15, no_tag_mask=2, partial_mask=4, failed_mask=8, blocked_mask=0)
        cb(dict(code=0, result=result))
        self.ace._query_rfid_full_data.assert_not_called()
        result["pending_mask"] = 0
        cb(dict(code=0, result=result))
        self.ace._query_rfid_full_data.assert_called_once_with(0)

    def test_invalid_args(self):
        for params in ({}, {"SLOT": 4}, {"ALL": 0}, {"ALL": 1, "SLOT": 0}):
            with self.assertRaises(ValueError):
                commands.cmd_ACE_SCAN_RFID(self.gcmd(**params))
        self.ace.send_request.assert_not_called()


    def test_monitor_only_polls_and_refreshes(self):
        ace = self.ace
        ace.reactor.monotonic.return_value = 10.
        result = dict(available=True, scan_id=7, pending_mask=4,
                      active_slot_plus1=0, done_mask=0, no_tag_mask=0,
                      partial_mask=0, failed_mask=0, blocked_mask=0)
        commands._rfid_jobs_monitor(ace, dict(code=0, result=result))
        tick = ace.reactor.register_timer.call_args.args[0]
        self.assertEqual(tick(11.), 12.)
        request, cb = ace.send_request.call_args.args
        self.assertEqual(request, ("scan_rfid", {}))
        result.update(pending_mask=0, done_mask=4)
        cb(dict(code=0, result=result))
        ace._query_rfid_full_data.assert_called_once_with(2)
        self.assertEqual(tick(12.), ace.reactor.NEVER)

    def test_assist_paused_for_scan_and_restored(self):
        ace = self.ace
        ace._feed_assist_index = 2
        ace._disable_feed_assist.side_effect = lambda slot: setattr(ace, "_feed_assist_index", -1)
        self.manager.state.get.side_effect = lambda key, default: 2 if key == "ace_current_index" else default
        with patch.object(commands, "get_instance_from_tool", return_value=0),                 patch.object(commands, "get_local_slot", return_value=2):
            commands.cmd_ACE_SCAN_RFID(self.gcmd(ALL=1))
            ace._disable_feed_assist.assert_called_once_with(2)
            ace._enable_feed_assist.assert_not_called()
            result = dict(available=True, scan_id=3, pending_mask=0, active_slot_plus1=0,
                          done_mask=4, no_tag_mask=4, partial_mask=0, failed_mask=0, blocked_mask=0)
            commands._rfid_jobs_monitor(ace, dict(code=0, result=result))
            ace.reactor.register_callback.call_args.args[0](0.)
            ace._enable_feed_assist.assert_called_once_with(2)
            # a different tool loaded meanwhile: no restore
            ace._enable_feed_assist.reset_mock()
            ace._rfid_assist_restore = 1
            commands._rfid_restore_assist(ace)
            ace._enable_feed_assist.assert_not_called()

    def test_monitor_refuses_replaced_batch(self):
        ace = self.ace
        ace.reactor.monotonic.return_value = 10.
        result = dict(available=True, scan_id=7, pending_mask=4, active_slot_plus1=0)
        commands._rfid_jobs_monitor(ace, dict(code=0, result=result))
        tick = ace.reactor.register_timer.call_args.args[0]
        tick(11.)
        cb = ace.send_request.call_args.args[1]
        cb(dict(code=0, result=dict(result, scan_id=8, pending_mask=0)))
        self.assertIn("replaced", ace._rfid_job_status["monitor_error"])
        ace._query_rfid_full_data.assert_not_called()


    def test_idle_observer_refreshes_auto_recovery_once(self):
        from ace.instance import AceInstance
        ace = self.ace
        ace._info = {"status": "ready"}
        ace._rfid_job_token = None
        ace._rfid_jobs_next_poll = 0
        ace._rfid_job_status = {}
        ace.reactor.monotonic.return_value = 10.
        AceInstance._maybe_poll_rfid_jobs(ace)
        request, cb = ace.send_request.call_args.args
        self.assertEqual(request, ("scan_rfid", {}))
        result = dict(available=True, scan_id=9, pending_mask=0,
                      active_slot_plus1=0, done_mask=4, no_tag_mask=0,
                      partial_mask=0, failed_mask=0, blocked_mask=0)
        cb(dict(code=0, result=result))
        cb(dict(code=0, result=result))
        ace._query_rfid_full_data.assert_called_once_with(2)
        AceInstance._maybe_poll_rfid_jobs(ace)
        self.assertEqual(ace.send_request.call_count, 1)


    def test_partial_does_not_replace_inventory(self):
        from ace.instance import AceInstance
        from ace.config import RFID_STATE_IDENTIFIED
        ace = self.ace
        ace._pending_rfid_queries = {2}
        ace.inventory = {2: {"material": "PETG", "color": [1, 2, 3], "temp": 240}}
        AceInstance._handle_rfid_info_response(ace, 2, {"code": 0, "result": {
            "rfid": RFID_STATE_IDENTIFIED, "rfid_diag": {"partial": True},
            "type": "PLA", "color": [0, 0, 0]}})
        self.assertEqual(ace.inventory[2], {"material": "PETG", "color": [1, 2, 3], "temp": 240})
        self.assertEqual(ace._pending_rfid_queries, set())

    def test_missing_sensor_and_duplicate_monitor_block(self):
        self.manager.sensors = {}
        with self.assertRaises(ValueError):
            commands.cmd_ACE_SCAN_RFID(self.gcmd(ALL=1))
        self.manager.sensors = {commands.SENSOR_TOOLHEAD: Mock(), commands.SENSOR_RDM: Mock()}
        self.ace._rfid_job_token = object()
        with self.assertRaises(ValueError):
            commands.cmd_ACE_SCAN_RFID(self.gcmd(ALL=1))
        self.ace.send_request.assert_not_called()


class RfidUidMoveTests(unittest.TestCase):
    """OpenACE uidmove: a tag read on a new slot leaves no copy on the old slot."""
    def test_uid_read_on_new_slot_clears_old_slot(self):
        from ace.instance import AceInstance
        from ace.config import RFID_STATE_IDENTIFIED
        ace = Mock(instance_num=0, SLOT_COUNT=4, MATERIAL_TEMPS={}, DEFAULT_TEMP=200,
                   ace_config={}, RFID_FIELDS=AceInstance.RFID_FIELDS)
        ace._clear_rfid_fields.side_effect = lambda i: AceInstance._clear_rfid_fields(ace, i)
        ace._pending_rfid_queries = {0, 2}
        ace.inventory = {i: {"status": "ready"} for i in range(4)}
        ace.inventory[0].update(material="PLA", color=[9, 9, 9], rfid=True, source="rfid",
                                sku="A00-K0", uid="04AABBCC", total=330)
        AceInstance._handle_rfid_info_response(ace, 2, {"code": 0, "result": {
            "rfid": RFID_STATE_IDENTIFIED, "type": "PLA", "sku": "A00-K0", "uid": "04AABBCC"}})
        self.assertEqual(ace.inventory[2]["uid"], "04AABBCC")
        self.assertEqual(ace.inventory[0], {"status": "ready", "material": "PLA",
                                            "color": [9, 9, 9], "rfid": False,
                                            "source": "library"})
        self.assertEqual(ace._pending_rfid_queries, set())


class RfidJobs2Tests(RfidJobsTests):
    """Jobs2c: host_idle lease, per-slot results, one refresh per batch."""
    def setUp(self):
        super().setUp()
        self.ace.serial_mgr.device_info = {"fa_rfid_scan_jobs": 1, "fa_rfid_segment_jobs": 2}
        self.ace._rfid_slot_results = None
        self.ace._rfid_jobs_refreshed = None

    def test_single_and_all(self):
        commands.cmd_ACE_SCAN_RFID(self.gcmd(SLOT=2))
        self.assertEqual(self.ace.send_request.call_args.args[0],
                         ("scan_rfid", {"index": 2, "loaded_mask": 0, "host_idle": 1}))

    def test_loaded_mask(self):
        pass  # covered by the Jobs1e class

    def test_status_only_and_complete_slots(self):
        commands.cmd_ACE_RFID_STATUS(self.gcmd())
        cb = self.ace.send_request.call_args.args[1]
        batch = dict(available=True, scan_id=5, pending_mask=0, active_slot_plus1=0,
                     done_mask=6, no_tag_mask=0, partial_mask=0, failed_mask=0, blocked_mask=0)
        cb(dict(code=0, result=batch))
        cb(dict(code=0, result=dict(batch, heap_free=123)))  # same batch: no second refresh
        requests = [c.args[0] for c in self.ace.send_request.call_args_list[1:]]
        self.assertEqual(requests, [("scan_rfid", {"result_index": 1}),
                                    ("scan_rfid", {"result_index": 2})])
        cb1, cb2 = [c.args[1] for c in self.ace.send_request.call_args_list[1:]]
        cb1(dict(code=0, result=dict(scan_id=5, slot=1, tag_valid=False, position_uncertain=True)))
        cb2(dict(code=0, result=dict(scan_id=4, slot=2, tag_valid=True)))   # stale batch
        self.ace._query_rfid_full_data.assert_not_called()
        self.assertIn("incerta", self.ace.gcode.respond_info.call_args.args[0])
        cb2(dict(code=0, result=dict(scan_id=5, slot=2, tag_valid=True)))
        self.ace._query_rfid_full_data.assert_called_once_with(2)
        self.assertTrue(self.ace._rfid_slot_results[2]["tag_valid"])

    def test_monitor_only_polls_and_refreshes(self):
        pass  # Jobs1e flow; Jobs2 refresh covered above

    def test_idle_observer_refreshes_auto_recovery_once(self):
        pass

    def test_lease_renews_when_idle_and_revokes_once(self):
        from ace.instance import AceInstance
        ace = self.ace
        ace._rfid_lease_sent = None
        ace._rfid_lease_unavailable = False
        ace.RFID_LEASE_PERIOD_S = AceInstance.RFID_LEASE_PERIOD_S
        ace.manager = self.manager
        ace._rfid_host_idle = lambda: AceInstance._rfid_host_idle(ace)
        AceInstance._rfid_lease_tick(ace, 0.)
        AceInstance._rfid_lease_tick(ace, 0.3)
        self.assertEqual([c.args[0] for c in ace.send_request.call_args_list],
                         [("scan_rfid", {"host_idle": 1})] * 2)
        ace._is_printing_or_paused.return_value = True
        AceInstance._rfid_lease_tick(ace, 0.6)
        AceInstance._rfid_lease_tick(ace, 0.9)
        self.assertEqual(ace.send_request.call_args_list[-1].args[0], ("scan_rfid", {"host_idle": 0}))
        self.assertEqual(ace.send_request.call_count, 3)
        ace.serial_mgr.device_info = {"fa_rfid_scan_jobs": 1}   # Jobs1e: no lease traffic
        ace._is_printing_or_paused.return_value = False
        self.assertEqual(AceInstance._rfid_lease_tick(ace, 1.), 2.)
        self.assertEqual(ace.send_request.call_count, 3)

    def test_lease_backs_off_when_unavailable(self):
        from ace.instance import AceInstance
        ace = self.ace
        ace._rfid_lease_sent = None
        ace._rfid_lease_unavailable = False
        ace.RFID_LEASE_PERIOD_S = AceInstance.RFID_LEASE_PERIOD_S
        ace.manager = self.manager
        ace._rfid_host_idle = lambda: True
        AceInstance._rfid_lease_tick(ace, 0.)
        ace.send_request.call_args.args[1](dict(code=2, result=dict(available=False)))
        self.assertEqual(AceInstance._rfid_lease_tick(ace, 0.3), 60.3)
        self.assertEqual(ace.send_request.call_count, 1)

    def test_refusal_messages(self):
        busy = dict(available=True, blocked_mask=1, position_uncertain_mask=15, skipped_loaded_mask=0)
        self.assertIn("ACE occupato", commands._rfid_refusal_text(dict(code=3, result=busy)))
        self.assertIn("(slot 3)", commands._rfid_refusal_text(
            dict(code=3, result=dict(busy, blocked_mask=7, skipped_loaded_mask=8))))
        self.assertIn("non disponibile", commands._rfid_refusal_text(dict(code=2, result=dict(available=False))))
        self.assertIsNone(commands._rfid_refusal_text(dict(code=0, result=busy)))

class RfidJobs2gTests(unittest.TestCase):
    """Jobs2g: forward max before the scan, RDM watch sends forward_stop once per rising edge."""
    setUp = RfidJobsTests.setUp
    gcmd = RfidJobsTests.gcmd

    def _ready(self):
        self.ace.serial_mgr.device_info = {"fa_rfid_scan_jobs": 1, "fa_rfid_segment_jobs": 3}

    def test_forward_max_then_scan(self):
        self._ready()
        commands.cmd_ACE_SCAN_RFID(self.gcmd(ALL=1))
        cfg, cb = self.ace.send_request.call_args.args
        self.assertEqual(cfg, ("scan_rfid", {"host_idle": 1, "rfid_search_forward_max_mm": 600}))
        cb(response=dict(code=0, result={}))  # SerialManager passes response= by keyword
        req, scan_cb = self.ace.send_request.call_args.args
        self.assertEqual(req, ("scan_rfid", {"all": 1, "loaded_mask": 0, "host_idle": 1}))
        scan_cb(response=dict(code=3, result={"available": True}, msg="busy"))
        commands.cmd_ACE_SCAN_RFID(self.gcmd(SLOT=1, FORWARD_MAX=100))
        self.assertEqual(self.ace.send_request.call_args.args[0][1]["rfid_search_forward_max_mm"], 100)
        with self.assertRaises(ValueError):
            commands.cmd_ACE_SCAN_RFID(self.gcmd(SLOT=1, FORWARD_MAX=700))
        with self.assertRaises(ValueError):  # STEP needs Jobs2i
            commands.cmd_ACE_SCAN_RFID(self.gcmd(SLOT=1, STEP=25))
        self.ace.serial_mgr.device_info["fa_rfid_segment_jobs"] = 5
        with self.assertRaises(ValueError):
            commands.cmd_ACE_SCAN_RFID(self.gcmd(SLOT=1, STEP=10))
        commands.cmd_ACE_SCAN_RFID(self.gcmd(SLOT=1, STEP=25))
        self.assertEqual(self.ace.send_request.call_args.args[0][1]["rfid_search_step_mm"], 25)

    def test_loaded_forward_only_from_a_known_park(self):
        """Tool loaded on slot 2: a parked slot advances rfid_scan_forward_loaded_mm,
        a slot with an unknown tip position or ALL with one unknown slot does not."""
        self._ready()
        self.ace.rfid_scan_forward_loaded_mm = 40
        self.ace.slot_park_state = ["parked", "unknown", "loaded", "parked"]
        self.manager.state.get.side_effect = lambda key, default: 2 if key == "ace_current_index" else default
        with patch.object(commands, "get_instance_from_tool", return_value=0), \
                patch.object(commands, "get_local_slot", return_value=2):
            for params, fwd in (({"SLOT": 0}, 40), ({"SLOT": 1}, 0), ({"SLOT": 2}, 0), ({"ALL": 1}, 0)):
                commands.cmd_ACE_SCAN_RFID(self.gcmd(**params))
                self.assertEqual(self.ace.send_request.call_args.args[0][1]["rfid_search_forward_max_mm"], fwd, params)
            self.ace.slot_park_state[1] = "parked"
            commands.cmd_ACE_SCAN_RFID(self.gcmd(ALL=1))
            self.assertEqual(self.ace.send_request.call_args.args[0][1]["rfid_search_forward_max_mm"], 40)
            # firmware with a reliable buffer stop: the trip is the reference again, unknown tip included
            self.ace.serial_mgr.device_info["fa_rfid_trip_stop"] = 1
            commands.cmd_ACE_SCAN_RFID(self.gcmd(SLOT=1))
            self.assertEqual(self.ace.send_request.call_args.args[0][1]["rfid_search_forward_max_mm"], 650)

    def test_uncertain_result_forgets_the_park(self):
        self.ace._rfid_slot_results = None
        commands._rfid_slot_result(self.ace, 7, 2)
        self.ace.send_request.call_args.args[1](dict(code=0, result=dict(scan_id=7, slot=2, position_uncertain=True)))
        self.ace.set_slot_park_state.assert_called_once_with(2, "unknown")

    def test_rdm_watch_stops_once_per_edge(self):
        self._ready()
        ace = self.ace
        ace.reactor.monotonic.return_value = 0.
        sensor = {"v": False}
        self.manager.get_instant_switch_state.side_effect = lambda name: sensor["v"]
        result = dict(available=True, scan_id=5, pending_mask=15, active_slot_plus1=1, done_mask=0,
                      no_tag_mask=0, partial_mask=0, failed_mask=0, blocked_mask=0)
        commands._rfid_jobs_monitor(ace, dict(code=0, result=result), watch_rdm=True)
        timers = [c.args[0] for c in ace.reactor.register_timer.call_args_list]
        watch = timers[0]
        ace.send_request.reset_mock()
        watch(0.1)
        ace.send_request.assert_not_called()
        sensor["v"] = True
        watch(0.2); watch(0.3)
        self.assertEqual(ace.send_request.call_count, 1)
        self.assertEqual(ace.send_request.call_args.args[0], ("scan_rfid", {"forward_stop": 1, "host_idle": 1}))
        sensor["v"] = False
        watch(0.4)
        sensor["v"] = True
        watch(0.5)
        self.assertEqual(ace.send_request.call_count, 2)
        ace._rfid_job_token = None
        self.assertEqual(watch(0.6), ace.reactor.NEVER)

class RfidHoldEmptyTests(unittest.TestCase):
    """Jobs2h: an empty seen during a scan is held until the scan ends; the loaded tool never is."""
    def test_hold(self):
        from ace import instance
        hold = instance.AceInstance._rfid_hold_empty
        me = Mock(instance_num=0, tool_offset=0, _rfid_job_token=None, _rfid_empty_held=None)
        me.manager.state.get.side_effect = lambda key, default: 3 if key == "ace_current_index" else default
        self.assertFalse(hold(me, 1, "ready", "empty"))  # no scan: real empty
        me._rfid_job_token = object()
        self.assertTrue(hold(me, 1, "ready", "empty"))
        self.assertTrue(hold(me, 1, "ready", "empty"))
        self.assertEqual(me.gcode.respond_info.call_count, 1)  # logged once per scan
        self.assertFalse(hold(me, 3, "ready", "empty"))  # loaded tool
        self.assertFalse(hold(me, 1, "empty", "empty"))
        self.assertFalse(hold(me, 1, "ready", "feeding"))
