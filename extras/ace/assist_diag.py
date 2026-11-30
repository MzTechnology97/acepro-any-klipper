"""SV08: automatic capture of the OpenACE feed assist diagnostics.

OpenACE firmware builds can answer two read-only RPCs, advertised in get_info:
- fa_events=1: get_assist_events, the last 4 feed assist lifecycle events
  (start ACK success/FORBIDDEN/empty, host stop, cleanup with counters read
  before they are cleared, selector/motor/communication errors);
- fa_diag=2: get_assist_diagnostics, a raw snapshot of the assist context.

The ring keeps only 4 events, so the driver reads both at the moments that
matter (pause, runout, tangle, refused or stalled assist, reconnect, failed
handoff) and writes them decoded to klippy.log, with a one-line summary in the
console. Firmware without these capabilities is left alone. Decoding follows
OpenACE tools/decode_assist_events.py and decode_assistdiag.py.
"""

import logging
import struct

EVENT_NAMES = {
    1: "start_ack_success", 2: "start_ack_forbidden", 3: "start_ack_empty",
    4: "host_stop_request", 5: "cleanup_enter", 6: "presence_absent_cleanup",
    7: "cleanup_clear", 8: "selector_mismatch_clear", 9: "motor_start_error",
    10: "communication_not_ready", 11: "selector_call_error",
}
MIN_INTERVAL_S = 3.0   # one capture per instance at most this often


def decode_events(reply):
    """schema 1 history -> (sequence, [event dicts]). Raises ValueError."""
    result = (reply or {}).get("result")
    if (reply or {}).get("code") != 0 or not isinstance(result, dict) or result.get("schema") != 1:
        raise ValueError("invalid event reply")
    history = result.get("history")
    if not isinstance(history, str) or len(history) != 224:
        raise ValueError("invalid history")
    b = bytes.fromhex(history)
    seq = struct.unpack_from("<I", b)[0]
    events = []
    for i in range(max(0, seq - 4), seq):
        tick, tag, count, left, saved, raw = struct.unpack_from("<6I", b, 16 + (i & 3) * 24)
        code, slot, op, aux = struct.pack("<I", tag)
        events.append({
            "seq": i + 1, "tick": tick, "event": EVENT_NAMES.get(code, f"code{code}"),
            "slot": slot if slot < 4 else None, "op": op, "aux": aux, "count": count,
            "remaining": left, "residual": saved,
            "presence": [(raw >> (8 + j)) & 1 for j in range(4)],
            "comm": (raw >> 17) & 7, "usb": (raw >> 20) & 7,
            "motor_error": bool(raw & (1 << 23)), "selector": raw >> 24,
        })
    return seq, events


SNAP_SPANS = ((0x05dc, 4), (0x71ea, 2), (0x02c1, 1), (0x6766, 1), (0x7298, 12), (0x72a4, 2),
              (0x72b9, 5), (0x72c0, 8), (0x72cc, 4), (0x620f, 10), (0x799c, 2), (0x89b9, 2),
              (0x89bc, 8), (0x89c8, 4), (0x8190, 8), (0x81a2, 2), (0x02e8, 4))


def decode_snapshot(reply):
    """schema 2 snapshot -> dict of the main fields. Raises ValueError."""
    result = (reply or {}).get("result")
    if (reply or {}).get("code") != 0 or not isinstance(result, dict) or result.get("schema") != 2:
        raise ValueError("invalid snapshot reply")
    h = result.get("snapshot")
    if not isinstance(h, str) or len(h) != 2 * sum(n for _, n in SNAP_SPANS):
        raise ValueError("invalid snapshot")
    b = bytes.fromhex(h)
    chunks, pos = {}, 0
    for offset, n in SNAP_SPANS:
        chunks[offset] = b[pos:pos + n]
        pos += n
    slot = chunks[0x72b9][0]
    count, _ = struct.unpack("<II", chunks[0x72c0])
    motor_error, _, _ = struct.unpack("<BBh", chunks[0x89c8])
    sensors = chunks[0x620f]
    return {
        "uptime_ms": int.from_bytes(chunks[0x05dc], "little"),
        "op": chunks[0x71ea][1], "prev_op": chunks[0x71ea][0],
        "comm": chunks[0x02c1][0], "usb": chunks[0x6766][0],
        "assist_slot": slot if slot < 4 else None, "assist_flags": list(chunks[0x72b9][1:]),
        "count": count, "presence": list(sensors[9:5:-1]), "hall1": list(sensors[5:1:-1]),
        "selector": list(chunks[0x799c]), "motor_error": motor_error,
        "selector_result": list(struct.unpack("<bb", chunks[0x81a2])),
        "slot_states": list(chunks[0x02e8]),
    }


class AssistDiagnostics:
    def __init__(self, instance):
        self.instance = instance
        self._last = -1e9

    def _caps(self):
        info = getattr(getattr(self.instance, "serial_mgr", None), "device_info", None) or {}
        return bool(info.get("fa_events")), bool(info.get("fa_diag"))

    def capture(self, reason):
        """Ask the ACE for its event history and snapshot (non-blocking)."""
        inst = self.instance
        try:
            events_ok, diag_ok = self._caps()
            if not (events_ok or diag_ok):
                return False
            now = inst.reactor.monotonic()
            if now - self._last < MIN_INTERVAL_S:
                return False
            self._last = now
            tag = f"ACE[{inst.instance_num}] diag ({reason})"
            # the serial manager calls back with response= as a keyword
            if events_ok:
                inst.send_request(inst.protocol.build_debug_request("get_assist_events", {}),
                                  lambda response: self._on_events(tag, response))
            if diag_ok:
                inst.send_request(inst.protocol.build_debug_request("get_assist_diagnostics", {}),
                                  lambda response: self._on_snapshot(tag, response))
            return True
        except Exception as e:
            logging.warning(f"ACE: diagnostics capture failed ({reason}): {e}")
            return False

    def _on_events(self, tag, reply):
        try:
            seq, events = decode_events(reply)
        except Exception as e:
            logging.info(f"{tag}: events unreadable ({e}): {reply}")
            return
        logging.info(f"{tag}: raw events {reply.get('result', {}).get('history')}")
        for ev in events:
            logging.info(f"{tag}: event {ev}")
        names = ", ".join(f"{ev['event']}@{ev['tick']}" for ev in events) or "none"
        self.instance.gcode.respond_info(f"{tag}: last {len(events)} of {seq} assist events: {names}")

    def _on_snapshot(self, tag, reply):
        try:
            snap = decode_snapshot(reply)
        except Exception as e:
            logging.info(f"{tag}: snapshot unreadable ({e}): {reply}")
            return
        logging.info(f"{tag}: raw snapshot {reply.get('result', {}).get('snapshot')}")
        logging.info(f"{tag}: snapshot {snap}")
