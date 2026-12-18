"""Driver behaviours switched from Mainsail (ACE_SET_LOGIC), saved across restarts."""
import unittest
from unittest.mock import Mock, patch

from ace import commands
from ace.manager import AceManager


def run_cmd(manager, store, **params):
    manager.state.get = lambda k, d=None: store.get(k, d)
    manager.state.set_and_save = lambda k, v: store.__setitem__(k, v)
    gcmd = Mock()
    gcmd.error = ValueError
    gcmd.get = lambda name, default=None: params.get(name, default)
    gcmd.get_int = lambda name, default=None, **kw: params.get(name, default)
    with patch.object(commands, "ace_get_manager", return_value=manager):
        commands.cmd_ACE_SET_LOGIC(gcmd)
    return gcmd


class TestSetLogic(unittest.TestCase):
    def test_saved_and_handoff_follows(self):
        store, manager = {}, Mock()
        run_cmd(manager, store, NAME="stall_pause", ENABLE=0)
        run_cmd(manager, store, NAME="Spool_Handoff", ENABLE=0)
        self.assertEqual(store["ace_logic"], {"stall_pause": False, "spool_handoff": False})
        self.assertIs(manager.spool_handoff.enabled, False)
        run_cmd(manager, store, NAME="stall_pause", ENABLE=1)
        self.assertIs(store["ace_logic"]["stall_pause"], True)

    def test_unknown_name(self):
        with self.assertRaises(ValueError):
            run_cmd(Mock(), {}, NAME="bogus", ENABLE=1)

    def test_defaults(self):
        manager = AceManager.__new__(AceManager)
        manager.state = Mock()
        manager.state.get = lambda k, d=None: {"ace_logic": {"auto_unload": False}}.get(k, d)
        manager.ace_config = {"spool_handoff": True}
        self.assertIs(manager.logic("auto_unload"), False)   # saved value
        self.assertIs(manager.logic("stall_pause"), True)    # default on
        self.assertIs(manager.logic("spool_handoff"), True)  # from the config
        self.assertIs(manager.logic("orbiter_follow"), False)  # untested: starts off


if __name__ == "__main__":
    unittest.main()
