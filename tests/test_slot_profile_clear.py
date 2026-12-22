"""SV08: a removed spool takes its profile with it (the loaded tool keeps it for runout)."""
import unittest
from unittest.mock import Mock
from ace.instance import AceInstance


def make_ace(loaded=-1):
    ace = Mock(instance_num=0, SLOT_COUNT=4, tool_offset=0, rfid_inventory_sync_enabled=True,
               DEFAULT_MATERIAL="Unknown", DEFAULT_COLOR=[0, 0, 0], DEFAULT_TEMP=0,
               RFID_FIELDS=AceInstance.RFID_FIELDS, PROFILE_FIELDS=AceInstance.PROFILE_FIELDS)
    ace.SPOOL_BLIP_S = AceInstance.SPOOL_BLIP_S
    ace.reactor.monotonic.return_value = 100.0
    ace._loaded_empty = {}
    for name in ("_clear_profile", "_has_profile", "_clear_rfid_fields", "_is_loaded_tool",
                 "_note_loaded_empty", "_loaded_blip_return", "_is_handoff_spool", "_is_outgoing_spool",
                 "_rdm_reads_filament", "_track_loaded_empty_rdm"):
        getattr(ace, name).side_effect = (lambda n: lambda *a: getattr(AceInstance, n)(ace, *a))(name)
    ace.manager.has_rdm_sensor.return_value = True
    ace.manager.get_switch_state.return_value = False   # external sensor clear
    ace._rfid_hold_empty.return_value = False
    ace._rfid_job_token = None
    ace._assist_off_empty = -1
    ace._feed_assist_index = -1
    ace._pending_rfid_refresh = False
    ace._pending_rfid_refresh_slots = []
    ace._pending_rfid_queries = set()
    ace._rfid_state_seen = {}
    ace._profile_kept_loaded = set()
    ace.manager.state.get.side_effect = lambda k, d=None: loaded if k == "ace_current_index" else d
    ace.inventory = {i: {"status": "empty", "material": "", "color": [0, 0, 0], "temp": 0, "rfid": False}
                     for i in range(4)}
    ace.inventory[1].update(status="ready", material="PETG", color=[1, 2, 3], temp=240,
                            filament_id="petg", source="library", name="PETG HF")
    return ace


def status(ace, s1, rfid=0):
    slots = [{"index": i, "status": ace.inventory[i]["status"], "rfid": 0} for i in range(4)]
    slots[1] = {"index": 1, "status": s1, "rfid": rfid}
    AceInstance._status_update_callback(ace, {"result": {"slots": slots}})


