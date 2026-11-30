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

from .config import SENSOR_RDM, SENSOR_TOOLHEAD, get_ace_instance_and_slot_for_tool
from .intake_gated import PATHS_SHARED

TICK_S = 0.4
# attempts and pull-back come from [ace] toolhead_load_retries (+1) and
# load_retry_retract_length, the same as a normal load
GEARS_PAST_SENSOR_MM = 40.0   # toolhead sensor -> well into the extruder gears
MAX_TOOLHEAD_GAP_MM = 25.0    # toolhead sensor empty this long: the new tip did not arrive


class SpoolHandoff:
    def __init__(self, manager, enabled, rdm_to_toolhead_mm):
        self.manager = manager
        self.printer = manager.printer
        self.reactor = manager.reactor
        self.gcode = manager.gcode
        self.enabled = bool(enabled)
        self.rdm_to_toolhead = float(rdm_to_toolhead_mm)
        self.active = None
        self._timer = None

    # ------------------------------------------------------------------
    def is_active(self):
        return self.active is not None

    def status(self):
        h = self.active
        return {
            "enabled": self.enabled,
            "active": h is not None,
            "from_tool": h["from"] if h else -1,
            "to_tool": h["to"] if h else -1,
            "phase": h["phase"] if h else "",
            "attempt": h["attempt"] if h else 0,
        }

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
            f"ACE: T{from_tool} ran out at the external sensor - queueing T{to_tool}"
            f" behind it, no tool change")
        # the timer watches the toolhead sensor from now on; the feed runs apart
        self._timer = self.reactor.register_timer(self._tick, self.reactor.NOW)
        self.reactor.register_callback(self._feed_to_rdm)
        return True

    def _feed_attempt(self, h):
        """Push the new spool to the external sensor once. True when it got there."""
        inst, slot = h["inst"], h["slot"]
        length = inst.parkposition_to_rdm_length + 50
        inst.wait_ready()
        inst._feed(slot, length, inst.feed_speed)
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
                    f"ACE: T{h['to']} did not reach the external sensor (attempt"
                    f" {attempt}/{attempts}) - pulling back {back:g} mm and pushing again")
                inst.wait_ready()
                inst._retract(slot, back, inst.retract_speed)
            if self.active is not h:
                return
            # the slot's buffer keeps it pushed against the old tail
            inst._enable_feed_assist(slot)
        except Exception as e:
            if self.active is h:
                self.abort(f"T{h['to']} could not be queued behind T{h['from']}: {e}",
                           retract_new=True)
            return
        if self.active is not h:
            return
        h["phase"] = "assist"
        self.gcode.respond_info(
            f"ACE: T{h['to']} pushed against T{h['from']}'s tail (feed assist)")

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
                self.abort(f"no filament at the toolhead while T{h['to']} was still"
                           f" being fed (attempt {h['attempt']}/{h['attempts']})",
                           retract_new=True, pause=True)
                return self.reactor.NEVER
            return eventtime + TICK_S
        if h["phase"] != "assist":
            return eventtime + TICK_S

        step = joint_step(h, tail, at_toolhead)
        if step == "lost":
            self.abort(f"T{h['to']} did not reach the toolhead sensor within"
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
            f"ACE: Spool handoff done - printing on with T{to}, T{frm} is empty")
        mgr.endless_spool.notify(
            "runout_swap", "ACE runout handoff",
            f"T{frm} ran out, T{to} was queued behind it - printing on")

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
                    self.gcode.respond_info(f"ACE: pulling T{h['to']} back failed: {e}")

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
    # a tight joint may never show a gap: then the measured external sensor ->
    # toolhead sensor length tells where the sensor is
    sensor = h["sensor_at"] if h["sensor_at"] is not None else h["rdm_to_toolhead"]
    if tail >= sensor + GEARS_PAST_SENSOR_MM and tail - h["arrived_at"] >= GEARS_PAST_SENSOR_MM:
        return "done"
    return None
