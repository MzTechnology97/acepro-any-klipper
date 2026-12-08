"""SV08: a failed unload leaves the filament taut at the toolhead, which presses the
Orbiter unload button, whose macro asks ACE_CHANGE_TOOL TOOL=-1 again. The retry waits."""
import unittest
from unittest.mock import Mock, patch

import ace.commands
from ace.commands import UNLOAD_RETRY_HOLD_S, cmd_ACE_CHANGE_TOOL
from ace.manager import AceManager


def make_manager(now, failed_at, failures=2):
    m = Mock()
    m.get_ace_global_enabled.return_value = True
    m.reactor.monotonic.return_value = now
    m.unload_failed_at = failed_at
    m.unload_failures = failures if failed_at is not None else 0
    m.state.get.return_value = 3
    m.smart_unload.return_value = True
    return m


def make_gcmd(force=0):
    g = Mock()
    g.get_int.side_effect = lambda name, default=None, **kw: force if name == "FORCE" else 0
    return g


class UnloadRetryHoldTests(unittest.TestCase):
    def run_unload(self, manager, gcmd):
        with patch.object(ace.commands, "get_printer", return_value=Mock()):
            cmd_ACE_CHANGE_TOOL(manager, gcmd, -1)

    def test_one_retry_then_stops(self):
        m = make_manager(100.0, 95.0, failures=1)
        self.run_unload(m, make_gcmd())
        m.smart_unload.assert_called_once_with(3)
        m, g = make_manager(100.0, 95.0, failures=2), make_gcmd()
        self.run_unload(m, g)
        m.smart_unload.assert_not_called()
        self.assertIn("FORCE=1", g.respond_info.call_args.args[0])

    def test_force_or_time_lets_it_run(self):
        m = make_manager(100.0, 95.0)
        self.run_unload(m, make_gcmd(force=1))
        m.smart_unload.assert_called_once_with(3)
        m = make_manager(100.0 + UNLOAD_RETRY_HOLD_S, 100.0)
        self.run_unload(m, make_gcmd())
        m.smart_unload.assert_called_once_with(3)

    def test_no_failure_runs(self):
        m = make_manager(100.0, None)
        self.run_unload(m, make_gcmd())
        m.smart_unload.assert_called_once_with(3)


class SmartUnloadRecordsFailureTests(unittest.TestCase):
    def make(self):
        m = Mock()
        m._toolchange_depth = 0
        m.state.get.return_value = 3
        m.reactor.monotonic.return_value = 42.0
        m.unload_failed_at = None
        m.unload_failures = 0
        m._note_unload = lambda ok: AceManager._note_unload(m, ok)
        return m

    def call(self, m):
        return AceManager.smart_unload(m, 3)

    def test_failures_in_a_row_and_success(self):
        m = self.make()
        m._smart_unload.return_value = False
        self.call(m)
        self.assertEqual((m.unload_failures, m.unload_failed_at), (1, 42.0))
        m._smart_unload.side_effect = Exception("jam")
        with self.assertRaises(Exception):
            self.call(m)
        self.assertEqual(m.unload_failures, 2)
        m._smart_unload.side_effect = None
        m._smart_unload.return_value = True
        self.call(m)
        self.assertEqual((m.unload_failures, m.unload_failed_at), (0, None))


if __name__ == "__main__":
    unittest.main()
