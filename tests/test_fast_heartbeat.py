"""SV08: the ACE status is polled fast while a driver wait watches it (hurry)."""
import unittest
from unittest.mock import Mock

from ace.serial_manager import AceSerialManager


def make():
    sm = AceSerialManager.__new__(AceSerialManager)
    sm.instance_num = 0
    sm.heartbeat_interval = 1.0
    sm._fast_until = 0.0
    sm._last_status_request_time = 0
    sm.heartbeat_timer = "timer"
    sm.reactor = Mock()
    sm.reactor.NOW = 0.0
    sm.reactor.monotonic = Mock(return_value=100.0)
    sm._send_heartbeat_request = Mock()
    return sm


class TestFastHeartbeat(unittest.TestCase):
    def test_slow_when_nobody_waits(self):
        sm = make()
        self.assertEqual(sm._heartbeat_tick(100.0), 101.0)

    def test_fast_while_hurried_then_slow_again(self):
        sm = make()
        sm.hurry()
        sm.reactor.update_timer.assert_called_once_with("timer", 0.0)  # first poll now
        self.assertEqual(sm._heartbeat_tick(100.0), 100.25)
        sm.hurry()                                    # already fast: no extra poll
        sm.reactor.update_timer.assert_called_once()
        sm.reactor.monotonic.return_value = 102.5     # 2 s after the last hurry
        self.assertEqual(sm._heartbeat_tick(102.5), 103.5)

    def test_configured_faster_interval_wins(self):
        sm = make()
        sm.heartbeat_interval = 0.2
        sm.hurry()
        self.assertAlmostEqual(sm._heartbeat_tick(100.0), 100.2)


if __name__ == "__main__":
    unittest.main()
