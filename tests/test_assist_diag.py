"""SV08: OpenACE feed assist diagnostics, decoded from replies recorded on the SV08's ACE."""
import unittest
from unittest.mock import Mock

from ace.assist_diag import AssistDiagnostics, decode_events, decode_link, decode_page, decode_snapshot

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


def page_reply(seq, cap, page, records):
    count = len(records)
    first = seq - 8 * page - count + 1 if count else 0
    return {"code": 0, "msg": "success", "result": {
        "schema": 2, "sequence": seq, "capacity": cap, "page": page,
        "first": first, "count": count, "records": "".join(records)}}


# the two real records of HISTORY (start_ack_empty, host_stop_request), 48 hex chars each
REC_EMPTY, REC_STOP = HISTORY[32:80], HISTORY[80:128]


class TestPages(unittest.TestCase):
    def test_real_empty_page(self):
        reply = {"id": 124, "code": 0, "msg": "success", "result": {
            "schema": 2, "sequence": 0, "capacity": 32, "page": 0, "first": 0, "count": 0, "records": ""}}
        self.assertEqual(decode_page(reply), (0, 32, 0, []))

    def test_page_records(self):
        seq, cap, page, events = decode_page(page_reply(2, 32, 0, [REC_EMPTY, REC_STOP]))
        self.assertEqual([e["event"] for e in events], ["start_ack_empty", "host_stop_request"])
        self.assertEqual([e["seq"] for e in events], [1, 2])

    def test_inconsistent_count_rejected(self):
        with self.assertRaises(ValueError):
            decode_page(page_reply(10, 32, 0, [REC_EMPTY]))    # page 0 of 10 must hold 8

    def test_capture_walks_the_pages(self):
        inst = Mock()
        inst.instance_num = 0
        inst.serial_mgr.device_info = {"fa_events": 1, "fa_events_pages": 1}
        inst.reactor.monotonic = Mock(return_value=100.0)
        sent = []
        inst.send_request = lambda request, callback: sent.append(callback)
        diag = AssistDiagnostics(inst)
        self.assertTrue(diag.capture("pause"))
        pages = [c.args[1] for c in inst.protocol.build_debug_request.call_args_list]
        self.assertEqual(pages, [{"page": 0}])
        sent[0](response=page_reply(10, 32, 0, [REC_EMPTY] * 8))     # 10 events: 2 pages
        self.assertEqual(inst.protocol.build_debug_request.call_args[0][1], {"page": 1})
        sent[1](response=page_reply(10, 32, 1, [REC_STOP] * 2))
        summary = inst.gcode.respond_info.call_args[0][0]
        self.assertIn("10 of 10 assist events (capacity 32)", summary)
        self.assertNotIn("partial", summary)


class TestLink(unittest.TestCase):
    """events v3a page 0 recorded on the SV08's ACE right after the flash."""
    REPLY = {"id": 225, "code": 0, "msg": "success", "result": {
        "schema": 2, "sequence": 1, "capacity": 32, "page": 0, "first": 1, "count": 1,
        "records": "520c00000cff020200000000000000000000000000f63200",
        "link": {"reset_raw": 469762048, "crc_valid": 13, "crc_invalid": 0,
                 "last_valid_tick": 10467, "last_invalid_tick": 0}}}

    def test_real_page_with_link(self):
        seq, cap, page, events = decode_page(self.REPLY)
        self.assertEqual(events[0]["event"], "supervisor_first_sample")
        link = decode_link(self.REPLY["result"]["link"])
        self.assertEqual(link["reset_flags"], ["external_pin", "power", "software"])
        self.assertEqual((link["crc_valid"], link["crc_invalid"]), (13, 0))
        self.assertIsNone(decode_link(None))

    def test_summary_carries_link(self):
        inst = Mock()
        inst.instance_num = 0
        inst.serial_mgr.device_info = {"fa_events": 1, "fa_events_pages": 1, "fa_link_diag": 1}
        inst.reactor.monotonic = Mock(return_value=100.0)
        sent = []
        inst.send_request = lambda request, callback: sent.append(callback)
        inst._info = {"feed_assist": {"phase": "off", "last_stop_reason": "none"}}
        AssistDiagnostics(inst).capture("pause")
        sent[0](response=self.REPLY)
        summary = inst.gcode.respond_info.call_args[0][0]
        self.assertIn("supervisor_first_sample", summary)
        self.assertIn("assist off, last stop none", summary)   # fa_arm_status
        self.assertIn("bad CRC 0", summary)
        self.assertIn("external_pin+power+software", summary)


