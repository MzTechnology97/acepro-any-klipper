"""Runout/swap messages name the ACE slot (1-based), not the T number."""
import unittest
from unittest.mock import patch
from ace import config


class SlotLabelTests(unittest.TestCase):
    def test_slot_label(self):
        with patch.dict(config.ACE_INSTANCES, {0: object(), 1: object()}, clear=True), \
                patch.object(config, "_tool_base", 0):
            self.assertEqual(config.slot_label(0), "Slot 1")
            self.assertEqual(config.slot_label(3), "Slot 4")
            self.assertEqual(config.slot_label(5), "ACE 2 Slot 2")
            self.assertEqual(config.slot_label(9), "T9")   # not an ACE tool


if __name__ == "__main__":
    unittest.main()
