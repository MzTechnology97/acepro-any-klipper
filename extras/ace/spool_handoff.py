"""SV08: spool handoff - queue an identical spool behind one that ran out.

The external (RDM) sensor sits after the splitter. When it reports the end of
the printing spool during a print, the tail has already cleared the splitter,
so an identical ready spool can be fed through it and pushed against the tail:

1. feed the new slot until the external sensor sees it; if it does not get
   there, pull it back load_retry_retract_length and push again, at most
   1 + toolhead_load_retries times (the [ace] options of a normal load);
2. feed assist on the new slot: the ACE pushes until the slot's buffer meets
   the resistance of the old tail, and pushes again as the extruder uses it;
3. the toolhead sensor shows the joint go by: once the old tail is
   GEARS_PAST_SENSOR_MM past it, the new filament is in the gears and the
   tool switches to the new slot.

No tool change, purge or pause. The print pauses when the toolhead sensor
reads no filament while the new spool is still on its way (feeding attempts,
or MAX_TOOLHEAD_GAP_MM of extrusion after the old tail went by). When every
attempt fails while the toolhead still has filament, the new spool is pulled
back and the normal runout path stays in charge.
"""

import logging

from .config import SENSOR_RDM, SENSOR_TOOLHEAD, get_ace_instance_and_slot_for_tool, slot_label
from .intake_gated import PATHS_SHARED

TICK_S = 0.4
# attempts and pull-back come from [ace] toolhead_load_retries (+1) and
# load_retry_retract_length, the same as a normal load
GEARS_PAST_SENSOR_MM = 40.0   # toolhead sensor -> well into the extruder gears
MAX_TOOLHEAD_GAP_MM = 25.0    # toolhead sensor empty this long: the new tip did not arrive
# with no gap seen, wait this much past the configured length: a tail pushed by the next
# spool snakes in the tube (2026-12-15: joint at ~713 mm with 630 configured, paused as a break)
TIGHT_JOINT_MARGIN_MM = 150.0
# shortcut: fixed bound for the tail's way from the ACE input to the external sensor
# (ACE + tube to the splitter, ~1 m on the SV08); make it a config option if a setup needs more
SUSPEND_MAX_MM = 2000.0
# The old tail keeps moving while the new spool is pushed to the external sensor; feed assist
# pushes only on extruder demand, which a free tip never makes (2026-12-19: 3 pushes, the gap
# never closed, paused). A gap past GAP_FEED_MIN_MM is fed shut, a little past the tail,
# measured again after each feed since the tail moves on meanwhile.
GAP_FEED_MIN_MM = 15.0
GAP_FEED_EXTRA_MM = 10.0
GAP_FEED_ROUNDS = 3
# a feed sent while the ACE still runs the last pull-back answers FORBIDDEN (its ready
# status lags ~1 s): resend it, it is not a failed push
FORBIDDEN_RETRIES = 5


