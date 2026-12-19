"""SV08: RFID tag passes during a print only on the printed slot, and only if its spool showed a tag."""
import unittest
from unittest.mock import Mock, patch
from ace.instance import AceInstance


def make_ace(printing=True, tool=2, tag_seen=()):
    ace = Mock(instance_num=0, firmware_update_active=False, _tag_pass_key=None,
               TAG_PASS_KEY=16, TAG_PASS_PERIOD_MS=250, TAG_PASS_PERIOD_S=1.)
    ace._tag_seen = set(tag_seen)
    ace._tag_pass_next_poll = 0
    ace._tag_pass_key_retry_at = 0
    ace.tool_offset = 0
    ace.serial_mgr.device_info = {"fa_rfid_tag_passes": 1}
    ace.reactor.monotonic.return_value = 100.
    ace._is_printing_or_paused.return_value = printing
    ace.manager.state.get.side_effect = lambda k, d=None: tool if k == "ace_current_index" else d
    ace.protocol.build_debug_request.side_effect = lambda m, p: {"method": m, "params": p}
    return ace


def written(ace):
    return [c.args[0]["params"]["value"] for c in ace.send_request.call_args_list
            if c.args[0]["method"] == "runtime_config"]


class TagPassGateTests(unittest.TestCase):
    def sync(self, ace):
        with patch("ace.instance.get_ace_instance_and_slot_for_tool",
                   lambda t: (ace, t) if 0 <= t < 4 else (None, -1)):
            AceInstance._sync_tag_pass_key(ace)

    def test_tagless_printed_slot_turns_polling_off_once(self):
        ace = make_ace(tool=2)
        self.sync(ace)
        self.sync(ace)
        self.assertEqual(written(ace), [0])

    def test_tagged_printed_slot_keeps_polling(self):
        ace = make_ace(tool=2, tag_seen={2})
        self.sync(ace)
        self.assertEqual(written(ace), [250])

    def test_tag_on_another_slot_does_not_count(self):
        ace = make_ace(tool=2, tag_seen={0})
        self.sync(ace)
        self.assertEqual(written(ace), [0])

    def test_outside_a_print_polling_stays_on_for_loads(self):
        ace = make_ace(printing=False, tool=2)
        self.sync(ace)
        self.assertEqual(written(ace), [250])

    def test_refusal_is_retried_later(self):
        ace = make_ace(tool=2)
        self.sync(ace)
        reply = ace.send_request.call_args.args[1]
        reply({"code": 1, "msg": "busy"})
        self.assertIsNone(ace._tag_pass_key)
        self.sync(ace)                                  # within 30 s: no new write
        self.assertEqual(written(ace), [0])
        ace.reactor.monotonic.return_value = 131.
        self.sync(ace)
        self.assertEqual(written(ace), [0, 0])

    def test_host_poll_skips_a_tagless_slot(self):
        ace = make_ace(tool=2)
        ace.manager.spool_remaining.tag_pass_slot.return_value = 2
        AceInstance._maybe_poll_tag_passes(ace)
        ace.send_request.assert_not_called()
        ace._tag_seen.add(2)
        AceInstance._maybe_poll_tag_passes(ace)
        self.assertEqual(ace.send_request.call_args.args[0]["params"], {"tag_passes": 1})


class AbsenceKeyTests(unittest.TestCase):
    def make(self):
        ace = make_ace()
        ace._absence_key = None
        ace._absence_key_retry_at = 0
        ace.ABSENCE_KEY, ace.ABSENCE_MS = AceInstance.ABSENCE_KEY, AceInstance.ABSENCE_MS
        return ace

    def sync(self, ace, reply=None):
        AceInstance._sync_absence_key(ace)
        if reply is not None:
            ace.send_request.call_args.args[1](reply)

    def test_written_once(self):
        ace = self.make()
        self.sync(ace, {"code": 0})
        self.sync(ace)
        self.assertEqual(written(ace), [10000])
        self.assertEqual(ace.send_request.call_args.args[0]["params"]["key"], 30)

    def test_old_firmware_is_not_asked_again(self):
        ace = self.make()
        self.sync(ace, {"code": 1, "msg": "invalid key or value"})
        ace.reactor.monotonic.return_value = 1000.
        self.sync(ace)
        self.assertEqual(written(ace), [10000])

    def test_other_refusal_retried_after_30_s(self):
        ace = self.make()
        self.sync(ace, {"code": 1, "msg": "unavailable"})
        self.sync(ace)
        self.assertEqual(written(ace), [10000])
        ace.reactor.monotonic.return_value = 131.
        self.sync(ace)
        self.assertEqual(written(ace), [10000, 10000])


