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
