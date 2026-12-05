"""The OrcaSlicer plugin's pure functions (orca_plugin/ace_pro_slots.py), without OrcaSlicer."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "orca_plugin"))
import ace_pro_slots as plugin  # noqa: E402

STATUS = {
    "ace": {"ace_instances": 1, "ace_pro_enabled": True, "current_index": 3,
            "spool_remaining": {"0": {"total_m": 335.0, "remaining_m": 100.5, "percent": 30.0, "source": "klipper"}},
            "external_spool": {"tool": 4, "status": "ready", "material": "PETG", "color": [255, 255, 255]}},
    "ace_instance_0": {"temp": 45, "dryer_status": {"status": "drying"}, "connection_state": "connected", "slots": [
        {"tool": 0, "status": "ready", "material": "PLA", "color": [247, 230, 222], "name": "Bambu PLA Basic",
         "orca_filament_id": "OFoiVqVM", "temp": 220},
        {"tool": 1, "status": "ready", "material": "PETG-CF", "color": [0, 0, 0]},
        {"tool": 2, "status": "ready", "material": "PETG", "color": [255, 255, 255]},
        {"tool": 3, "status": "empty", "material": "", "color": [0, 0, 0]},
    ]},
}


class TestAceProSlots(unittest.TestCase):
    def setUp(self):
        self.units = plugin.ace_units(STATUS)
        self.slots = self.units[0]["slots"]

    def test_units_and_external(self):
        self.assertEqual((len(self.slots), self.slots[0]["color"], self.units[0]["drying"]), (4, "#F7E6DE", True))
        self.assertEqual(plugin.external_slot(STATUS)["tool"], 4)
        self.assertEqual([b["remaining"] for b in self.slots], [30.0, None, None, None])
        self.assertEqual(plugin.build_ams(self.units)["ams"][0]["tray"][0]["remain"], 30)

    def test_propose_material_then_colour(self):
        fils = [{"type": "petg", "color": "#101010"}, {"type": "PLA", "color": "#0000FF"},
                {"type": "ABS", "color": "#FF0000"}]
        mapping = plugin.propose_map(fils, self.slots)
        self.assertEqual(mapping, {0: 2, 1: 0})                     # PETG-CF is not PETG, ABS has no slot
        self.assertEqual(plugin.check_map(fils, {0: 1, 1: 0, 2: 3}, self.slots),
                         {0: "material", 1: "color", 2: "not_ready"})

    def test_map_line_written_once(self):
        self.assertIsNone(plugin.map_line({0: 2}, [0, 1]))           # T2 without a slot: printer decides
        line = plugin.map_line({0: 2, 1: 0}, [0, 1])
        with tempfile.NamedTemporaryFile("w", suffix=".gcode", delete=False) as handle:
            handle.write("; HEADER_BLOCK_START\nG28\n; filament used [mm] = 10.0,0.0,5\n")
        try:
            plugin.write_map_line(handle.name, "; ACE_TOOL_MAP = 0:1\n")
            plugin.write_map_line(handle.name, line)               # a second export replaces it
            with open(handle.name) as f:
                text = f.read()
            self.assertEqual(plugin.used_tools(handle.name), [0, 2])
        finally:
            os.unlink(handle.name)
        self.assertEqual(text, "; HEADER_BLOCK_START\n; ACE_TOOL_MAP = 0:2,1:0\nG28\n; filament used [mm] = 10.0,0.0,5\n")

    def test_print_dialog_and_trays(self):
        trays = {0: 0, 1: 1, 2: 2, 3: 3}
        self.assertEqual(plugin.print_dialog_map("[2, -1, 254]", "", trays), {0: 2})
        self.assertEqual(plugin.print_dialog_map("", '[{"ams_id": 0, "slot_id": 1}]', trays), {0: 1})
        ams = plugin.build_ams(self.units)
        tray = ams["ams"][0]["tray"][0]
        self.assertEqual((tray["tray_info_idx"], tray["tray_color"], ams["tray_exist_bits"]), ("OFoiVqVM", "F7E6DEFF", "7"))
        self.assertEqual(plugin.parse_host("http://10.10.1.22:7125/"), ("10.10.1.22", "7125", False))

    def test_runout_order(self):
        # the group [0, 2] reordered by hand keeps the other group's order in front
        self.assertEqual(plugin.merged_runout_order([3, 1, 0, 2], [2, 0]), [3, 1, 2, 0])
        self.assertEqual(plugin.merged_runout_order([3, 1, 0, 2], [0, 2], manual=False), [3, 1])
        self.assertEqual(plugin.runout_order_script([]), "ACE_SET_RUNOUT_ORDER ORDER=AUTO")
        self.assertEqual(plugin.runout_order_script([3, 1]), "ACE_SET_RUNOUT_ORDER ORDER=3,1")


if __name__ == "__main__":
    unittest.main()
