"""Remaining filament of each ACE spool, estimated by Klipper.

K2-OpenHost keeps the same host estimate as a fallback for the CFS; the ACE
firmware reports no usable remaining (stock answers fixed 330/0), so here it
is the main source until OpenACE reads it from the tag.

Estimate = nominal length - filament the extruder used while the spool was
the loaded one, measured from print_stats.filament_used (prints only: manual
extrusion and purges outside a print are not counted).

Nominal length, first known of (K2-OpenHost order, plus spool weight):
  1. the tag's length (OpenACE field filament_length_m, once it reads it)
  2. the library profile's nominal_length_m
  3. the net weight (tag spool_weight_g, else profile nominal_weight_g)
     turned into metres with the material's generic density
  4. a 1 kg spool of the material (generic profile density), else 330 m

shortcut: the ACE firmware exposes no tag UID, so the estimate follows the
spool in its slot: removing it ends the estimate and a spool moved to another
slot starts again from full. Key it by UID once OpenACE reports one.

A spool with an RFID tag shows no remaining until it is known: measured from
its revolutions during a print, or set by hand. A spool without a tag starts
at 100 % on every insertion.
"""
import logging

from .config import ACE_INSTANCES, get_instance_from_tool, get_local_slot, get_tool_offset

STATE_KEY = "ace_spool_remaining"
SAMPLE_S = 5.0
SAVE_EVERY_M = 0.5

# metres in a 1 kg, 1.75 mm spool (same table as K2-OpenHost's box_materials,
# from the generic profiles' densities: 1000 / (density * 2.405 cm3/m))
SPOOL_LENGTH_M = {
    "ABS": 400.0, "ASA": 390.0, "HIPS": 400.0, "PA": 365.0, "PA-CF": 355.0,
    "PC": 345.0, "PCTG": 340.0, "PETG": 327.0, "PETG-CF": 320.0,
    "PLA": 335.0, "PLA-CF": 320.0, "PP": 460.0, "PVA": 340.0, "TPU": 345.0,
}
FALLBACK_M = 330.0
DEFAULT_WEIGHT_G = 1000.0

# Spool geometry by vendor, from K2-OpenHost (box_spool_profiles.cfg and the
# CFS stock firmware): (core, full) circumference of the winding in mm.
# Bambu core is the effective value calibrated from consumption to runout
# (the bare 83 mm cardboard, C260.8, overestimated used spools).
# shortcut: Anycubic spools are not measured yet and use the Creality values;
# calibrate them like K2-OpenHost (full spool measured, core by caliper).
SPOOL_GEOMETRY_MM = {"bambu": (284.7, 508.3), "creality": (301.6, 540.4)}
DEFAULT_GEOMETRY = "creality"
# The ACE turns the spool only in feed assist pushes and sees the tag with some lag, so
# a turn reads short of what the K2 CFS measures: the same new Bambu spool gave 487.3 mm
# per turn on the ACE with ~2.5 m used, i.e. ~507 mm on the K2 scale (2026-12-09).
# shortcut: from one spool; re-check it on the next new one.
ROTATION_SCALE = 1.04
ROTATION_REVOLUTIONS = 3      # revolutions measured before the estimate is calibrated
ROTATION_SPREAD = 0.03        # they must agree within 3 % of their median
PASS_OPEN = 4                 # OpenACE R3 tag_passes flag: the pass is still open


def vendor_name(value):
    value = str(value or "").strip().lower()
    return {"bambulab": "bambu", "bambu lab": "bambu"}.get(value, value)


def percent_from_circumference(circumference, vendor=None):
    """Filament left (%) from the circumference of the outer winding, as the
    K2 CFS does: ring area between core and winding over that of a full spool."""
    core, full = SPOOL_GEOMETRY_MM.get(vendor_name(vendor), SPOOL_GEOMETRY_MM[DEFAULT_GEOMETRY])
    pct = 100.0 * (circumference ** 2 - core ** 2) / (full ** 2 - core ** 2)
    return max(0.0, min(100.0, round(pct, 1)))