class TagSeenTrackingTests(unittest.TestCase):
    def status(self, ace, st, rfid):
        slots = [{"index": i, "status": ace.inventory[i]["status"], "rfid": 0} for i in range(4)]
        slots[1] = {"index": 1, "status": st, "rfid": rfid}
        AceInstance._status_update_callback(ace, {"result": {"slots": slots}})

    def make(self, saved=None):
        from test_slot_profile_clear import make_ace as make_inv_ace
        ace = make_inv_ace()
        ace._tag_seen = set()
        ace._tag_seen_loaded = False
        ace.TAG_SEEN_VAR = AceInstance.TAG_SEEN_VAR
        store = {"ace_tag_slots": saved} if saved is not None else {}
        ace.manager.state.get.side_effect = lambda k, d=None: store.get(k, -1 if k == "ace_current_index" else d)
        ace.manager.state.set_and_save.side_effect = store.__setitem__
        for name in ("_set_tag_seen", "_load_tag_seen"):
            setattr(ace, name, (lambda n: lambda *a: getattr(AceInstance, n)(ace, *a))(name))
        return ace, store

    def test_tagged_slot_survives_a_restart(self):
        ace, store = self.make()
        self.status(ace, "ready", 2)
        self.assertEqual(store["ace_tag_slots"], {"0": [1]})
        ace2, _ = self.make(saved=store["ace_tag_slots"])
        self.status(ace2, "ready", 0)      # the ACE forgot the tag after a power cycle
        self.assertIn(1, ace2._tag_seen)
        self.status(ace2, "empty", 0)
        self.assertNotIn(1, ace2._tag_seen)
        self.assertEqual(store["ace_tag_slots"], {"0": [1]})   # ace2's own store was written

    def test_tag_seen_until_the_spool_leaves(self):
        ace, _ = self.make()
        self.status(ace, "ready", 0)
        self.assertNotIn(1, ace._tag_seen)
        self.status(ace, "ready", 1)       # the ACE's "scanned, no tag" (seen on tagless spools)
        self.assertNotIn(1, ace._tag_seen)
        self.status(ace, "ready", 2)       # a tag was read (a Bambu tag reports 2 as well)
        self.assertIn(1, ace._tag_seen)
        self.status(ace, "ready", 0)       # stays: the spool did not change
        self.assertIn(1, ace._tag_seen)
        self.status(ace, "empty", 0)
        self.assertNotIn(1, ace._tag_seen)


class AbsenceMmKeyTests(unittest.TestCase):
    def make(self):
        ace = make_ace()
        ace.ABSENCE_MM_KEY, ace.ABSENCE_MM = AceInstance.ABSENCE_MM_KEY, AceInstance.ABSENCE_MM
        ace._absence_mm = None
        return ace

    def test_key_31_written_and_remembered(self):
        ace = self.make()
        AceInstance._sync_absence_mm(ace)
        self.assertEqual(ace.send_request.call_args.args[0]["params"], {"key": 31, "value": 50})
        ace.send_request.call_args.args[1]({"code": 0})
        self.assertEqual(ace._absence_mm, 50)

    def test_old_firmware_stays_time_based(self):
        ace = self.make()
        AceInstance._sync_absence_mm(ace)
        ace.send_request.call_args.args[1]({"code": 1, "msg": "invalid key or value"})
        self.assertIsNone(ace._absence_mm)

    def test_key_30_accepted_brings_key_31(self):
        ace = make_ace()
        ace._absence_key, ace._absence_key_retry_at = None, 0
        ace.ABSENCE_KEY, ace.ABSENCE_MS = AceInstance.ABSENCE_KEY, AceInstance.ABSENCE_MS
        AceInstance._sync_absence_key(ace)
        ace.send_request.call_args.args[1]({"code": 0})
        ace._sync_absence_mm.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