class TestWatchdog(unittest.TestCase):
    """watchdog1 page 0 recorded on the SV08's ACE right after the flash, then latched."""
    RESULT = {"schema": 2, "sequence": 1, "capacity": 32, "page": 0, "first": 1, "count": 1,
              "records": "540c00000cff020200000000000000000000000000f63200",
              "assist_watchdog": {"timeout_ms": 30000, "tracked_slot": None, "latched": False,
                                  "heartbeat_age_ms": 0}}

    def summary(self, watchdog, **extra):
        inst = Mock()
        inst.instance_num = 0
        inst.serial_mgr.device_info = {"fa_events": 1, "fa_events_pages": 1}
        inst.reactor.monotonic = Mock(return_value=100.0)
        sent = []
        inst.send_request = lambda request, callback: sent.append(callback)
        AssistDiagnostics(inst).capture("pause")
        sent[0](response={"code": 0, "result": dict(self.RESULT, assist_watchdog=watchdog, **extra)})
        return inst.gcode.respond_info.call_args[0][0]

    def test_idle_watchdog_is_quiet(self):
        self.assertNotIn("watchdog", self.summary(self.RESULT["assist_watchdog"]))

    def test_latched_watchdog_is_reported(self):
        wd = {"timeout_ms": 30000, "tracked_slot": 1, "latched": True, "heartbeat_age_ms": 30001}
        self.assertIn("watchdog STOPPED assist on T1", self.summary(wd))

    def test_input_loss(self):
        # inputloss1 page 0 recorded on the SV08: no loss yet -> nothing in the summary
        self.assertNotIn("input loss", self.summary(
            self.RESULT["assist_watchdog"], input_presence=[0, 1, 1, 0], last_input_loss=None))
        self.assertIn("last input loss T2 at tick 4200", self.summary(
            self.RESULT["assist_watchdog"], input_presence=[0, 1, 0, 0],
            last_input_loss={"slot": 2, "tick": 4200}))

    def test_event_names(self):
        rec = "00000000" + "1c010000" + "00" * 16     # tick 0, code 28 on slot 1
        self.assertEqual(decode_page({"code": 0, "result": dict(
            self.RESULT, records=rec)})[3][0]["event"], "assist_host_silence_latched")


class TestHallTrace(unittest.TestCase):
    """halltrace1 snapshot recorded on the SV08's ACE right after the flash (assist off)."""
    IDLE = {"id": 10066, "code": 0, "msg": "success", "result": {
        "schema": 2, "snapshot": (
            "f075000003020103a8790020d4810020987900200000ff000000000000000000000000ec100208000001010101"
            "000101000000000000000000000000000000a00f8921000000000000010100010100"),
        "presence_cache_raw": [0, 1, 1, 0], "selector_label_raw": [90, 48],
        "hall_trace": None, "assist_stop_complete": True}}

    def snap(self, reply):
        inst = Mock()
        diag = AssistDiagnostics(inst)
        diag._on_snapshot("t", reply)
        return inst, diag.snapshot

    def test_idle_snapshot(self):
        inst, s = self.snap(self.IDLE)
        self.assertEqual((s["hall1"], s["hall2"]), ([1, 1, 1, 1], 0))
        self.assertIsNone(s["hall_trace"])
        self.assertTrue(s["assist_stop_complete"])
        inst.gcode.respond_info.assert_not_called()

    def test_armed_trace_is_reported(self):
        trace = {"slot": 1, "tick": 10090, "filtered_mask": 29, "gpio_mask": 2, "decision": 1,
                 "samples": 1000, "changes": 1}     # example from docs/assist-halltrace.md
        reply = {"code": 0, "result": dict(self.IDLE["result"], hall_trace=trace, assist_stop_complete=False)}
        inst, s = self.snap(reply)
        self.assertEqual(s["hall_trace"], trace)
        text = inst.gcode.respond_info.call_args[0][0]
        self.assertIn("buffer sensors T1", text)
        self.assertIn("last decision no demand", text)

    def test_event31(self):
        rec = "00000000" + "1f010009" + "00" * 16     # code 31 on slot 1, aux 2 << 2 | 1: GPIO mask 2, no demand
        ev = decode_page({"code": 0, "result": dict(TestWatchdog.RESULT, records=rec)})[3][0]
        self.assertEqual(ev["event"], "hall_decision_changed")
        self.assertEqual(ev["hall"], {"decision": "no demand", "gpio_mask": 2})


