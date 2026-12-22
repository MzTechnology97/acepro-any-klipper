"""SV08: endless spool as on K2-OpenHost - group order, identical loaded spool,
swap at infill, swap in place without PAUSE."""
import unittest
from unittest.mock import Mock, patch

from ace.config import ACE_INSTANCES
from ace.runout_monitor import RunoutMonitor
from test_chain_stats import make_spool


def printing(es, state="printing"):
    print_stats = Mock()
    print_stats.get_status = Mock(return_value={"state": state})
    es.printer.lookup_object = lambda name, default=None: (
        print_stats if name == "print_stats" else default)


class TestGroupOrder(unittest.TestCase):
    def tearDown(self):
        ACE_INSTANCES.clear()

    def test_chain_is_the_group_order(self):
        _, es = make_spool()
        es.set_chain(0, [2, 1])
        self.assertEqual(es._chain_sequence(0), [2, 1])
        self.assertEqual(es._chain_sequence(2), [1, 0])
        self.assertEqual(es.find_exact_match(2), 1)
        self.assertEqual(es._chain_sequence(5), [])


class TestRunoutOrder(unittest.TestCase):
    """K2 runout groups: automatic = slot order, manual only when it covers the group."""

    def tearDown(self):
        ACE_INSTANCES.clear()

    def setUp(self):
        self.manager, self.es = make_spool()   # 8 identical ready PLA spools, T0-T7
        for tool in range(3, 8):
            ACE_INSTANCES[tool // 4].inventory[tool % 4]["material"] = "PETG"
        self.manager.state.data["ace_current_index"] = 1

    def test_groups_and_auto_order(self):
        groups = self.es.runout_groups()
        pla = [g for g in groups if g["material"] == "PLA"][0]
        self.assertEqual(pla["slots"], [0, 1, 2])
        self.assertEqual(pla["strategy"], "remaining_order")
        self.assertEqual(pla["color"], "#010203")
        status = self.es.runout_status()
        self.assertEqual(status["sequence"], [1, 2, 0])   # slot order from the loaded spool on

    def test_other_brand_is_not_the_same_spool(self):
        # 2026-12-17: a CC3D PBT stored as PETG followed a SUNLU PETG of the same colour
        inv = ACE_INSTANCES[0].inventory
        inv[0]["brand"], inv[1]["brand"], inv[2]["brand"] = "Bambulab", "Bambu Lab", "CC3D"
        self.es.set_runout_order([3, 0, 2, 1])
        self.assertEqual(self.es.runout_status()["chain"], [0])
        self.assertEqual(self.es.find_exact_match(1), 0)
        self.assertFalse(self.es._identical(inv[1], inv[2]))
        self.assertEqual([g["slots"] for g in self.es.runout_groups() if g["material"] == "PLA"], [[0, 1]])
        inv[0]["status"] = "empty"
        self.assertEqual(self.es.find_exact_match(1), -1)
        self.es.set_chain(1, [0])                      # nothing ready in the chain: same rule
        self.assertEqual(self.es.find_exact_match(1), -1)
        self.es.set_chain(1, [2])                      # an explicit chain is the user's choice
        self.assertEqual(self.es.find_exact_match(1), 2)

    def test_manual_order_needs_the_whole_group(self):
        self.es.set_chain(5, [6])
        self.es.set_runout_order([2, 0])               # T1 missing: still automatic
        self.assertEqual(self.es.get_chains(), {})     # chains are dropped
        self.assertEqual(self.es.runout_status()["strategy"], "remaining_order")
        self.es.set_runout_order([2, 0, 1])
        status = self.es.runout_status()
        self.assertEqual(status["strategy"], "manual_order")
        self.assertEqual(status["chain"], [2, 0])
        self.assertEqual(self.es.find_exact_match(1), 2)
        ACE_INSTANCES[0].inventory[2]["status"] = "empty"
        self.assertEqual(self.es.find_exact_match(1), 0)

    def test_auto_order_uses_the_emptiest_spool_first(self):
        # T1 loaded at 80 %, T2 at 30 %, T0 new (no estimate = full)
        self.manager.spool_remaining.data = {"1": {"total_m": 330, "used_m": 66},
                                             "2": {"total_m": 330, "used_m": 231}}
        pla = [g for g in self.es.runout_groups() if g["material"] == "PLA"][0]
        self.assertEqual(pla["slots"], [2, 1, 0])
        self.assertEqual(self.es.runout_status()["chain"], [2, 0])
        self.assertEqual(self.es.find_exact_match(1), 2)

    def test_manual_sequence_goes_on_from_the_loaded_spool(self):
        # user sequence T2 -> T0 -> T1: from T0 the next is T1, then back to T2
        self.es.set_runout_order([2, 0, 1])
        self.manager.state.data["ace_current_index"] = 0
        self.assertEqual(self.es.runout_status()["chain"], [1, 2])
        self.assertEqual(self.es.find_exact_match(0), 1)

    def test_command(self):
        from ace.config import INSTANCE_MANAGERS
        import ace.commands as commands
        gcmd = Mock()
        gcmd.get = Mock(return_value="T2, 0,1")
        INSTANCE_MANAGERS.clear()
        INSTANCE_MANAGERS[0] = self.manager
        try:
            commands.cmd_ACE_SET_RUNOUT_ORDER(gcmd)
            self.assertEqual(self.es.get_runout_order(), [2, 0, 1])
            gcmd.get = Mock(return_value="AUTO")
            commands.cmd_ACE_SET_RUNOUT_ORDER(gcmd)
            self.assertEqual(self.es.get_runout_order(), [])
        finally:
            INSTANCE_MANAGERS.clear()


class TestUnusableSpools(unittest.TestCase):
    """An empty spool whose end is still in the slot reads 'ready': once it fails
    to feed it is skipped until refilled or the print ends."""

    def tearDown(self):
        ACE_INSTANCES.clear()

    def test_failed_spool_is_skipped_then_cleared(self):
        manager, es = make_spool()
        es.gcode = Mock()
        es.set_chain(0, [1, 2])
        self.assertEqual(es.find_exact_match(0), 1)
        es.mark_unusable(1)
        self.assertEqual(es.find_exact_match(0), 2)       # chain skips it
        es.clear_chains()
        self.assertEqual(es.find_exact_match(0), 2)       # slot order skips it
        self.assertNotIn(1, [t for t, _ in es._ready_slots()])
        es.clear_unusable(1)
        self.assertEqual(es.find_exact_match(0), 1)


class TestPreferLoaded(unittest.TestCase):
    def tearDown(self):
        ACE_INSTANCES.clear()

    def setUp(self):
        self.manager, self.es = make_spool()
        self.manager.state.data.update(
            {"ace_endless_spool_enabled": True, "ace_current_index": 1,
             "ace_filament_pos": "nozzle"})
        self.manager.get_switch_state = Mock(return_value=True)
        self.manager.tool_map.has_selection_for = Mock(return_value=False)
        printing(self.es)

    def test_mapping_choice_wins(self):
        self.manager.tool_map.has_selection_for = Mock(return_value=True)
        self.assertEqual(self.es.prefer_loaded(0), 0)
        self.manager.tool_map.redirect.assert_not_called()

    def test_manual_sequence_wins(self):
        group = [t for t, _ in self.es._ready_slots()]   # all identical in make_spool
        self.es.set_runout_order(group)
        self.assertEqual(self.es.prefer_loaded(0), 0)
        self.manager.tool_map.redirect.assert_not_called()

    def test_identical_loaded_spool_is_used(self):
        self.assertEqual(self.es.prefer_loaded(0), 1)
        self.manager.tool_map.redirect.assert_called_once_with(0, 1)

    def test_spool_not_at_the_nozzle_keeps_the_tool(self):
        # 2026-12-02: a failed unload left T0 as current with its filament parked;
        # the print asked for T3 and must load T3, not T0
        self.manager.get_switch_state = Mock(return_value=False)
        self.assertEqual(self.es.prefer_loaded(0), 0)
        self.manager.get_switch_state = Mock(return_value=True)
        self.manager.state.data["ace_filament_pos"] = "bowden"
        self.assertEqual(self.es.prefer_loaded(0), 0)
        self.manager.tool_map.redirect.assert_not_called()

    def test_other_colour_keeps_the_tool(self):
        ACE_INSTANCES[0].inventory[0]["color"] = [9, 9, 9]
        self.assertEqual(self.es.prefer_loaded(0), 0)

    def test_off_or_idle_keeps_the_tool(self):
        printing(self.es, "standby")
        self.assertEqual(self.es.prefer_loaded(0), 0)
        printing(self.es)
        self.manager.state.data["ace_endless_spool_enabled"] = False
        self.assertEqual(self.es.prefer_loaded(0), 0)


class TestInfillDefer(unittest.TestCase):
    def setUp(self):
        self.sd = Mock()
        self.sd.is_active = Mock(return_value=True)
        self.toolhead = Mock()
        self.toolhead.get_position = Mock(return_value=[0, 0, 0, 100.0])
        printer = Mock()
        printer.lookup_object = lambda name, default=None: {
            "virtual_sdcard": self.sd, "toolhead": self.toolhead}.get(name, default)
        self.manager = Mock()
        self.manager.state.get = lambda key, default=None: (
            True if key == "ace_endless_spool_enabled" else default)
        self.mon = RunoutMonitor(printer, Mock(), Mock(), Mock(), self.manager)

    @patch("ace.runout_monitor.monitor_events.queue")
    def test_waits_for_infill(self, queue):
        self.mon._observe_sd_line(";TYPE:Outer wall")
        self.mon._runout_confirmed(0)
        queue.assert_not_called()
        self.mon._observe_sd_line("G1 X1 Y1 E0.1")
        queue.assert_not_called()
        self.mon._observe_sd_line(";TYPE:Sparse infill")
        queue.assert_called_once_with(self.mon, "runout", 0)
        self.assertIsNone(self.mon._runout_defer)

    @patch("ace.runout_monitor.monitor_events.queue")
    def test_already_in_infill_swaps_now(self, queue):
        self.mon._observe_sd_line(";TYPE:Internal solid infill")
        self.mon._runout_confirmed(0)
        queue.assert_called_once_with(self.mon, "runout", 0)

    def test_observer_wraps_sd_gcode_once(self):
        inner = self.sd.gcode
        self.mon._install_sd_observer()
        self.mon._install_sd_observer()
        self.mon._sd_feature = ""
        self.sd.gcode.run_script(";TYPE:Gap infill")
        inner.run_script.assert_called_once_with(";TYPE:Gap infill")
        self.assertEqual(self.mon._sd_feature, "gap infill")


class TestSwapInPlace(unittest.TestCase):
    def tearDown(self):
        ACE_INSTANCES.clear()

    def run_runout(self, user_paused, sensor=False, slot_empty=True):
        manager, _ = make_spool()
        manager.state.data["ace_endless_spool_enabled"] = True
        manager.has_intake_transfer = Mock(return_value=False)
        manager.get_switch_state = Mock(return_value=sensor)
        manager.slot_reads_empty = Mock(return_value=slot_empty)
        pause_resume = Mock(is_paused=user_paused)
        printer = Mock()
        printer.lookup_object = lambda name, default=None: (
            pause_resume if name == "pause_resume" else default)
        es = Mock()
        es.find_exact_match = Mock(return_value=1)
        mon = RunoutMonitor(printer, Mock(), Mock(), es, manager)
        mon._pause_for_runout = Mock()
        mon._handle_runout_detected(0)
        return mon, es

    def test_identical_spool_swaps_without_pause(self):
        mon, es = self.run_runout(user_paused=False)
        mon._pause_for_runout.assert_not_called()
        es.execute_swap.assert_called_once_with(0, 1, inline=True)

    def test_an_error_pauses_instead_of_leaving_the_nozzle_on_the_part(self):
        self.runout_error(is_paused=False).assert_called_once()

    def test_an_error_does_not_pause_twice(self):
        self.runout_error(is_paused=True).assert_not_called()

    def runout_error(self, is_paused):
        with patch("ace.runout_monitor.RunoutMonitor._pause_for_runout") as pause:
            manager, _ = make_spool()
            manager.has_intake_transfer = Mock(side_effect=RuntimeError("boom"))
            printer = Mock()
            printer.lookup_object = lambda name, default=None: Mock(is_paused=is_paused)
            es = Mock()
            mon = RunoutMonitor(printer, Mock(), Mock(), es, manager)
            mon._handle_runout_detected(0)
        es.notify.assert_called_once()
        return pause

    def test_user_pause_keeps_the_old_flow(self):
        mon, es = self.run_runout(user_paused=True)
        mon._pause_for_runout.assert_called_once()
        es.execute_swap.assert_called_once_with(0, 1)

    def test_sensor_reads_filament_again_pauses_without_swap(self):
        mon, es = self.run_runout(user_paused=False, sensor=True)
        mon._pause_for_runout.assert_called_once()
        es.execute_swap.assert_not_called()

    def test_slot_still_full_pauses_without_swap(self):
        # 2026-12-02: sensor flicker on T0 while its spool was full - the swap jammed T3
        mon, es = self.run_runout(user_paused=False, slot_empty=False)
        mon._pause_for_runout.assert_called_once()
        es.execute_swap.assert_not_called()


if __name__ == "__main__":
    unittest.main()
