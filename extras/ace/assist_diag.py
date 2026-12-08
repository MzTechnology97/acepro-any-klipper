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
import time

EVENT_NAMES = {
    1: "start_ack_success", 2: "start_ack_forbidden", 3: "start_ack_empty",
    4: "host_stop_request", 5: "cleanup_enter", 6: "presence_absent_cleanup",
    7: "cleanup_clear", 8: "selector_mismatch_clear", 9: "motor_start_error",
    10: "communication_not_ready", 11: "selector_call_error",
    # fa_link_diag firmware (events v3a): sampled transitions and requests
    12: "supervisor_first_sample", 13: "operation_state_changed",
    14: "usb_state_changed", 15: "communication_state_changed",
    16: "selector_position_changed", 17: "preload_pending_during_assist",
    18: "preload_selector_request", 19: "manual_rfid_state_request", 20: "nfc_read_request",
    # fa_persist firmware (persist2b): guarded auto-rearm and 2 s presence loss
    21: "persistent_internal_begin", 22: "persistent_internal_complete",
    23: "persistent_rearm_requested", 24: "persistent_intent_revoked",
    25: "persistent_lease_stop", 26: "persistent_internal_abort",
    27: "assist_presence_absent_2000ms",
    # fa_assist_watchdog_ms firmware (watchdog1): no host get_status for 30 s while assisting
    28: "assist_host_silence_latched", 29: "assist_watchdog_stop_requested",
    30: "runtime_config_changed",   # fa_runtime_config (runtime_config1), aux = key 1..4
    # fa_hall_trace firmware (halltrace1): aux = decision (bits 0-1) | GPIO mask << 2
    31: "hall_decision_changed", 32: "assist_context_released",
    # critical1: slot input mask change, aux = previous mask | current mask << 4
    33: "input_presence_changed_sampled",
    # unwind1a: explicit-unwind absence debounce (aux = slot) and host-stop cleanup rewind
    34: "unwind_absence_deferred", 35: "unwind_presence_recovered", 36: "unwind_absence_confirmed",
    37: "cleanup_rewind_selected",   # aux = applied nominal length 0..13
    38: "cleanup_rewind_returned",
    # preloadmode1a (fa_auto_preload_mode): automatic preload policy
    39: "auto_preload_suppressed",     # mode 0, aux = slot
    40: "loaded_slot_mask_changed",    # mode 2, aux = mask
    41: "preload_reservation_held",    # aux = hold reason << 4 | queue head (15 unknown)
    42: "preload_enqueue_requested",
    # SyncBench (fa_sync_feed_experimental): 43 aux = slot, 44 aux = reason,
    # 45 aux = 1 acquire / 0 hand back, 46 aux = limit reason
    43: "sync_start", 44: "sync_stop", 45: "sync_handoff", 46: "sync_limit_changed",
    47: "loaded_slot_absence_released",   # fa_loaded_runout_release, aux = slot
    # fa_preload_debounce (Preload1a): mode 3 auto-preload presence guard
    48: "preload_absence_started", 49: "preload_presence_recovered",
    50: "preload_absence_confirmed",
    51: "auto_preload_suppressed_detail",  # aux = reason << 4 | slot
    53: "rfid_auto_followup_queued",
    54: "rfid_corrective_motion_completed",
    55: "rfid_job_slot_started",
    56: "rfid_job_attempt_finished",
    # Jobs2: count = scan_id, aux = slot, remaining = forward pulses, saved = net pulses
    57: "rfid_scan_begin", 58: "rfid_scan_end",
    59: "rfid_input_drop", 60: "rfid_read_outcome", 62: "rfid_selector_switch",
    69: "rfid_uid_moved",   # uidmove: aux = new slot | old slot << 4, the old record is cleared
    70: "rfid_step_low",    # key 25: a feed STEP half pulse finished at an M entry, aux = slot | 16
    71: "cdc_tx_drop",      # key 28: aux = kind (1 endpoint busy, 2 not configured, 3 packet timeout) | packet << 2
    52: "preload_initial_reverse_skipped",  # Preload1b, fa_preload_no_initial_reverse
}
HALL_DECISIONS = ("not evaluated", "no demand", "demand")
RESET_FLAGS = ((26, "external_pin"), (27, "power"), (28, "software"),
               (29, "free_watchdog"), (30, "window_watchdog"), (31, "low_power"))