class TestCritical(unittest.TestCase):
    """critical1: separate 16-entry ring read after the ordinary pages."""

    def test_event33(self):
        rec = "00000000" + "21ff0064" + "00" * 16     # code 33, aux 0x64: input mask 4 -> 6 (slot 2 back)
        ev = decode_page({"code": 0, "result": dict(TestWatchdog.RESULT, records=rec)})[3][0]
        self.assertEqual(ev["event"], "input_presence_changed_sampled")
        self.assertEqual(ev["inputs"], {"before": [0, 0, 1, 0], "after": [0, 1, 1, 0]})

    def test_capacity_rules(self):
        crit = dict(page_reply(2, 16, 0, [REC_EMPTY, REC_STOP]), critical=True)
        crit["result"]["critical"] = True
        self.assertEqual(decode_page(crit)[1], 16)
        with self.assertRaises(ValueError):
            decode_page(page_reply(2, 16, 0, [REC_EMPTY, REC_STOP]))   # 16 only on the critical ring

    def test_capture_reads_critical_after_ordinary(self):
        inst = Mock()
        inst.instance_num = 0
        inst.serial_mgr.device_info = {"fa_events": 1, "fa_events_pages": 1, "fa_critical_events": 1}
        inst.reactor.monotonic = Mock(return_value=100.0)
        sent = []
        inst.send_request = lambda request, callback: sent.append(callback)
        diag = AssistDiagnostics(inst)
        diag.capture("manual")
        sent[0](response=page_reply(2, 32, 0, [REC_EMPTY, REC_STOP]))
        self.assertEqual(inst.protocol.build_debug_request.call_args[0],
                         ("get_assist_events", {"page": 0, "critical": 1}))
        crit = page_reply(1, 16, 0, [REC_STOP])
        crit["result"]["critical"] = True
        sent[1](response=crit)
        self.assertEqual([e["event"] for e in diag.status()["critical_events"]], ["host_stop_request"])
        self.assertIn("1 of 1 critical events", inst.gcode.respond_info.call_args[0][0])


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


class TestLiveSnapshot(unittest.TestCase):
    """Mainsail's live view: the snapshot read quietly, one request at a time."""

    def test_quiet_read_updates_the_status(self):
        from unittest.mock import Mock
        inst = Mock()
        inst.serial_mgr.device_info = {"fa_diag": 1}
        sent = []
        inst.send_request = lambda request, callback: sent.append(callback)
        diag = AssistDiagnostics(inst)
        self.assertTrue(diag.live_snapshot())
        self.assertTrue(diag.live_snapshot())          # still in flight: no second request
        self.assertEqual(len(sent), 1)
        sent[0](SNAPSHOT)
        snap = diag.status()["snapshot"]
        self.assertIn("hall1", snap)
        self.assertIn("presence", snap)
        self.assertIn("time", snap)
        inst.gcode.respond_info.assert_not_called()
        diag.live_snapshot()                           # answered: the next one goes out
        self.assertEqual(len(sent), 2)

    def test_no_snapshot_firmware(self):
        from unittest.mock import Mock
        inst = Mock()
        inst.serial_mgr.device_info = {"fa_events": 1}
        self.assertFalse(AssistDiagnostics(inst).live_snapshot())
