"""SV08: K2-OpenHost style filament library (filament_library.py) and its slot wiring."""
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import ace.commands
from ace.config import ACE_INSTANCES, INSTANCE_MANAGERS
from ace.filament_library import FilamentLibrary, LibraryError, apply_profile
from ace.manager import AceManager


class LibraryCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "ace_filaments.json")
        self.lib = FilamentLibrary(self.path)

    def tearDown(self):
        self.dir.cleanup()


class TestLibrary(LibraryCase):
    def test_catalog_loaded_and_file_created_on_first_save(self):
        self.assertIn("BBL-PLA-BASIC", self.lib.system)
        self.assertFalse(os.path.exists(self.path))
        self.lib.set("u1", {"material": "PETG", "brand": "Sunlu", "target_temp": "235",
                            "color": "#ff0000", "rfid_codes": ["x-1"]})
        with open(self.path) as f:
            saved = json.load(f)["materials"]
        self.assertEqual(saved[0]["id"], "U1")
        self.assertEqual(saved[0]["target_temp"], 235)
        self.assertEqual(saved[0]["color"], "#FF0000")
        self.assertEqual(saved[0]["rfid_codes"], ["X-1"])

    def test_sku_lookup_exact_then_bambu_series(self):
        self.assertEqual(self.lib.for_sku("A00-P0")["id"], "BBL-PLA-BASIC")
        self.assertEqual(self.lib.for_sku("a01-k1")["id"], "BBL-PLA-MATTE")
        self.assertIsNone(self.lib.for_sku("ZZ9-Q"))
        self.lib.set("BEIGE", {"material": "PLA", "rfid_codes": ["A00-P0"]})
        self.assertEqual(self.lib.for_sku("A00-P0")["id"], "BEIGE")   # exact user code wins
        self.assertEqual(self.lib.for_sku("A00-K0")["id"], "BBL-PLA-BASIC")

    def test_refusals(self):
        with self.assertRaises(LibraryError):
            self.lib.set("BBL-PLA-BASIC", {"material": "PLA"})        # system profile
        with self.assertRaises(LibraryError):
            self.lib.set("X", {"material": ""})
        with self.assertRaises(LibraryError):
            self.lib.set("X", {"material": "PLA", "target_temp": 900})
        self.lib.set("A", {"material": "PLA", "rfid_codes": ["T1"]})
        with self.assertRaises(LibraryError):
            self.lib.set("B", {"material": "PLA", "rfid_codes": ["T1"]})   # code owned by A

    def test_external_edit_reloaded_and_damaged_file_blocks_writes(self):
        self.lib.set("A", {"material": "PLA"})
        with open(self.path, "w") as f:
            json.dump({"materials": [{"id": "B", "material": "ABS"}]}, f)
        os.utime(self.path, (1, 1))
        previous = self.lib.refresh()
        self.assertIn("A", previous)
        self.assertEqual(list(self.lib.user), ["B"])
        with open(self.path, "w") as f:
            f.write("{broken")
        os.utime(self.path, (2, 2))
        self.lib.refresh()
        self.assertTrue(self.lib.error)
        with self.assertRaises(LibraryError):
            self.lib.set("C", {"material": "PLA"})


class TestApplyProfile(unittest.TestCase):
    def test_keeps_tag_fields_and_picks_colour(self):
        entry = {"id": "P", "material": "PLA", "target_temp": 215, "brand": "B", "name": "N",
                 "color": "#00FF00", "orca_preset": "Generic PLA @System", "orca_filament_id": "X",
                 "bed_temp": None}
        inv = {"sku": "A00-P0", "rfid": True, "color": [0, 0, 0]}
        apply_profile(inv, entry, "rfid")
        self.assertEqual(inv["color"], [0, 255, 0])        # no colour given: the profile's
        self.assertEqual((inv["sku"], inv["rfid"], inv["temp"]), ("A00-P0", True, 215))
        self.assertEqual(inv["custom_name"], "Generic PLA @System")
        apply_profile(inv, entry, "library", color=[10, 20, 30])
        self.assertEqual(inv["color"], [10, 20, 30])
        apply_profile(inv, entry, "library", color=[0, 0, 0])   # a black spool stays black
        self.assertEqual(inv["color"], [0, 0, 0])


def make_manager(lib, inventories):
    m = AceManager.__new__(AceManager)
    m.filament_library = lib
    m.ace_config = {"filament_library_auto_register": True}
    m.gcode = Mock()
    m._sync_inventory_to_persistent = Mock()
    m.instances = []
    for n, inv in enumerate(inventories):
        inst = Mock()
        inst.instance_num = n
        inst.inventory = inv
        inst.DEFAULT_MATERIAL = "Unknown"
        m.instances.append(inst)
    return m


