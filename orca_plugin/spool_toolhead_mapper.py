# /// script
# requires-python = ">=3.12"
#
# [tool.orcaslicer.plugin]
# name = "Spool and Toolhead Mapper"
# description = "One plugin for two printers: ACE Pro (acepro-any-klipper) and WonderMaker ZR Ultra-S toolheads. It asks the printer which one it is, shows the spools or toolheads in a panel, and writes the choice into the G-code (ACE_SET_TOOL_MAP or WM_SET_TOOL_MAP)."
# author = "ducati1198"
# version = "0.8.1"
# ///
"""Spool and Toolhead Mapper for OrcaSlicer 2.5.

Combines "ACE Spool Mapper" (acepro-any-klipper, ACE Pro) and "WM Toolhead Mapper" (WonderMaker ZR Ultra-S,
wm-ultra-fluidd-acepro-panel). NOT YET TESTED IN ORCASLICER (the helper functions are tested outside it).

The printer is detected through Moonraker each time the panel refreshes or G-code is written:

  * the printer has filament_switch_sensor filament0..3            -> kind "wm"  (the four WonderMaker toolheads)
  * otherwise the printer has the Klipper object "ace"             -> kind "ace" (ACE Pro spools T0..T3, T4..T7 ...)
  * anything else                                                   -> nothing is written into the G-code

A WonderMaker printer that also has an ACE Pro (both exist) is a "wm" printer: WM_SET_TOOL_MAP is the map that matters
there. To force one side, set printer_kind to "wm" or "ace" in Plugins > Spool and Toolhead Mapper > Config
(default "auto").

Three capabilities:

* "ACE Pro Spools" (printer agent, ACE Pro only, OrcaSlicer builds with printer agents): select it in the printer
  preset (Printer Agent) with the Moonraker address host:7125 as print host. Every ACE slot is published as an AMS
  tray carrying the printer's OrcaSlicer filament_id (ace_instance_<n>.slots[].orca_filament_id), so filament Sync
  selects each slot's exact preset. With Orca's "Use printer agents" option on, the print dialog's slot choice is
  sent as ACE_SET_TOOL_MAP before the print starts.

* "Spools and Toolheads" (Script): docks a panel beside the 3D view listing every project filament with a dropdown
  of the printer's live spools or toolheads. "Auto" picks the best one (same material, closest colour, each used
  once where possible); you can pin any filament to a spool/toolhead or to "as sliced".

* "Spool and Toolhead Map" (Slicing Pipeline, G-code post-process step): enable it once in
  Process > Others > Slicing Pipeline Plugin. When G-code is exported or uploaded it inserts, before the start G-code:

      ACE_SET_TOOL_MAP MAP=0:4,1:2 FILE="name.gcode" KEEP_EXISTING=1                 (ACE Pro)
      WM_SET_TOOL_MAP MAP=0:2,1:3,2:2,3:3 FILE="name.gcode" KEEP_EXISTING=1          (WonderMaker, always all four)

  ACE Pro printers can also get the purge length per tool change (panel section "Purge length", off by default):
  Orca's flush volumes are written as ACE_SET_PURGE_AMOUNT PURGELENGTH=<mm> PURGESPEED=<mm/min> before each T<n>.

  This step never opens UI (Orca forbids UI calls from slicing hooks); it uses the panel's choices, else
  auto-matches against what it can read from the printer.
"""
import http.client
import json
import os
import re
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request

import orca

SLOTS_PER_ACE = 4
HEADS = 4
COLOUR_WARN = 300   # colour_distance above this (e.g. blue vs light blue) is shown as a warning
SAVE_FILE = os.path.join(os.path.expanduser("~"), ".spool_toolhead_mapper.json")
KINDS = {"ace": "ACE_SET_TOOL_MAP", "wm": "WM_SET_TOOL_MAP"}
LOG_FILE = os.path.join(os.path.expanduser("~"), ".spool_toolhead_mapper.log")   # what the panel did, for troubleshooting
DEFAULT_TIMEOUT_S = 3.0
RE_READ_S = 30          # the open panel reads the printer again when its data is older than this many seconds
# Your printer (Moonraker). Change it in Plugins > Spool and Toolhead Mapper > Config, or leave it empty to use
# the printer preset's print host.
DEFAULT_PRINTER_URL = ""  # empty = use the printer preset's print host

# Shared between the panel (UI thread) and the post-process step (slicing worker thread).
STATE = {
    "spools": [],          # last spools read from the printer
    "spools_base": "",     # Moonraker base URL they came from
    "kind": "",            # "ace", "wm" or "" (not known): what that printer is
    "spools_time": 0.0,
    "choices": {},         # str(filament index) -> "auto" | "sliced" | "<ace tool number>"
    "signature": [],       # [(colour, type)] per filament when choices were made
    "enabled": True,       # write the map into exported G-code
    "last_written": "",    # human readable summary of the last post-process
    "saved": None,         # picks kept between Orca sessions: {printer base URL: {"signature": ..., "choices": ...}}
    "purge": None,         # purge settings (see PURGE_DEFAULTS); loaded from SAVE_FILE on first use
    "last_purge": "",      # human readable summary of the last purge step
}


# --------------------------------------------------------------------------------------
# Pure helpers (no orca dependency, unit-testable)
# --------------------------------------------------------------------------------------

def parse_config_list(value):
    """Parse an Orca serialized vector option into a list of strings.

    Handles '#AA0000;#00FF00', '"AF LGX Sunlu PLA";"PETG Basic"', and escaped quotes."""
    if value is None:
        return []
    text = str(value).strip()
    if not text:
        return []
    items, cur, in_q, esc, quoted = [], [], False, False, False
    for ch in text:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\" and in_q:
            esc = True
        elif ch == '"':
            in_q = not in_q
            quoted = True
        elif ch == ";" and not in_q:
            items.append("".join(cur).strip() if not quoted else "".join(cur))
            cur, quoted = [], False
        else:
            cur.append(ch)
    items.append("".join(cur).strip() if not quoted else "".join(cur))
    return items


def moonraker_base(print_host, override=""):
    host = str(override or print_host or "").strip().strip("\"'").strip()
    if not host:
        return ""
    if "://" not in host:
        host = "http://" + host
    return host.rstrip("/")


def log_line(text, path=None):
    """Append one line to the log file. Never raises."""
    try:
        with open(path or LOG_FILE, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + str(text) + "\n")
    except Exception:  # noqa: BLE001
        pass


def clean_printer_id(value):
    """The printer preset name as Orca returns it, without quote marks."""
    return str(value or "").strip().strip("\"'").strip()


def pick_host(override, saved_host, orca_host):
    """Which address to use: the plugin setting, else the one typed in the panel for this printer, else Orca's print host."""
    return override or saved_host or orca_host or ""


def normalize_material(value):
    text = re.sub(r"[\s_]+", "", (value or "").upper())
    return re.sub(r"^PA(?=$|[-+])", "NYLON", text)


def hex_to_rgb(value):
    m = re.match(r"^#?([0-9a-fA-F]{6})", (value or "").strip())
    if not m:
        return None
    v = int(m.group(1), 16)
    return ((v >> 16) & 255, (v >> 8) & 255, v & 255)


def color_distance(a, b):
    ca, cb = hex_to_rgb(a), hex_to_rgb(b)
    if not ca or not cb:
        return 400.0
    r_mean = (ca[0] + cb[0]) / 2
    dr, dg, db = ca[0] - cb[0], ca[1] - cb[1], ca[2] - cb[2]
    return ((2 + r_mean / 256) * dr * dr + 4 * dg * dg + (2 + (255 - r_mean) / 256) * db * db) ** 0.5


def rgb_to_hex(rgb):
    try:
        r, g, b = (max(0, min(255, int(c))) for c in list(rgb)[:3])
        return "#%02X%02X%02X" % (r, g, b)
    except (TypeError, ValueError):
        return "#808080"


def project_filaments(colours, types, names):
    count = max(len(colours), len(types), len(names))

    def pick(lst, i):
        if i < len(lst):
            return lst[i]
        return lst[0] if len(lst) == 1 else ""

    return [
        {"index": i, "colour": pick(colours, i), "type": pick(types, i), "name": pick(names, i)}
        for i in range(count)
    ]


def spools_from_status(status, instance_count):
    spools = []
    for unit in range(instance_count):
        inst = status.get(f"ace_instance_{unit}") or {}
        slots = inst.get("slots") or []
        for local in range(SLOTS_PER_ACE):
            slot = next((s for s in slots if s.get("index") == local), {}) or {}
            tool = slot.get("tool", unit * SLOTS_PER_ACE + local)
            status_text = slot.get("status") or "unknown"
            # custom_name is the OrcaSlicer preset name (filament library), not a material
            material = slot.get("material") or ""
            spools.append({
                "tool": int(tool),
                "unit": unit,
                "slot": local,
                "status": status_text,
                "ready": status_text != "empty",
                "material": material if status_text != "empty" else "",
                "colour": rgb_to_hex(slot.get("color") or [128, 128, 128]),
                "temp": slot.get("temp") or 0,
                "rfid": bool(slot.get("rfid")),
                # filament library: the OrcaSlicer preset id the printer agent publishes for Sync
                "orca_filament_id": str(slot.get("orca_filament_id") or ""),
                "name": str(slot.get("name") or ""),
                "brand": str(slot.get("brand") or ""),
                "sku": str(slot.get("sku") or ""),
            })
    return spools


# WonderMaker touchscreen colours and materials (tmt1.ini: colorN / materialN are indexes into these lists).
ZR_COLOURS = [
    "#FFFFFF", "#F3E8C8", "#9A6738", "#C7D5DF", "#000000", "#00DDE3", "#13A7E8", "#0B4BD8", "#16E900",
    "#00A84F", "#FFF200", "#FF5A1F", "#DDBFDE", "#E72DBE", "#FF1C2E", "#006EFF", "#D9A520", "#B86B44",
    "#AFC0CC", "#C060C0", "#D5E8EE",
]
ZR_MATERIALS = [
    ("PLA", 210), ("PLA Silk", 215), ("ABS", 250), ("PETG", 240), ("PLA Matte", 210), ("PLA Metal", 215),
    ("ABS Matte", 250), ("PETG Matte", 240), ("PVA", 200), ("TPE", 225), ("Marble", 210), ("HIPS", 235),
    ("TPU", 225), ("PET", 240), ("Wood", 200), ("ASA", 255),
    # added at the end by the ZR Tools screen (same order as its touchscreen list)
    ("PLA+", 215), ("PLA-CF", 220), ("PETG-CF", 250), ("PA", 270), ("PA-CF", 280),
    ("PC", 270), ("ABS-CF", 260), ("PA-GF", 280), ("PC-ABS", 260), ("PP", 230), ("BVOH", 210),
]
# The ZR Tools screen (KlipperScreen) keeps its own material list; zr_t<N>_mat in saved_variables is an index into it.
ZR_TOOLS_MATERIALS = [
    ("Empty", 0), ("PLA", 210), ("PLA+", 215), ("PLA Silk", 215), ("PLA Matte", 210), ("PLA-CF", 220), ("PETG", 240),
    ("PETG-CF", 245), ("ABS", 250), ("ASA", 255), ("TPU", 220), ("PA / Nylon", 270), ("PC", 270), ("PVA", 195),
    ("HIPS", 235), ("Other", 220),
]


