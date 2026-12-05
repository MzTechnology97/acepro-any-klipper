"""Remaining filament of each ACE spool, estimated by Klipper.

K2-OpenHost keeps the same host estimate as a fallback for the CFS; the ACE
firmware reports no usable remaining (stock answers fixed 330/0), so here it
is the main source until OpenACE reads it from the tag.

Estimate = nominal length - filament the extruder used while the spool was
the loaded one, measured from print_stats.filament_used (prints only: manual
extrusion and purges outside a print are not counted).

Nominal length: the library profile's nominal_length_m, else the reference
length of the material for a 1 kg 1.75 mm spool, else 330 m.

shortcut: the ACE firmware exposes no tag UID, so the estimate follows the
spool in its slot: removing it ends the estimate and a spool moved to another
slot starts again from full. Key it by UID once OpenACE reports one.
"""
import logging

from .config import ACE_INSTANCES, get_tool_offset

STATE_KEY = "ace_spool_remaining"
SAMPLE_S = 5.0
SAVE_EVERY_M = 0.5

# metres in a 1 kg, 1.75 mm spool (same table as K2-OpenHost's box_materials)
SPOOL_LENGTH_M = {
    "ABS": 400.0, "ASA": 390.0, "HIPS": 400.0, "PA": 365.0, "PA-CF": 355.0,
    "PC": 345.0, "PCTG": 340.0, "PETG": 327.0, "PETG-CF": 320.0,
    "PLA": 335.0, "PLA-CF": 320.0, "PP": 460.0, "PVA": 340.0, "TPU": 345.0,
}
FALLBACK_M = 330.0


def material_length_m(material):
    """Reference length for a material name, by exact name then family (PLA-SILK -> PLA)."""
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

    def nominal_m(self, inv):
        fid = inv.get("filament_id")
        entry = self.manager.filament_library.get(fid) if fid else None
        length = (entry or {}).get("nominal_length_m")
        return float(length) if length else material_length_m(inv.get("material"))

    def sync_slots(self):
        """A slot that emptied ends its spool's estimate; a new spool starts full."""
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
            elif entry is None or entry.get("sig") != sig:
                self.data[key] = {"sig": sig, "total_m": self.nominal_m(inv), "used_m": 0.0}
                changed = True
        for key in [k for k in self.data if k not in seen]:
            del self.data[key]
            changed = True
        if changed:
            self.save()

    def set_spool(self, tool, total_m=None, percent=None):
        """ACE_SPOOL_NEW: a spool that is not full or not 1 kg."""
        inv = dict(self._slots()).get(tool)
        sig = spool_signature(inv)
        if sig is None:
            raise ValueError(f"T{tool} has no ready spool")
        total = float(total_m) if total_m else self.nominal_m(inv)
        left = 100.0 if percent is None else max(0.0, min(100.0, float(percent)))
        self.data[str(tool)] = {"sig": sig, "total_m": total, "used_m": round(total * (1 - left / 100.0), 3)}
        self.save()
        return self.data[str(tool)]

    def save(self):
        self._unsaved_m = 0.0
        self.manager.state.set_and_save(STATE_KEY, {k: dict(v) for k, v in self.data.items()})

    def status(self):
        """{tool: {total_m, remaining_m, percent, source}} for the ready spools."""
        out = {}
        for key, entry in self.data.items():
            total = float(entry.get("total_m") or 0.0)
            if total <= 0:
                continue
            left = max(0.0, total - float(entry.get("used_m") or 0.0))
            out[key] = {"total_m": round(total, 1), "remaining_m": round(left, 1),
                        "percent": round(100.0 * left / total, 1), "source": "klipper"}
        return out
