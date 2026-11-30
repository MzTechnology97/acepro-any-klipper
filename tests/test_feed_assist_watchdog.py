"""SV08: ACE1 feed assist watchdog - feed_assist_count must grow while the extruder pulls."""
import unittest
from unittest.mock import Mock, patch

from ace.instance import AceInstance


def make(state="printing"):
    inst = AceInstance.__new__(AceInstance)
    inst.instance_num = 0
    inst._feed_assist_index = 0
    inst._pending_feed_assist_restore = -1
    inst._feed_assist_restore_attempts = 5
    inst._info = {"feed_assist_count": 10}
    inst._is_slot_empty = Mock(return_value=False)
    inst._manager_toolchange_in_progress = Mock(return_value=False)
    inst.gcode = Mock()
    inst.reactor = Mock()
    inst.e_pos = 0.0
    extruder = Mock()
    extruder.find_past_position = lambda t: inst.e_pos
    toolhead = Mock()
    toolhead.get_extruder = Mock(return_value=extruder)
    print_stats = Mock()
    print_stats.get_status = Mock(return_value={"state": state})
    inst.printer = Mock()
    inst.printer.lookup_object = lambda name: {
        "print_stats": print_stats, "toolhead": toolhead, "mcu": Mock()}[name]
    return inst


class TestAce1Watchdog(unittest.TestCase):
    def test_stalled_count_queues_restore(self):
        inst = make()
        inst._reconcile_ace1_feed_assist()      # baseline
        inst.e_pos = 299.0
        inst._reconcile_ace1_feed_assist()
        self.assertEqual(inst._pending_feed_assist_restore, -1)
        inst.e_pos = 301.0
        inst._reconcile_ace1_feed_assist()
        self.assertEqual(inst._pending_feed_assist_restore, 0)
        self.assertEqual(inst._feed_assist_restore_attempts, 0)

    def test_growing_count_is_fine(self):
        inst = make()
        inst._reconcile_ace1_feed_assist()
        for step in range(1, 8):
            inst.e_pos = step * 100.0
            inst._info["feed_assist_count"] += 1
            inst._reconcile_ace1_feed_assist()
        self.assertEqual(inst._pending_feed_assist_restore, -1)

    def test_not_printing_resets(self):
        inst = make(state="paused")
        inst._reconcile_ace1_feed_assist()
        inst.e_pos = 1000.0
        inst._reconcile_ace1_feed_assist()
        self.assertEqual(inst._pending_feed_assist_restore, -1)
        self.assertIsNone(inst._ace1_fa_base)


class TestStartReply(unittest.TestCase):
    """ACE1 answers start_feed_assist with code 0 even when it refuses."""

    def make(self, ace2=False):
        inst = AceInstance.__new__(AceInstance)
        inst.instance_num = 0
        inst._feed_assist_index = -1
        inst._pending_feed_assist_restore = -1
        inst._feed_assist_restore_attempts = 3
        inst.protocol = Mock()
        inst.protocol.feed_assist_causes_busy = Mock(return_value=ace2)
        inst.gcode = Mock()
        inst.serial_mgr = Mock()
        inst.wait_ready = Mock()
        inst.sent = []
        inst.send_request = lambda request, callback: inst.sent.append(callback)
        return inst

    def test_accepted_only_on_success(self):
        inst = self.make()
        ok = inst._feed_assist_start_accepted
        self.assertTrue(ok({"code": 0, "msg": "success"}))
        self.assertFalse(ok({"code": 0, "msg": "FORBIDDEN"}))
        self.assertFalse(ok({"code": 0, "msg": "empty"}))   # real reply, empty slot
        self.assertFalse(ok({"code": 0, "msg": ""}))
        self.assertFalse(ok({"code": 1, "msg": "success"}))
        self.assertFalse(ok(None))
        self.assertTrue(self.make(ace2=True)._feed_assist_start_accepted({"code": 0, "msg": ""}))

    def test_refused_start_queues_a_retry(self):
        inst = self.make()
        with patch.object(AceInstance, "state", new=Mock()):
            inst._enable_feed_assist(0)
            self.assertEqual(inst._feed_assist_index, 0)
            inst.sent[0]({"code": 0, "msg": "FORBIDDEN"})
        self.assertEqual(inst._feed_assist_index, -1)
        self.assertEqual(inst._pending_feed_assist_restore, 0)
        self.assertEqual(inst._feed_assist_restore_attempts, 0)

    def test_accepted_start_is_kept(self):
        inst = self.make()
        with patch.object(AceInstance, "state", new=Mock()):
            inst._enable_feed_assist(2)
            inst.sent[0]({"code": 0, "msg": "success"})
        self.assertEqual(inst._feed_assist_index, 2)
        self.assertEqual(inst._pending_feed_assist_restore, -1)


if __name__ == "__main__":
    unittest.main()