def parse_tmt1_slots(text):
    """[slot] colorN / materialN from tmt1.ini -> [{'color': idx|None, 'material': idx|None}] x 4."""
    slots = [{"color": None, "material": None} for _ in range(HEADS)]
    section = ""
    for raw in str(text or "").splitlines():
        line = raw.strip()
        sec = re.match(r"^\[(.+)\]$", line)
        if sec:
            section = sec.group(1).strip().lower()
            continue
        if section != "slot":
            continue
        m = re.match(r"^(color|material)([0-3])\s*=\s*(-?\d+)\s*$", line, re.IGNORECASE)
        if m:
            key, head, value = m.group(1).lower(), int(m.group(2)), int(m.group(3))
            limit = len(ZR_COLOURS) if key == "color" else len(ZR_MATERIALS)
            slots[head][key] = value if 0 <= value < limit else None
    return slots


def _as_int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def heads_from_data(slots, sensors, temps=None, variables=None):
    """Four toolheads as 'spools': tool = toolhead number (0-3). `sensors` = {head: filament_detected or None}.

    Same priority as the ZR Tools screen: material = zr_t<N>_mat (saved_variables, index in the ZR Tools list) when set,
    else the tmt1.ini material; colour = tmt1.ini colour when set, else zr_t<N>_color (0xRRGGBB integer)."""
    variables = variables if isinstance(variables, dict) else {}
    heads = []
    for i in range(HEADS):
        slot = slots[i] if i < len(slots) else {"color": None, "material": None}
        detected = sensors.get(i)
        mat = None            # (name, default temperature) or None when unknown
        zr_mat = _as_int(variables.get(f"zr_t{i}_mat"))
        if zr_mat is not None and 0 <= zr_mat < len(ZR_TOOLS_MATERIALS):
            mat = ZR_TOOLS_MATERIALS[zr_mat] if zr_mat > 0 else ("", 0)      # 0 = Empty on the ZR Tools screen
        elif slot["material"] is not None:
            mat = ZR_MATERIALS[slot["material"]]
        if slot["color"] is not None:
            colour = ZR_COLOURS[slot["color"]]
        else:
            rgb = _as_int(variables.get(f"zr_t{i}_color"))
            colour = "#%06X" % (rgb & 0xFFFFFF) if rgb is not None and variables.get(f"zr_t{i}_color") is not None else "#808080"
        has_mat = bool(mat and mat[0])
        ready = detected is not False and has_mat
        temp = _as_int(variables.get(f"zr_t{i}_temp")) or (temps or {}).get(i) or (mat[1] if mat else 0)
        heads.append({
            "tool": i,
            "unit": 0,
            "slot": i,
            "status": "empty" if detected is False else ("ready" if ready else "unknown"),
            "ready": bool(ready),
            "material": mat[0] if (has_mat and detected is not False) else "",
            "colour": colour,
            "temp": temp,
            "rfid": False,
        })
    return heads


def _http_get(url, api_key="", timeout=DEFAULT_TIMEOUT_S):
    headers = {"Accept": "application/json"}
    if api_key:
        headers["X-Api-Key"] = api_key
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _query(base, objects, api_key="", timeout=DEFAULT_TIMEOUT_S):
    qs = "&".join(urllib.parse.quote(o, safe="") for o in objects)
    return json.loads(_http_get(f"{base}/printer/objects/query?{qs}", api_key, timeout))["result"]["status"]


def detect_kind(objects, prefer="auto"):
    """Which printer is this? `objects` = the Klipper object names from /printer/objects/list.

    `prefer` = "auto" (WonderMaker toolheads win when both exist), "wm" or "ace" (force that side when the printer has it)."""
    names = set(objects or [])
    has_wm = any(f"filament_switch_sensor filament{i}" in names for i in range(HEADS))
    has_ace = "ace" in names
    prefer = str(prefer or "auto").strip().lower()
    if prefer == "ace" and has_ace:
        return "ace"
    if prefer == "wm" and has_wm:
        return "wm"
    if has_wm:
        return "wm"
    if has_ace:
        return "ace"
    return ""


def fetch_spools_ace(base, api_key="", timeout=DEFAULT_TIMEOUT_S):
    """Read the ACE spools from Moonraker. Raises on network/HTTP problems."""
    def query(objects):
        return _query(base, objects, api_key, timeout)

    manager = query(["ace"]).get("ace") or {}
    if "ace_instances" not in manager:
        raise RuntimeError("printer has no ACE driver object ('ace')")
    count = max(1, int(manager.get("ace_instances") or 1))
    status = query([f"ace_instance_{i}" for i in range(count)])
    return spools_from_status(status, count), manager


def fetch_spools_wm(base, api_key="", timeout=DEFAULT_TIMEOUT_S):
    """Read the four WonderMaker toolheads (tmt1.ini + filament sensors). Raises on network/HTTP problems."""
    ini = _http_get(f"{base}/server/files/config/tmt1.ini", api_key, timeout)
    status = _query(base, [f"filament_switch_sensor filament{i}" for i in range(HEADS)] + ["save_variables"], api_key, timeout)
    variables = (status.get("save_variables") or {}).get("variables") or {}
    sensors = {}
    for i in range(HEADS):
        v = (status.get(f"filament_switch_sensor filament{i}") or {}).get("filament_detected")
        sensors[i] = v if isinstance(v, bool) else None
    if all(v is None for v in sensors.values()):
        raise RuntimeError("printer has no filament0..3 sensors (is this a ZR Ultra-S with Klipper running?)")
    return heads_from_data(parse_tmt1_slots(ini), sensors, None, variables), {}


def fetch_spools(base, api_key="", timeout=DEFAULT_TIMEOUT_S, prefer="auto"):
    """Detect the printer and read its spools or toolheads. Returns (spools, kind). Raises when it is neither."""
    listing = json.loads(_http_get(f"{base}/printer/objects/list", api_key, timeout))["result"]["objects"]
    kind = detect_kind(listing, prefer)
    if kind == "ace":
        return fetch_spools_ace(base, api_key, timeout)[0], kind
    if kind == "wm":
        return fetch_spools_wm(base, api_key, timeout)[0], kind
    raise RuntimeError("this printer has neither an ACE Pro ('ace') nor the WonderMaker filament sensors")


def auto_match(filaments, spools, only=None):
    """Best spool per filament: same material, closest colour, spools used once when possible."""
    ready = [s for s in spools if s.get("ready")]
    result, used = {}, set()
    for fil in filaments:
        if only is not None and fil["index"] not in only:
            continue
        if not ready:
            result[fil["index"]] = fil["index"]
            continue

        def score(spool):
            same = (not fil["type"]) or normalize_material(fil["type"]) == normalize_material(spool["material"])
            s = (0 if same else 1000) + (color_distance(fil["colour"], spool["colour"]) if fil["colour"] else 0)
            if spool["tool"] in used:
                s += 500
            if spool["tool"] == fil["index"]:
                s -= 1
            return s

        best = min(ready, key=score)
        result[fil["index"]] = best["tool"]
        used.add(best["tool"])
    return result


def resolve_mapping(filaments, spools, choices, only=None):
    """Combine panel choices with auto-match. Returns {sliced tool: ACE tool or WonderMaker toolhead}."""
    pinned = {}
    for fil in filaments:
        if only is not None and fil["index"] not in only:
            continue
        choice = str(choices.get(str(fil["index"]), "auto"))
        if choice == "sliced":
            pinned[fil["index"]] = fil["index"]
        elif choice.isdigit():
            pinned[fil["index"]] = int(choice)
    auto_for = [f for f in filaments if f["index"] not in pinned and (only is None or f["index"] in only)]
    taken = set(pinned.values())
    remaining = [s for s in spools if s["tool"] not in taken] or spools
    mapping = dict(pinned)
    mapping.update(auto_match(auto_for, remaining))
    return mapping


def tools_in_gcode(lines):
    used = set()
    tool_re = re.compile(r"^\s*T(\d+)\s*(?:;.*)?$")
    start_re = re.compile(r"\bTOOL=(\d+)\b", re.IGNORECASE)
    for line in lines:
        m = tool_re.match(line)
        if m:
            used.add(int(m.group(1)))
            continue
        if "START_PRINT" in line.upper() and not line.lstrip().startswith(";"):
            m = start_re.search(line)
            if m:
                used.add(int(m.group(1)))
    return sorted(used)


def gcode_param(value):
    text = str(value)
    if re.fullmatch(r"[A-Za-z0-9._/\-]+", text):
        return text
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def short_name(value):
    """Only the file name, no folders (Fluidd and Moonraker store the name only, the macro compares them)."""
    return re.split(r"[\\/]", str(value or "").strip())[-1]


def map_lines(mapping, output_name, summary, kind="ace"):
    if kind == "wm":    # the WonderMaker macro always gets all four print tools (a map from an earlier print is never reused)
        full = {t: t for t in range(HEADS)}
        full.update({a: b for a, b in mapping.items() if 0 <= a < HEADS and 0 <= b < HEADS})
        pairs = ",".join(f"{a}:{b}" for a, b in sorted(full.items()))
    else:
        pairs = ",".join(f"{a}:{b}" for a, b in sorted(mapping.items()) if a != b)
    cmd = f"{KINDS.get(kind, KINDS['ace'])} MAP={pairs}"
    if short_name(output_name):
        cmd += f" FILE={gcode_param(short_name(output_name))}"
    cmd += " KEEP_EXISTING=1"
    return [f"; Spool and Toolhead Mapper ({kind}): {summary}\n", cmd + "\n"]


def insert_before_first_command(lines, new_lines):
    """Insert after the leading comment/thumbnail header, before the first real command."""
    idx = 0
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped and not stripped.startswith(";"):
            idx = i
            break
    else:
        idx = len(lines)
    return lines[:idx] + new_lines + lines[idx:]


def describe(mapping, filaments, spools, kind="ace"):
    by_tool = {s["tool"]: s for s in spools}
    parts = []
    for a, b in sorted(mapping.items()):
        sp = by_tool.get(b)
        label = (f"Toolhead {b + 1}" if kind == "wm" else f"T{b}") + (f" {sp['material']}" if sp and sp["material"] else "")
        parts.append(f"T{a}->{label}" if a != b else f"T{a} as sliced")
    return ", ".join(parts) if parts else "no filaments"


# --------------------------------------------------------------------------------------
# Printer agent helpers (ACE Pro only). Ported from K2-OpenHost's k2_openhost_cfs.py: every ACE slot is
# published as an AMS tray whose tray_info_idx is the slot's OrcaSlicer filament_id, so Orca's filament
# Sync selects that exact preset instead of "Generic <material>".
# --------------------------------------------------------------------------------------