def decode_link(link):
    """fa_link_diag counters: frames with valid / invalid CRC and the raw, cumulative
    GD32 reset flags (RCU_RSTSCK) - flags, not the cause of the last reset."""
    if link is None:
        return None
    keys = ("reset_raw", "crc_valid", "crc_invalid", "last_valid_tick", "last_invalid_tick")
    if not isinstance(link, dict) or any(type(link.get(k)) is not int for k in keys):
        raise ValueError("invalid link diagnostics")
    out = {k: link[k] for k in keys}
    out["reset_flags"] = [name for bit, name in RESET_FLAGS if link["reset_raw"] & (1 << bit)]
    return out
MIN_INTERVAL_S = 3.0   # one capture per instance at most this often
STATUS_EVENTS = 12     # newest events kept for the status object (Mainsail)

# fa_runtime_config (runtime_config1): RAM-only settings, lost when the ACE resets.
# name -> (key, default, min, max), as in OpenACE docs/runtime-config-v1.md
RUNTIME_KEYS = {
    "preload_mm": (1, 650, 300, 650),
    "insertion_filter_ms": (2, 500, 500, 3000),
    "assist_segment_mm": (3, 17, 5, 17),
    "assist_speed": (4, 28, 10, 28),
    # unwind1a (fa_host_stop_rewind): the cleanup rewind after a host stop of assist, 13 = stock;
    # preloadmode2a applies it to every ordinary assist cleanup
    "host_stop_rewind_mm": (5, 13, 0, 13),
    # preloadmode1a: 0 no automatic preload, 1 stock (unwind1a), 2 coordinated with the host loads,
    # 3 insertion only (preloadmode2a, fa_preload_insert_only)
    "auto_preload_mode": (6, 1, 0, 3),
    # preloadmode2a: cleanup rewind after a confirmed input loss (spool end), 0 = none
    "input_loss_rewind_mm": (7, 0, 0, 13),
    # reader build (OpenACE docs/rfid-reader-spi.md): RFID reader SPI step, 0 stock .. 6 (x84);
    # bench 2026-12-07: step 1 (x2) reads on both readers, step 2 (x5) garbles the reads
    "rfid_spi_speed": (20, 0, 0, 6),
    # cdc_tx build (OpenACE docs/cdc-tx.md): 1 = reply transmit that a host packet arriving
    # mid-reply cannot cut (stock shares its length field with the RX interrupt); 0 = stock
    "cdc_tx": (28, 0, 0, 1),
}
# keys a firmware only has with this capability: name, or (name, bit mask)
RUNTIME_KEY_CAPS = {"host_stop_rewind_mm": "fa_host_stop_rewind",
                    "auto_preload_mode": "fa_auto_preload_mode",
                    "input_loss_rewind_mm": "fa_input_loss_rewind",
                    # fa_rfid_spi_steps (uidmove and later); the safe build 59e11763 has only
                    # fa_rfid_listen bit 3. shortcut: 3592468 also sets that bit with another
                    # step table; never flash it
                    "rfid_spi_speed": ("fa_rfid_spi_steps", ("fa_rfid_listen", 8))}
# auto_preload_mode values a firmware only has with this capability
PRELOAD_MODE_CAPS = {3: "fa_preload_insert_only"}
# preloadmode1a runtime_config preload_hold_reason
PRELOAD_HOLD_REASONS = ("none", "automatic preload disabled", "slot loaded toward the toolhead",
                        "after an unwind", "fault or link down")