class TestManagerWiring(LibraryCase):
    def test_tag_resolves_series_profile(self):
        m = make_manager(self.lib, [[{"color": [0, 0, 0]}]])
        entry = m.library_resolve_tag(m.instances[0], 0, "A00-P0", "", [0, 0, 0], "Bambu Lab", None)
        inv = m.instances[0].inventory[0]
        self.assertEqual(entry["id"], "BBL-PLA-BASIC")
        self.assertEqual((inv["material"], inv["temp"], inv["source"]), ("PLA", 220, "rfid"))

    def test_tag_with_material_registers_profile_unknown_tag_does_not(self):
        m = make_manager(self.lib, [[{}, {"material": "PETG"}]])
        m.library_resolve_tag(m.instances[0], 0, "AHPLBK-101", "PLA", [1, 2, 3], "Anycubic", 205)
        self.assertEqual(self.lib.get("AHPLBK-101")["rfid_codes"], ["AHPLBK-101"])
        self.assertEqual(m.instances[0].inventory[0]["filament_id"], "AHPLBK-101")
        self.assertIsNone(m.library_resolve_tag(m.instances[0], 1, "QQ-1", "", None, "", None))
        self.assertEqual(m.instances[0].inventory[1]["material"], "Unknown")   # stale PETG dropped

    def test_profile_edit_reaches_slots_and_delete_detaches(self):
        self.lib.set("P", {"material": "PLA", "target_temp": 200, "color": "#FF0000"})
        inv_a = {}
        inv_b = {}
        m = make_manager(self.lib, [[inv_a, inv_b]])
        apply_profile(inv_a, self.lib.get("P"), "library")                    # profile colour
        apply_profile(inv_b, self.lib.get("P"), "library", color=[0, 0, 255])  # own colour
        entry, previous = self.lib.set("P", {"material": "PLA+", "target_temp": 210, "color": "#00FF00"})
        m.library_profile_changed("P", entry, previous)
        self.assertEqual((inv_a["material"], inv_a["temp"], inv_a["color"]), ("PLA+", 210, [0, 255, 0]))
        self.assertEqual(inv_b["color"], [0, 0, 255])
        m.library_profile_changed("P", None, entry)
        self.assertNotIn("filament_id", inv_a)
        self.assertEqual(inv_a["source"], "manual")


class TestCommands(LibraryCase):
    def tearDown(self):
        INSTANCE_MANAGERS.clear()
        ACE_INSTANCES.clear()
        super().tearDown()

    def gcmd(self, params):
        g = Mock()
        g.get_command_parameters = Mock(return_value=params)
        g.get = Mock(side_effect=lambda k, d=None: params.get(k, d))
        g.get_int = Mock(side_effect=lambda k, d=None: int(params[k]) if k in params else d)
        g.error = Exception
        return g

    def setup_slot(self, inv):
        inst = Mock()
        inst.SLOT_COUNT = 4
        inst.instance_num = 0
        inst.tool_offset = 0
        inst.inventory = [inv, {}, {}, {}]
        m = make_manager(self.lib, [])
        m.instances = [inst]
        ACE_INSTANCES[0] = inst
        INSTANCE_MANAGERS[0] = m
        return inst, m

    def test_set_assign_and_link_tag(self):
        inst, m = self.setup_slot({"sku": "A00-P0", "rfid": True, "color": [0, 0, 0]})
        ace.commands.cmd_ACE_FILAMENT_SET(self.gcmd(
            {"ID": "beige", "MATERIAL": "PLA", "NAME": "PLA Basic Beige", "TEMP": "215", "COLOR": "F5DEB3"}))
        with patch("ace.commands.ace_get_instance_and_slot", return_value=(inst, 0)):
            ace.commands.cmd_ACE_SLOT_ASSIGN(self.gcmd({"T": "0", "ID": "BEIGE", "LINK_TAG": "1"}))
        inv = inst.inventory[0]
        self.assertEqual((inv["filament_id"], inv["temp"], inv["color"]), ("BEIGE", 215, [245, 222, 179]))
        self.assertTrue(inv["rfid"])
        self.assertEqual(self.lib.for_sku("A00-P0")["id"], "BEIGE")
        # partial update keeps the other fields
        ace.commands.cmd_ACE_FILAMENT_SET(self.gcmd({"ID": "BEIGE", "TEMP": "220"}))
        self.assertEqual(self.lib.get("BEIGE")["name"], "PLA Basic Beige")
        self.assertEqual(inv["temp"], 220)

    def test_manual_set_slot_keeps_the_tag(self):
        inst, m = self.setup_slot({"sku": "A00-P0", "rfid": True, "brand": "Bambu Lab"})
        params = {"COLOR": "255,0,0", "MATERIAL": "PLA", "TEMP": "210"}
        g = self.gcmd(params)
        with patch("ace.commands.ace_get_instance_and_slot", return_value=(inst, 0)), \
                patch("ace.commands.ace_get_manager", return_value=m):
            ace.commands.cmd_ACE_SET_SLOT(g)
        inv = inst.inventory[0]
        self.assertTrue(inv["rfid"])                      # no re-read that would undo the edit
        self.assertEqual((inv["sku"], inv["source"]), ("A00-P0", "manual"))