PLUGIN_VERSION = "0.8.1"
AGENT_ID = "acepro_spools"
AGENT_NAME = "ACE Pro Spools"
AGENT_DEFAULTS = {"poll_interval_s": 2.0, "model_id": "", "use_slot_map": True}
AGENT_STATUS_OBJECTS = ["print_stats", "virtual_sdcard", "extruder", "heater_bed", "fan", "toolhead"]
FULL_PUSH_EVERY_S = 30.0
PLACEHOLDER_KEYS = ("", "88888888")   # what OrcaSlicer itself puts in an empty API key field
# Network status codes (slic3r/Utils/bambu_networking.hpp) and PrintingStage values for update_fn.
SUCCESS, ERR_INVALID_HANDLE, ERR_FILE_NOT_EXIST, ERR_CANCELED = 0, -1, -14, -18
ERR_UPLOAD_FAILED, ERR_START_FAILED, CONNECT_OK = -4020, -4030, 0
STAGE_CREATE, STAGE_UPLOAD, STAGE_SENDING, STAGE_FINISHED, STAGE_ERROR = 0, 1, 3, 6, 7


def normalize_color(value):
    """'#B1BEC6' -> 'B1BEC6FF' (the AMS tray colour format)."""
    text = str(value or "").strip().lstrip("#").upper()
    if len(text) in (6, 8) and all(c in "0123456789ABCDEF" for c in text):
        return text if len(text) == 8 else text + "FF"
    return "00000000"


def tray_info_idx(spool):
    """The filament_id OrcaSlicer matches the slot with.

    The printer's own id when it has one (the library profile's preset, else the material's generic preset).
    Otherwise an id no preset has, so OrcaSlicer falls back to its "Generic <material>" preset; an empty id
    would make it an unknown filament."""
    orca_id = str(spool.get("orca_filament_id") or "").strip()
    if orca_id:
        return orca_id
    return "ACE_" + str(spool.get("material") or "UNKNOWN").strip().upper()


def build_ams(spools):
    """The AMS block of a push_status message from spools_from_status().

    Every ACE is one 4-tray unit with ams_id = ACE unit, so the tray index ams_id * 4 + slot."""
    spools = spools or []
    by_tray = {(s["unit"], s["slot"]): s for s in spools}
    units, ams_bits, tray_bits = [], 0, 0
    for unit in sorted({s["unit"] for s in spools}):
        ams_bits |= 1 << unit
        trays = []
        for slot in range(SLOTS_PER_ACE):
            spool = by_tray.get((unit, slot)) or {}
            tray = {"id": str(slot), "tag_uid": "0000000000000000"}
            material = str(spool.get("material") or "").strip()
            if spool.get("ready") and material:
                tray_bits |= 1 << (unit * SLOTS_PER_ACE + slot)
                tray.update({
                    "tray_info_idx": tray_info_idx(spool),
                    "tray_type": material,
                    "tray_color": normalize_color(spool.get("colour")),
                    "tray_sub_brands": str(spool.get("name") or material),
                })
                temp = spool.get("temp")
                if isinstance(temp, (int, float)) and temp > 0:
                    tray["nozzle_temp_min"] = tray["nozzle_temp_max"] = str(int(temp))
            else:
                tray.update({"tray_info_idx": "", "tray_type": "", "tray_color": "00000000",
                             "tray_slot_placeholder": "1"})
            trays.append(tray)
        units.append({"id": str(unit), "info": "0002", "tray": trays})
    return {"ams": units, "ams_exist_bits": "%X" % ams_bits, "tray_exist_bits": "%X" % tray_bits}


def moonraker_state(state):
    return {"printing": "RUNNING", "paused": "PAUSE", "complete": "FINISH",
            "cancelled": "FINISH", "error": "FAILED"}.get(state or "", "IDLE")


def build_status(status, model_id="", ams=None, sequence_id=0):
    """A push_status message from a Moonraker objects query.

    OrcaSlicer logs an error for a "print" message without sequence_id, so one is always sent. model_id goes out
    once per connection (the caller passes "" afterwards): OrcaSlicer keeps printer_type."""
    stats = status.get("print_stats") or {}
    state = stats.get("state")
    print_ = {
        "command": "push_status", "msg": 0, "support_mqtt_alive": True,
        "sequence_id": str(sequence_id),
        "gcode_state": moonraker_state(state),
        "mc_print_stage": {"printing": 1, "paused": 2, "complete": 3, "error": 4}.get(state, 0),
        "mc_print_error_code": 0, "print_error": 0,
        "nozzle_temp_range": [100, 370], "bed_temp_range": [0, 120],
        "support_send_to_sd": True, "support_bed_leveling": 1,
        "sdcard": True,
    }
    if model_id:
        print_["printer_type"] = model_id
    homed = str((status.get("toolhead") or {}).get("homed_axes") or "").upper()
    print_["home_flag"] = (("X" in homed) * 1) | (("Y" in homed) * 2) | (("Z" in homed) * 4)
    for key, name in (("extruder", "nozzle"), ("heater_bed", "bed")):
        heater = status.get(key) or {}
        if isinstance(heater.get("temperature"), (int, float)):
            print_[name + "_temper"] = float(heater["temperature"])
        if isinstance(heater.get("target"), (int, float)):
            print_[name + "_target_temper"] = float(heater["target"])
    fan = status.get("fan") or {}
    if isinstance(fan.get("speed"), (int, float)):
        print_["fan_gear"] = max(0, min(255, int(fan["speed"] * 255 + 0.5)))
    if stats.get("filename"):
        print_["subtask_name"] = print_["gcode_file"] = stats["filename"]
    progress = (status.get("virtual_sdcard") or {}).get("progress")
    if isinstance(progress, (int, float)) and progress >= 0:
        print_["mc_percent"] = max(0, min(100, int(progress * 100 + 0.5)))
    total, elapsed = stats.get("total_duration"), stats.get("print_duration")
    if isinstance(total, (int, float)) and isinstance(elapsed, (int, float)) and total > 0:
        print_["mc_remaining_time"] = max(0, int((total - elapsed) / 60))
    if ams is not None:
        print_["ams"] = ams
    return {"print": print_, "t_utc": int(time.time() * 1000)}


def parse_slot_map(ams_mapping, ams_mapping2="", trays=()):
    """{Orca filament (G-code tool) -> AMS tray} from the print dialog.

    ams_mapping lists one tray per project filament: ams_id * 4 + slot_id, or -1 for a filament the plate does
    not use; ams_mapping2 has the same as {"ams_id", "slot_id"} pairs. Trays that are not ACE slots (external
    spool 254/255) are dropped."""
    valid = set(trays)

    def accept(tool, tray, out):
        if isinstance(tray, int) and tray >= 0 and (not valid or tray in valid):
            out[tool] = tray

    mapping = {}
    try:
        values = json.loads(ams_mapping) if ams_mapping else []
    except (TypeError, ValueError):
        values = []
    if isinstance(values, list):
        for tool, value in enumerate(values):
            try:
                accept(tool, int(value), mapping)
            except (TypeError, ValueError):
                continue
    if mapping:
        return mapping
    try:
        pairs = json.loads(ams_mapping2) if ams_mapping2 else []
    except (TypeError, ValueError):
        pairs = []
    if isinstance(pairs, list):
        for tool, pair in enumerate(pairs):
            if not isinstance(pair, dict):
                continue
            try:
                ams_id, slot_id = int(pair.get("ams_id")), int(pair.get("slot_id"))
            except (TypeError, ValueError):
                continue
            if 0 <= ams_id < 64 and 0 <= slot_id < SLOTS_PER_ACE:
                accept(tool, ams_id * SLOTS_PER_ACE + slot_id, mapping)
    return mapping


def dialog_tool_map(ams_mapping, ams_mapping2, spools):
    """{G-code tool -> ACE tool} from the print dialog's tray choice."""
    tools = {s["unit"] * SLOTS_PER_ACE + s["slot"]: s["tool"] for s in spools or []}
    return {tool: tools[tray] for tool, tray in parse_slot_map(ams_mapping, ams_mapping2, tools).items()}


def tool_map_script(filename, mapping, used_tools):
    """The ACE_SET_TOOL_MAP line sent before the print starts, and an error when the map is short.

    No KEEP_EXISTING: the print dialog's choice is the newest one and wins over the line the G-code step wrote
    into the file (that line has KEEP_EXISTING=1, so it keeps this map when the file names match)."""
    missing = sorted(set(used_tools) - set(mapping))
    if missing:
        return None, "OrcaSlicer did not map %s to an ACE slot" % ", ".join("T%d" % t for t in missing)
    pairs = ",".join("%d:%d" % (t, mapping[t]) for t in sorted(used_tools))
    return "ACE_SET_TOOL_MAP MAP=%s FILE=%s" % (pairs, gcode_param(filename)), None


def safe_filename(name):
    base = os.path.basename(str(name or "").replace("\\", "/")) or "orca_print.gcode"
    base = "".join(c if c.isalnum() or c in " ._-()+@" else "_" for c in base).strip()
    if not base.lower().endswith(".gcode"):
        base += ".gcode"
    return base


def agent_base(host, port="", use_ssl=False):
    """Moonraker base URL from the agent's connect parameters (host may already carry the port)."""
    host = str(host or "").strip()
    if not host:
        return ""
    if "://" not in host:
        host = ("https://" if use_ssl else "http://") + host
    if str(port or "").isdigit() and urllib.parse.urlsplit(host).port is None:
        host = host.rstrip("/") + ":" + str(port)
    return moonraker_base(host)


def _http_post(url, body, api_key="", timeout=DEFAULT_TIMEOUT_S):
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if api_key:
        headers["X-Api-Key"] = api_key
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def upload_gcode(base, path, filename, api_key="", progress=None, cancelled=None):
    """Stream path to Moonraker's gcodes folder. False when cancelled; raises on errors."""
    url = urllib.parse.urlsplit(base)
    conn_class = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    boundary = "----acepro" + uuid.uuid4().hex
    head = ("--%s\r\nContent-Disposition: form-data; name=\"root\"\r\n\r\ngcodes\r\n"
            "--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
            "Content-Type: application/octet-stream\r\n\r\n" % (boundary, boundary, filename)).encode()
    tail = ("\r\n--%s--\r\n" % boundary).encode()
    size = os.path.getsize(path)
    conn = conn_class(url.hostname, url.port, timeout=300.0)
    try:
        conn.putrequest("POST", (url.path.rstrip("/") or "") + "/server/files/upload")
        headers = {"Content-Type": "multipart/form-data; boundary=" + boundary,
                   "Content-Length": str(len(head) + size + len(tail))}
        if api_key:
            headers["X-Api-Key"] = api_key
        for key, value in headers.items():
            conn.putheader(key, value)
        conn.endheaders()
        conn.send(head)
        sent = 0
        with open(path, "rb") as handle:
            while True:
                if cancelled is not None and cancelled():
                    return False
                chunk = handle.read(256 * 1024)
                if not chunk:
                    break
                conn.send(chunk)
                sent += len(chunk)
                if progress is not None and size:
                    progress(int(sent * 100 / size))
        conn.send(tail)
        resp = conn.getresponse()
        resp.read()
        if resp.status not in (200, 201):
            raise RuntimeError("upload HTTP %d" % resp.status)
        return True
    finally:
        conn.close()


# --------------------------------------------------------------------------------------
# Purge length (ACE Pro only): Orca flush volumes -> ACE_SET_PURGE_AMOUNT before each tool change
# --------------------------------------------------------------------------------------