def runtime_keys(device_info):
    """The RUNTIME_KEYS entries this firmware accepts."""
    info = device_info or {}

    def has(cap):
        """A name, a (name, bit mask), or a tuple of those (any of them)."""
        if isinstance(cap, tuple) and not (len(cap) == 2 and isinstance(cap[1], int)):
            return any(has(c) for c in cap)
        name, mask = cap if isinstance(cap, tuple) else (cap, None)
        value = info.get(name)
        return bool(value) if mask is None else isinstance(value, int) and bool(value & mask)
    return {n: v for n, v in RUNTIME_KEYS.items()
            if n not in RUNTIME_KEY_CAPS or has(RUNTIME_KEY_CAPS[n])}


def preload_mode_supported(mode, device_info):
    """auto_preload_mode 3 needs preloadmode2a (the firmware refuses it otherwise)."""
    cap = PRELOAD_MODE_CAPS.get(mode)
    return cap is None or bool((device_info or {}).get(cap))
# runtime_config2: why the firmware refuses a write (idle_blockers bit mask)
IDLE_BLOCKERS = (
    (1, "no memory for the settings"), (2, "USB not ready"), (4, "fault observed"),
    (8, "ACE busy"), (16, "feed assist owns the unit"), (32, "feed assist active"),
    (64, "feed or unwind pending"), (128, "motor moving"), (256, "filament motor residual"),
    (512, "selector not in position"), (1024, "a slot is busy"), (2048, "insertion pending"),
    (4096, "invalid queue"), (8192, "preload queued"), (16384, "RFID reading"),
)


def blocker_names(mask):
    return [name for bit, name in IDLE_BLOCKERS if (mask or 0) & bit]


def _event(seq, tick, tag, count, left, saved, raw):
    code, slot, op, aux = struct.pack("<I", tag)
    ev = {
        "seq": seq, "tick": tick, "event": EVENT_NAMES.get(code, f"code{code}"),
        "slot": slot if slot < 4 else None, "op": op, "aux": aux, "count": count,
        "remaining": left, "residual": saved,
        "presence": [(raw >> (8 + j)) & 1 for j in range(4)],
        "comm": (raw >> 17) & 7, "usb": (raw >> 20) & 7,
        "motor_error": bool(raw & (1 << 23)), "selector": raw >> 24,
    }
    if code == 31:
        ev["hall"] = {"decision": HALL_DECISIONS[aux & 3] if aux & 3 < 3 else aux & 3,
                      "gpio_mask": (aux >> 2) & 31}
    elif code == 33:   # bit n = filament at slot n's input
        ev["inputs"] = {"before": [(aux >> j) & 1 for j in range(4)],
                        "after": [(aux >> (4 + j)) & 1 for j in range(4)]}
    return ev


def decode_events(reply):
    """schema 1 history (last 4) -> (sequence, [event dicts]). Raises ValueError."""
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
        events.append(_event(i + 1, *struct.unpack_from("<6I", b, 16 + (i & 3) * 24)))
    return seq, events


PAGE_SIZE = 8


def decode_page(reply):
    """schema 2 page (fa_events_pages) -> (sequence, capacity, page, [events]).
    Follows OpenACE tools/decode_assist_events_v2.py. Raises ValueError."""
    r = (reply or {}).get("result")
    if (reply or {}).get("code") != 0 or not isinstance(r, dict) or r.get("schema") != 2:
        raise ValueError("invalid page reply")
    seq, cap, page, first, count = (r.get(k) for k in ("sequence", "capacity", "page", "first", "count"))
    if (any(type(x) is not int for x in (seq, cap, page, first, count))
            or cap not in ((0, 16) if r.get("critical") else (4, 32)) or not 0 <= page <= 3):
        raise ValueError("invalid page metadata")
    expected = max(0, min(PAGE_SIZE, min(seq, cap) - PAGE_SIZE * page))
    if count != expected or first != (seq - PAGE_SIZE * page - count + 1 if count else 0):
        raise ValueError("inconsistent page range")
    h = r.get("records")
    if not isinstance(h, str) or len(h) != 48 * count:
        raise ValueError("invalid records")
    events = [_event(first + i, *rec) for i, rec in enumerate(struct.iter_unpack("<6I", bytes.fromhex(h)))]
    return seq, cap, page, events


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
        "hall2": sensors[1],
        "selector": list(chunks[0x799c]), "motor_error": motor_error,
        "selector_result": list(struct.unpack("<bb", chunks[0x81a2])),
        "slot_states": list(chunks[0x02e8]),
    }