class TestOrca(LibraryCase):
    def test_default_override_and_reset(self):
        basic = self.lib.get("BBL-PLA-BASIC")
        self.assertEqual(basic["orca_preset"], "Bambu PLA Basic @System")
        self.assertFalse(basic["orca_filament_id_custom"])
        self.assertTrue(self.lib.get("GEN-PLA")["orca_preset"].startswith("Generic PLA @"))
        generic_pla = self.lib.get("GEN-PLA")["orca_filament_id"]
        entry = self.lib.set_orca("BBL-PLA-BASIC", generic_pla)       # system profiles too
        self.assertTrue(entry["orca_filament_id_custom"])
        with open(self.path) as f:
            self.assertEqual(json.load(f)["orca_filament_ids"], {"BBL-PLA-BASIC": generic_pla})
        reloaded = FilamentLibrary(self.path)
        self.assertEqual(reloaded.get("BBL-PLA-BASIC")["orca_filament_id"], generic_pla)
        entry = self.lib.set_orca("BBL-PLA-BASIC", "")
        self.assertFalse(entry["orca_filament_id_custom"])
        with self.assertRaises(LibraryError):
            self.lib.set_orca("BBL-PLA-BASIC", "bad id!")

    def test_tag_profile_carries_orca_id_and_material_fallback(self):
        m = make_manager(self.lib, [[{}]])
        m.library_resolve_tag(m.instances[0], 0, "A01-K1", "", None, "Bambu Lab", None)
        inv = m.instances[0].inventory[0]
        self.assertEqual(inv["custom_name"], "Bambu PLA Matte @System")
        self.assertEqual(inv["orca_filament_id"], self.lib.get("BBL-PLA-MATTE")["orca_filament_id"])
        self.assertEqual(self.lib.material_orca_id("petg"), self.lib.get("GEN-PETG")["orca_filament_id"])


class TestRfidSyncSwitch(unittest.TestCase):
    def test_saved_and_reads_tags_when_switched_on(self):
        m = AceManager.__new__(AceManager)
        m.state = Mock()
        m.state.get = Mock(return_value={})
        inst = Mock()
        inst.instance_num = 0
        inst.inventory = [{"rfid": True, "status": "ready"}, {"status": "ready"}, {}, {}]
        m.set_rfid_sync(inst, True)
        self.assertTrue(inst.rfid_inventory_sync_enabled)
        m.state.set_and_save.assert_called_with("ace_rfid_sync", {"0": True})
        inst._query_rfid_full_data.assert_called_once_with(0)


class TestRfidRecheck(unittest.TestCase):
    """A tag read only after the preload still replaces the old profile."""

    def make_instance(self):
        from ace.instance import AceInstance
        inst = AceInstance.__new__(AceInstance)
        inst.inventory = [{"status": "ready", "rfid": False, "material": "PLA", "color": [0, 0, 0]}]
        inst.rfid_inventory_sync_enabled = True
        inst._rfid_recheck_slots = set()
        inst._info = {"status": "busy", "slots": [{"status": "preload"}]}
        inst.reactor = Mock(NEVER=-1)
        inst.reactor.monotonic.return_value = 0.0
        inst._query_rfid_full_data = Mock()
        return inst

    def test_queries_once_the_ace_is_idle(self):
        inst = self.make_instance()
        inst._schedule_rfid_recheck(0)
        check = inst.reactor.register_timer.call_args[0][0]
        self.assertEqual(check(2.0), 2.0 + inst.RFID_RECHECK_DELAY_S)   # still preloading
        inst._query_rfid_full_data.assert_not_called()
        inst._info = {"status": "ready", "slots": [{"status": "ready"}]}
        self.assertEqual(check(4.0), -1)
        inst._query_rfid_full_data.assert_called_once_with(0)

    def test_skips_when_the_tag_was_already_read(self):
        inst = self.make_instance()
        inst._schedule_rfid_recheck(0)
        inst.inventory[0]["rfid"] = True
        inst.reactor.register_timer.call_args[0][0](2.0)
        inst._query_rfid_full_data.assert_not_called()


if __name__ == "__main__":
    unittest.main()
