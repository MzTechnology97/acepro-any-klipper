"""SV08: spool handoff - queue an identical spool behind one that ran out.

The external (RDM) sensor sits after the splitter. When it reports the end of
the printing spool during a print, the tail has already cleared the splitter,
so an identical ready spool can be fed through it and follow the old tail:

1. feed the new slot until the external sensor sees it again;
2. follow the tail with commanded feeds that match what the extruder used,
   LAG_MM behind it (room for retractions) - the ACE1 assist only pushes
   filament the extruder pulls, it would not chase a loose tail;
3. the toolhead sensor tells where the tail really was: when the new tip
   reaches it, the position estimate is corrected;
4. once the new filament is GEARS_PAST_SENSOR_MM past the toolhead sensor it
   is in the gears: feed assist moves to the new slot and the tool switches.

No tool change, purge or pause. If the new spool cannot be fed, or does not
reach the toolhead sensor in time, the normal runout path takes over (the
in-place swap or a pause).
"""

import logging

from .config import SENSOR_RDM, SENSOR_TOOLHEAD, get_ace_instance_and_slot_for_tool
from .intake_gated import PATHS_SHARED

LAG_MM = 2.0                  # kept behind the old tail, for retractions
MIN_FEED_MM = 2.0             # smaller steps wait for the next tick
TICK_S = 0.4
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
            "e0": self._extruded(), "tip": 0.0, "phase": "feed",
            "sensor_at": None, "gap_from": None, "pending": False,
            "rdm_to_toolhead": self.rdm_to_toolhead,
        }
        self.gcode.respond_info(
            f"ACE: T{from_tool} ran out at the external sensor - queueing T{to_tool}"
            f" behind it, no tool change")
        self.reactor.register_callback(self._feed_to_rdm)
        return True

    def _feed_to_rdm(self, _eventtime):
        h = self.active
        if h is None:
            return
        try:
            inst_from = h["inst_from"]
            if inst_from is not None and inst_from._feed_assist_index == h["slot_from"]:
                inst_from._disable_feed_assist(h["slot_from"])
            inst = h["inst"]
            inst._feed_filament_to_verification_sensor(
                h["slot"], SENSOR_RDM, inst.parkposition_to_rdm_length + 50)
        except Exception as e:
            self.abort(f"feeding T{h['to']} to the external sensor failed: {e}",
                       retract_new=True)
            return
        if self.active is not h:
            return
        h["phase"] = "follow"
        self.gcode.respond_info(
            f"ACE: T{h['to']} at the external sensor, following T{h['from']}'s tail")
        self._timer = self.reactor.register_timer(self._tick, self.reactor.NOW)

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

        step = follow_step(h, tail, at_toolhead)
        if step == "lost":
            self.abort(f"T{h['to']} did not reach the toolhead sensor within"
                       f" {MAX_TOOLHEAD_GAP_MM:g} mm", retract_new=True, fallback=True)
            return self.reactor.NEVER
        if step == "done":
            h["phase"] = "finish"
            self.reactor.register_callback(self._finish)
            return self.reactor.NEVER
        if step > 0 and not h["pending"]:
            self._feed(h, step)
        return eventtime + TICK_S

    def _feed(self, h, length):
        inst = h["inst"]
        length = int(length)  # whole mm for the firmware; the rest goes with the next step
        if length <= 0:
            return
        h["pending"] = True

        def callback(response):
            h["pending"] = False
            if response and response.get("code") == 0:
                h["tip"] += length
            else:
                logging.info(f"ACE: handoff feed of {length} mm not accepted: {response}")

        inst.send_request(
            inst.protocol.build_feed_filament_request(h["slot"], length, inst.feed_speed),
            callback)

    def _finish(self, _eventtime):
        h = self.active
        if h is None:
            return
        frm, to = h["from"], h["to"]
        try:
            h["inst"]._enable_feed_assist(h["slot"])
        except Exception as e:
            logging.warning(f"ACE: handoff feed assist on T{to} failed: {e}")
        self.active = None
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

    def abort(self, reason, retract_new=False, fallback=False):
        """Stop the handoff. retract_new pulls the new spool back to its park;
        fallback hands the runout to the normal path right away."""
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
        monitor = self.manager.runout_monitor
        if fallback:
            # stop the file now: the extruder is about to run dry
            pause_resume = self.printer.lookup_object("pause_resume", None)
            if pause_resume is not None:
                pause_resume.send_pause_command()

        def later(_eventtime):
            if retract_new:
                try:
                    h["inst"]._smart_unload_slot(
                        h["slot"], length=h["tip"] + h["inst"].parkposition_to_rdm_length + 50)
                except Exception as e:
                    self.gcode.respond_info(f"ACE: pulling T{h['to']} back failed: {e}")
            if fallback:
                monitor.prev_toolhead_sensor_state = False
                monitor._queue_event("runout", h["from"])

        self.reactor.register_callback(later)


def follow_step(h, tail, at_toolhead):
    """One follow tick. `tail`: mm the old tail moved past the external sensor;
    `h["tip"]`: mm the new tip is past it. Returns "done", "lost", or the mm to
    feed now (0 = nothing). Updates the toolhead-sensor calibration in h."""
    if not at_toolhead:
        if h["gap_from"] is None:
            h["gap_from"] = tail          # the tail just left the toolhead sensor
        elif tail - h["gap_from"] > MAX_TOOLHEAD_GAP_MM:
            return "lost"
    elif h["gap_from"] is not None:
        # the new tip reached the toolhead sensor, where the tail was at gap_from
        h["sensor_at"] = h["gap_from"]
        h["tip"] = max(h["tip"], h["gap_from"])
        h["gap_from"] = None
    # a tight follow may never show a gap at the toolhead sensor: then the
    # measured external sensor -> toolhead sensor length stands in for it
    sensor = h["sensor_at"] if h["sensor_at"] is not None else h["rdm_to_toolhead"]
    if at_toolhead and h["gap_from"] is None and h["tip"] >= sensor + GEARS_PAST_SENSOR_MM:
        return "done"
    want = tail - LAG_MM - h["tip"]
    return want if want >= MIN_FEED_MM else 0
