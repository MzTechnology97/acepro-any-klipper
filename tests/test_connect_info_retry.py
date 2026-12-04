"""A get_info timeout right after connect (ACE still booting) is retried, not stored as empty."""
import unittest
from unittest.mock import Mock

from ace.serial_manager import AceSerialManager


class TestConnectInfoRetry(unittest.TestCase):
    def test_timeout_retries_then_stores(self):
        m = AceSerialManager.__new__(AceSerialManager)
        sent = []
        m.send_request = lambda request, callback: sent.append(callback)
        m.protocol = Mock()
        m.is_connected = Mock(return_value=True)
        m.reactor = Mock()
        m.reactor.monotonic = Mock(return_value=0.0)
        m.reactor.register_callback = lambda cb, when: cb(None)
        m._log_info_response = Mock()
        m._request_connect_info(3)
        sent[0](None)  # first get_info timed out
        self.assertEqual(len(sent), 2)
        m._log_info_response.assert_not_called()
        sent[1]({"result": {"fa_rfid_scan_jobs": 1}})
        m._log_info_response.assert_called_once()


if __name__ == "__main__":
    unittest.main()
