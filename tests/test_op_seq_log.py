"""SV08: the OpenACE op_seq ticket of motion replies is written to klippy.log."""
import threading
import unittest
from unittest.mock import Mock

from ace.serial_manager import AceSerialManager


def make():
    sm = AceSerialManager.__new__(AceSerialManager)
    sm.instance_num = 0
    sm._lock = threading.RLock()
    sm._callback_map = {7: Mock(), 8: Mock()}
    sm.inflight = {7: 0., 8: 0.}
    sm._op_methods = {7: "feed_filament"}
    sm._recently_dispatched_ids = {}
    sm.RECENT_DISPATCH_WINDOW = 5.0
    sm.reactor = Mock()
    sm.reactor.monotonic.return_value = 100.
    return sm


class TestOpSeqLog(unittest.TestCase):
    def test_logs_the_ticket_of_a_motion_reply(self):
        sm = make()
        with self.assertLogs(level="INFO") as log:
            cb, solicited = sm.dispatch_response({"id": 7, "code": 0, "msg": "success", "op_seq": 13})
        self.assertTrue(solicited)
        self.assertIn("feed_filament op_seq=13 code=0", log.output[0])
        self.assertEqual(sm._op_methods, {})

    def test_other_replies_are_not_logged(self):
        sm = make()
        with self.assertNoLogs(level="INFO"):
            sm.dispatch_response({"id": 8, "code": 0, "msg": "success"})


if __name__ == "__main__":
    unittest.main()