class AssistDiagnostics:
    def __init__(self, instance):
        self.instance = instance
        self._last = -1e9
        self.last = {}        # latest capture, exported in the instance status
        self.runtime = None   # latest runtime_config reply (effective values)
        self.critical = None  # fa_critical_events: the separate ring of stops/faults

    def _store_snapshot(self, snap, reply):
        """Keep the decoded snapshot for the status object; returns the raw result."""
        self.snapshot = {k: snap[k] for k in ("uptime_ms", "op", "selector", "motor_error", "slot_states",
                                              "hall1", "hall2", "presence") if k in snap}
        self.snapshot["time"] = time.time()
        result = reply.get("result") or {}
        # fa_hall_trace firmware: last sample of the buffer sensors while assist is armed
        # (mask bits 0-3 = slot Hall1, bit 4 = shared Hall2), null when assist is off
        for key in ("hall_trace", "assist_stop_complete"):
            if key in result:
                self.snapshot[key] = result[key]
        return result

    def live_snapshot(self):
        """Read the snapshot for Mainsail's live view: no log, no console, one
        request in flight at most. False when the firmware has no snapshot."""
        if not self._caps()[1]:
            return False
        now = time.monotonic()
        # a request lost with a disconnect never calls back: give up on it after 10 s
        if now - getattr(self, "_live_sent", -1e9) < 10.0:
            return True
        self._live_sent = now

        def on_reply(response):
            self._live_sent = -1e9
            try:
                self._store_snapshot(decode_snapshot(response), response)
            except Exception:
                pass   # an odd reply: the next one will do
        self.instance.send_request(
            self.instance.protocol.build_debug_request("get_assist_diagnostics", {}), on_reply)
        return True

    def status(self):
        out = dict(self.last)
        if getattr(self, "snapshot", None):
            out["snapshot"] = self.snapshot
        if getattr(self, "critical", None) is not None:
            out["critical_events"] = self.critical
        if self.runtime is not None:
            out["runtime_config"] = self.runtime
        return out

    def _caps(self):
        info = getattr(getattr(self.instance, "serial_mgr", None), "device_info", None) or {}
        return bool(info.get("fa_events")), bool(info.get("fa_diag"))

    def _pages(self):
        info = getattr(getattr(self.instance, "serial_mgr", None), "device_info", None) or {}
        return bool(info.get("fa_events_pages"))

    def _request_page(self, tag, st, page):
        inst = self.instance
        params = {"page": page, "critical": 1} if st.get("critical") else {"page": page}
        inst.send_request(
            inst.protocol.build_debug_request("get_assist_events", params),
            lambda response: self._on_page(tag, st, page, response))

    def _on_page(self, tag, st, page, reply):
        """Pages come one at a time: page 0 tells how many exist (newest first)."""
        try:
            seq, cap, got, events = decode_page(reply)
        except Exception as e:
            logging.info(f"{tag}: event page {page} unreadable ({e}): {reply}")
            return self._finish_pages(tag, st, partial=True)
        if page == 0:
            st["seq"], st["cap"] = seq, cap
            st["needed"] = (min(seq, cap) + PAGE_SIZE - 1) // PAGE_SIZE
            try:
                st["link"] = decode_link((reply.get("result") or {}).get("link"))
            except Exception as e:
                logging.info(f"{tag}: link diagnostics unreadable ({e})")
            r0 = reply.get("result") or {}
            if isinstance(r0.get("assist_watchdog"), dict):
                st["watchdog"] = r0["assist_watchdog"]
            # fa_input_loss firmware: filtered slot inputs now, and the last loss confirmed
            # during assist (history, not a current empty flag)
            if "input_presence" in r0:
                st["input"] = (r0.get("input_presence"), r0.get("last_input_loss"))
        elif (seq, cap) != (st["seq"], st["cap"]):
            # new events arrived between pages: do not merge inconsistent ranges
            logging.info(f"{tag}: events changed while reading (sequence {st['seq']} -> {seq})")
            st["events"].extend(events)
            return self._finish_pages(tag, st, partial=True)
        st["events"].extend(events)
        if page + 1 < st["needed"]:
            self._request_page(tag, st, page + 1)
        else:
            self._finish_pages(tag, st)

    def _finish_pages(self, tag, st, partial=False):
        events = sorted(st["events"], key=lambda e: e["seq"])
        if st.get("critical"):
            # own sequence (not the ordinary one): correlate by tick
            for ev in events:
                logging.info(f"{tag}: critical event {ev}")
            self.critical = [{k: ev[k] for k in ("seq", "tick", "event", "slot", "count") if k in ev}
                             for ev in events]
            names = ", ".join(f"{ev['event']}@{ev['tick']}" for ev in events[-6:]) or "none"
            self.instance.gcode.respond_info(
                f"{tag}: {len(events)} of {st.get('seq')} critical events"
                f"{' - partial' if partial else ''}, latest: {names}")
            return
        for ev in events:
            logging.info(f"{tag}: event {ev}")
        last = ", ".join(f"{ev['event']}@{ev['tick']}" for ev in events[-6:]) or "none"
        link = st.get("link")
        link_txt = ""
        fa = (getattr(self.instance, "_info", None) or {}).get("feed_assist")
        if isinstance(fa, dict):
            link_txt += (f"; assist {fa.get('phase')}, last stop {fa.get('last_stop_reason')}")
        wd = st.get("watchdog")
        if wd:
            logging.info(f"{tag}: assist watchdog {wd}")
            if wd.get("latched"):
                link_txt += (f"; watchdog STOPPED assist on T{wd.get('tracked_slot')}"
                             f" (no host status for {wd.get('timeout_ms')} ms)")
        if st.get("input"):
            presence, loss = st["input"]
            logging.info(f"{tag}: input presence {presence}, last input loss {loss}")
            if isinstance(loss, dict):
                link_txt += f"; last input loss T{loss.get('slot')} at tick {loss.get('tick')}"
        if link:
            logging.info(f"{tag}: link {link}")
            link_txt += (f"; frames ok {link['crc_valid']}, bad CRC {link['crc_invalid']},"
                         f" reset flags {'+'.join(link['reset_flags']) or 'none'}")
        presence, loss = st.get("input") or (None, None)
        self.last = {
            "time": time.time(), "reason": st.get("reason", ""), "partial": partial,
            "sequence": st.get("seq"), "capacity": st.get("cap"),
            "events": [{k: ev[k] for k in ("seq", "tick", "event", "slot", "count", "hall", "inputs") if k in ev}
                       for ev in events[-STATUS_EVENTS:]],
            "link": link, "watchdog": st.get("watchdog"),
            "input_presence": presence, "last_input_loss": loss,
        }
        self.instance.gcode.respond_info(
            f"{tag}: {len(events)} of {st.get('seq')} assist events (capacity {st.get('cap')})"
            f"{' - partial' if partial else ''}, latest: {last}{link_txt}")
        info = getattr(getattr(self.instance, "serial_mgr", None), "device_info", None) or {}
        if info.get("fa_critical_events"):
            # critical1: stops, faults and recovery in a ring selector moves cannot evict
            self._request_page(tag, {"events": [], "reason": st.get("reason"), "critical": True}, 0)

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
            # fa_arm_status firmware: the latest get_status feed_assist object
            fa = (getattr(inst, "_info", None) or {}).get("feed_assist")
            if isinstance(fa, dict):
                logging.info(f"{tag}: feed_assist status {fa}")
            # the serial manager calls back with response= as a keyword
            if events_ok and self._pages():
                self._request_page(tag, {"events": [], "reason": reason}, 0)
            elif events_ok:
                inst.send_request(inst.protocol.build_debug_request("get_assist_events", {}),
                                  lambda response: self._on_events(tag, response))
            if diag_ok:
                inst.send_request(inst.protocol.build_debug_request("get_assist_diagnostics", {}),
                                  lambda response: self._on_snapshot(tag, response))
            if self.runtime_supported():
                self.runtime_config()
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
        result = self._store_snapshot(snap, reply)
        trace = result.get("hall_trace")
        if isinstance(trace, dict):
            decision = trace.get("decision")
            self.instance.gcode.respond_info(
                f"{tag}: buffer sensors T{trace.get('slot')}: Hall1 {snap['hall1']}, shared Hall2 {snap['hall2']},"
                f" last decision {HALL_DECISIONS[decision] if decision in (0, 1, 2) else decision},"
                f" filtered mask {trace.get('filtered_mask')}, GPIO mask {trace.get('gpio_mask')},"
                f" {trace.get('changes')} changes in {trace.get('samples')} samples")

    # ------------------------------------------------------------------
    # fa_runtime_config
    def runtime_supported(self):
        info = getattr(getattr(self.instance, "serial_mgr", None), "device_info", None) or {}
        return bool(info.get("fa_runtime_config"))

    def runtime_config(self, writes=(), done=None):
        """Read the runtime settings, or write [(name, value)] one request at a
        time (the firmware takes one key per request, only while idle). done(lines)
        gets one line per request. The effective values end up in self.runtime."""
        inst = self.instance
        todo = list(writes) or [None]
        lines = []

        def send():
            item = todo.pop(0)
            params = {} if item is None else {"key": RUNTIME_KEYS[item[0]][0], "value": int(item[1])}
            inst.send_request(inst.protocol.build_debug_request("runtime_config", params),
                              lambda response: reply(item, response))

        def reply(item, response):
            r = (response or {}).get("result")
            if isinstance(r, dict) and r.get("schema") == 1:
                self.runtime = {k: r.get(k) for k in ("available", *RUNTIME_KEYS)
                                if k == "available" or k in r}
                if isinstance(r.get("idle_blockers"), int):
                    self.runtime["idle_blockers"] = r["idle_blockers"]
                    self.runtime["blocked_by"] = blocker_names(r["idle_blockers"])
                for k in ("loaded_slot_mask", "preload_queue_raw", "insertion_eligible_mask"):
                    if k in r:
                        self.runtime[k] = r[k]
                hold = r.get("preload_hold_reason")
                if isinstance(hold, int):
                    self.runtime["preload_hold"] = (PRELOAD_HOLD_REASONS[hold]
                                                    if hold < len(PRELOAD_HOLD_REASONS) else f"reason {hold}")
            code = (response or {}).get("code")
            msg = (response or {}).get("msg", "no response")
            if item is not None:
                why = ", ".join(blocker_names(r.get("idle_blockers"))) if isinstance(r, dict) else ""
                lines.append(f"{item[0]}={item[1]}: {'ok' if code == 0 else msg}"
                             + (f" ({why})" if code != 0 and why else ""))
            elif code != 0:
                lines.append(f"read failed: {msg}")
            if todo:
                send()
            elif done is not None:
                done(lines)

        send()
