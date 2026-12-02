"""Per-slot extruder sync setting (ACE_SET_SYNC): kept per tool, survives an empty slot."""
import unittest
from unittest.mock import Mock, patch

from ace import commands


class TestSetSync(unittest.TestCase):
    def run_cmd(self, store, **params):
        manager = Mock()
        manager.state.get = lambda k, d=None: store.get(k, d)
        manager.state.set_and_save = lambda k, v: store.__setitem__(k, v)
        manager._sync_supported.return_value = False
        gcmd = Mock()
        gcmd.get_int = lambda name, default=None, **kw: params.get(name, default)
        with patch.object(commands, "ace_get_manager", return_value=manager), \
                patch.object(commands, "get_instance_from_tool", side_effect=lambda t: 0 if t < 4 else -1):
            commands.cmd_ACE_SET_SYNC(gcmd)
        return gcmd

    def test_on_off_per_tool(self):
        store = {}
        gcmd = self.run_cmd(store, T=2, ENABLE=1)
        self.assertEqual(store["ace_sync_tools"], [2])
        self.assertIn("no extruder sync yet", gcmd.respond_info.call_args[0][0])
        self.run_cmd(store, T=0, ENABLE=1)
        self.assertEqual(store["ace_sync_tools"], [0, 2])
        self.run_cmd(store, T=2, ENABLE=0)
        self.assertEqual(store["ace_sync_tools"], [0])

    def test_not_an_ace_slot(self):
        gcmd = Mock()
        gcmd.error = ValueError
        gcmd.get_int = lambda name, default=None, **kw: {"T": 9}.get(name, default)
        with patch.object(commands, "ace_get_manager", return_value=Mock()), \
                patch.object(commands, "get_instance_from_tool", return_value=-1):
            with self.assertRaises(ValueError):
                commands.cmd_ACE_SET_SYNC(gcmd)