class SlotProfileClearTests(unittest.TestCase):
    def test_removed_spool_leaves_slot_without_profile(self):
        ace = make_ace()
        status(ace, "empty")
        inv = ace.inventory[1]
        self.assertEqual((inv["material"], inv["color"], inv["temp"]), ("", [0, 0, 0], 0))
        for key in ("filament_id", "source", "name"):
            self.assertNotIn(key, inv)
        status(ace, "ready")   # an untagged spool: no profile comes back
        self.assertEqual(ace.inventory[1]["material"], "Unknown")
        self.assertNotIn("filament_id", ace.inventory[1])

    def test_loaded_tool_keeps_profile_until_a_new_spool(self):
        ace = make_ace(loaded=1)
        ace.inventory[1]["brand"] = "SUNLU"
        status(ace, "empty")
        self.assertEqual(ace.inventory[1]["material"], "PETG")   # endless spool still matches it
        ace.manager.state.get.side_effect = lambda k, d=None: d   # unloaded during the swap
        status(ace, "empty")
        self.assertEqual(ace.inventory[1]["brand"], "SUNLU")      # a retry still needs the brand
        ace.reactor.monotonic.return_value = 100.0 + AceInstance.SPOOL_BLIP_S + 1
        status(ace, "ready")
        self.assertEqual(ace.inventory[1]["material"], "Unknown")
        self.assertNotIn("filament_id", ace.inventory[1])
        self.assertEqual(ace._profile_kept_loaded, set())
        ace.manager.spool_remaining.on_spool_inserted.assert_called_once_with(1)

    def test_loaded_tool_back_at_once_is_the_same_spool(self):
        ace = make_ace(loaded=1)
        ace.inventory[1].update(rfid=True, sku="A00-K0", total=330)
        status(ace, "empty")
        ace.reactor.monotonic.return_value = 103.0
        status(ace, "ready")
        inv = ace.inventory[1]
        self.assertEqual((inv["status"], inv["material"], inv["filament_id"], inv["sku"], inv["rfid"]),
                         ("ready", "PETG", "petg", "A00-K0", True))
        self.assertEqual(ace._profile_kept_loaded, set())
        ace.manager.spool_remaining.on_spool_inserted.assert_not_called()

    def test_spool_being_handed_off_back_at_once_is_the_same_spool(self):
        ace = make_ace(loaded=3)
        ace.manager.spool_handoff.is_incoming.side_effect = lambda inst, slot: slot == 1
        ace._feed_assist_index = 1
        ace._stop_assist_on_empty.side_effect = lambda i: setattr(ace, "_assist_off_empty", i)
        status(ace, "empty")
        ace.reactor.monotonic.return_value = 103.0
        status(ace, "ready")
        self.assertEqual(ace.inventory[1]["filament_id"], "petg")
        self.assertEqual(ace._pending_feed_assist_restore, 1)   # pushed again

    def test_refilled_spool_being_replaced_does_not_take_the_restore(self):
        # slot 1 ran out, slot 3 is queued behind it and its assist waits to be restored
        for outgoing, pending in ((True, 3), (False, 1)):
            ace = make_ace(loaded=1)
            ace.manager.spool_handoff.is_outgoing.side_effect = lambda inst, slot: outgoing and slot == 1
            ace._stop_assist_on_empty.side_effect = lambda i: setattr(ace, "_assist_off_empty", i)
            ace._feed_assist_index = 1
            status(ace, "empty")
            ace._feed_assist_index, ace._pending_feed_assist_restore = -1, 3
            status(ace, "ready")
            self.assertEqual(ace._pending_feed_assist_restore, pending)

    def test_loaded_tool_back_late_with_external_sensor_held_is_the_same_spool(self):
        ace = make_ace(loaded=1)
        ace.manager.get_switch_state.return_value = True   # strand still at the external sensor
        status(ace, "empty")
        ace.reactor.monotonic.return_value = 100.0 + AceInstance.SPOOL_BLIP_S + 15
        status(ace, "empty")
        status(ace, "ready")
        self.assertEqual(ace.inventory[1]["filament_id"], "petg")
        ace.manager.spool_remaining.on_spool_inserted.assert_not_called()

    def test_loaded_tool_back_late_after_external_sensor_cleared_is_a_new_spool(self):
        ace = make_ace(loaded=1)
        ace.manager.get_switch_state.return_value = True
        status(ace, "empty")
        ace.manager.get_switch_state.return_value = False  # the tail went past it
        status(ace, "empty")
        ace.manager.get_switch_state.return_value = True   # the next spool reached it
        ace.reactor.monotonic.return_value = 100.0 + AceInstance.SPOOL_BLIP_S + 15
        status(ace, "ready")
        self.assertEqual(ace.inventory[1]["material"], "Unknown")
        ace.manager.spool_remaining.on_spool_inserted.assert_called_once_with(1)

    def test_unloaded_slot_back_at_once_is_a_new_spool(self):
        ace = make_ace(loaded=-1)
        status(ace, "empty")
        status(ace, "ready")
        self.assertEqual(ace.inventory[1]["material"], "Unknown")


class InputLossAssistTests(unittest.TestCase):
    def reconcile(self, loaded, empty=False):
        inst = Mock(tool_offset=0, _fa_enabled_at=None, _fa_off_streak=1, _fa_drop_handled=None,
                    _fa_auto_restores=[], _pending_feed_assist_restore=-1, instance_num=0)
        inst._manager_toolchange_in_progress.return_value = False
        inst._is_slot_empty.return_value = empty
        inst._is_loaded_tool.return_value = loaded
        inst.reactor.monotonic.return_value = 100.0
        AceInstance._reconcile_reported_feed_assist(
            inst, 0, {"phase": "off", "last_stop_reason": "presence_absent"})
        return inst._pending_feed_assist_restore

    def test_loaded_slot_still_full_gets_assist_back(self):
        self.assertEqual(self.reconcile(loaded=True), 0)

    def test_empty_slot_is_left_to_the_runout(self):
        self.assertEqual(self.reconcile(loaded=True, empty=True), -1)

    def test_slot_not_loaded_is_left_alone(self):
        self.assertEqual(self.reconcile(loaded=False), -1)


class PreloadParkBlameTests(unittest.TestCase):
    def test_new_insertion_records_the_rdm_state_afresh(self):
        ace = Mock(_preload_rdm_before={1: False})   # left by an earlier insertion
        ace._preload_rdm_state.return_value = True    # another slot's tip is at the RDM now
        AceInstance._note_preload_start(ace, 1)
        ace._preload_park_slots = set()
        AceInstance._schedule_preload_park(ace, 1)
        self.assertEqual(ace._preload_park_slots, set())   # not blamed, nothing scheduled
        ace.reactor.register_timer.assert_not_called()


if __name__ == "__main__":
    unittest.main()