def material_length_m(material):
    """Length of a 1 kg spool of a material, by exact name then family (PLA-SILK -> PLA)."""
    name = str(material or "").strip().upper()
    if name in SPOOL_LENGTH_M:
        return SPOOL_LENGTH_M[name]
    base, _, suffix = name.partition("-")
    if base.startswith("PA"):
        base = "PA"
    for key in (base + "-" + suffix if suffix else base, base):
        if key in SPOOL_LENGTH_M:
            return SPOOL_LENGTH_M[key]
    return FALLBACK_M


def grams_per_m(material):
    """Generic density of a material as grams per metre of 1.75 mm filament."""
    return DEFAULT_WEIGHT_G / material_length_m(material)


def _positive(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def spool_signature(inv):
    """What identifies the spool in a slot (no UID available): material and colour."""
    if (inv or {}).get("status") != "ready":
        return None
    material = str(inv.get("material") or "").strip().upper()
    if not material or material == "UNKNOWN":
        return None
    return "%s|%s" % (material, ",".join(str(int(c)) for c in (inv.get("color") or [])[:3]))


class SpoolRemaining:
    def __init__(self, manager):
        self.manager = manager
        saved = manager.state.get(STATE_KEY, None) or {}
        self.data = {str(k): dict(v) for k, v in saved.items() if isinstance(v, dict)}
        self._last_used_mm = None
        self._unsaved_m = 0.0
        self._rotation = None     # {"tool", "used": [(t, mm)], "passes": {uid: [centre t]}, "revs": [mm]}

    def start(self, reactor):
        reactor.register_timer(self._tick, reactor.NOW)

    def _tick(self, eventtime):
        try:
            self.sample()
            self.sync_slots()
        except Exception:
            logging.exception("ACE: spool remaining update failed")
        return eventtime + SAMPLE_S

    # -- consumption -------------------------------------------------------
    def _print_stats(self):
        stats = self.manager.printer.lookup_object("print_stats", None)
        if stats is None:
            return {}
        return stats.get_status(self.manager.reactor.monotonic())

    def sample(self):
        """Charge the filament used since the last sample to the loaded spool.
        Called every few seconds and right before a tool change."""
        stats = self._print_stats()
        used = stats.get("filament_used")
        if stats.get("state") not in ("printing", "paused") or not isinstance(used, (int, float)):
            self._last_used_mm = None
            return
        last, self._last_used_mm = self._last_used_mm, used
        if last is None or used <= last:   # first sample, or a new print restarted the counter
            return
        tool = self.manager.state.get("ace_current_index", -1)
        entry = self.data.get(str(tool))
        if entry is None or not self.manager.get_ace_global_enabled():
            return
        delta_m = (used - last) / 1000.0
        entry["used_m"] = round(entry.get("used_m", 0.0) + delta_m, 3)
        self._unsaved_m += delta_m
        if self._unsaved_m >= SAVE_EVERY_M:
            self.save()

    # -- spools --------------------------------------------------------------
    def _slots(self):
        for inst_num, ace in sorted(ACE_INSTANCES.items()):
            for local, inv in enumerate(ace.inventory):
                yield get_tool_offset(inst_num) + local, inv or {}

    def nominal(self, inv):
        """(metres on a full spool, source) of the spool in a slot."""
        fid = inv.get("filament_id")
        profile = (self.manager.filament_library.get(fid) if fid else None) or {}
        length = _positive(inv.get("filament_length_m"))
        if length:
            return length, "tag"
        length = _positive(profile.get("nominal_length_m"))
        if length:
            return length, "profile"
        weight = _positive(inv.get("spool_weight_g")) or _positive(profile.get("nominal_weight_g"))
        material = profile.get("material") or inv.get("material")
        if weight:
            return round(weight / grams_per_m(material), 1), "weight"
        return material_length_m(material), "material"

    def sync_slots(self):
        """A slot that emptied ends its spool's estimate; a new spool starts full;
        an edited profile or a newly read tag rescales the length at the same percentage."""
        changed = False
        seen = set()
        for tool, inv in self._slots():
            key, sig = str(tool), spool_signature(inv)
            seen.add(key)
            entry = self.data.get(key)
            if sig is None:
                # only a real removal/runout ends it: feeding, preload, identifying are transient
                if entry is not None and inv.get("status") == "empty":
                    del self.data[key]
                    changed = True
                continue
            total, source = self.nominal(inv)
            if entry is None or entry.get("sig") != sig:
                self.data[key] = {"sig": sig, "total_m": total, "used_m": 0.0, "src": source}
                changed = True
            # a tag length outlives the ACE's RAM (OpenACE forgets it on reboot until the next read)
            elif (entry.get("src") != "manual" and entry.get("total_m") != total
                    and (source == "tag" or entry.get("src") != "tag")):
                old = float(entry.get("total_m") or total)
                entry["used_m"] = round(float(entry.get("used_m") or 0.0) * total / old, 3)
                entry.update(total_m=total, src=source)
                changed = True
        for key in [k for k in self.data if k not in seen]:
            del self.data[key]
            changed = True
        if changed:
            self.save()

    def on_spool_inserted(self, tool):
        """A spool went into an empty slot: whatever was there is gone, even when
        the swap was faster than the sampling and the profile is the same."""
        if self.data.pop(str(tool), None) is not None:
            self.save()

    def set_spool(self, tool, total_m=None, percent=None, weight_g=None, remaining_g=None):
        """ACE_SPOOL_NEW: a spool that is not full or not 1 kg, or its remaining grams."""
        inv = dict(self._slots()).get(tool)
        sig = spool_signature(inv)
        if sig is None:
            raise ValueError(f"T{tool} has no ready spool")
        g_per_m = grams_per_m(inv.get("material"))
        if total_m:
            total, source = float(total_m), "manual"
        elif weight_g:
            total, source = round(float(weight_g) / g_per_m, 1), "manual"
        else:
            total, source = self.nominal(inv)
        # "manual": lengths given by hand are not replaced by later profile edits
        if remaining_g is not None:
            left_m = max(0.0, float(remaining_g)) / g_per_m
            if left_m > total:                  # more than a full spool of the nominal length
                total, source = round(left_m, 1), "manual"
            left = 100.0 * left_m / total
        else:
            left = 100.0 if percent is None else max(0.0, min(100.0, float(percent)))
        entry = {"sig": sig, "total_m": total, "src": source,
                 "used_m": round(total * (1 - left / 100.0), 3)}
        if remaining_g is not None or percent is not None:
            entry["calibrated"] = "manual"      # known remaining: shown on a tagged spool, no rotation pass
        self.data[str(tool)] = entry
        self.save()
        return entry

    # -- revolutions from RFID tag passes (OpenACE R3) ----------------------
    def tag_pass_slot(self, inst_num):
        """Local slot whose tag passes this ACE should poll now, or None:
        a print feeding a spool not calibrated yet and not set by hand."""
        if self._print_stats().get("state") != "printing":
            return None
        tool = self.manager.state.get("ace_current_index", -1)
        entry = self.data.get(str(tool))
        if (entry is None or entry.get("src") == "manual" or entry.get("calibrated")
                or get_instance_from_tool(tool) != inst_num):
            return None
        return get_local_slot(tool, inst_num)

    def _used_at(self, t):
        """Extruded mm at time t, interpolated from the samples."""
        samples = self._rotation["used"]
        for (t0, u0), (t1, u1) in zip(samples, samples[1:]):
            if t0 <= t <= t1:
                return u0 + (u1 - u0) * (t - t0) / (t1 - t0) if t1 > t0 else u1
        return None

    def on_tag_passes(self, tool, result, now):
        """One scan_rfid {"tag_passes":1} reply received at host time `now`.

        A closed pass of the same UID one revolution after another means the
        filament extruded between their centres is the winding's circumference.
        A tag that stays in the field (the paired slot's) is one open pass and
        never counts. When ROTATION_REVOLUTIONS agree, the estimate takes the
        remaining from the vendor's spool geometry."""
        stats = self._print_stats()
        used = stats.get("filament_used")
        rot = self._rotation
        if rot is None or rot["tool"] != tool:
            rot = self._rotation = {"tool": tool, "used": [], "passes": {}, "revs": []}
        if not isinstance(used, (int, float)):
            return None
        rot["used"].append((now, float(used)))
        del rot["used"][:-600]                     # ~10 min at one reply per second
        for uid, first_ago, last_ago, _count, flags in result.get("passes") or []:
            if flags & PASS_OPEN:
                continue
            centre = round(now - (first_ago + last_ago) / 2000.0, 1)
            seen = rot["passes"].setdefault(uid, [])
            if any(abs(centre - c) < 0.5 for c in seen):
                continue                           # the same pass in a later reply
            seen.append(centre)
            seen.sort()
            i = seen.index(centre)
            if i == 0:
                continue
            a, b = self._used_at(seen[i - 1]), self._used_at(centre)
            if a is not None and b is not None:
                rot["revs"].append((b - a) * ROTATION_SCALE)
        return self._calibrate_from_rotation(tool)

    def _calibrate_from_rotation(self, tool):
        entry = self.data.get(str(tool))
        inv = dict(self._slots()).get(tool) or {}
        fid = inv.get("filament_id")
        profile = (self.manager.filament_library.get(fid) if fid else None) or {}
        vendor = profile.get("brand") or inv.get("brand")
        core, full = SPOOL_GEOMETRY_MM.get(vendor_name(vendor), SPOOL_GEOMETRY_MM[DEFAULT_GEOMETRY])
        # missed or doubled passes give a length outside the spool: dropped
        revs = [c for c in self._rotation["revs"] if 0.9 * core <= c <= 1.05 * full]
        if entry is None or len(revs) < ROTATION_REVOLUTIONS:
            return None
        last = sorted(revs[-ROTATION_REVOLUTIONS:])
        median = last[len(last) // 2]
        if last[-1] - last[0] > ROTATION_SPREAD * median:
            return None
        pct = percent_from_circumference(median, vendor)
        total = float(entry["total_m"])
        entry["used_m"] = round(total * (1 - pct / 100.0), 3)
        entry["calibrated"] = "rotation"
        entry["circumference_mm"] = round(median, 1)
        self.save()
        logging.info("ACE: T%s spool calibrated from %d revolutions: %.1f mm -> %.1f %%",
                     tool, len(last), median, pct)
        return pct

    def save(self):
        self._unsaved_m = 0.0
        self.manager.state.set_and_save(STATE_KEY, {k: dict(v) for k, v in self.data.items()})

    def status(self):
        """{tool: {total_m, remaining_m, remaining_g, percent, length_source, source}}."""
        slots = {str(tool): inv for tool, inv in self._slots()}
        out = {}
        for key, entry in self.data.items():
            total = float(entry.get("total_m") or 0.0)
            inv = slots.get(key) or {}
            if total <= 0 or (inv.get("rfid") and not entry.get("calibrated")):
                continue                        # a tagged spool waits for its measured remaining
            left = max(0.0, total - float(entry.get("used_m") or 0.0))
            out[key] = {"total_m": round(total, 1), "remaining_m": round(left, 1),
                        "remaining_g": round(left * grams_per_m(inv.get("material"))),
                        "percent": round(100.0 * left / total, 1),
                        "length_source": entry.get("src", "material"), "source": "klipper",
                        "calibrated": entry.get("calibrated", "")}
        return out
