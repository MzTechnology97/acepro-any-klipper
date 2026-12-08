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


class TagSeenTrackingTests(unittest.TestCase):
    def status(self, ace, st, rfid):
        slots = [{"index": i, "status": ace.inventory[i]["status"], "rfid": 0} for i in range(4)]
        slots[1] = {"index": 1, "status": st, "rfid": rfid}
        AceInstance._status_update_callback(ace, {"result": {"slots": slots}})

    def test_tag_seen_until_the_spool_leaves(self):
        from test_slot_profile_clear import make_ace as make_inv_ace
        ace = make_inv_ace()
        ace._tag_seen = set()
        self.status(ace, "ready", 0)
        self.assertNotIn(1, ace._tag_seen)
        self.status(ace, "ready", 1)       # a tag answered (unreadable Bambu tags too)
        self.assertIn(1, ace._tag_seen)
        self.status(ace, "ready", 0)       # stays: the spool did not change
        self.assertIn(1, ace._tag_seen)
        self.status(ace, "empty", 0)
        self.assertNotIn(1, ace._tag_seen)


if __name__ == "__main__":
    unittest.main()
