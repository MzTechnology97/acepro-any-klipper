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

    def test_spool_new(self):
        self.assertEqual(self.est.set_spool(1, total_m=100, percent=40)["used_m"], 60.0)
        self.assertEqual(self.est.status()["1"]["remaining_m"], 40.0)
        with self.assertRaises(ValueError):
            self.est.set_spool(2)


if __name__ == "__main__":
    unittest.main()
