"""The tools a G-code file uses and whether the ACE can feed each of them;
ACE_CHECK_PRINT_TOOLS (commands.py) runs it first in the start macro, so a
print that needs an empty slot ends before anything moves.

The file parsing follows kx_print_tools.py of the Kobra Klipper fork, which
does the same check for the Kobra X's own tools.
"""
import math
import re

from .config import (
    ACE_INSTANCES,
    SLOTS_PER_ACE,
    get_instance_from_tool,
    get_local_slot,
    get_tool_offset,
    normalize_ace_slot_state,
)
from .filament_library import hex_to_rgb, rgb_to_hex
from .tool_map import parse_map_string

# Orca writes its summary about 30 KB before the end, its config after it.
SUMMARY_BYTES = 128 * 1024
# Bounds the time between two reactor turns while scanning a file without
# a summary (a few ms per chunk on a Pi-class host).
CHUNK_BYTES = 64 * 1024
# the Orca plugin's slot choice, written near the top of the file (like K2-OpenHost's K2OH_TOOL_MAP)
HEAD_BYTES = 16 * 1024
FILE_TOOL_MAP = re.compile(r'^;\s*ACE_TOOL_MAP\s*=\s*([0-9:,\s]*?)\s*$', re.M)
FILAMENT_USED = re.compile(r'^;\s*filament used \[mm\]\s*=\s*(.+?)\s*$', re.M)
FILAMENT_TYPE = re.compile(r'^;\s*filament_type\s*=\s*(.+?)\s*$', re.M)
FILAMENT_COLOUR = re.compile(r'^;\s*filament_colour\s*=\s*(.+?)\s*$', re.M)
FLUSH_MATRIX = re.compile(r'^;\s*flush_volumes_matrix\s*=\s*(.+?)\s*$', re.M)
FLUSH_MULTIPLIER = re.compile(r'^;\s*flush_multiplier\s*=\s*(.+?)\s*$', re.M)
PA_ENABLED = re.compile(r'^;\s*enable_pressure_advance\s*=\s*(.+?)\s*$', re.M)
PA_VALUES = re.compile(r'^;\s*pressure_advance\s*=\s*(.+?)\s*$', re.M)
FILAMENT_NAME = re.compile(r'^;\s*filament_settings_id\s*=\s*(.+?)\s*$', re.M)
FILAMENT_VENDOR = re.compile(r'^;\s*filament_vendor\s*=\s*(.+?)\s*$', re.M)
FILAMENT_IDS = re.compile(r'^;\s*filament_ids\s*=\s*(.+?)\s*$', re.M)
# colours further apart than this get a "colour differs" note (never a block)
COLOR_WARN_DISTANCE = 3 * 48 ** 2
TOOL_LINE = re.compile(r'^[ \t]*T(\d+)(?=[ \t;]|$)', re.M)

# Filament present, or a spool the ACE is taking in right now.
USABLE_SLOT_STATES = ("ready", "preload", "identifying")


def tools_from_summary(text):
    """The filaments with a length above 0 in the last '; filament used
    [mm] = a, b, ...' line; None without one or with a value that is no
    number."""
    found = FILAMENT_USED.findall(text)
    if not found:
        return None
    try:
        lengths = [float(value) for value in found[-1].split(',')]
    except ValueError:
        return None
    return [tool for tool, length in enumerate(lengths) if length > 0.]


def tools_used(path, pause, chunk_bytes=CHUNK_BYTES):
    """Sorted tool numbers the file at `path` uses. The slicer's summary
    decides when the file has one; else every T<n> line, read in chunks
    with `pause()` between them so a long file does not stall the reactor."""
    with open(path, 'rb') as handle:
        handle.seek(0, 2)
        handle.seek(max(0, handle.tell() - SUMMARY_BYTES))
        summary = tools_from_summary(handle.read().decode('utf-8', 'replace'))
        if summary is not None:
            return summary
        handle.seek(0)
        tools = set()
        partial = ''
        while True:
            data = handle.read(chunk_bytes)
            if not data:
                break
            text = partial + data.decode('utf-8', 'replace')
            # A line cut by the read is finished by the next one.
            text, _, partial = text.rpartition('\n')
            tools.update(int(n) for n in TOOL_LINE.findall(text))
            pause()
        tools.update(int(n) for n in TOOL_LINE.findall(partial))
    return sorted(tools)


