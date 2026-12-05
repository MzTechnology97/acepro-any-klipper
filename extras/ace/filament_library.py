"""Filament library, modelled on K2-OpenHost's CFS library.

Two layers, merged into one view:
- the system catalog (filament_catalog.json next to this file): read-only,
  reloaded at every start;
- the user's profiles (ace_filaments.json in the printer config folder):
  written atomically, reloaded when the file changes on disk.

A slot points at a profile by id (inventory "filament_id") with a "source":
"library" (assigned by hand), "rfid" (resolved from the tag) or "manual"
(typed values, no profile). Editing a profile updates every slot that uses it;
deleting it detaches them.
"""
import json
import logging
import os

from .orca_presets import ORCA_ID_RE, OrcaPresetTable, clean_orca_id

ORCA_ID_OK = ORCA_ID_RE.match

LIBRARY_VERSION = 1
SOURCES = ("user", "import", "rfid")
HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG_PATH = os.path.join(HERE, "filament_catalog.json")
ORCA_TABLE_PATH = os.path.join(HERE, "orca_sv08_filament_ids.json")


class LibraryError(Exception):
    pass


def _clean_float(value, low, high, name, fid):
    if value in (None, ""):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise LibraryError("Invalid %s for filament %s" % (name, fid))
    if not low <= value <= high:
        raise LibraryError("Invalid %s for filament %s" % (name, fid))
    return value


def _codes(values, exclude=""):
    result = []
    for raw in values:
        code = str(raw or "").strip().upper()
        if code and code != exclude and code not in result:
            result.append(code)
    return result


def clean_entry(key, value):
    """Validate one profile; return (id, entry). Raises LibraryError."""
    if not isinstance(value, dict):
        raise LibraryError("Invalid filament entry %r" % (key,))
    fid = str(value.get("id", key) or "").strip().upper()
    if not fid or len(fid) > 64 or any(c in fid for c in " \"'=;\\"):
        raise LibraryError("Invalid filament ID %r" % (key,))
    material = str(value.get("material", "") or "").strip()
    if not material or len(material) > 32:
        raise LibraryError("Filament %s has no material" % fid)
    color = str(value.get("color", "") or "").strip().upper()
    if color and (len(color) != 7 or color[0] != "#"
                  or any(c not in "0123456789ABCDEF" for c in color[1:])):
        raise LibraryError("Invalid color for filament %s" % fid)
    target = _clean_float(value.get("target_temp"), 150, 350, "target_temp", fid)
    min_temp = _clean_float(value.get("min_temp"), 0, 500, "min_temp", fid)
    max_temp = _clean_float(value.get("max_temp"), 0, 500, "max_temp", fid)
    bed = _clean_float(value.get("bed_temp"), 0, 150, "bed_temp", fid)
    pa = _clean_float(value.get("pressure_advance"), 0, 2, "pressure_advance", fid)
    flow = _clean_float(value.get("max_flow"), 0.1, 200, "max_flow", fid)
    length = _clean_float(value.get("nominal_length_m"), 1, 10000, "nominal_length_m", fid)
    weight = _clean_float(value.get("nominal_weight_g"), 1, 10000, "nominal_weight_g", fid)
    spoolman = value.get("spoolman_id")
    if spoolman in (None, ""):
        spoolman = None
    else:
        try:
            spoolman = int(spoolman)
        except (TypeError, ValueError):
            raise LibraryError("Invalid Spoolman ID for filament %s" % fid)
        if spoolman < 0:
            spoolman = None
    source = str(value.get("source", "") or "").strip().lower()
    return fid, {
        "id": fid,
        "material": material,
        "color": color,
        "brand": str(value.get("brand", "") or "").strip(),
        "name": str(value.get("name", "") or "").strip(),
        "target_temp": None if target is None else int(round(target)),
        "min_temp": None if min_temp is None else int(round(min_temp)),
        "max_temp": None if max_temp is None else int(round(max_temp)),
        "bed_temp": None if bed is None else int(round(bed)),
        "pressure_advance": None if pa is None else round(pa, 6),
        "max_flow": None if flow is None else round(flow, 2),
        "nominal_length_m": None if length is None else round(length, 1),
        "nominal_weight_g": None if weight is None else round(weight),  # net filament weight
        "rfid_codes": _codes(list(value.get("rfid_codes") or [])
                             + [value.get("rfid_code", "")]),
        "aliases": _codes(value.get("aliases") or [], exclude=fid),
        "spoolman_id": spoolman,
        "source": source if source in SOURCES else "user",
    }


def hex_to_rgb(color):
    color = str(color or "").strip().lstrip("#")
    if len(color) != 6:
        return None
    try:
        return [int(color[i:i + 2], 16) for i in (0, 2, 4)]
    except ValueError:
        return None