class SpoolHandoff:
    def __init__(self, manager, enabled, rdm_to_toolhead_mm, suspend_pin=""):
        self.manager = manager
        self.printer = manager.printer
        self.reactor = manager.reactor
        self.gcode = manager.gcode
        self.enabled = bool(enabled)
        self.rdm_to_toolhead = float(rdm_to_toolhead_mm)
        self.active = None
        self._timer = None
        # output_pin (Orbiter tangle switch) off while the free tail is dragged unassisted
        self.suspend_pin = str(suspend_pin or "").strip()
        self._suspend = None
        self._suspend_timer = None

    # ------------------------------------------------------------------
    def is_active(self):
        return self.active is not None

    def is_incoming(self, inst, slot):
        """True while the handoff pushes this slot behind the old tail."""
        h = self.active
        return h is not None and h["inst"] is inst and h["slot"] == slot

    def is_outgoing(self, inst, slot):
        """True while the handoff replaces this slot's spool: no assist there any more,
        even if the slot reads filament again (refilled, or its sensor flickered)."""
        h = self.active
        return h is not None and h.get("inst_from") is inst and h.get("slot_from") == slot

    @staticmethod
    def _assist_on(h):
        """The ACE itself reports the incoming slot assisted; other firmware: as last asked."""
        inst, slot = h["inst"], h["slot"]
        fa = inst._info.get("feed_assist")
        if not isinstance(fa, dict):
            return inst._feed_assist_index == slot
        return fa.get("phase") in inst.ARMED_PHASES and fa.get("active_slot", slot) == slot

    def assist_target(self, inst, slot):
        """Where feed assist asked for (inst, slot) belongs. While the new spool is pushed
        against the old tail ace_current_index still names the empty slot: PAUSE and RESUME
        moved the assist back there and the new spool stood still (2026-12-22, 31 h print
        lost). (None, -1): the new spool is still being fed, no assist now."""
        h = self.active
        if h is None or inst is not h["inst_from"] or slot != h["slot_from"]:
            return inst, slot
        return (None, -1) if h["phase"] == "feed" else (h["inst"], h["slot"])

    def status(self):
        h = self.active
        return {
            "enabled": self.enabled,
            "active": h is not None,
            "from_tool": h["from"] if h else -1,
            "to_tool": h["to"] if h else -1,
            "phase": h["phase"] if h else "",
            "attempt": h["attempt"] if h else 0,
            "pin_suspended": self.suspend_pin if self._suspend else "",
        }

    # ------------------------------------------------------------------
    def on_input_loss(self, tool, inst, slot, where="ended at the ACE input"):
        """The ACE confirmed tool's spool end at its input.
        Its free tail is now dragged unassisted by the extruder through the tubes
        up to the external sensor: switch suspend_pin off until the next spool
        reaches that sensor. Left alone when it is already off (the user's choice)."""
        if not (self.enabled and self.suspend_pin) or self._suspend is not None:
            return False
        state = self.manager.state
        if (self._print_state() != "printing"
                or state.get("ace_current_index", -1) != tool
                or not state.get("ace_endless_spool_enabled", False)):
            return False
        pin = self.printer.lookup_object("output_pin " + self.suspend_pin, None)
        if pin is None:
            return False
        prev = pin.get_status(self.reactor.monotonic()).get("value", 0)
        if not prev:
            return False
        try:
            e0 = self._extruded()
        except Exception:
            return False
        self._suspend = {"tool": tool, "inst": inst, "slot": slot, "e0": e0, "prev": prev}
        self._set_pin(0, f"ACE: {slot_label(tool)}'s spool {where} - {self.suspend_pin}"
                         f" off until the next spool reaches the external sensor")
        self._suspend_timer = self.reactor.register_timer(
            self._suspend_tick, self.reactor.monotonic() + TICK_S)
        return True

    def resume_pin(self, why):
        """Put suspend_pin back to the value it had. No-op when it was not suspended."""
        s = self._suspend
        if s is None:
            return
        self._suspend = None
        if self._suspend_timer is not None:
            try:
                self.reactor.unregister_timer(self._suspend_timer)
            except Exception:
                pass
            self._suspend_timer = None
        self._set_pin(s["prev"], f"ACE: {self.suspend_pin} back on: {why}")

    def _set_pin(self, value, msg):
        def run(_eventtime):
            try:
                self.gcode.run_script(f"SET_PIN PIN={self.suspend_pin} VALUE={value:g}")
                self.gcode.respond_info(msg)
            except Exception as e:
                self.gcode.respond_info(f"ACE: SET_PIN {self.suspend_pin} failed: {e}")
        self.reactor.register_callback(run)

    def _suspend_tick(self, eventtime):
        """Until a handoff takes over: put the pin back when the print ends or
        pauses, the loss was false (filament at the input again), or the tail
        never reached the external sensor."""
        s = self._suspend
        if s is None:
            return self.reactor.NEVER
        state = self._print_state()
        if state not in ("printing", "paused"):
            self.resume_pin(f"print {state or 'ended'}")
            return self.reactor.NEVER
        if self.active is not None:
            return eventtime + TICK_S   # the handoff puts it back
        if state == "paused":
            self.resume_pin("print paused")
            return self.reactor.NEVER
        presence = (getattr(s["inst"], "_info", None) or {}).get("input_presence")
        if isinstance(presence, list) and s["slot"] < len(presence) and presence[s["slot"]] == 1:
            self.resume_pin(f"{slot_label(s['tool'])} reads filament at the ACE input again")
            return self.reactor.NEVER
        try:
            used = self._extruded() - s["e0"]
        except Exception:
            return eventtime + TICK_S
        if used > SUSPEND_MAX_MM:
            self.resume_pin(f"no spool end at the external sensor within {SUSPEND_MAX_MM:g} mm")
            return self.reactor.NEVER
        return eventtime + TICK_S

    def _extruded(self):
        """Filament the extruder has really moved (not the queued moves)."""
        toolhead = self.printer.lookup_object("toolhead")
        mcu = self.printer.lookup_object("mcu")
        return toolhead.get_extruder().find_past_position(
            mcu.estimated_print_time(self.reactor.monotonic()))

    def _print_state(self):
        print_stats = self.printer.lookup_object("print_stats", None)
        if print_stats is None:
            return ""
        return print_stats.get_status(self.reactor.monotonic()).get("state") or ""

    # ------------------------------------------------------------------
    def start(self, from_tool):
        """The external sensor just reported the end of from_tool's spool.
        Returns True when a handoff started."""
        if not self.enabled or self.active is not None or from_tool < 0:
            return False
        if getattr(self.manager, "toolhead_paths", PATHS_SHARED) != PATHS_SHARED:
            return False
        es = self.manager.endless_spool
        to_tool = es.find_exact_match(from_tool)
        if to_tool < 0:
            return False
        # no purge follows: only a spool of the same material and colour
        if not es._identical(es._inventory(from_tool) or {}, es._inventory(to_tool) or {}):
            return False
        inst_from, slot_from = get_ace_instance_and_slot_for_tool(from_tool)
        inst_to, slot_to = get_ace_instance_and_slot_for_tool(to_tool)
        if inst_to is None:
            return False
        self.active = {
            "from": from_tool, "to": to_tool,
            "inst_from": inst_from, "slot_from": slot_from,
            "inst": inst_to, "slot": slot_to,
            "e0": self._extruded(), "phase": "feed", "attempt": 0,
            "attempts": 1 + int(getattr(inst_to, "toolhead_load_retries", 0)),
            "sensor_at": None, "gap_from": None, "arrived_at": 0.0,
            "rdm_to_toolhead": self.rdm_to_toolhead,
        }
        self.gcode.respond_info(
            f"ACE: {slot_label(from_tool)} ran out at the external sensor - queueing {slot_label(to_tool)}"
            f" behind it, no tool change")
        # the input sensor can miss the spool end (2026-12-22): the tail is unassisted now
        self.on_input_loss(from_tool, inst_from, slot_from, "ended at the external sensor")
        # the timer watches the toolhead sensor from now on; the feed runs apart
        self._timer = self.reactor.register_timer(self._tick, self.reactor.NOW)
        self.reactor.register_callback(self._feed_to_rdm)
        return True

    def _feed_attempt(self, h):
        """Push the new spool to the external sensor once. True when it got there."""
        inst, slot = h["inst"], h["slot"]
        length = inst.parkposition_to_rdm_length + 50
        if not self._send_feed(h, length):
            return False
        start = self.reactor.monotonic()
        deadline = start + length / inst.feed_speed * inst.timeout_multiplier
        try:
            while self.active is h:
                if self.manager.get_switch_state(SENSOR_RDM):
                    return True
                now = self.reactor.monotonic()
                if now - start > inst.FEED_ERROR_GRACE_S and inst._get_slot_feed_error(slot):
                    return False
                if now > deadline:
                    return False
                self.reactor.pause(now + 0.05)
            return False
        finally:
            inst._stop_feed(slot)

    def _send_feed(self, h, length):
        """Start a feed of the new slot. True once the ACE took it (or did not answer:
        the caller watches the sensors anyway); a FORBIDDEN answer is sent again."""
        inst, slot = h["inst"], h["slot"]
        for _ in range(FORBIDDEN_RETRIES):
            inst.wait_ready()
            reply = {}
            inst._feed(slot, length, inst.feed_speed,
                       callback=lambda response: reply.update(response or {"msg": "no answer"}))
            deadline = self.reactor.monotonic() + 3.0
            while not reply and self.active is h and self.reactor.monotonic() < deadline:
                self.reactor.pause(self.reactor.monotonic() + 0.05)
            if reply.get("msg") != "FORBIDDEN":
                return True
            self.gcode.respond_info(f"ACE: {slot_label(h['to'])} feed refused, the ACE is"
                                    f" still busy - sending it again")
            self.reactor.pause(self.reactor.monotonic() + 1.0)
        return False

    def _close_gap(self, h):
        """The new tip is at the external sensor: feed it up to the old tail."""
        inst = h["inst"]
        fed = 0.0
        for _ in range(GAP_FEED_ROUNDS):
            gap = self._extruded() - h["e0"] - fed
            length = min(gap + GAP_FEED_EXTRA_MM, h["rdm_to_toolhead"] - fed)
            if gap < GAP_FEED_MIN_MM or length <= 0 or self.active is not h:
                return
            self.gcode.respond_info(
                f"ACE: {slot_label(h['to'])} is {gap:.0f} mm behind {slot_label(h['from'])}'s"
                f" tail - feeding {length:.0f} mm to close the gap")
            if not self._send_feed(h, length):
                raise RuntimeError("the ACE kept refusing the feed")
            self.reactor.pause(self.reactor.monotonic() + length / inst.feed_speed + 1.5)
            inst.wait_ready()
            fed += length

    def _feed_to_rdm(self, _eventtime):
        h = self.active
        if h is None:
            return
        inst, slot = h["inst"], h["slot"]
        attempts = h["attempts"]
        back = float(getattr(inst, "load_retry_retract_length", 150.))
        try:
            inst_from = h["inst_from"]
            if inst_from is not None and inst_from._feed_assist_index == h["slot_from"]:
                inst_from._disable_feed_assist(h["slot_from"])
            for attempt in range(1, attempts + 1):
                h["attempt"] = attempt
                if self._feed_attempt(h):
                    break
                if self.active is not h:
                    return
                if attempt == attempts:
                    # most likely an empty spool whose end still sits in the slot
                    self.manager.endless_spool.mark_unusable(h["to"])
                    raise RuntimeError(
                        f"it did not reach the external sensor in {attempts} attempts")
                self.gcode.respond_info(
                    f"ACE: {slot_label(h['to'])} did not reach the external sensor (attempt"
                    f" {attempt}/{attempts}) - pulling back {back:g} mm and pushing again")
                inst.wait_ready()
                inst._retract(slot, back, inst.retract_speed)
            if self.active is not h:
                return
            self._close_gap(h)
            if self.active is not h:
                return
            # the slot's buffer keeps it pushed against the old tail
            inst._enable_feed_assist(slot)
        except Exception as e:
            if self.active is h:
                self.abort(f"{slot_label(h['to'])} could not be queued behind {slot_label(h['from'])}: {e}",
                           retract_new=True)
            return
        if self.active is not h:
            return
        h["phase"] = "assist"
        self.gcode.respond_info(
            f"ACE: {slot_label(h['to'])} pushed against {slot_label(h['from'])}'s tail (feed assist)")
        # suspend_pin comes back from _tick once the ACE reports the assist armed

    def _tick(self, eventtime):
        h = self.active
        if h is None:
            return self.reactor.NEVER
        state = self._print_state()
        if state not in ("printing", "paused"):
            self.abort(f"print {state or 'ended'}")
            return self.reactor.NEVER
        if state == "paused":
            return eventtime + TICK_S
        try:
            tail = self._extruded() - h["e0"]
            at_toolhead = self.manager.get_switch_state(SENSOR_TOOLHEAD)
        except Exception as e:
            logging.warning(f"ACE: spool handoff tick failed: {e}")
            return eventtime + TICK_S

        if h["phase"] == "feed":
            if not at_toolhead:
                self.abort(f"no filament at the toolhead while {slot_label(h['to'])} was still"
                           f" being fed (attempt {h['attempt']}/{h['attempts']})",
                           retract_new=True, pause=True)
                return self.reactor.NEVER
            return eventtime + TICK_S
        if h["phase"] != "assist":
            return eventtime + TICK_S
        if self._suspend is not None and self._assist_on(h):
            self.resume_pin(f"{slot_label(h['to'])} is being pushed by the ACE")

        step = joint_step(h, tail, at_toolhead)
        if step == "lost":
            self.abort(f"{slot_label(h['to'])} did not reach the toolhead sensor within"
                       f" {MAX_TOOLHEAD_GAP_MM:g} mm", retract_new=True, pause=True)
            return self.reactor.NEVER
        if step == "done":
            h["phase"] = "finish"
            self.reactor.register_callback(self._finish)
            return self.reactor.NEVER
        return eventtime + TICK_S

    def _finish(self, _eventtime):
        h = self.active
        if h is None:
            return
        frm, to = h["from"], h["to"]
        self.active = None
        self._timer = None
        self.resume_pin("spool handoff done")
        mgr = self.manager
        mgr.state.set("ace_current_index", to)
        try:
            inv = mgr.endless_spool._inventory(frm)
            if inv is not None:
                inv["status"] = "empty"
        except Exception:
            pass
        tool_map = getattr(mgr, "tool_map", None)
        if tool_map is not None:
            tool_map.redirect(frm, to)
        mgr.runout_monitor.prev_toolhead_sensor_state = mgr.get_switch_state(SENSOR_TOOLHEAD)
        mgr.runout_monitor._rdm_empty_e = None   # new filament behind: not a dry toolhead
        mgr.record_stat("runout_swaps", 1)
        try:
            self.gcode.run_script(
                f"SET_GCODE_VARIABLE MACRO=_ACE_STATE VARIABLE=active VALUE={to}")
        except Exception as e:
            logging.info(f"ACE: handoff could not sync _ACE_STATE: {e}")
        self.gcode.respond_info(
            f"ACE: Spool handoff done - printing on with {slot_label(to)}, {slot_label(frm)} is empty")
        inst, slot = h["inst"], h["slot"]
        if not self._assist_on(h) and inst._pending_feed_assist_restore != slot:
            self.gcode.respond_info(f"ACE: feed assist was not on {slot_label(to)} - turning it on")
            try:
                inst._enable_feed_assist(slot)
            except Exception as e:
                self.gcode.respond_info(f"ACE: feed assist on {slot_label(to)} failed: {e}")
        mgr.endless_spool.notify(
            "runout_swap", "ACE runout handoff",
            f"{slot_label(frm)} ran out, {slot_label(to)} was queued behind it - printing on")

    def abort(self, reason, retract_new=False, pause=False):
        """Stop the handoff. retract_new pulls the new spool back to its park;
        pause stops the print (PAUSE) first."""
        h = self.active
        self.active = None
        if self._timer is not None:
            try:
                self.reactor.unregister_timer(self._timer)
            except Exception:
                pass
            self._timer = None
        self.resume_pin("spool handoff stopped")
        if h is None:
            return
        self.gcode.respond_info(f"ACE: spool handoff stopped: {reason}")
        capture = getattr(self.manager, "capture_ace_diagnostics", None)
        if callable(capture):
            capture("spool handoff stopped")
        if pause:
            # stop the file now: the extruder is about to run dry
            pause_resume = self.printer.lookup_object("pause_resume", None)
            if pause_resume is not None:
                pause_resume.send_pause_command()
            self.manager.runout_monitor.prev_toolhead_sensor_state = None

        def later(_eventtime):
            if pause:
                try:
                    self.gcode.run_script("PAUSE")
                except Exception as e:
                    self.gcode.respond_info(f"ACE: PAUSE failed: {e}")
                self.manager.endless_spool.notify(
                    "runout", "ACE runout", f"Print paused: {reason}")
            if retract_new:
                inst = h["inst"]
                try:
                    if inst._feed_assist_index == h["slot"]:
                        inst._disable_feed_assist(h["slot"])
                    inst._smart_unload_slot(
                        h["slot"],
                        length=h["rdm_to_toolhead"] + inst.parkposition_to_rdm_length + 100)
                except Exception as e:
                    self.gcode.respond_info(f"ACE: pulling {slot_label(h['to'])} back failed: {e}")

        self.reactor.register_callback(later)


def joint_step(h, tail, at_toolhead):
    """One tick while the new spool rides on feed assist behind the old tail.
    `tail`: mm the old tail moved past the external sensor. Returns "done",
    "lost" or None, and records in h where the toolhead sensor really is."""
    if not at_toolhead:
        if h["gap_from"] is None:
            h["gap_from"] = tail          # the tail just left the toolhead sensor
        elif tail - h["gap_from"] > MAX_TOOLHEAD_GAP_MM:
            return "lost"
        return None
    if h["gap_from"] is not None:
        # the new tip reached the toolhead sensor, where the tail was at gap_from
        h["sensor_at"] = h["gap_from"]
        h["arrived_at"] = tail
        h["gap_from"] = None
    # a tight joint may never show a gap: then the configured external sensor ->
    # toolhead sensor length, plus a margin, tells where the sensor is
    sensor = (h["sensor_at"] if h["sensor_at"] is not None
              else h["rdm_to_toolhead"] + TIGHT_JOINT_MARGIN_MM)
    if tail >= sensor + GEARS_PAST_SENSOR_MM and tail - h["arrived_at"] >= GEARS_PAST_SENSOR_MM:
        return "done"
    return None