def unusable_tools(used):
    """(tool, reason) for each tool in `used` the ACE cannot feed, from the
    driver's inventory and the ACE's own slot state; no motion. Tools below
    the tool base belong to a printer-side tool changer and are skipped."""
    first = get_tool_offset(0)
    last = first + len(ACE_INSTANCES) * SLOTS_PER_ACE - 1
    problems = []
    for tool in used:
        if tool < first:
            continue
        instance_num = get_instance_from_tool(tool)
        if instance_num < 0:
            problems.append((tool, f"beyond the ACE tools T{first}-T{last}"))
            continue
        instance = ACE_INSTANCES[instance_num]
        slot = get_local_slot(tool, instance_num)
        if not instance.serial_mgr.is_connected():
            problems.append((tool, f"ACE {instance_num} is not connected"))
            continue
        inventory = normalize_ace_slot_state(instance.inventory[slot].get("status"))
        device_slots = instance._info.get("slots", [])
        device = normalize_ace_slot_state(
            device_slots[slot].get("status") if slot < len(device_slots) else None)
        if inventory not in USABLE_SLOT_STATES or device not in USABLE_SLOT_STATES:
            problems.append((tool, f"ACE {instance_num} slot {slot} is {device}"
                                   f" (inventory: {inventory})"))
    return problems


def tool_names(tools):
    return ", ".join(f"T{tool}" for tool in tools)


def _tail(path):
    with open(path, 'rb') as handle:
        handle.seek(0, 2)
        handle.seek(max(0, handle.tell() - SUMMARY_BYTES))
        return handle.read().decode('utf-8', 'replace')


def _numbers(pattern, text):
    found = pattern.findall(text)
    if not found:
        return None
    try:
        values = [float(v) for v in found[-1].split(',')]
    except ValueError:
        return None
    return values if all(math.isfinite(v) and v >= 0 for v in values) else None


def slicer_filaments(path):
    """[{"type": "PETG", "color": [r, g, b] or None}, ...] per sliced tool,
    from Orca's config block at the end of the file; [] without one."""
    text = _tail(path)
    types = FILAMENT_TYPE.findall(text)
    if not types:
        return []
    colours = FILAMENT_COLOUR.findall(text)
    colours = colours[-1].split(';') if colours else []
    names = FILAMENT_NAME.findall(text)
    names = [n.strip().strip('"') for n in names[-1].split(';')] if names else []
    vendors, ids = (_split(rx.findall(text)) for rx in (FILAMENT_VENDOR, FILAMENT_IDS))
    return [{"type": kind.strip(), "color": hex_to_rgb(colours[i]) if i < len(colours) else None,
             "name": names[i] if i < len(names) else "",
             "vendor": vendors[i] if i < len(vendors) else "",
             "orca_id": ids[i] if i < len(ids) else ""}
            for i, kind in enumerate(types[-1].split(';'))]


def _split(found):
    """The last `; key = a;b` line of a file as ["a", "b"]."""
    return [v.strip().strip('"') for v in found[-1].split(';')] if found else []


def brand_key(value):
    """Brand as compared: "Bambu Lab" and "Bambulab" are one."""
    return "".join(c for c in str(value or "").casefold() if c.isalnum())


def ready_slots():
    """[(tool, material, [r, g, b], brand, OrcaSlicer filament_id)] for every
    ACE slot that could feed now; material "" when the spool's is not known."""
    first = get_tool_offset(0)
    slots = []
    for tool in range(first, first + len(ACE_INSTANCES) * SLOTS_PER_ACE):
        if unusable_tools([tool]):
            continue
        instance_num = get_instance_from_tool(tool)
        inventory = ACE_INSTANCES[instance_num].inventory[get_local_slot(tool, instance_num)]
        material = str(inventory.get("material") or "").strip()
        slots.append((tool, "" if material.lower() == "unknown" else material, inventory.get("color"),
                      inventory.get("brand") or "", inventory.get("orca_filament_id") or ""))
    return slots


