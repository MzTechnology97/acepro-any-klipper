"""Klipper's remaining-filament estimate per ACE spool (extras/ace/spool_remaining.py)."""
import unittest
from unittest.mock import Mock, patch

from ace import spool_remaining as sr


class FakeState(dict):
    def set_and_save(self, key, value):
        self[key] = value


def slot(material, color=(255, 255, 255), status="ready"):
    return {"status": status, "material": material, "color": list(color)}


class TestSpoolRemaining(unittest.TestCase):
    def setUp(self):
        self.stats = {"state": "standby", "filament_used": 0.0}
        m = Mock()
        m.state = FakeState(ace_current_index=0)
        m.filament_library.get = Mock(return_value=None)
        m.get_ace_global_enabled = Mock(return_value=True)
        m.printer.lookup_object = Mock(return_value=Mock(get_status=lambda t: dict(self.stats)))
        self.ace = Mock(inventory=[slot("PETG"), slot("PLA", (0, 0, 0)), slot("", status="empty"), slot("ABS")])
        self.patches = [patch.object(sr, "ACE_INSTANCES", {0: self.ace}),
                        patch.object(sr, "get_tool_offset", lambda n: n * 4)]
        for p in self.patches:
            p.start()
        self.est = sr.SpoolRemaining(m)
        self.est.sync_slots()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_lengths(self):
        self.assertEqual((sr.material_length_m("pla-silk"), sr.material_length_m("PA12-CF"),
                          sr.material_length_m("???")), (335.0, 355.0, 330.0))
        self.assertEqual(sorted(self.est.status()), ["0", "1", "3"])
        self.assertEqual(self.est.status()["0"]["remaining_m"], 327.0)

    def test_print_consumption_and_slot_changes(self):
        self.stats.update(state="printing", filament_used=1000.0)
        self.est.sample()                                   # first sample: baseline only
        self.stats["filament_used"] = 33700.0
        self.est.sample()
        self.assertEqual(self.est.status()["0"]["remaining_m"], 294.3)
        self.ace.inventory[0]["status"] = "feeding"         # transient: estimate kept
        self.est.sync_slots()
        self.assertIn("0", self.est.status())
        self.ace.inventory[0] = slot("PETG", (255, 0, 0))   # another spool: starts full
        self.est.sync_slots()
        self.assertEqual(self.est.status()["0"]["percent"], 100.0)
        self.ace.inventory[3]["status"] = "empty"           # removed: estimate ends
        self.est.sync_slots()
        self.assertNotIn("3", self.est.status())

    def test_fallback_order(self):
        lib = {"P1": {"material": "PLA", "nominal_length_m": 250.0}, "W1": {"material": "PETG", "nominal_weight_g": 750}}
        self.est.manager.filament_library.get = lambda fid: lib.get(fid)
        self.assertEqual(self.est.nominal({"material": "PLA", "filament_length_m": 240}), (240.0, "tag"))
        self.assertEqual(self.est.nominal({"material": "PLA", "filament_id": "P1"}), (250.0, "profile"))
        self.assertEqual(self.est.nominal({"material": "PETG", "filament_id": "W1"}), (245.2, "weight"))
        self.assertEqual(self.est.nominal({"material": "PLA", "spool_weight_g": 500}), (167.5, "weight"))
        self.assertEqual(self.est.nominal({"material": "ABS"}), (400.0, "material"))
        self.assertEqual(self.est.status()["0"]["remaining_g"], 1000)
        # a profile length set later rescales the estimate at the same percentage
        self.est.data["0"]["used_m"] = 163.5
        self.ace.inventory[0]["filament_id"] = "W1"
        self.est.sync_slots()
        self.assertEqual((self.est.status()["0"]["percent"], self.est.status()["0"]["length_source"]), (50.0, "weight"))
        # the tag's length wins and is kept when the ACE reboots and forgets it
        self.ace.inventory[0]["filament_length_m"] = 300
        self.est.sync_slots()
        self.assertEqual(self.est.status()["0"]["length_source"], "tag")
        del self.ace.inventory[0]["filament_length_m"]
        self.est.sync_slots()
        self.assertEqual((self.est.status()["0"]["total_m"], self.est.status()["0"]["percent"]), (300.0, 50.0))

    def test_circumference(self):
        self.assertEqual(sr.percent_from_circumference(508.3, "Bambu Lab"), 100.0)
        # new 1 kg Bambu spool measured on the ACE, ~2.5 m used (2026-12-09)
        self.assertEqual(sr.percent_from_circumference(487.3 * sr.ROTATION_SCALE, "Bambu Lab"), 99.1)
        self.assertEqual(sr.percent_from_circumference(284.7, "bambulab"), 0.0)
        self.assertEqual(sr.percent_from_circumference(400.0, "bambu"), 44.5)
        self.assertEqual(sr.percent_from_circumference(540.4, "ACME"), 100.0)

    def test_rotation_calibration(self):
        """Tag passes every 400 mm of extrusion on a Bambu spool -> 416 mm on the K2 scale -> 51.9 % left."""
        self.est.manager.filament_library.get = lambda fid: {"material": "PETG", "brand": "Bambu Lab"}
        self.ace.inventory[0]["filament_id"] = "B1"
        self.patches.append(patch.object(sr, "get_instance_from_tool", lambda t: 0))
        self.patches.append(patch.object(sr, "get_local_slot", lambda t, i: t))
        for p in self.patches[-2:]:
            p.start()
        self.stats["state"] = "printing"
        self.assertEqual(self.est.tag_pass_slot(0), 0)
        rate, centres, pct = 10.0, [10.0, 50.0, 90.0, 130.0], None   # mm/s, a pass every 40 s
        for now in range(1, 141):
            self.stats["filament_used"] = rate * now
            passes = [["b1a2b3c4", int((now - c + 0.5) * 1000), int((now - c - 0.5) * 1000), 4, 0]
                      for c in centres if now >= c + 1.5]
            passes.append(["99887766", 120000, 200, 255, 4])          # paired slot's tag, always open
            pct = self.est.on_tag_passes(0, {"available": True, "ring": True, "slot": 0, "passes": passes}, float(now))
            if pct is not None:
                break
        self.assertEqual(pct, 51.9)
        self.assertEqual(self.est.status()["0"]["calibrated"], "rotation")
        self.assertAlmostEqual(self.est.status()["0"]["percent"], 51.9, delta=0.1)
        self.assertIsNone(self.est.tag_pass_slot(0))                    # calibrated once

    def test_spool_new(self):
        self.assertEqual(self.est.set_spool(1, total_m=100, percent=40)["used_m"], 60.0)
        self.assertEqual(self.est.status()["1"]["remaining_m"], 40.0)
        self.assertEqual(self.est.set_spool(0, weight_g=250)["total_m"], 81.8)
        self.est.sync_slots()                               # by hand: kept over the material length
        self.assertEqual(self.est.status()["0"]["total_m"], 81.8)
        with self.assertRaises(ValueError):
            self.est.set_spool(2)

    def test_remaining_grams_and_tagged_spools(self):
        # PETG 327 m/kg: 400 g = 130.8 m of the 327 m nominal
        self.assertEqual(self.est.set_spool(0, remaining_g=400)["total_m"], 327.0)
        self.assertEqual((self.est.status()["0"]["remaining_g"], self.est.status()["0"]["percent"]), (400, 40.0))
        self.assertEqual(self.est.set_spool(0, remaining_g=1500)["total_m"], 490.5)   # bigger than 1 kg
        self.assertEqual(self.est.status()["0"]["percent"], 100.0)
        # a tagged spool shows nothing until its remaining is measured or set
        self.ace.inventory[3]["rfid"] = True
        self.assertNotIn("3", self.est.status())
        self.est.set_spool(3, remaining_g=200)
        self.assertEqual(self.est.status()["3"]["remaining_g"], 200)
        # reinserted: the untagged spool is full again, the tagged one unknown again
        self.est.on_spool_inserted(0)
        self.est.on_spool_inserted(3)
        self.est.sync_slots()
        self.assertEqual(self.est.status()["0"]["percent"], 100.0)
        self.assertNotIn("3", self.est.status())


if __name__ == "__main__":
    unittest.main()