PURGE_DEFAULTS = {
    "enabled": False,     # off until you tick it in the panel
    "multiplier": 1.0,    # scales Orca's flush volumes (done here, NOT with purge_multiplier in the printer config)
    "speed": 300.0,       # mm/min, written as PURGESPEED
    "min_mm": 20.0,       # shortest purge written (mm of filament)
    "max_mm": 400.0,      # longest purge written (mm of filament)
    "reset_mm": 50.0,     # must equal default_color_change_purge_length in acepro_setting.cfg
    "reset_lines": True,  # also write ACE_SET_PURGE_AMOUNT <reset_mm> at the start and end of the file
}
PURGE_MARK = "; Spool and Toolhead Mapper purge"
_PURGE_LIMITS = {"multiplier": (0.0, 20.0), "speed": (30.0, 3000.0), "min_mm": (0.0, 1000.0),
                 "max_mm": (0.0, 2000.0), "reset_mm": (0.0, 1000.0)}


def clean_purge(values, base=None):
    """Return a complete, valid purge settings dict from partial or untrusted values."""
    out = dict(base or PURGE_DEFAULTS)
    values = values if isinstance(values, dict) else {}
    for key, (lo, hi) in _PURGE_LIMITS.items():
        if key in values:
            try:
                v = float(values[key])
            except (TypeError, ValueError):
                continue
            if v == v:   # not NaN
                out[key] = min(max(v, lo), hi)
    for key in ("enabled", "reset_lines"):
        if key in values:
            out[key] = bool(values[key])
    if out["max_mm"] < out["min_mm"]:
        out["max_mm"] = out["min_mm"]
    return out


def parse_number_list(value):
    """Floats from an Orca vector option; ';' and ',' both separate (flush matrices use ',')."""
    out = []
    for part in re.split(r"[;,]", str(value or "")):
        part = part.strip().strip('"')
        if not part:
            continue
        try:
            out.append(float(part))
        except ValueError:
            return []
    return out


def flush_matrix(value, n):
    """n x n flush volumes (mm3), row = from filament, column = to filament; None if the option does not fit."""
    nums = parse_number_list(value)
    if n < 1 or len(nums) < n * n or len(nums) % (n * n):
        return None
    return [nums[r * n:(r + 1) * n] for r in range(n)]   # first block only (a multi-extruder printer repeats it)


def purge_mm(volume_mm3, diameter, multiplier, min_mm, max_mm):
    """Flush volume (mm3) -> mm of filament, scaled and limited."""
    d = diameter if diameter and diameter > 0 else 1.75
    mm = (volume_mm3 / (3.141592653589793 * (d / 2.0) ** 2)) * multiplier
    return round(min(max(mm, min_mm), max_mm), 1)


def purge_table(matrix, diameters, flush_mult, settings):
    """{(from, to): mm of filament} for every pair of different filaments."""
    n = len(matrix)
    table = {}
    for a in range(n):
        for b in range(n):
            if a != b:
                d = diameters[b] if b < len(diameters) else (diameters[0] if diameters else 1.75)
                table[(a, b)] = purge_mm(matrix[a][b] * flush_mult, d, settings["multiplier"],
                                         settings["min_mm"], settings["max_mm"])
    return table


def purge_command(mm, speed, label=""):
    cmd = f"ACE_SET_PURGE_AMOUNT PURGELENGTH={mm:.1f} PURGESPEED={speed:g}"
    return cmd + (f" ; {label}" if label else "") + "\n"


def insert_purge_lines(lines, table, settings):
    """Put ACE_SET_PURGE_AMOUNT before every tool change T<n> (the sliced tool numbers). Returns (lines, count).

    The first tool of the file is not a change (the printer loads it with the default purge length)."""
    tool_re = re.compile(r"^\s*T(\d+)\s*(?:;.*)?$")
    start_re = re.compile(r"\bTOOL=(\d+)\b", re.IGNORECASE)
    out, current, count = [], None, 0
    for line in lines:
        stripped = line.lstrip()
        if current is None and "START_PRINT" in stripped.upper() and not stripped.startswith(";"):
            m = start_re.search(line)
            if m:
                current = int(m.group(1))
        m = tool_re.match(line)
        if m:
            n = int(m.group(1))
            if current is None:
                current = n
            elif n != current:
                mm = table.get((current, n))
                if mm is not None:
                    out.append(purge_command(mm, settings["speed"], f"T{current}->T{n}"))
                    count += 1
                current = n
        out.append(line)
    return out, count


def reset_lines(settings):
    return [purge_command(settings["reset_mm"], settings["speed"], "reset to the default purge length")]


def apply_purge(lines, matrix, diameters, flush_mult, settings):
    """All purge edits for one G-code file: per-change lines plus the optional reset at start and end.

    Returns (lines, summary). `lines` is unchanged when there is nothing to do."""
    if any(line.startswith(PURGE_MARK) for line in lines[:400]):
        return lines, "already present"
    if matrix is None:
        return lines, "flush volumes not found - purge left to the printer's default"
    table = purge_table(matrix, diameters, flush_mult, settings)
    lines, count = insert_purge_lines(lines, table, settings)
    head = [f"{PURGE_MARK}: {count} tool change(s), x{settings['multiplier']:g}, {settings['speed']:g} mm/min, "
            f"{settings['min_mm']:g}-{settings['max_mm']:g} mm\n"]
    if settings["reset_lines"]:
        head += reset_lines(settings)
        if lines and not lines[-1].endswith("\n"):
            lines = lines[:-1] + [lines[-1] + "\n"]
        lines = lines + reset_lines(settings)
    lines = insert_before_first_command(lines, head)
    return lines, f"{count} change(s) x{settings['multiplier']:g}"


# --------------------------------------------------------------------------------------
# Orca glue
# --------------------------------------------------------------------------------------

def _bundle_value(key):
    try:
        return orca.host.preset_bundle().full_config_value(key)
    except Exception:
        return None


def _current_project():
    colours = parse_config_list(_bundle_value("filament_colour"))
    types = parse_config_list(_bundle_value("filament_type"))
    names = parse_config_list(_bundle_value("filament_settings_id"))
    return project_filaments(colours, types, names)


def _signature(filaments):
    return [[f["colour"], f["type"]] for f in filaments]


def _prune_choices(filaments):
    """Forget pinned choices for filaments whose colour/type changed since they were made."""
    old = STATE.get("signature") or []
    new = _signature(filaments)
    for key in list(STATE["choices"].keys()):
        i = int(key)
        if i >= len(new) or i >= len(old) or old[i] != new[i]:
            STATE["choices"].pop(key, None)
    STATE["signature"] = new


def warnings_for(filaments, spools, resolved, kind="ace"):
    """Hints shown under each filament: {filament index: [text]}. Never blocks anything."""
    by_tool = {s["tool"]: s for s in spools}
    name = (lambda t: f"Toolhead {t + 1}") if kind == "wm" else (lambda t: f"T{t}")
    users = {}
    for f in filaments:
        t = resolved.get(f["index"])
        if t is not None:
            users.setdefault(t, []).append(f["index"])
    out = {}
    for f in filaments:
        t = resolved.get(f["index"])
        sp = by_tool.get(t)
        msgs = []
        if t is not None and len(users.get(t, [])) > 1:
            others = ", ".join(str(i + 1) for i in users[t] if i != f["index"])
            msgs.append(f"{name(t)} is also used by filament {others}")
        if sp is not None and not sp.get("ready") and kind == "wm":
            msgs.append(f"{name(t)} shows empty: load filament before you start")
        if sp is not None and sp.get("ready") and f.get("colour") and sp.get("colour") \
                and color_distance(f["colour"], sp["colour"]) > COLOUR_WARN:
            msgs.append(f"colour differs from {name(t)}")
        if msgs:
            out[f["index"]] = msgs
    return out


