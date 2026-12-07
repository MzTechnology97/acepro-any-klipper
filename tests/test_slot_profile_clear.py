"""SV08: a removed spool takes its profile with it (the loaded tool keeps it for runout)."""
import unittest
from unittest.mock import Mock
from ace.instance import AceInstance


def make_ace(loaded=-1):
    ace = Mock(instance_num=0, SLOT_COUNT=4, tool_offset=0, rfid_inventory_sync_enabled=True,
               DEFAULT_MATERIAL="Unknown", DEFAULT_COLOR=[0, 0, 0], DEFAULT_TEMP=0,
               RFID_FIELDS=AceInstance.RFID_FIELDS, PROFILE_FIELDS=AceInstance.PROFILE_FIELDS)
    for name in ("_clear_profile", "_has_profile", "_clear_rfid_fields"):
        getattr(ace, name).side_effect = (lambda n: lambda *a: getattr(AceInstance, n)(ace, *a))(name)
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
        status(ace, "empty")
        self.assertEqual(ace.inventory[1]["material"], "PETG")   # endless spool still matches it
        status(ace, "ready")
        self.assertEqual(ace.inventory[1]["material"], "Unknown")
        self.assertNotIn("filament_id", ace.inventory[1])
        self.assertEqual(ace._profile_kept_loaded, set())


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