def rgb_to_hex(rgb):
    if not rgb or len(rgb) < 3:
        return ""
    return "#%02X%02X%02X" % tuple(max(0, min(255, int(c))) for c in rgb[:3])


def _read_entries(path, strict):
    """Return (entries, meta) from a library/catalog file; raise LibraryError."""
    try:
        with open(path, "r", encoding="utf-8-sig") as stream:
            text = stream.read()
    except OSError as exc:
        raise LibraryError("Unable to read %s: %s" % (path, exc))
    if not text.strip():
        return {}, {}
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise LibraryError("%s is not valid JSON: %s" % (path, exc))
    if isinstance(payload, list):
        payload = {"materials": payload}
    if not isinstance(payload, dict):
        raise LibraryError("%s must contain a JSON object" % path)
    items = payload.get("materials", [])
    if isinstance(items, dict):
        items = [dict(v, id=v.get("id", k)) for k, v in items.items() if isinstance(v, dict)]
    if not isinstance(items, list):
        raise LibraryError("%s: materials must be a list" % path)
    entries = {}
    for item in items:
        try:
            fid, entry = clean_entry(item.get("id") if isinstance(item, dict) else item, item)
        except LibraryError as exc:
            if strict:
                raise
            # One damaged profile must not take the rest of the library down.
            logging.warning("ACE library: skipping %s", exc)
            continue
        entries[fid] = entry
    meta = {k: v for k, v in payload.items() if k != "materials"}
    return entries, meta