def load_saved(path=None):
    """Picks kept from an earlier session. Never raises: a missing or unreadable file means no saved picks."""
    try:
        with open(path or SAVE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_picks(base, signature, choices, path=None):
    """Remember the picks for this printer. Best effort: Orca may not allow writing a file, then picks last for the session."""
    saved = STATE.get("saved")
    if saved is None:
        saved = STATE["saved"] = load_saved(path)
    if choices:
        saved[base or ""] = {"signature": signature, "choices": dict(choices)}
    else:
        saved.pop(base or "", None)
    try:
        with open(path or SAVE_FILE, "w", encoding="utf-8") as f:
            json.dump(saved, f)
    except OSError:
        pass


def restore_picks(base, filaments, path=None):
    """Put back this printer's saved picks when the project's filaments are the same as when they were made."""
    saved = STATE.get("saved")
    if saved is None:
        saved = STATE["saved"] = load_saved(path)
    entry = saved.get(base or "") or {}
    sig = _signature(filaments)
    if entry.get("signature") == sig and isinstance(entry.get("choices"), dict):
        STATE["choices"], STATE["signature"] = dict(entry["choices"]), sig
        return True
    return False


def load_purge(path=None):
    """Purge settings from STATE, else from the save file (key "_purge"), else the defaults."""
    if STATE.get("purge") is None:
        saved = STATE.get("saved")
        if saved is None:
            saved = STATE["saved"] = load_saved(path)
        STATE["purge"] = clean_purge(saved.get("_purge"))
    return STATE["purge"]


def save_purge(values, path=None):
    STATE["purge"] = clean_purge(values, load_purge(path))
    saved = STATE.get("saved")
    if saved is None:
        saved = STATE["saved"] = load_saved(path)
    saved["_purge"] = dict(STATE["purge"])
    try:
        with open(path or SAVE_FILE, "w", encoding="utf-8") as f:
            json.dump(saved, f)
    except OSError:
        pass
    return STATE["purge"]


def saved_host(printer_id, path=None):
    """The address typed in the panel for this printer preset ('' when none)."""
    saved = STATE.get("saved")
    if saved is None:
        saved = STATE["saved"] = load_saved(path)
    hosts = saved.get("_hosts")
    return str((hosts or {}).get(clean_printer_id(printer_id), "")) if isinstance(hosts, dict) else ""


def remembered_kind(printer_id, path=None):
    """'ace' or 'wm' when the panel once read that printer preset's printer ('' otherwise)."""
    saved = STATE.get("saved")
    if saved is None:
        saved = STATE["saved"] = load_saved(path)
    kinds = saved.get("_kinds")
    return str((kinds or {}).get(clean_printer_id(printer_id), "")) if isinstance(kinds, dict) else ""


def remember_kind(printer_id, kind, path=None):
    if remembered_kind(printer_id, path) == kind:
        return
    saved = STATE["saved"]
    kinds = saved.get("_kinds") if isinstance(saved.get("_kinds"), dict) else {}
    kinds[clean_printer_id(printer_id)] = kind
    saved["_kinds"] = kinds
    try:
        with open(path or SAVE_FILE, "w", encoding="utf-8") as f:
            json.dump(saved, f)
    except OSError:
        pass


def save_host(printer_id, value, path=None):
    """Remember the address for this printer preset. An empty value forgets it."""
    saved = STATE.get("saved")
    if saved is None:
        saved = STATE["saved"] = load_saved(path)
    hosts = saved.get("_hosts") if isinstance(saved.get("_hosts"), dict) else {}
    key, value = clean_printer_id(printer_id), str(value or "").strip()
    if value:
        hosts[key] = value
    else:
        hosts.pop(key, None)
    saved["_hosts"] = hosts
    try:
        with open(path or SAVE_FILE, "w", encoding="utf-8") as f:
            json.dump(saved, f)
    except OSError:
        pass


def purge_inputs(value_of, n):
    """(matrix, diameters, flush multiplier) from project settings; value_of(key) reads one option."""
    matrix = flush_matrix(value_of("flush_volumes_matrix"), n)
    diameters = parse_number_list(value_of("filament_diameter"))
    mult = parse_number_list(value_of("flush_multiplier"))
    return matrix, diameters, (mult[0] if mult else 1.0)


def purge_preview():
    """Rows for the panel: mm of filament purged for every from -> to pair of the current project."""
    filaments = _current_project()
    matrix, diameters, fm = purge_inputs(_bundle_value, len(filaments))
    if matrix is None:
        return None
    table = purge_table(matrix, diameters, fm, load_purge())
    n = len(matrix)
    return [[None if a == b else table[(a, b)] for b in range(n)] for a in range(n)]


def _config(cap):
    try:
        cfg = json.loads(cap.get_config() or "{}")
    except (AttributeError, TypeError, ValueError):
        cfg = {}
    return cfg if isinstance(cfg, dict) else {}


PANEL_HTML = r"""
<style>
  body { margin: 0; padding: 10px; font-size: 13px; }
  h3 { margin: 0 0 2px; font-size: 14px; }
  .muted { color: var(--orca-muted); font-size: 12px; }
  .bar { display: flex; gap: 6px; align-items: center; margin: 8px 0; flex-wrap: wrap; }
  .row { display: grid; grid-template-columns: 18px 1fr; gap: 6px 8px; align-items: center;
         padding: 7px 0; border-top: 1px solid var(--orca-border); }
  .dot { width: 16px; height: 16px; border-radius: 50%; border: 1px solid var(--orca-border); }
  .name { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .dd { grid-column: 2; position: relative; }
  .dd-btn { width: 100%; display: flex; align-items: center; gap: 6px; text-align: left; padding: 4px 6px;
            background: var(--orca-bg); color: var(--orca-fg); border: 1px solid var(--orca-border); border-radius: 4px; }
  .dd-btn .lbl { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .dd-btn .caret { opacity: .6; font-size: 10px; }
  .dd-list { display: none; position: absolute; left: 0; right: 0; top: 100%; z-index: 10; margin-top: 2px;
             max-height: 260px; overflow-y: auto; background: var(--orca-bg); color: var(--orca-fg);
             border: 1px solid var(--orca-border); border-radius: 4px; box-shadow: 0 4px 14px rgba(0,0,0,.35); }
  .dd.open .dd-list { display: block; }
  .dd-opt { display: flex; align-items: center; gap: 6px; padding: 5px 6px; cursor: pointer; }
  .dd-opt:hover { background: var(--orca-accent); color: var(--orca-accent-fg); }
  .dd-opt.sel { font-weight: 600; }
  .dd-opt.off { opacity: .45; cursor: default; }
  .dd-opt.off:hover { background: none; color: inherit; }
  .sw { flex: none; width: 14px; height: 14px; border-radius: 3px; border: 1px solid var(--orca-border); }
  .sw.none { background: repeating-linear-gradient(45deg, transparent 0 3px, var(--orca-border) 3px 5px); }
  .hint { grid-column: 2; font-size: 12px; color: var(--orca-muted); }
  .warn { color: #e0a030; }
  .err { color: #e05050; margin-top: 6px; }
  label.chk { display: flex; gap: 6px; align-items: center; margin-top: 10px; }
  .pgrid { display: grid; grid-template-columns: 1fr 90px; gap: 5px 8px; align-items: center; margin-top: 8px; }
  .pgrid input { width: 90px; }
  table.pv { border-collapse: collapse; margin-top: 4px; }
  table.pv td, table.pv th { border: 1px solid var(--orca-border); padding: 2px 6px; text-align: right; font-weight: normal; }
</style>
<h3 id="title">Spools and toolheads</h3>
<div class="muted" id="host">Printer: …</div>
<div class="bar">
  <input type="text" id="host_in" placeholder="Printer address, e.g. 10.11.88.77" style="flex:1; min-width:120px">
  <button type="button" id="host_save">Save address</button>
</div>
<div class="bar">
  <button type="button" id="refresh">Refresh</button>
  <button type="button" id="reset" class="quiet">All auto</button>
</div>
<div class="muted" id="status"></div>
<div id="rows"></div>
<label class="chk"><input type="checkbox" id="enabled"> Write this map into G-code when sending</label>
<div class="muted" style="margin-top:6px" id="what">When ticked, your picks are written as one line near the top of the G-code, so the printer uses them at print start. Untick it to send the file as sliced.</div>
<div class="muted" style="margin-top:6px"><b>One-time setup:</b> switch Orca to Advanced mode, open Process › Others › Slicing Pipeline Plugin, add “Spool and Toolhead Map” and save the process preset (for each process preset you print with). Without this step nothing is written, even when the box is ticked.</div>
<div class="muted" id="last"></div>
<div id="purgebox" style="display:none">
  <h3 style="margin-top:14px">Purge length (ACE Pro)</h3>
  <label class="chk"><input type="checkbox" id="p_enabled"> Write purge lengths into G-code</label>
  <div class="muted" style="margin-top:4px">Orca's flush volumes become <code>ACE_SET_PURGE_AMOUNT</code> before each tool change. Needs <code>purge_multiplier: 1.0</code> in acepro_setting.cfg.</div>
  <div class="pgrid">
    <label>Multiplier</label><input type="number" step="0.1" min="0" id="p_multiplier">
    <label>Speed (mm/min)</label><input type="number" step="10" min="30" id="p_speed">
    <label>Min (mm)</label><input type="number" step="1" min="0" id="p_min_mm">
    <label>Max (mm)</label><input type="number" step="10" min="0" id="p_max_mm">
    <label>Reset length (mm)</label><input type="number" step="1" min="0" id="p_reset_mm">
  </div>
  <label class="chk"><input type="checkbox" id="p_reset_lines"> Reset to this length at the start and end of the file</label>
  <div class="muted" style="margin-top:4px">Reset length must equal <code>default_color_change_purge_length</code> in acepro_setting.cfg.</div>
  <div class="muted" style="margin-top:8px"><b>Preview</b> (mm of filament, from row to column)</div>
  <div id="p_preview" class="muted"></div>
  <div class="muted" id="p_last"></div>
</div>
<div class="err" id="error"></div>
<script>
(function () {
  var state = null;
  function esc(v) { var s = document.createElement("span"); s.textContent = v == null ? "" : String(v); return s.innerHTML; }
  function slotName(s) { return state.kind === "wm" ? "Toolhead " + (s.tool + 1) : "T" + s.tool; }
  function spoolLabel(s) {
    var where = (state.kind !== "wm" && state.units > 1) ? " (ACE " + (s.unit + 1) + ")" : "";
    if (!s.ready) return slotName(s) + " · empty" + where;
    return slotName(s) + " · " + (s.material || "?") + (s.temp ? " · " + s.temp + "°C" : "") + where;
  }
  function swatch(c) {
    return c ? '<span class="sw" style="background:' + esc(c) + '"></span>' : '<span class="sw none"></span>';
  }
  function closeAll() {
    Array.prototype.forEach.call(document.querySelectorAll(".dd.open"), function (d) { d.classList.remove("open"); });
  }
  document.addEventListener("click", closeAll);
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeAll(); });
  function render() {
    if (!state) return;
    document.getElementById("host").textContent = "Printer " + (state.printer_id ? "“" + state.printer_id + "” " : "") + ": " +
      (state.host || "no address yet (type it below)") + (state.refreshed ? " · read " + state.refreshed : "");
    var hin = document.getElementById("host_in");
    if (document.activeElement !== hin) hin.value = state.host_saved || "";
    document.getElementById("title").textContent = state.kind === "wm" ? "WonderMaker toolheads" :
      (state.kind === "ace" ? "ACE Pro spools" : "Spools and toolheads");
    document.getElementById("enabled").checked = !!state.enabled;
    var macro = state.kind === "wm" ? "WM_SET_TOOL_MAP" : (state.kind === "ace" ? "ACE_SET_TOOL_MAP" : "WM_SET_TOOL_MAP or ACE_SET_TOOL_MAP");
    document.getElementById("what").textContent = "When ticked, your picks are written as one line (" + macro +
      ") near the top of the G-code, so the printer uses them at print start. Untick it to send the file as sliced.";
    document.getElementById("error").textContent = state.error || "";
    document.getElementById("last").textContent = state.last ? "Last G-code: " + state.last : "";
    var html = "";
    if (!state.filaments.length) html = '<div class="muted">No filaments in this project.</div>';
    state.filaments.forEach(function (f) {
      var choice = state.choices[String(f.index)] || "auto";
      var target = state.resolved[String(f.index)];
      var sp = state.spools.filter(function (s) { return s.tool === target; })[0];
      var asSliced = state.spools.filter(function (s) { return s.tool === f.index; })[0];
      var items = [{ value: "auto", colour: sp && sp.ready ? sp.colour : "", label: "Auto" + (sp ? " → " + spoolLabel(sp) : "") },
                   { value: "sliced", colour: asSliced && asSliced.ready ? asSliced.colour : "", label: "As sliced (" + (state.kind === "wm" ? "Toolhead " + (f.index + 1) : "T" + f.index) + ")" }];
      state.spools.forEach(function (s) {
        items.push({ value: String(s.tool), colour: s.ready ? s.colour : "", label: spoolLabel(s), off: !s.ready && state.kind !== "wm" });
      });
      var cur = items.filter(function (it) { return it.value === choice; })[0] || items[0];
      var list = items.map(function (it) {
        return '<div class="dd-opt' + (it.value === choice ? ' sel' : '') + (it.off ? ' off' : '') + '" data-value="' + esc(it.value) + '">' +
               swatch(it.colour) + '<span>' + esc(it.label) + '</span></div>';
      }).join("");
      var dd = '<div class="dd" data-index="' + f.index + '"><button type="button" class="dd-btn">' + swatch(cur.colour) +
               '<span class="lbl">' + esc(cur.label) + '</span><span class="caret">▼</span></button>' +
               '<div class="dd-list">' + list + '</div></div>';
      var warn = "";
      if (sp && f.type && sp.material && f.type.toUpperCase().replace(/\s/g, "") !== sp.material.toUpperCase().replace(/\s/g, ""))
        warn = '<div class="hint warn">Sliced for ' + esc(f.type) + ', ' + (state.kind === "wm" ? "toolhead holds " : "spool is ") + esc(sp.material) + '</div>';
      html += '<div class="row"><div class="dot" style="background:' + esc(f.colour || "#888") + '"></div>' +
              '<div class="name">Filament ' + (f.index + 1) + ' · ' + esc(f.type || "?") +
              (f.name ? ' <span class="muted">' + esc(f.name) + '</span>' : '') + '</div>' +
              dd +
              ((state.warnings[String(f.index)] || []).map(function (w) { return '<div class="hint warn">' + esc(w) + '</div>'; }).join('')) +
              (sp ? '<div class="hint"><span class="dot" style="display:inline-block;width:10px;height:10px;vertical-align:middle;background:' +
                    esc(sp.colour) + '"></span> prints from ' + esc(spoolLabel(sp)) + '</div>' : '') + warn + '</div>';
    });
    document.getElementById("rows").innerHTML = html;
    renderPurge();
    Array.prototype.forEach.call(document.querySelectorAll(".dd"), function (dd) {
      dd.querySelector(".dd-btn").addEventListener("click", function (e) {
        e.stopPropagation();
        var wasOpen = dd.classList.contains("open");
        closeAll();
        if (!wasOpen) dd.classList.add("open");
      });
      Array.prototype.forEach.call(dd.querySelectorAll(".dd-opt"), function (opt) {
        opt.addEventListener("click", function (e) {
          e.stopPropagation();
          if (opt.classList.contains("off")) return;
          closeAll();
          send({ command: "set", index: Number(dd.getAttribute("data-index")), choice: opt.getAttribute("data-value") });
        });
      });
    });
  }
  var PKEYS = ["multiplier", "speed", "min_mm", "max_mm", "reset_mm"];
  function renderPurge() {
    var box = document.getElementById("purgebox");
    box.style.display = state.kind === "ace" && state.purge ? "block" : "none";
    if (!state.purge) return;
    document.getElementById("p_enabled").checked = !!state.purge.enabled;
    document.getElementById("p_reset_lines").checked = !!state.purge.reset_lines;
    PKEYS.forEach(function (k) {
      var el = document.getElementById("p_" + k);
      if (document.activeElement !== el) el.value = state.purge[k];
    });
    var pv = state.purge_preview, t = "";
    if (!pv) t = "Flush volumes not found for this project.";
    else {
      // colour of the spool each filament prints from (the live colour read from the printer), else the project colour
      var cols = (state.filaments || []).map(function (f) {
        var target = state.resolved[String(f.index)];
        var sp = state.spools.filter(function (x) { return x.tool === target; })[0];
        return sp && sp.ready && sp.colour ? sp.colour : (f.colour || "");
      });
      function head(i) { return '<span class="sw" style="display:inline-block;vertical-align:middle;margin-right:4px;background:' + esc(cols[i] || "#888") + '"></span>T' + i; }
      t = '<table class="pv"><tr><th></th>' + pv.map(function (r, i) { return "<th>" + head(i) + "</th>"; }).join("") + "</tr>" +
        pv.map(function (row, a) {
          return "<tr><th>" + head(a) + "</th>" + row.map(function (v) { return "<td>" + (v == null ? "·" : v) + "</td>"; }).join("") + "</tr>";
        }).join("") + "</table>";
    }
    document.getElementById("p_preview").innerHTML = t;
    document.getElementById("p_last").textContent = state.purge_last ? "Last G-code: " + state.purge_last : "";
  }
  function sendPurge() {
    var v = { enabled: document.getElementById("p_enabled").checked, reset_lines: document.getElementById("p_reset_lines").checked };
    PKEYS.forEach(function (k) { v[k] = Number(document.getElementById("p_" + k).value); });
    send({ command: "purge", values: v });
  }
  ["p_enabled", "p_reset_lines"].concat(PKEYS.map(function (k) { return "p_" + k; })).forEach(function (id) {
    document.getElementById(id).addEventListener("change", sendPurge);
  });
  var waiting = null;
  function stamp() { var d = new Date(); return ("0" + d.getHours()).slice(-2) + ":" + ("0" + d.getMinutes()).slice(-2) + ":" + ("0" + d.getSeconds()).slice(-2); }
  function status(t) { document.getElementById("status").textContent = t; }
  function send(msg) {
    status("Sent " + msg.command + " at " + stamp() + " …");
    if (waiting) clearTimeout(waiting);
    waiting = setTimeout(function () {
      status("No answer from the plugin to " + msg.command + " (sent " + stamp() + "). The message did not arrive or the plugin is stuck.");
    }, 6000);
    orca.postMessage(msg);
  }
  orca.onMessage(function (m) {
    if (!m) return;
    if (m.command === "state") { if (waiting) { clearTimeout(waiting); waiting = null; } status("Answer received " + stamp()); state = m; render(); }
    if (m.command === "plugin_error") { if (waiting) { clearTimeout(waiting); waiting = null; } status(""); document.getElementById("error").textContent = m.error || ""; }
  });
  document.getElementById("refresh").addEventListener("click", function () { send({ command: "refresh" }); });
  document.getElementById("host_save").addEventListener("click", function () {
    send({ command: "set_host", value: document.getElementById("host_in").value });
  });
  document.getElementById("host_in").addEventListener("keydown", function (e) {
    if (e.key === "Enter") send({ command: "set_host", value: this.value });
  });
  document.getElementById("reset").addEventListener("click", function () { send({ command: "reset" }); });
  document.getElementById("enabled").addEventListener("change", function (e) {
    send({ command: "enable", value: e.target.checked });
  });
  send({ command: "refresh" });
  setInterval(function () { orca.postMessage({ command: "tick" }); }, 3000);   // notices a printer switch
})();
</script>
"""


PANEL_EVENTS = ("PresetSelected", "PresetSaved", "ProjectOpened", "NewProject")


class SpoolsPanel(orca.script.ScriptPluginCapabilityBase):
    panel = None
    error = ""

    def get_name(self):
        return "Spools and Toolheads"

    def get_default_config(self):
        return {"printer_url": DEFAULT_PRINTER_URL, "timeout_s": DEFAULT_TIMEOUT_S, "open_on_start": True, "printer_kind": "auto"}

    # Orca's supported way to show a pane at startup: create it from on_load; the host waits until
    # the main window is on screen before docking it.
    def on_load(self):
        try:
            self._last_printer = self._printer_id()
            if _config(self).get("open_on_start", True) and self._is_mapper_printer():
                self._open()
        except Exception:  # noqa: BLE001 - never block the plugin from loading
            pass

    def _is_mapper_printer(self):
        """The printer preset uses the ACE agent, or the panel once found an ACE / WonderMaker behind it."""
        return (clean_printer_id(_bundle_value("printer_agent")) == AGENT_ID
                or remembered_kind(self._printer_id()) in KINDS)

    # Like K2-OpenHost's CFS panel: hidden for other printers, back (or opened) when one of ours is selected.
    def on_lifecycle_event(self, event, ctx):
        name = getattr(event, "name", str(event)).split(".")[-1]
        if name not in PANEL_EVENTS or threading.current_thread() is not threading.main_thread():
            return
        try:
            printer = self._printer_id()
            changed, self._last_printer = printer != getattr(self, "_last_printer", None), printer
            is_open = self.panel is not None and self.panel.is_open()
            if not self._is_mapper_printer():
                if is_open:
                    self.panel.hide()
            elif is_open:
                self.panel.show()
            elif changed and _config(self).get("open_on_start", True):
                self._open()    # only on a printer switch: a panel closed by hand stays closed
        except Exception:  # noqa: BLE001 - a lifecycle hook must never break Orca
            pass

    def execute(self):
        if self._open():
            return orca.ExecutionResult.success("Spools and Toolheads panel opened.")
        return orca.ExecutionResult.success("Spools and Toolheads panel is already open.")

    def _open(self):
        if self.panel is not None and self.panel.is_open():
            self.panel.show()
            return False
        self.panel = orca.host.ui.create_dock_panel(
            html=PANEL_HTML, title="Spools and Toolheads", width=330, height=520,
            on_message=self.on_message, on_close=self.on_close, dock="right")
        return True

    def on_close(self):
        self.panel = None

    def _printer_id(self):
        return clean_printer_id(_bundle_value("printer_settings_id"))

    def _base(self):
        cfg = _config(self)
        host = pick_host(cfg.get("printer_url", ""), saved_host(self._printer_id()), clean_printer_id(_bundle_value("print_host")))
        return moonraker_base(host)

    def _refresh(self):
        self.error = ""
        old_base, old_kind = STATE["spools_base"], STATE["kind"]
        base = self._base()
        STATE["printer_key"] = (self._printer_id(), base)
        if not base:
            pid = self._printer_id()
            self.error = ("No address for printer" + (f" “{pid}”" if pid else "") +
                          ". Type it in the box at the top (for example 10.11.88.77) and press Save address.")
            return
        cfg = _config(self)
        try:
            spools, kind = fetch_spools(base, _bundle_value("printhost_apikey") or "",
                                        float(cfg.get("timeout_s", DEFAULT_TIMEOUT_S)), cfg.get("printer_kind", "auto"))
            STATE.update(spools=spools, spools_base=base, spools_time=time.time(), kind=kind)
            remember_kind(self._printer_id(), kind)
            log_line(f"read {base} printer={self._printer_id()!r} kind={kind}: " +
                     "; ".join(f"T{x['tool']} {x['status']} {x['material'] or '-'} {x['colour']}" for x in spools))
            if (base, kind) != (old_base, old_kind):    # another printer: its picks, not the last one's
                STATE["choices"], STATE["signature"] = {}, []
                restore_picks(base, _current_project())
        except PermissionError as e:
            self.error = f"OrcaSlicer blocked the network request ({e}). Allow it when asked, then Refresh."
            log_line(f"read {base} printer={self._printer_id()!r} BLOCKED: {e}")
        except Exception as e:  # noqa: BLE001 - shown to the user
            self.error = f"Could not read the spools or toolheads from {base}: {e}"
            log_line(f"read {base} printer={self._printer_id()!r} FAILED: {type(e).__name__}: {e}")

    def _push(self):
        if self.panel is None:
            return
        filaments = _current_project()
        if not STATE["choices"] and not STATE["signature"]:
            restore_picks(STATE["spools_base"] or self._base(), filaments)
        _prune_choices(filaments)
        resolved = resolve_mapping(filaments, STATE["spools"], STATE["choices"])
        line = ("show printer=%r kind=%s project=[%s] picks=%s -> %s" % (
            self._printer_id(), STATE["kind"], ", ".join(f"{f['index']}:{f['type'] or '?'} {f['colour']}" for f in filaments),
            STATE["choices"], resolved))
        if line != STATE.get("last_show"):
            STATE["last_show"] = line
            log_line(line)
        self.panel.post({
            "command": "state",
            "printer_id": self._printer_id(),
            "host_saved": saved_host(self._printer_id()),
            "host": self._base() or STATE["spools_base"],
            "refreshed": time.strftime("%H:%M:%S", time.localtime(STATE["spools_time"])) if STATE["spools_time"] else "",
            "filaments": filaments,
            "spools": STATE["spools"],
            "kind": STATE["kind"],
            "warnings": {str(k): v for k, v in warnings_for(filaments, STATE["spools"], resolved, STATE["kind"]).items()},
            "units": len({s["unit"] for s in STATE["spools"]}) or 1,
            "choices": STATE["choices"],
            "resolved": {str(k): v for k, v in resolved.items()},
            "enabled": STATE["enabled"],
            "error": self.error,
            "last": STATE["last_written"],
            "purge": load_purge(),
            "purge_preview": purge_preview(),
            "purge_last": STATE["last_purge"],
        })

    # Runs on the UI thread.
    def on_message(self, message):
        message = message if isinstance(message, dict) else {}
        command = message.get("command")
        if command != "tick":
            log_line(f"panel message: {command}")
        try:
            self._handle(message, command)
        except Exception as e:  # noqa: BLE001 - show it in the panel instead of failing silently
            import traceback
            log_line("panel error: " + traceback.format_exc().replace("\n", " | "))
            self.error = f"Plugin error in '{command}': {type(e).__name__}: {e}"
            try:
                if self.panel is not None:
                    self.panel.post({"command": "plugin_error", "error": self.error})
            except Exception:  # noqa: BLE001
                pass

    def _handle(self, message, command):
        if command == "refresh":
            self._refresh()
        elif command == "set_host":
            save_host(self._printer_id(), message.get("value", ""))
            self._refresh()
        elif command == "tick":
            key = (self._printer_id(), self._base())
            if key != STATE.get("printer_key"):            # another printer preset or address: read the new printer
                STATE["printer_key"] = key
                STATE["choices"], STATE["signature"] = {}, []
                STATE["spools"], STATE["kind"] = [], ""
                self._refresh()
            else:
                sig = json.dumps(_signature(_current_project()))
                if sig != STATE.get("project_sig"):               # filaments added or recoloured in Orca: redraw
                    STATE["project_sig"] = sig
                elif time.time() - STATE["spools_time"] > RE_READ_S and self._base():   # printer may have changed: read it again
                    self._refresh()
                else:
                    return
        elif command == "set":
            STATE["choices"][str(int(message.get("index", 0)))] = str(message.get("choice", "auto"))
            save_picks(STATE["spools_base"], STATE["signature"], STATE["choices"])
        elif command == "reset":
            STATE["choices"].clear()
            save_picks(STATE["spools_base"], STATE["signature"], STATE["choices"])
        elif command == "purge":
            save_purge(message.get("values"))
        elif command == "enable":
            STATE["enabled"] = bool(message.get("value"))
        self._push()


class SpoolToolheadMap(orca.slicing.SlicingPipelineCapabilityBase):
    """G-code post-process: write ACE_SET_TOOL_MAP (ACE Pro) or WM_SET_TOOL_MAP (WonderMaker). Never touches orca.host.ui (worker thread)."""

    def get_name(self):
        return "Spool and Toolhead Map"

    def get_default_config(self):
        return {"printer_url": DEFAULT_PRINTER_URL, "timeout_s": DEFAULT_TIMEOUT_S, "live_lookup": True, "printer_kind": "auto"}

    def execute(self, ctx):
        if ctx.step != orca.slicing.Step.psGCodePostProcess:
            return orca.ExecutionResult.success()
        if not ctx.gcode_path:
            return orca.ExecutionResult.success("Spool and Toolhead Map: no G-code path")
        log_line(f"slicing step: started for {short_name(ctx.output_name)!r}")
        if not STATE["enabled"]:
            log_line("slicing step: skipped, disabled in the panel")
            return orca.ExecutionResult.success("Spool and Toolhead Map: disabled in the Spools and Toolheads panel")

        cfg = _config(self)
        filaments = project_filaments(
            parse_config_list(ctx.config_value("filament_colour")),
            parse_config_list(ctx.config_value("filament_type")),
            parse_config_list(ctx.config_value("filament_settings_id")))

        with open(ctx.gcode_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        if any(line.startswith(m) for line in lines[:400] for m in KINDS.values()):
            return orca.ExecutionResult.success("Spool and Toolhead Map: already present")
        used = tools_in_gcode(lines) or [0]

        spools, kind = [], ""
        host = pick_host(cfg.get("printer_url", ""), saved_host(ctx.config_value("printer_settings_id")),
                         clean_printer_id(ctx.config_value("print_host")))
        base = moonraker_base(host) or STATE["spools_base"]
        if base and cfg.get("live_lookup", True):
            try:
                # Network access to the printer is granted once when the plugin loads
                # (register_capabilities); without it this call fails and the cached data is used.
                spools, kind = fetch_spools(base, ctx.config_value("printhost_apikey") or "",
                                            float(cfg.get("timeout_s", DEFAULT_TIMEOUT_S)), cfg.get("printer_kind", "auto"))
                STATE.update(spools=spools, spools_base=base, spools_time=time.time(), kind=kind)
            except Exception:  # noqa: BLE001
                spools, kind = [], ""
        if not spools and STATE["spools"] and (not base or STATE["spools_base"] == base):
            spools, kind = STATE["spools"], STATE["kind"]
        if not kind and base and STATE["spools_base"] == base:
            kind = STATE["kind"]
        if kind not in KINDS:
            # Unknown printer: write nothing. A macro the printer does not have would stop the print.
            STATE["last_written"] = "printer not recognised (no ACE Pro, no WonderMaker sensors) - G-code left as sliced"
            return orca.ExecutionResult.success("Spool and Toolhead Map: " + STATE["last_written"])
        name = {"ace": "ACE", "wm": "WonderMaker"}[kind]

        if not STATE["choices"] and not STATE["signature"]:
            restore_picks(base, filaments)
        sig_ok = STATE.get("signature") == _signature(filaments)
        choices = STATE["choices"] if sig_ok else {}
        if not spools and not any(str(c).isdigit() for c in choices.values()):
            STATE["last_written"] = f"no {name} data - printed as sliced"
            ident = ",".join(f"{t}:{t}" for t in range(HEADS)) if kind == "wm" else ""
            new_lines = [
                f"; Spool and Toolhead Mapper: no {name} data (open the Spools and Toolheads panel and Refresh) - as sliced\n",
                f"{KINDS[kind]} MAP={ident}" + (f" FILE={gcode_param(short_name(ctx.output_name))}" if short_name(ctx.output_name) else "")
                + " KEEP_EXISTING=1\n",
            ]
        else:
            mapping = resolve_mapping(filaments, spools, choices, only=set(used))
            for t in used:
                mapping.setdefault(t, t)
            summary = describe(mapping, filaments, spools, kind)
            STATE["last_written"] = f"{short_name(ctx.output_name) or 'G-code'}: {summary}"
            new_lines = map_lines(mapping, ctx.output_name, summary, kind)

        lines = insert_before_first_command(lines, new_lines)
        purge = load_purge()
        if kind == "ace" and purge["enabled"]:
            try:
                matrix, diameters, fm = purge_inputs(ctx.config_value, len(filaments))
                lines, STATE["last_purge"] = apply_purge(lines, matrix, diameters, fm, purge)
            except Exception as e:  # noqa: BLE001 - never lose the map because of the purge step
                STATE["last_purge"] = f"purge step failed: {e}"
        with open(ctx.gcode_path, "w", encoding="utf-8") as f:
            f.writelines(lines)
        log_line(f"slicing step: kind={kind} file={short_name(ctx.output_name)!r} wrote: {STATE['last_written']}")
        extra = f"; purge: {STATE['last_purge']}" if STATE["last_purge"] and kind == "ace" and purge["enabled"] else ""
        return orca.ExecutionResult.success("Spool and Toolhead Map: " + STATE["last_written"] + extra)


# --------------------------------------------------------------------------------------
# Printer agent (ACE Pro). Same API as K2-OpenHost's K2OpenHostCfsAgent; the Moonraker calls reuse this file's
# helpers (fetch_spools_ace, _query, _http_get) instead of a client class.
# --------------------------------------------------------------------------------------

_agent_api = getattr(orca, "printer_agent", None)    # None on OrcaSlicer builds without printer agents
_AgentBase = getattr(_agent_api, "PrinterAgentBase", object)


def _call(fn, *args):
    if fn is None:
        return None
    try:
        return fn(*args)
    except Exception as exc:  # noqa: BLE001 - a callback must never kill the agent thread
        log_line(f"agent: callback failed: {exc}")
        return None


class AcePrinterAgent(_AgentBase):
    def __init__(self):
        super().__init__()
        self._lock = threading.RLock()
        self._base = ""
        self._api_key = ""
        self._dev_id = ""
        self._dev_name = ""
        self._version = ""
        self._selected = ""
        self._model_id = ""
        self._generation = 0
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._callbacks = {}
        self._last_ams = None
        self._last_full = 0.0
        self._last_error = ""
        self._spools = []
        self._sequence = 0
        self._type_sent = False

    # -- plugin metadata ----------------------------------------------------
    def get_name(self):
        return AGENT_NAME

    def get_default_config(self):
        return dict(AGENT_DEFAULTS)

    def _agent_config(self):
        return {**AGENT_DEFAULTS, **_config(self)}

    def get_agent_info(self):
        return _agent_api.AgentInfo(
            AGENT_ID, AGENT_NAME, PLUGIN_VERSION,
            "Anycubic ACE Pro on Klipper (acepro-any-klipper + Moonraker): ACE slot sync by OrcaSlicer filament id "
            "and the print dialog's slot choice sent as ACE_SET_TOOL_MAP")

    def get_filament_sync_mode(self):
        return _agent_api.FilamentSyncMode.Subscription

    def get_camera_stream_mode(self):
        return _agent_api.CameraStreamMode.None_

    # -- callbacks ---------------------------------------------------------
    def _set_callback(self, name, fn):
        with self._lock:
            self._callbacks[name] = fn
        return SUCCESS

    def set_server_callback(self, fn):
        return self._set_callback("server_err", fn)

    def set_on_ssdp_msg_fn(self, fn):
        return self._set_callback("ssdp", fn)

    def set_on_printer_connected_fn(self, fn):
        return self._set_callback("connected", fn)

    def set_on_subscribe_failure_fn(self, fn):
        return self._set_callback("subscribe_failure", fn)

    def set_on_message_fn(self, fn):
        return self._set_callback("message", fn)

    def set_on_user_message_fn(self, fn):
        return self._set_callback("user_message", fn)

    def set_on_local_connect_fn(self, fn):
        return self._set_callback("local_connect", fn)

    def set_on_local_message_fn(self, fn):
        return self._set_callback("local_message", fn)

    def set_queue_on_main_fn(self, fn):
        return self._set_callback("queue_on_main", fn)

    def _dispatch(self, payload):
        with self._lock:
            dev_id = self._dev_id
            fn = self._callbacks.get("local_message") or self._callbacks.get("message")
        if dev_id:
            _call(fn, dev_id, json.dumps(payload))

    def _log_once(self, text):
        """Log a failure once, not every poll while the printer is off."""
        if text != self._last_error:
            self._last_error = text
            log_line("agent: " + text)

    # -- Moonraker -----------------------------------------------------------
    def _gcode(self, script, timeout=60.0):
        _http_post(self._base + "/printer/gcode/script", {"script": script}, self._api_key, timeout)

    # -- connection --------------------------------------------------------
    def _resolve_model_id(self):
        configured = str(self._agent_config().get("model_id") or "").strip()
        if configured:
            return configured
        try:
            preset = orca.host.preset_bundle().current_printer_preset()
            return str(preset.config_value("printer_model") or "").strip().strip('"').replace(" ", "_")
        except Exception:  # noqa: BLE001
            return ""

    def connect_printer(self, params):
        if not params.dev_id or not params.host:
            return ERR_INVALID_HANDLE
        self.disconnect_printer()
        with self._lock:
            self._generation += 1
            generation = self._generation
            self._dev_id = self._dev_name = params.dev_id
            self._base = agent_base(params.host, params.port, bool(params.use_ssl))
            self._api_key = "" if params.password in PLACEHOLDER_KEYS else str(params.password or "")
            self._model_id = self._resolve_model_id()
            self._last_ams = None
            self._type_sent = False
            self._stop = threading.Event()
            self._wake = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(generation, self._stop), daemon=True,
                                            name="acepro-spools-agent")
            self._thread.start()
        return SUCCESS

    def disconnect_printer(self):
        with self._lock:
            self._generation += 1
            self._stop.set()
            self._wake.set()
        return SUCCESS

    def _current(self, generation):
        with self._lock:
            return generation == self._generation

    def _announce_connected(self):
        """Report the connection once Moonraker answers; False until then.

        The first attempt can be refused: OrcaSlicer asks the user before a plugin opens its first network
        connection, and denies the attempt that triggered the question. So the poll loop retries it."""
        try:
            info = json.loads(_http_get(self._base + "/server/info", self._api_key)).get("result") or {}
        except Exception as exc:  # noqa: BLE001
            self._log_once(f"Moonraker not reachable yet at {self._base}: {exc}")
            return False
        with self._lock:
            self._dev_name = info.get("machine_name") or info.get("hostname") or self._dev_id
            self._version = info.get("moonraker_version", "")
            local_fn = self._callbacks.get("local_connect")
            connected_fn = self._callbacks.get("connected")
            dev_id = self._dev_id
        _call(local_fn, CONNECT_OK, dev_id, "0")
        _call(connected_fn, dev_id)
        self._send_version_info()
        return True

    def _run(self, generation, stop):
        connected = False
        while not stop.is_set() and self._current(generation):
            if not connected:
                connected = self._announce_connected()
            if connected:
                self._poll(force_ams=False)
            interval = max(0.5, float(self._agent_config().get("poll_interval_s") or 2.0))
            self._wake.wait(interval)
            self._wake.clear()

    def _poll(self, force_ams):
        base, key = self._base, self._api_key
        if not base:
            return
        try:
            status = _query(base, AGENT_STATUS_OBJECTS, key)
        except Exception as exc:  # noqa: BLE001
            self._log_once(f"status query failed: {exc}")
            return
        try:
            spools = fetch_spools_ace(base, key)[0]
        except Exception as exc:  # noqa: BLE001 - no ACE driver (or not ready): status without trays
            self._log_once(f"ACE slots not read: {exc}")
            spools = None
        ams = build_ams(spools) if spools is not None else None
        now = time.monotonic()
        with self._lock:
            if spools is not None:
                self._spools = spools
            send_ams = ams is not None and (force_ams or ams != self._last_ams
                                            or now - self._last_full >= FULL_PUSH_EVERY_S)
            if send_ams:
                self._last_ams = ams
                self._last_full = now
            model_id = "" if self._type_sent else self._model_id
            self._type_sent = True
            self._sequence += 1
            sequence = self._sequence
        self._dispatch(build_status(status, model_id, ams if send_ams else None, sequence))

    def _send_version_info(self):
        self._dispatch({"info": {"command": "get_version", "result": "success",
                                 "module": [{"name": "ota", "sw_ver": self._version or "1.0.0",
                                             "product_name": "ACE Pro Klipper"}]}})

    # -- discovery and binding --------------------------------------------
    def start_discovery(self, start, sending):
        if not start:
            return True
        with self._lock:
            fn, dev_id, base = self._callbacks.get("ssdp"), self._dev_id, self._base
            name, model = self._dev_name, self._model_id
        if fn is not None and dev_id and base:
            _call(fn, json.dumps({
                "dev_name": name or dev_id, "dev_id": dev_id, "dev_ip": dev_id,
                "dev_type": model or name or dev_id, "dev_signal": "0",
                "connect_type": "lan", "bind_state": "free",
                "sec_link": "secure", "ssdp_version": "v1"}))
            with self._lock:
                self._selected = self._selected or dev_id
        return True

    def bind_detect(self, dev_ip, sec_link, detect):
        with self._lock:
            detect.dev_id = self._dev_id or dev_ip
            detect.dev_name = self._dev_name or dev_ip
            detect.model_id = self._model_id
            detect.version = self._version
        detect.connect_type = "lan"
        detect.bind_state = "free"
        return SUCCESS

    def get_user_selected_machine(self):
        with self._lock:
            return self._selected

    def set_user_selected_machine(self, dev_id):
        with self._lock:
            self._selected = dev_id
        return SUCCESS

    # -- commands from the Device tab -------------------------------------
    def send_message(self, dev_id, json_str, qos, flag):
        return self._handle(json_str)

    def send_message_to_printer(self, dev_id, json_str, qos, flag):
        return self._handle(json_str)

    def _gcode_async(self, script, reply=None):
        def run():
            ok = True
            try:
                self._gcode(script)
            except Exception as exc:  # noqa: BLE001
                ok = False
                log_line(f"agent: G-code {script!r} failed: {exc}")
            if reply is not None:
                reply["print"]["result"] = "success" if ok else "failed"
                self._dispatch(reply)
        threading.Thread(target=run, daemon=True).start()

    def _handle(self, json_str):
        try:
            request = json.loads(json_str)
        except ValueError:
            return ERR_INVALID_HANDLE
        if (request.get("info") or {}).get("command") == "get_version":
            self._send_version_info()
            return SUCCESS
        if (request.get("system") or {}).get("command") == "get_access_code":
            self._dispatch({"system": {"command": "get_access_code", "access_code": self._api_key}})
            return SUCCESS
        print_ = request.get("print") or {}
        command = print_.get("command")
        if not self._base or not isinstance(command, str):
            return SUCCESS
        if command in ("pushall", "push_all"):
            with self._lock:
                self._last_ams = None
            self._wake.set()
        elif command == "gcode_line" and isinstance(print_.get("param"), str):
            sequence_id = print_.get("sequence_id")
            reply = {"print": {"command": "gcode_line", "param": print_["param"],
                               "sequence_id": sequence_id if isinstance(sequence_id, str) else "0"}}
            self._gcode_async(print_["param"], reply)
        elif command in ("pause", "resume", "stop"):
            self._gcode_async({"pause": "PAUSE", "resume": "RESUME", "stop": "CANCEL_PRINT"}[command])
        elif command == "set_bed_temp" and isinstance(print_.get("temp"), (int, float)):
            self._gcode_async("SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=%d" % int(print_["temp"]))
        elif command == "set_nozzle_temp" and isinstance(print_.get("target_temp"), (int, float)):
            self._gcode_async("SET_HEATER_TEMPERATURE HEATER=extruder TARGET=%d" % int(print_["target_temp"]))
        elif command == "home":
            self._gcode_async("G28")
        return SUCCESS

    # -- filament sync ------------------------------------------------------
    def fetch_filament_info(self, dev_id, sync_mode):
        self._poll(force_ams=True)
        return True

    # -- printing ------------------------------------------------------------
    def _gcode_path(self, params):
        path = params.dst_file or params.filename
        return path if path and os.path.isfile(path) else ""

    def _upload(self, params, update_fn, cancel_fn):
        path = self._gcode_path(params)
        if not path:
            log_line(f"agent: G-code file not found: {params.dst_file!r} / {params.filename!r}")
            return None, ERR_FILE_NOT_EXIST
        name = safe_filename(path if path.lower().endswith(".gcode") else (params.task_name or path))
        _call(update_fn, STAGE_UPLOAD, 0, "Uploading G-code...")
        try:
            done = upload_gcode(self._base, path, name, self._api_key,
                                progress=lambda pct: _call(update_fn, STAGE_UPLOAD, pct, "Uploading G-code..."),
                                cancelled=cancel_fn)
        except Exception as exc:  # noqa: BLE001
            log_line(f"agent: upload failed: {exc}")
            _call(update_fn, STAGE_ERROR, 0, "Upload failed: %s" % exc)
            return None, ERR_UPLOAD_FAILED
        if not done:
            return None, ERR_CANCELED
        return name, SUCCESS

    def start_local_print(self, params, update_fn, cancel_fn):
        if not self._base:
            return ERR_INVALID_HANDLE
        _call(update_fn, STAGE_CREATE, 0, "Preparing...")
        name, code = self._upload(params, update_fn, cancel_fn)
        if code != SUCCESS:
            return code
        if cancel_fn is not None and _call(cancel_fn):
            return ERR_CANCELED
        _call(update_fn, STAGE_SENDING, 0, "Starting print...")
        with self._lock:
            spools = list(self._spools)
        mapping = {}
        if params.task_use_ams and self._agent_config().get("use_slot_map", True):
            mapping = dialog_tool_map(params.ams_mapping, params.ams_mapping2, spools)
        try:
            if mapping:
                # The printer has no "tools this file uses" query (K2's BOX_PRINT_INFO): read them from the file.
                with open(self._gcode_path(params), "r", encoding="utf-8", errors="replace") as f:
                    used = tools_in_gcode(f) or [0]
                script, error = tool_map_script(name, mapping, used)
                if error:
                    log_line("agent: " + error)
                    _call(update_fn, STAGE_ERROR, 0, error)
                    return ERR_START_FAILED
                log_line(f"agent: starting {name} after {script}")
                self._gcode(script)
            else:
                log_line(f"agent: starting {name} without a dialog map (the G-code step's map or as sliced)")
            _http_post(self._base + "/printer/print/start", {"filename": name}, self._api_key, 30.0)
        except Exception as exc:  # noqa: BLE001
            log_line(f"agent: print start failed: {exc}")
            _call(update_fn, STAGE_ERROR, 0, "Print start failed: %s" % exc)
            return ERR_START_FAILED
        _call(update_fn, STAGE_FINISHED, 100, "Print started")
        return SUCCESS

    def start_local_print_with_record(self, params, update_fn, cancel_fn, wait_fn):
        return self.start_local_print(params, update_fn, cancel_fn)

    def start_print(self, params, update_fn, cancel_fn, wait_fn):
        return self.start_local_print(params, update_fn, cancel_fn)

    def start_sdcard_print(self, params, update_fn, cancel_fn):
        return self.start_local_print(params, update_fn, cancel_fn)

    def start_send_gcode_to_sdcard(self, params, update_fn, cancel_fn, wait_fn):
        if not self._base:
            return ERR_INVALID_HANDLE
        _call(update_fn, STAGE_CREATE, 0, "Preparing...")
        name, code = self._upload(params, update_fn, cancel_fn)
        if code == SUCCESS:
            _call(update_fn, STAGE_FINISHED, 100, "File uploaded: %s" % name)
        return code


@orca.plugin
class SpoolToolheadMapperPlugin(orca.base):
    def register_capabilities(self):
        orca.register_capability(SpoolsPanel)
        orca.register_capability(SpoolToolheadMap)
        if _agent_api is not None:
            orca.register_capability(AcePrinterAgent)
        # Ask for network access to the printer once, when Orca loads the plugin. The grant covers
        # the whole host, so later lookups (panel Refresh and the post-process step at print start)
        # never pop a permission dialog.
        request = getattr(orca, "request_permissions", None)
        if request is None:
            return
        hosts = []
        for candidate in (_safe_bundle_host(), DEFAULT_PRINTER_URL):
            base = moonraker_base(candidate) if candidate else ""
            if base and base not in hosts:
                hosts.append(base)
        try:
            request(network=hosts)
        except ValueError:  # an odd print_host value; fall back to the default printer
            request(network=[moonraker_base(DEFAULT_PRINTER_URL)])


def _safe_bundle_host():
    try:
        return str(_bundle_value("print_host") or "").strip().strip('"')
    except Exception:  # noqa: BLE001
        return ""