def color_distance(a, b):
    if not a or not b:
        return 3 * 255 ** 2
    return sum((x - y) ** 2 for x, y in zip(a, b))


def auto_map(used, filaments, slots, rank=None):
    """K2 OpenHost's rule: each used tool goes to the slot with its material
    (case ignored) and the closest colour; on a tie the spool of the sliced
    OrcaSlicer preset, then of the sliced brand, then the first in the runout
    order (`rank`: {slot tool: position}, emptiest spool first), then the lowest slot.
    Returns ({tool: slot tool}, [tools with no slot of their material])."""
    rank = rank or {}
    mapping, missing = {}, []
    for tool in used:
        if tool >= len(filaments):
            continue    # no slicer data for it: printed as sliced
        wanted = filaments[tool]
        same = [s for s in slots if s[1] and s[1].upper() == wanted["type"].upper()]
        if not same:
            missing.append(tool)
            continue
        mapping[tool] = min(same, key=lambda s: (color_distance(wanted["color"], s[2]),
                                                 _other_filament(wanted, s),
                                                 rank.get(s[0], len(rank)), s[0]))[0]
    return mapping, missing


def _other_filament(wanted, slot):
    """0 the sliced OrcaSlicer preset, 1 the sliced brand, 2 another spool."""
    brand, orca_id = (slot[3], slot[4]) if len(slot) > 4 else ("", "")
    if orca_id and orca_id == wanted.get("orca_id"):
        return 0
    if brand_key(brand) and brand_key(brand) == brand_key(wanted.get("vendor")):
        return 1
    return 2


def wrong_slots(used, filaments, mapping, slots):
    """{tool: reason} per used tool whose slot (after `mapping`) cannot feed
    or holds another material than sliced; a spool of unknown material passes."""
    by_tool = {s[0]: s for s in slots}
    problems = {}
    for tool in used:
        target = mapping.get(tool, tool)
        sliced = filaments[tool]["type"] if tool < len(filaments) else ""
        slot = by_tool.get(target)
        if slot is None:
            problems[tool] = f"T{tool} {sliced} -> slot {target + 1} not ready"
        elif sliced and slot[1] and slot[1].upper() != sliced.upper():
            problems[tool] = f"T{tool} {sliced} -> slot {target + 1} holds {slot[1]}"
    return problems


def plan(used, filaments, slots, chosen=None, rank=None):
    """The slot of each used tool and why: the one rule of the start macro
    (ACE_AUTO_TOOL_MAP) and of the preview (ACE_PRINT_INFO). `chosen` is the
    map picked for the file (slicer, Mainsail, Printbuddy) or None. A chosen
    slot that cannot feed or holds another material is replaced by the
    automatic one. Returns (mapping, rows, problems): rows describe each tool,
    problems is {tool: reason} for the tools still without a right slot."""
    mapping = dict(chosen or {})
    redo = wrong_slots(used, filaments, mapping, slots) if chosen is not None else dict.fromkeys(used)
    auto = {}
    if filaments and redo:
        auto, _ = auto_map(sorted(redo), filaments, slots, rank)
        mapping.update(auto)
    problems = wrong_slots(used, filaments, mapping, slots)
    by_tool = {s[0]: s for s in slots}
    rows = []
    for tool in used:
        sliced = filaments[tool] if tool < len(filaments) else {}
        slot = mapping.get(tool, tool)
        held = by_tool.get(slot)
        if tool in problems:
            source = "blocked"
        elif tool in auto:
            source = "replaced" if chosen is not None else "auto"
        else:
            source = "chosen" if chosen is not None else "as_sliced"
        rows.append({
            "tool": tool, "material": sliced.get("type", ""), "name": sliced.get("name", ""),
            "color": rgb_to_hex(sliced.get("color")), "slot": slot,
            "slot_material": held[1] if held else "", "slot_color": rgb_to_hex(held[2]) if held else "",
            "source": source,
            "reason": problems.get(tool) or (redo.get(tool) if source == "replaced" else None),
            "color_differs": bool(held and sliced.get("color") and held[2]
                                  and color_distance(sliced["color"], held[2]) > COLOR_WARN_DISTANCE),
        })
    return mapping, rows, problems