class FilamentLibrary:
    def __init__(self, path, catalog_path=CATALOG_PATH, orca_path=ORCA_TABLE_PATH):
        self.path = path
        self.error = ""
        self.user = {}
        self.system = {}
        # OrcaSlicer filament_id chosen by the user per profile (system ones too)
        self.orca_overrides = {}
        self.orca = OrcaPresetTable(orca_path)
        self._mtime = None
        self._merged = None
        try:
            system, _meta = _read_entries(catalog_path, strict=False)
        except LibraryError as exc:
            logging.warning("ACE library: system catalog: %s", exc)
            system = {}
        for entry in system.values():
            entry["source"] = "system"
        self.system = system
        self.refresh(force=True)

    # --- file ---------------------------------------------------------------
    def _stat(self):
        try:
            return os.path.getmtime(self.path)
        except OSError:
            return None

    def refresh(self, force=False):
        """Reload the user file when it changed on disk. Returns the previous
        user profiles when it reloaded, else None."""
        mtime = self._stat()
        if not force and mtime == self._mtime:
            return None
        self._mtime = mtime
        previous = self.user
        if mtime is None:
            self.error = ""
            return None
        try:
            entries, meta = _read_entries(self.path, strict=False)
        except LibraryError as exc:
            # Keep running on a damaged upload; every write is refused until fixed.
            self.error = str(exc)
            logging.warning("ACE library: %s", exc)
            return None
        self.error = ""
        self.user = {k: v for k, v in entries.items() if k not in self.system}
        overrides = meta.get("orca_filament_ids")
        self.orca_overrides = {
            str(k).upper(): str(v) for k, v in (overrides if isinstance(overrides, dict) else {}).items()
            if v and ORCA_ID_OK(v)}
        self._merged = None
        return previous

    def save(self):
        if self.error:
            raise LibraryError("Filament library %s is damaged (%s): fix or remove it first"
                               % (self.path, self.error))
        payload = {
            "schema_version": LIBRARY_VERSION,
            "description": ("ACE Pro filament library: custom profiles only. rfid_codes are tag "
                            "SKUs (a Bambu series prefix like A00 matches A00-*). Edit from "
                            "Mainsail or replace this file; it is reloaded automatically."),
            "orca_filament_ids": dict(sorted(self.orca_overrides.items())),
            "materials": [self.user[k] for k in sorted(self.user)],
        }
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True, ensure_ascii=False)
            stream.write("\n")
        os.replace(tmp, self.path)
        self._mtime = self._stat()
        self._merged = None

    # --- view ---------------------------------------------------------------
    def merged(self):
        """System and user profiles, decorated with their OrcaSlicer preset
        (the decoration is never saved into the profiles)."""
        if self._merged is None:
            merged = dict(self.system)
            merged.update(self.user)
            self._merged = {k: dict(v, **self._orca_fields(k, v)) for k, v in merged.items()}
        return self._merged

    def _orca_fields(self, fid, entry):
        default = self.orca.default_for(entry)
        override = self.orca_overrides.get(fid, "")
        effective = override or default
        return {"orca_filament_id": effective, "orca_filament_id_default": default,
                "orca_filament_id_custom": bool(override),
                "orca_preset": self.orca.preset_name(effective)}

    def set_orca(self, fid, orca_id):
        """Set (or with "" reset) a profile's OrcaSlicer filament_id."""
        fid = str(fid or "").strip().upper()
        self.refresh()
        entry = self.get(fid)
        if entry is None:
            raise LibraryError("Unknown filament %s" % fid)
        try:
            orca_id = clean_orca_id(orca_id)
        except ValueError as exc:
            raise LibraryError(str(exc))
        if orca_id and orca_id != entry["orca_filament_id_default"]:
            self.orca_overrides[fid] = orca_id
        else:
            self.orca_overrides.pop(fid, None)
        self._merged = None
        self.save()
        return self.get(fid)

    def material_orca_id(self, material):
        return self.orca.material_default(material)

    def get(self, fid):
        return self.merged().get(str(fid or "").strip().upper())

    def status(self):
        return {"path": self.path, "custom_count": len(self.user),
                "system_count": len(self.system), "error": self.error}

    # --- edits --------------------------------------------------------------
    def set(self, fid, values):
        """Create or replace a user profile; returns (entry, previous or None)."""
        fid = str(fid or "").strip().upper()
        if fid in self.system:
            raise LibraryError("%s is a system profile: duplicate it to change it" % fid)
        self.refresh()
        fid, entry = clean_entry(fid, dict(values, id=fid))
        for code in entry["rfid_codes"]:
            owner = self._code_owner(code, skip=fid)
            if owner:
                raise LibraryError("RFID code %s already belongs to %s" % (code, owner))
        previous = self.get(fid) if fid in self.user else None
        self.user[fid] = entry
        self._merged = None
        self.save()
        return self.get(fid), previous

    def delete(self, fid):
        fid = str(fid or "").strip().upper()
        if fid in self.system:
            raise LibraryError("%s is a system profile" % fid)
        self.refresh()
        if fid not in self.user:
            return False
        del self.user[fid]
        self.orca_overrides.pop(fid, None)
        self._merged = None
        self.save()
        return True

    def add_code(self, fid, code):
        """Link a tag SKU to a user profile (no-op when it is already linked)."""
        fid = str(fid or "").strip().upper()
        entry = self.get(fid)
        code = str(code or "").strip().upper()
        if entry is None or not code or code in entry["rfid_codes"]:
            return entry
        if fid in self.system:
            raise LibraryError("%s is a system profile: duplicate it to link a tag" % fid)
        return self.set(fid, dict(entry, rfid_codes=entry["rfid_codes"] + [code]))[0]

    def _code_owner(self, code, skip=""):
        for fid, entry in self.user.items():
            if fid != skip and code in entry["rfid_codes"]:
                return fid
        return ""

    # --- RFID ---------------------------------------------------------------
    def for_sku(self, sku):
        """Profile for a tag SKU: an exact code/id/alias first (user profiles
        before the catalog), then the series prefix (Bambu "A00" for "A00-P0")."""
        sku = str(sku or "").strip().upper()
        if not sku:
            return None
        ordered = list(self.user.values()) + list(self.system.values())
        for entry in ordered:
            if sku == entry["id"] or sku in entry["rfid_codes"] or sku in entry["aliases"]:
                return self.get(entry["id"])
        series = sku.split("-", 1)[0]
        if series != sku:
            for entry in ordered:
                if series in entry["rfid_codes"]:
                    return self.get(entry["id"])
        return None


def apply_profile(inv, entry, source, color=None):
    """Copy a profile into a slot inventory dict, keeping its tag fields.
    Colour: the given one (black included), else the profile's, else the slot's."""
    inv["filament_id"] = entry["id"]
    inv["source"] = source
    inv["material"] = entry["material"]
    if entry.get("target_temp"):
        inv["temp"] = int(entry["target_temp"])
    if entry.get("brand"):
        inv["brand"] = entry["brand"]
    inv["name"] = entry.get("name") or ""
    # custom_name goes to OrcaSlicer as filament_settings_id (lane_data)
    inv["custom_name"] = entry.get("orca_preset") or ""
    inv["orca_filament_id"] = entry.get("orca_filament_id") or ""
    if color:
        inv["color"] = [int(c) for c in color[:3]]
    elif entry.get("color"):
        inv["color"] = hex_to_rgb(entry["color"])
    if entry.get("bed_temp"):
        inv["hotbed_temp"] = {"min": entry["bed_temp"], "max": entry["bed_temp"]}
    return inv


def detach_profile(inv):
    inv.pop("filament_id", None)
    if inv.get("source") in ("library", "rfid"):
        inv["source"] = "manual"
