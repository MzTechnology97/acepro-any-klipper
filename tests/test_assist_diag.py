"""SV08: OpenACE feed assist diagnostics, decoded from replies recorded on the SV08's ACE."""
import unittest
from unittest.mock import Mock

from ace.assist_diag import AssistDiagnostics, decode_events, decode_snapshot

HISTORY = "020000000000000000000000000000003171000003ff020000000000000000000000000000f63200f27e000004ff020000000000000000000000000000f63200000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"  # noqa: E501
EVENTS = {"id": 1945, "code": 0, "msg": "success", "result": {"schema": 1, "history": HISTORY}}
assert len(HISTORY) == 224
SNAPSHOT = {"id": 370, "code": 0, "msg": "success", "result": {"schema": 2, "snapshot": (
    "dcb0010003020103a8790020d4810020987900200000ff000000000000000000000000ec10020800000101010100"
    "0101000000000000000000000000000000a00faa21000000000000010100010100")}}


class TestDecode(unittest.TestCase):
    def test_events(self):
        seq, events = decode_events(EVENTS)
        self.assertEqual(seq, 2)
        self.assertEqual([e["event"] for e in events], ["start_ack_empty", "host_stop_request"])
        self.assertEqual(events[0]["tick"], 28977)
        self.assertEqual(events[0]["presence"], [0, 1, 1, 0])
        self.assertEqual(events[1]["tick"] - events[0]["tick"], 3521)

    def test_snapshot(self):
        s = decode_snapshot(SNAPSHOT)
        self.assertEqual(s["uptime_ms"], 110812)
        self.assertEqual((s["op"], s["comm"]), (2, 1))
        self.assertIsNone(s["assist_slot"])
        self.assertEqual(s["presence"], [0, 1, 1, 0])
        self.assertEqual(s["slot_states"], [0, 1, 1, 0])

    def test_bad_replies(self):
        with self.assertRaises(ValueError):
            decode_events({"code": 400, "msg": "InvalidCommand"})
        with self.assertRaises(ValueError):
            decode_snapshot({"code": 0, "result": {"schema": 1}})


class TestCapture(unittest.TestCase):
    def make(self, info):
        inst = Mock()
        inst.instance_num = 0
        inst.serial_mgr.device_info = info
        inst.reactor.monotonic = Mock(return_value=100.0)
        inst.sent = []
        inst.send_request = lambda request, callback: inst.sent.append((request, callback))
        return inst, AssistDiagnostics(inst)

    def test_only_with_capable_firmware(self):
        inst, diag = self.make({"firmware": "CV1.3.863"})
        self.assertFalse(diag.capture("pause"))
        self.assertEqual(inst.sent, [])

    def test_reads_both_and_rate_limits(self):
        inst, diag = self.make({"fa_events": 1, "fa_diag": 2})
        self.assertTrue(diag.capture("pause"))
        methods = [c.args[0] for c in inst.protocol.build_debug_request.call_args_list]
        self.assertEqual(methods, ["get_assist_events", "get_assist_diagnostics"])
        self.assertFalse(diag.capture("runout"))            # within 3 s
        inst.reactor.monotonic.return_value = 104.0
        self.assertTrue(diag.capture("runout"))
        inst.sent[0][1](response=EVENTS)                    # as the serial manager calls it
        inst.sent[1][1](response=SNAPSHOT)
        self.assertIn("start_ack_empty", inst.gcode.respond_info.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