def external_plan(used, filaments, spool):
    """ACE off: every tool prints from the external spool (K2-OpenHost's slot
    after the last box slot). Tools needing another material or colour than
    the first one cannot; a known spool material must match the file.
    `spool` is ace.external_spool. Returns (rows, problems) like plan()."""
    material = str(spool.get("material") or "").strip()
    if material.lower() == "unknown":
        material = ""
    color = spool.get("color") if spool.get("status") == "ready" else None
    first = filaments[used[0]] if used and used[0] < len(filaments) else {}
    problems = {}
    rows = []
    for tool in used:
        sliced = filaments[tool] if tool < len(filaments) else {}
        if sliced and first and (sliced["type"].upper() != first["type"].upper()
                                 or (sliced.get("color") or None) != (first.get("color") or None)):
            problems[tool] = (f"T{tool} {sliced['type']} needs another spool:"
                              " with the ACE off only the external spool feeds")
        elif sliced.get("type") and material and sliced["type"].upper() != material.upper():
            problems[tool] = f"T{tool} {sliced['type']} -> external spool holds {material}"
        rows.append({
            "tool": tool, "material": sliced.get("type", ""), "name": sliced.get("name", ""),
            "color": rgb_to_hex(sliced.get("color")), "slot": spool.get("tool", -1),
            "slot_material": material, "slot_color": rgb_to_hex(color),
            "source": "blocked" if tool in problems else "external",
            "reason": problems.get(tool),
            "color_differs": bool(color and sliced.get("color")
                                  and color_distance(sliced["color"], color) > COLOR_WARN_DISTANCE),
        })
    return rows, problems


def print_metadata(path):
    """K2-OpenHost (box_gcode): what the file says for tool changes.
    matrix: Orca's flush_volumes_matrix (mm3, square, by file tool) times
    flush_multiplier, or None. pressure_advance: {file tool: value} for the
    filaments whose profile enables pressure advance (Orca then sends
    SET_PRESSURE_ADVANCE itself, so the file's value wins over the library)."""
    text = _tail(path)
    volumes = _numbers(FLUSH_MATRIX, text) or []
    size = math.isqrt(len(volumes))
    multiplier = (_numbers(FLUSH_MULTIPLIER, text) or [1.])[0]
    matrix = ([[v * multiplier for v in volumes[i * size:(i + 1) * size]] for i in range(size)]
              if size and size * size == len(volumes) else None)
    enabled = _numbers(PA_ENABLED, text) or []
    values = _numbers(PA_VALUES, text) or []
    pressure_advance = {tool: values[tool] for tool, on in enumerate(enabled)
                        if on and tool < len(values)}
    return {"matrix": matrix, "pressure_advance": pressure_advance}


def purge_mm(matrix, source, target, diameter=1.75):
    """Purge length of a T<source> -> T<target> change (file tools) from the
    flush matrix; None when the matrix does not cover it."""
    if (matrix is None or source is None or target is None or source < 0 or target < 0
            or source == target or source >= len(matrix) or target >= len(matrix[source])):
        return None
    return matrix[source][target] / (math.pi * (diameter / 2.) ** 2)


def file_tool_map(path):
    """{tool: slot} the Orca plugin wrote at the top of the file
    ("; ACE_TOOL_MAP = 0:4,1:2"), or None."""
    with open(path, 'rb') as handle:
        head = handle.read(HEAD_BYTES).decode('utf-8', 'replace')
    found = FILE_TOOL_MAP.search(head)
    if not found:
        return None
    try:
        return parse_map_string(found.group(1)) or None
    except ValueError:
        return None
