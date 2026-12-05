# /// script
# requires-python = ">=3.12"
#
# [tool.orcaslicer.plugin]
# name = "ACE Pro Slots"
# description = "Anycubic ACE Pro on Klipper (acepro-any-klipper driver): the ACE slots in a panel beside the 3D view, each filament matched to a spool by material and colour, the choice written into the G-code, filament Sync with each slot's exact preset, and the print dialog's slot choice sent with the print."
# author = "MzTechnology97"
# version = "1.2.0"
# ///
"""ACE Pro Slots - OrcaSlicer 2.5 plugin for the ACE Pro on Klipper.

Three capabilities, all talking to Moonraker (the printer preset's print host):

* "ACE Pro Slots" (printer agent). Select it as the printer preset's Printer
  Agent. Every ACE slot is published as a tray with the OrcaSlicer filament id
  the driver keeps for it, so filament Sync picks the slot's own preset. With
  OrcaSlicer's "Use printer agents" option on, the print dialog's slot choice
  is sent as ACE_SET_TOOL_MAP before the print starts.
* "ACE Pro slots panel" (script). A panel beside the 3D view with the ACE
  units and their spools: click a filament, then the spool it prints from.
  "Propose" matches every filament by material, then the closest colour. It
  opens by itself for printers using this agent, and hides for the others.
  Its "Runout" section switches the swap to an identical spool on or off
  and sets the order identical spools are used in (like K2-OpenHost).
* "ACE Pro slot map" (slicing pipeline). Writes the panel's choice near the
  top of the exported G-code as "; ACE_TOOL_MAP = 0:3,1:2" (file tool : ACE
  tool). Add it once in Process > Others > Slicing Pipeline Plugin (advanced
  mode). At print start the driver (ACE_AUTO_TOOL_MAP) uses that choice
  unless a slot cannot feed or holds another material: then it picks the
  right slot itself, or stops before heating when there is none.

Purge lengths (OrcaSlicer's flush volumes) and pressure advance travel in the
G-code itself: the driver reads them, so this plugin has no purge settings.
"""

import http.client
import json
import os
import ssl
import sys
import threading
import time
import uuid

try:
    import orca
except ImportError:  # unit tests
    orca = None

VERSION = "1.2.0"
AGENT_ID = "ace_pro_slots"
AGENT_NAME = "ACE Pro Slots"
PANEL_NAME = "ACE Pro slots panel"
GCODE_MAP_NAME = "ACE Pro slot map"
MAP_KEY = "ACE_TOOL_MAP"
SLOTS_PER_ACE = 4
# What OrcaSlicer itself puts in an empty API key field.
PLACEHOLDER_KEYS = ("", "88888888")
FOOTER_BYTES = 1024 * 1024
HEAD_LINES = 50

LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ace_pro_slots.log")


def log(msg, *args):
    line = "%s [ace-pro-slots] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg % args if args else msg)
    print(line, file=sys.stderr, flush=True)
    if orca is None:
        return
    try:  # OrcaSlicer drops plugin stderr; the plugin folder is writable
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 512 * 1024:
            os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Pure functions (no OrcaSlicer, no network): unit tested
# ---------------------------------------------------------------------------

def hex_color(value):
    """[r, g, b], '#rrggbb' or 'rrggbbaa' -> '#RRGGBB'; '' when unknown."""
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        try:
            return "#%02X%02X%02X" % tuple(max(0, min(255, int(c))) for c in value[:3])
        except (TypeError, ValueError):
            return ""
    text = str(value or "").strip().lstrip("#")
    if len(text) in (6, 8) and all(c in "0123456789abcdefABCDEF" for c in text):
        return "#" + text[:6].upper()
    return ""


def _rgb(color):
    text = hex_color(color)
    return tuple(int(text[i:i + 2], 16) for i in (1, 3, 5)) if text else None


def color_distance(a, b):
    ra, rb = _rgb(a), _rgb(b)
    if ra is None or rb is None:
        return 3 * 255 ** 2
    return sum((x - y) ** 2 for x, y in zip(ra, rb))


# the driver's threshold for its "colour differs" note
COLOR_WARN = 3 * 48 ** 2


def config_list(value):
    """An OrcaSlicer list option ('"A";"B"', '#FF0000;#00FF00' or a list) -> [str]."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip().strip('"') for v in value]
    return [part.strip().strip('"') for part in str(value).split(";")]


def config_text(value):
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    return str(value or "").strip().strip('"')


def parse_host(print_host, port=""):
    """(host, port, use_ssl) from a print host such as 'http://10.0.0.5:7125/'."""
    text = config_text(print_host)
    use_ssl = text.lower().startswith("https://")
    for prefix in ("http://", "https://"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):]
    text = text.split("/", 1)[0]
    host, sep, inline_port = text.rpartition(":")
    if not sep or not inline_port.isdigit():
        host, inline_port = text, ""
    return host, inline_port or config_text(port), use_ssl


def ace_units(status):
    """The ACE units of a Moonraker query (objects 'ace' and 'ace_instance_<n>').

    [{"unit": 0, "connected": bool, "temp": °C or None, "drying": bool,
      "slots": [{"tool", "unit", "local", "ready", "material", "color",
                 "name", "orca_filament_id", "temp", "remaining"}]}]
    remaining: percent of filament left (driver's ace.spool_remaining) or None.
    """
    units = []
    left = (status.get("ace") or {}).get("spool_remaining") or {}
    n = 0
    while ("ace_instance_%d" % n) in status:
        inst = status["ace_instance_%d" % n] or {}
        dryer = inst.get("dryer_status") or {}
        slots = []
        for local, slot in enumerate((inst.get("slots") or [])[:SLOTS_PER_ACE]):
            slot = slot or {}
            material = str(slot.get("material") or "").strip()
            slots.append({
                "tool": slot.get("tool", n * SLOTS_PER_ACE + local),
                "unit": n, "local": local,
                "ready": slot.get("status") == "ready",
                "material": "" if material.lower() == "unknown" else material,
                "color": hex_color(slot.get("color")),
                "name": str(slot.get("name") or slot.get("custom_name") or "").strip(),
                "orca_filament_id": str(slot.get("orca_filament_id") or "").strip(),
                "temp": slot.get("temp") if isinstance(slot.get("temp"), (int, float)) else None,
            })
            pct = (left.get(str(slots[-1]["tool"])) or {}).get("percent")
            slots[-1]["remaining"] = pct if isinstance(pct, (int, float)) else None
        units.append({
            "unit": n,
            "connected": inst.get("connection_state", "connected") == "connected",
            "temp": inst.get("temp") if isinstance(inst.get("temp"), (int, float)) else None,
            "drying": dryer.get("status") == "drying",
            "slots": slots,
        })
        n += 1
    return units


def external_slot(status):
    """The spool fed straight to the toolhead with the ACE off, or None."""
    ext = (status.get("ace") or {}).get("external_spool") or {}
    if not isinstance(ext.get("tool"), int):
        return None
    material = str(ext.get("material") or "").strip()
    return {"tool": ext["tool"], "unit": -1, "local": 0, "ready": ext.get("status") == "ready",
            "material": material, "color": hex_color(ext.get("color")),
            "name": str(ext.get("name") or ext.get("custom_name") or "").strip(),
            "orca_filament_id": str(ext.get("orca_filament_id") or "").strip(), "temp": ext.get("temp")}


def propose_map(filaments, slots):
    """{file tool: ACE tool}: a ready slot with the same material (variants
    such as PETG-CF are other materials), then the closest colour, then the
    lowest slot. A filament without such a slot gets nothing."""
    ready = [s for s in slots if s["ready"] and s["material"]]
    mapping = {}
    for tool, fil in enumerate(filaments):
        material = str(fil.get("type") or "").strip().upper()
        same = [s for s in ready if s["material"].upper() == material]
        if same:
            best = min(same, key=lambda s: (color_distance(fil.get("color"), s["color"]), s["tool"]))
            mapping[tool] = best["tool"]
    return mapping


def check_map(filaments, mapping, slots):
    """{file tool: 'ok' | 'color' | 'material' | 'not_ready' | 'auto'} for the panel."""
    by_tool = {s["tool"]: s for s in slots}
    result = {}
    for tool, fil in enumerate(filaments):
        slot = by_tool.get(mapping.get(tool))
        if slot is None:
            result[tool] = "auto"
        elif not slot["ready"]:
            result[tool] = "not_ready"
        elif slot["material"] and slot["material"].upper() != str(fil.get("type") or "").strip().upper():
            result[tool] = "material"
        elif color_distance(fil.get("color"), slot["color"]) > COLOR_WARN:
            result[tool] = "color"
        else:
            result[tool] = "ok"
    return result


def used_tools(path):
    """File tools with filament used > 0, from OrcaSlicer's summary at the end."""
    with open(path, "rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        handle.seek(max(0, size - FOOTER_BYTES))
        tail = handle.read().decode("utf-8", "replace")
    for line in reversed(tail.splitlines()):
        text = line.lstrip("; \t")
        if text.startswith("filament used [mm]") and "=" in text:
            try:
                return [t for t, v in enumerate(text.split("=", 1)[1].split(",")) if float(v) > 0]
            except ValueError:
                return []
    return []


def map_line(mapping, tools):
    """'; ACE_TOOL_MAP = 0:3,1:2\\n' when every used tool has a slot, else None."""
    if not tools or any(t not in mapping for t in tools):
        return None
    return "; %s = %s\n" % (MAP_KEY, ",".join("%d:%d" % (t, mapping[t]) for t in tools))


def write_map_line(path, line):
    """Put line after the G-code's first line, replacing an older ACE_TOOL_MAP
    line (the post-process step can run twice on one export). Streams the file."""
    marker = MAP_KEY.encode()
    tmp = path + ".ace-tmp"
    with open(path, "rb") as src, open(tmp, "wb") as dst:
        dst.write(src.readline())
        dst.write(line.encode("utf-8"))
        for _ in range(HEAD_LINES):
            head = src.readline()
            if not head:
                break
            if marker not in head:
                dst.write(head)
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            dst.write(chunk)
    os.replace(tmp, path)


def print_dialog_map(ams_mapping, ams_mapping2, tray_to_tool):
    """{file tool: ACE tool} from the print dialog. ams_mapping has one tray per
    project filament (ams_id * 4 + tray, -1 = unused), ams_mapping2 the same as
    {"ams_id", "slot_id"}; trays that are not ACE slots are dropped."""
    mapping = {}
    try:
        flat = json.loads(ams_mapping) if ams_mapping else []
    except (TypeError, ValueError):
        flat = []
    for tool, tray in enumerate(flat if isinstance(flat, list) else []):
        if isinstance(tray, int) and tray in tray_to_tool:
            mapping[tool] = tray_to_tool[tray]
    if mapping:
        return mapping
    try:
        pairs = json.loads(ams_mapping2) if ams_mapping2 else []
    except (TypeError, ValueError):
        pairs = []
    for tool, pair in enumerate(pairs if isinstance(pairs, list) else []):
        if isinstance(pair, dict):
            try:
                tray = int(pair.get("ams_id")) * SLOTS_PER_ACE + int(pair.get("slot_id"))
            except (TypeError, ValueError):
                continue
            if tray in tray_to_tool:
                mapping[tool] = tray_to_tool[tray]
    return mapping


def build_ams(units):
    """The 'ams' block of a status message: one 4-tray unit per ACE, tray
    index unit * 4 + slot. Empty or unknown slots are placeholders."""
    out, ams_bits, tray_bits = [], 0, 0
    for unit in units:
        ams_bits |= 1 << unit["unit"]
        trays = []
        for slot in unit["slots"]:
            tray = {"id": str(slot["local"]), "tag_uid": "0000000000000000"}
            if slot["ready"] and slot["material"]:
                tray_bits |= 1 << (unit["unit"] * SLOTS_PER_ACE + slot["local"])
                tray.update({
                    # no preset has the ACE_ id: OrcaSlicer falls back to "Generic <material>"
                    "tray_info_idx": slot["orca_filament_id"] or "ACE_" + slot["material"].upper(),
                    "tray_type": slot["material"],
                    "tray_color": (slot["color"].lstrip("#") or "000000") + "FF",
                    "tray_sub_brands": slot["name"] or slot["material"],
                })
                if slot.get("remaining") is not None:
                    tray["remain"] = int(round(slot["remaining"]))
                if slot["temp"]:
                    tray["nozzle_temp_min"] = tray["nozzle_temp_max"] = str(int(slot["temp"]))
            else:
                tray.update({"tray_info_idx": "", "tray_type": "", "tray_color": "00000000",
                             "tray_slot_placeholder": "1"})
            trays.append(tray)
        out.append({"id": str(unit["unit"]), "info": "0002", "tray": trays})
    return {"ams": out, "ams_exist_bits": "%X" % ams_bits, "tray_exist_bits": "%X" % tray_bits}


def status_message(status, ams=None, sequence=0):
    """A push_status message for OrcaSlicer's Device tab from a Moonraker query."""
    stats = status.get("print_stats") or {}
    state = stats.get("state") or ""
    msg = {
        "command": "push_status", "msg": 0, "sequence_id": str(sequence),
        "gcode_state": {"printing": "RUNNING", "paused": "PAUSE", "complete": "FINISH",
                        "cancelled": "FINISH", "error": "FAILED"}.get(state, "IDLE"),
        "mc_print_stage": {"printing": 1, "paused": 2, "complete": 3, "error": 4}.get(state, 0),
        "mc_print_error_code": 0, "print_error": 0, "sdcard": True, "support_send_to_sd": True,
    }
    for key, name in (("extruder", "nozzle"), ("heater_bed", "bed")):
        heater = status.get(key) or {}
        if isinstance(heater.get("temperature"), (int, float)):
            msg[name + "_temper"] = float(heater["temperature"])
        if isinstance(heater.get("target"), (int, float)):
            msg[name + "_target_temper"] = float(heater["target"])
    if stats.get("filename"):
        msg["subtask_name"] = msg["gcode_file"] = stats["filename"]
    progress = (status.get("virtual_sdcard") or {}).get("progress")
    if isinstance(progress, (int, float)):
        msg["mc_percent"] = max(0, min(100, int(progress * 100 + 0.5)))
    if ams is not None:
        msg["ams"] = ams
    return {"print": msg, "t_utc": int(time.time() * 1000)}


def merged_runout_order(current, group, manual=True):
    """The driver's single runout order after reordering one group of
    identical spools. The driver uses a manual order only for a group whose
    spools are all in it, so the group is taken out and, for a manual order,
    appended in its new sequence; without manual it goes back to slot order."""
    group = [int(t) for t in group]
    rest = [int(t) for t in current or [] if int(t) not in group]
    return rest + group if manual else rest


def runout_order_script(order):
    return "ACE_SET_RUNOUT_ORDER ORDER=" + (",".join(str(t) for t in order) if order else "AUTO")


def safe_filename(name):
    base = os.path.basename(str(name or "").replace("\\", "/")) or "print.gcode"
    base = "".join(c if c.isalnum() or c in " ._-()+@" else "_" for c in base).strip()
    return base if base.lower().endswith(".gcode") else base + ".gcode"


def gcode_quote(text):
    return '"%s"' % str(text).replace('"', "'")


# ---------------------------------------------------------------------------
# Moonraker
# ---------------------------------------------------------------------------

class Moonraker:
    def __init__(self, host, port="", api_key="", use_ssl=False):
        self.host = host
        self.port = int(port) if str(port or "").isdigit() else (443 if use_ssl else 80)
        self.api_key = "" if api_key in PLACEHOLDER_KEYS else api_key
        self.use_ssl = use_ssl

    def _conn(self, timeout):
        if self.use_ssl:
            return http.client.HTTPSConnection(self.host, self.port, timeout=timeout,
                                               context=ssl.create_default_context())
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    def _headers(self, extra=None):
        headers = dict(extra or {})
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        return headers

    def request(self, method, path, body=None, timeout=8.0):
        conn = self._conn(timeout)
        try:
            data = None if body is None else json.dumps(body).encode()
            conn.request(method, path, body=data,
                         headers=self._headers({"Content-Type": "application/json"} if data else None))
            resp = conn.getresponse()
            raw = resp.read()
        finally:
            conn.close()
        try:
            payload = json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except ValueError:
            payload = {}
        if resp.status != 200:
            err = payload.get("error") if isinstance(payload, dict) else None
            raise RuntimeError((err or {}).get("message") if isinstance(err, dict) else "HTTP %d" % resp.status)
        return payload.get("result", payload) if isinstance(payload, dict) else payload

    def query(self, objects):
        """objects: {name: "field,field" or None}."""
        qs = "&".join(n if f is None else "%s=%s" % (n, f) for n, f in objects.items())
        return self.request("GET", "/printer/objects/query?" + qs.replace(" ", "%20"), timeout=5.0).get("status", {})

    def ace_status(self, extra=None):
        """'ace' plus every 'ace_instance_<n>' (and extra objects) in two queries."""
        first = dict(extra or {})
        first["ace"] = ("ace_instances,ace_pro_enabled,external_spool,current_index,"
                        "endless_spool_enabled,runout_groups,runout_order,spool_remaining")
        status = self.query(first)
        count = int((status.get("ace") or {}).get("ace_instances") or 0)
        if count:
            status.update(self.query({"ace_instance_%d" % n: "slots,temp,dryer_status,connection_state"
                                      for n in range(count)}))
        return status

    def gcode(self, script, timeout=60.0):
        return self.request("POST", "/printer/gcode/script", {"script": script}, timeout=timeout)

    def upload(self, path, filename, progress=None, cancelled=None):
        boundary = "----acepro" + uuid.uuid4().hex
        head = ("--%s\r\nContent-Disposition: form-data; name=\"root\"\r\n\r\ngcodes\r\n"
                "--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
                "Content-Type: application/octet-stream\r\n\r\n" % (boundary, boundary, filename)).encode()
        tail = ("\r\n--%s--\r\n" % boundary).encode()
        size = os.path.getsize(path)
        conn = self._conn(300.0)
        try:
            conn.putrequest("POST", "/server/files/upload")
            for key, value in self._headers({"Content-Type": "multipart/form-data; boundary=" + boundary,
                                             "Content-Length": str(len(head) + size + len(tail))}).items():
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


def client_for(printer):
    """A Moonraker client for a printer preset, or None without a print host."""
    host, port, use_ssl = parse_host(printer.config_value("print_host"), printer.config_value("printhost_port"))
    if not host:
        return None
    return Moonraker(host, port, config_text(printer.config_value("printhost_apikey")), use_ssl)


def is_our_printer(printer):
    try:
        return config_text(printer.config_value("printer_agent")) == AGENT_ID
    except Exception:
        return False


# The panel's choice, read by the G-code step (another thread):
# {"printer": preset name, "filaments": [preset names], "map": {file tool: ACE tool}}
_choice_lock = threading.Lock()
_choice = {}


def store_choice(printer, filaments, mapping):
    with _choice_lock:
        _choice.clear()
        _choice.update({"printer": printer, "filaments": list(filaments),
                        "map": {int(t): int(s) for t, s in mapping.items()}})


def stored_choice():
    with _choice_lock:
        return {"printer": _choice.get("printer"), "filaments": list(_choice.get("filaments") or []),
                "map": dict(_choice.get("map") or {})}


def map_for_export(gcode_path, printer, filament_names):
    """The ACE_TOOL_MAP line for an export and a note for the log."""
    choice = stored_choice()
    if not choice["map"]:
        return None, "no slot chosen: the printer picks the slots"
    if choice["printer"] != printer or choice["filaments"] != list(filament_names):
        return None, "the panel's choice is for another printer or filament list"
    tools = used_tools(gcode_path)
    line = map_line(choice["map"], tools)
    if line is None:
        missing = [t for t in tools if t not in choice["map"]]
        return None, "no slot for %s: the printer picks the slots" % ", ".join("T%d" % (t + 1) for t in missing)
    return line, line.strip()


# ---------------------------------------------------------------------------
# OrcaSlicer capabilities
# ---------------------------------------------------------------------------

# Network status codes (slic3r/Utils/bambu_networking.hpp) and print stages.
OK, ERR_HANDLE, ERR_NO_FILE, ERR_CANCELED, ERR_UPLOAD, ERR_START = 0, -1, -14, -18, -4020, -4030
STAGE_CREATE, STAGE_UPLOAD, STAGE_SENDING, STAGE_FINISHED, STAGE_ERROR = 0, 1, 3, 6, 7

_AgentBase = orca.printer_agent.PrinterAgentBase if orca is not None else object
_ScriptBase = orca.script.ScriptPluginCapabilityBase if orca is not None else object
_SlicingBase = orca.slicing.SlicingPipelineCapabilityBase if orca is not None else object


def _safe(fn, *args):
    if fn is None:
        return None
    try:
        return fn(*args)
    except Exception as exc:  # a host callback must never stop the agent thread
        log("callback failed: %s", exc)
        return None


class AceProAgent(_AgentBase):
    """Printer agent: keeps OrcaSlicer's device view and filament Sync in step
    with the ACE slots, and starts prints with the print dialog's slot choice."""

    def __init__(self):
        super().__init__()
        self._lock = threading.RLock()
        self._cb = {}
        self._client = None
        self._dev_id = ""
        self._name = ""
        self._selected = ""
        self._gen = 0
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._units = []
        self._last_ams = None
        self._last_push = 0.0
        self._seq = 0

    def get_name(self):
        return AGENT_NAME

    def get_default_config(self):
        return {"poll_interval_s": 3.0}

    def get_agent_info(self):
        return orca.printer_agent.AgentInfo(AGENT_ID, AGENT_NAME, VERSION,
                                            "ACE Pro on Klipper: slot sync and mapped print start")

    def get_filament_sync_mode(self):
        return orca.printer_agent.FilamentSyncMode.Subscription

    def get_camera_stream_mode(self):
        return orca.printer_agent.CameraStreamMode.None_

    # host callbacks: stored, called from the poll thread
    def _keep(self, name, fn):
        with self._lock:
            self._cb[name] = fn
        return OK

    def set_server_callback(self, fn): return self._keep("server", fn)
    def set_on_ssdp_msg_fn(self, fn): return self._keep("ssdp", fn)
    def set_on_printer_connected_fn(self, fn): return self._keep("connected", fn)
    def set_on_subscribe_failure_fn(self, fn): return self._keep("subscribe_failure", fn)
    def set_on_message_fn(self, fn): return self._keep("message", fn)
    def set_on_user_message_fn(self, fn): return self._keep("user_message", fn)
    def set_on_local_connect_fn(self, fn): return self._keep("local_connect", fn)
    def set_on_local_message_fn(self, fn): return self._keep("local_message", fn)
    def set_queue_on_main_fn(self, fn): return self._keep("queue_on_main", fn)

    def _send(self, payload):
        with self._lock:
            dev_id, fn = self._dev_id, self._cb.get("local_message") or self._cb.get("message")
        if dev_id:
            _safe(fn, dev_id, json.dumps(payload))

    def _interval(self):
        try:
            return max(1.0, float(json.loads(self.get_config()).get("poll_interval_s", 3.0)))
        except Exception:
            return 3.0

    def connect_printer(self, params):
        if not params.dev_id or not params.host:
            return ERR_HANDLE
        self.disconnect_printer()
        with self._lock:
            self._gen += 1
            self._dev_id = self._name = params.dev_id
            self._client = Moonraker(params.host, params.port, params.password, bool(params.use_ssl))
            self._last_ams = None
            self._stop, self._wake = threading.Event(), threading.Event()
            threading.Thread(target=self._run, args=(self._gen, self._stop), daemon=True,
                             name="ace-pro-agent").start()
        return OK

    def disconnect_printer(self):
        with self._lock:
            self._gen += 1
            self._stop.set()
            self._wake.set()
        return OK

    def _hello(self):
        """True once Moonraker answers. The first try can be refused while
        OrcaSlicer asks the user to allow the plugin's network access."""
        try:
            info = self._client.request("GET", "/server/info", timeout=5.0)
        except Exception as exc:
            log("Moonraker not reachable: %s", exc)
            return False
        with self._lock:
            self._name = info.get("machine_name") or info.get("hostname") or self._dev_id
            local_fn, conn_fn, dev_id = self._cb.get("local_connect"), self._cb.get("connected"), self._dev_id
        _safe(local_fn, 0, dev_id, "0")
        _safe(conn_fn, dev_id)
        self._send({"info": {"command": "get_version", "result": "success",
                             "module": [{"name": "ota", "sw_ver": VERSION, "product_name": "ACE Pro"}]}})
        return True

    def _run(self, gen, stop):
        connected = False
        while not stop.is_set() and gen == self._gen:
            connected = connected or self._hello()
            if connected:
                self._poll(False)
            self._wake.wait(self._interval())
            self._wake.clear()

    def _poll(self, force):
        client = self._client
        if client is None:
            return
        try:
            status = client.ace_status({"print_stats": None, "virtual_sdcard": "progress",
                                        "extruder": "temperature,target", "heater_bed": "temperature,target"})
        except Exception as exc:
            log("status query failed: %s", exc)
            return
        units = ace_units(status)
        ams = build_ams(units)
        now = time.monotonic()
        with self._lock:
            self._units = units
            push = force or ams != self._last_ams or now - self._last_push > 30.0
            if push:
                self._last_ams, self._last_push = ams, now
            self._seq += 1
            seq = self._seq
        self._send(status_message(status, ams if push else None, seq))

    def start_discovery(self, start, sending):
        if start:
            with self._lock:
                fn, dev_id, name = self._cb.get("ssdp"), self._dev_id, self._name
            if fn is not None and dev_id:
                _safe(fn, json.dumps({"dev_name": name or dev_id, "dev_id": dev_id, "dev_ip": dev_id,
                                      "dev_type": "ACE Pro", "dev_signal": "0", "connect_type": "lan",
                                      "bind_state": "free", "sec_link": "secure", "ssdp_version": "v1"}))
                with self._lock:
                    self._selected = self._selected or dev_id
        return True

    def bind_detect(self, dev_ip, sec_link, detect):
        with self._lock:
            detect.dev_id = self._dev_id or dev_ip
            detect.dev_name = self._name or dev_ip
        detect.model_id, detect.version = "", VERSION
        detect.connect_type, detect.bind_state = "lan", "free"
        return OK

    def get_user_selected_machine(self):
        with self._lock:
            return self._selected

    def set_user_selected_machine(self, dev_id):
        with self._lock:
            self._selected = dev_id
        return OK

    def send_message(self, dev_id, json_str, qos, flag):
        return self._command(json_str)

    def send_message_to_printer(self, dev_id, json_str, qos, flag):
        return self._command(json_str)

    def _command(self, json_str):
        """Device tab commands: refresh, pause/resume/stop, G-code lines."""
        try:
            req = (json.loads(json_str) or {}).get("print") or {}
        except ValueError:
            return ERR_HANDLE
        cmd, client = req.get("command"), self._client
        if client is None:
            return OK
        script = {"pause": "PAUSE", "resume": "RESUME", "stop": "CANCEL_PRINT"}.get(cmd)
        if cmd == "gcode_line" and isinstance(req.get("param"), str):
            script = req["param"]
        if cmd in ("pushall", "push_all"):
            with self._lock:
                self._last_ams = None
            self._wake.set()
        elif script:
            threading.Thread(target=lambda: _safe(client.gcode, script), daemon=True).start()
        return OK

    def fetch_filament_info(self, dev_id, sync_mode):
        self._poll(True)
        return True

    def _upload(self, params, update_fn, cancel_fn):
        path = params.dst_file or params.filename
        if not path or not os.path.isfile(path):
            return None, ERR_NO_FILE
        name = safe_filename(path if path.lower().endswith(".gcode") else (params.task_name or path))
        _safe(update_fn, STAGE_UPLOAD, 0, "Uploading G-code...")
        try:
            done = self._client.upload(path, name, cancelled=cancel_fn,
                                       progress=lambda p: _safe(update_fn, STAGE_UPLOAD, p, "Uploading G-code..."))
        except Exception as exc:
            log("upload failed: %s", exc)
            _safe(update_fn, STAGE_ERROR, 0, "Upload failed: %s" % exc)
            return None, ERR_UPLOAD
        return (name, OK) if done else (None, ERR_CANCELED)

    def start_local_print(self, params, update_fn, cancel_fn):
        if self._client is None:
            return ERR_HANDLE
        _safe(update_fn, STAGE_CREATE, 0, "Preparing...")
        name, code = self._upload(params, update_fn, cancel_fn)
        if code != OK:
            return code
        with self._lock:
            trays = {u["unit"] * SLOTS_PER_ACE + s["local"]: s["tool"] for u in self._units for s in u["slots"]}
        mapping = print_dialog_map(params.ams_mapping, params.ams_mapping2, trays) if params.task_use_ams else {}
        _safe(update_fn, STAGE_SENDING, 0, "Starting print...")
        try:
            if mapping:  # newest choice: wins over the file's ACE_TOOL_MAP line
                pairs = ",".join("%d:%d" % kv for kv in sorted(mapping.items()))
                self._client.gcode("ACE_SET_TOOL_MAP MAP=%s FILE=%s" % (pairs, gcode_quote(name)))
            self._client.request("POST", "/printer/print/start", {"filename": name})
        except Exception as exc:
            log("print start failed: %s", exc)
            _safe(update_fn, STAGE_ERROR, 0, "Print start failed: %s" % exc)
            return ERR_START
        log("started %s with %s", name, mapping or "the printer's slot choice")
        _safe(update_fn, STAGE_FINISHED, 100, "Print started")
        return OK

    def start_local_print_with_record(self, params, update_fn, cancel_fn, wait_fn):
        return self.start_local_print(params, update_fn, cancel_fn)

    def start_print(self, params, update_fn, cancel_fn, wait_fn):
        return self.start_local_print(params, update_fn, cancel_fn)

    def start_sdcard_print(self, params, update_fn, cancel_fn):
        return self.start_local_print(params, update_fn, cancel_fn)

    def start_send_gcode_to_sdcard(self, params, update_fn, cancel_fn, wait_fn):
        if self._client is None:
            return ERR_HANDLE
        name, code = self._upload(params, update_fn, cancel_fn)
        if code == OK:
            _safe(update_fn, STAGE_FINISHED, 100, "File uploaded: %s" % name)
        return code


TEXT = {
    "en": {"title": "ACE Pro slots", "refresh": "Refresh", "propose": "Propose",
           "pick": "Click a filament, then the spool it prints from.",
           "auto": "printer picks", "empty": "empty", "unit": "ACE", "external": "External spool",
           "ace_off": "ACE off: every filament prints from the external spool.",
           "drying": "drying", "offline": "offline", "in_use": "in use",
           "ok": "", "color": "colour differs", "material": "other material: the printer picks another slot",
           "not_ready": "slot not ready: the printer picks another slot",
           "no_host": "Set the Moonraker address (print host) in the printer preset.",
           "no_pipeline": "The choice is not written into the G-code: add \"" + GCODE_MAP_NAME +
                          "\" in Process > Others > Slicing Pipeline Plugin and save the process preset.",
           "chosen": "chosen", "runout": "Runout", "left": "left (Klipper estimate)",
           "swap": "Switch to an identical spool when one runs out",
           "no_groups": "No group: a swap needs at least two identical spools (same material and colour).",
           "manual_order": "manual order", "slot_order": "slot order", "auto_order": "Slot order"},
    "it": {"title": "Slot ACE Pro", "refresh": "Aggiorna", "propose": "Proponi",
           "pick": "Clicca un filamento, poi la bobina da cui deve stampare.",
           "auto": "sceglie la stampante", "empty": "vuoto", "unit": "ACE", "external": "Bobina esterna",
           "ace_off": "ACE spento: ogni filamento stampa dalla bobina esterna.",
           "drying": "in asciugatura", "offline": "non connesso", "in_use": "in uso",
           "ok": "", "color": "colore diverso",
           "material": "materiale diverso: la stampante sceglie un altro slot",
           "not_ready": "slot non pronto: la stampante sceglie un altro slot",
           "no_host": "Imposta l'indirizzo di Moonraker (host di stampa) nel preset stampante.",
           "no_pipeline": "La scelta non viene scritta nel G-code: aggiungi \"" + GCODE_MAP_NAME +
                          "\" in Processo > Altro > Slicing Pipeline Plugin e salva il preset di processo.",
           "chosen": "scelti", "runout": "Runout", "left": "rimasto (stima Klipper)",
           "swap": "Passa a una bobina uguale quando una finisce",
           "no_groups": "Nessun gruppo: lo scambio richiede almeno due bobine uguali (stesso materiale e colore).",
           "manual_order": "ordine manuale", "slot_order": "ordine degli slot", "auto_order": "Ordine degli slot"},
}

PANEL_HTML = r"""
<style>
  body { margin: 0; padding: 10px; font-size: 13px; }
  header { display: flex; align-items: center; gap: 6px; margin-bottom: 8px; }
  header h3 { flex: 1; margin: 0; font-size: 14px; }
  .muted { color: var(--orca-muted); font-size: 12px; }
  .warn { padding: 6px 8px; margin-bottom: 8px; border-radius: 8px; font-size: 12px;
          border: 1px solid #e0a000; background: rgba(224,160,0,.12); }
  .warn:empty { display: none; }
  .unit { border: 1px solid var(--orca-border); border-radius: 12px; padding: 8px; margin-bottom: 10px;
          background: rgba(127,127,127,.07); }
  .unit.off { opacity: .55; }
  .uhead { display: flex; justify-content: space-between; font-weight: 600; margin-bottom: 6px; }
  .uhead small { font-weight: 400; color: var(--orca-muted); }
  .bays { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 6px; }
  .bays.one { grid-template-columns: minmax(0, 90px); }
  .bay { position: relative; border: 2px solid transparent; border-radius: 10px; padding: 16px 2px 6px;
         text-align: center; background: rgba(0,0,0,.12); cursor: pointer; min-width: 0; }
  .bay.empty { opacity: .5; cursor: default; }
  .bay.pickable { border-color: var(--orca-accent, #00ae42); }
  .bay.active::after { content: ""; position: absolute; top: 5px; right: 6px; width: 8px; height: 8px;
                       border-radius: 50%; background: var(--orca-accent, #00ae42); }
  .bay svg { width: 100%; max-width: 60px; display: block; margin: 0 auto; }
  .n { font-weight: 700; font-size: 12px; }
  .mat { font-size: 11px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .nm { font-size: 10px; color: var(--orca-muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .tags { position: absolute; top: 2px; left: 3px; display: flex; gap: 2px; flex-wrap: wrap; }
  .tag { font-size: 10px; font-weight: 700; padding: 0 4px; border-radius: 6px; border: 1px solid rgba(0,0,0,.35); }
  .fil { display: flex; align-items: center; gap: 6px; padding: 5px 6px; margin: 4px 0; border-radius: 8px;
         border: 2px solid var(--orca-border); cursor: pointer; }
  .fil.sel { border-color: var(--orca-accent, #00ae42); }
  .sw { width: 16px; height: 16px; border-radius: 50%; border: 1px solid rgba(0,0,0,.4); flex: none; }
  .fname { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .dest { font-weight: 600; white-space: nowrap; }
  .chk { font-size: 11px; display: block; }
  .chk.material, .chk.not_ready { color: #e05050; }
  .chk.color { color: #d09000; }
  h4 { margin: 14px 0 6px; font-size: 13px; }
  .swap { display: flex; gap: 6px; align-items: center; margin-bottom: 8px; }
  .grp { border: 1px solid var(--orca-border); border-radius: 10px; padding: 6px 8px; margin-bottom: 8px; }
  .ghead { display: flex; align-items: center; gap: 6px; font-weight: 600; margin-bottom: 4px; }
  .ghead small { font-weight: 400; color: var(--orca-muted); }
  .ro { display: flex; align-items: center; gap: 6px; margin: 3px 0; }
  .ro b { width: 16px; text-align: right; }
  .ro span.l { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .ro button, .grp .auto { padding: 0 6px; }
  .clr { border: 0; background: none; color: var(--orca-muted); cursor: pointer; padding: 0 4px; }
</style>
<header><h3 id="title"></h3><button id="propose"></button><button id="refresh"></button></header>
<div class="warn" id="warn"></div>
<div id="units"></div>
<p class="muted" id="pick"></p>
<div id="fils"></div>
<p class="muted" id="status"></p>
<div id="runout"></div>
<script>
(function () {
  var s = null, sel = null;
  function esc(v) { var e = document.createElement("span"); e.textContent = v == null ? "" : v; return e.innerHTML; }
  function light(hex) {
    var h = String(hex || "").replace("#", ""); if (h.length < 6) return false;
    return (0.299 * parseInt(h.substr(0, 2), 16) + 0.587 * parseInt(h.substr(2, 2), 16) + 0.114 * parseInt(h.substr(4, 2), 16)) > 150;
  }
  function spool(color, empty, left) {
    if (empty) return '<svg viewBox="0 0 64 64"><circle cx="32" cy="32" r="27" fill="none" stroke="currentColor" stroke-opacity=".45" stroke-width="2" stroke-dasharray="5 4"/><circle cx="32" cy="32" r="8" fill="none" stroke="currentColor" stroke-opacity=".45" stroke-width="2"/></svg>';
    var c = esc(color || "#888888"), rings = "";
    for (var r = 17; r < 27; r += 3) rings += '<circle cx="32" cy="32" r="' + r + '" fill="none" stroke="rgba(0,0,0,.13)" stroke-width="1"/>';
    return '<svg viewBox="0 0 64 64"><circle cx="32" cy="32" r="30" fill="#2a2a2a" stroke="#5a5a5a" stroke-width="1.5"/>' +
      '<circle cx="32" cy="32" r="27" fill="' + c + '"/>' + rings +
      '<circle cx="32" cy="32" r="12" fill="#3b3b3b" stroke="#6a6a6a" stroke-width="1.5"/>' +
      (left == null ? '<circle cx="32" cy="32" r="4.5" fill="#1c1c1c"/>' :
        '<text x="32" y="35.5" text-anchor="middle" font-size="10" font-weight="700" fill="#fff">' + Math.round(left) + '%</text>') + '</svg>';
  }
  function slotLabel(tool) {
    var b = s.bays[tool]; if (!b) return "?";
    if (b.unit < 0) return s.text.external;
    return (s.units.length > 1 ? "ACE" + (b.unit + 1) + "·" : "Slot ") + (b.local + 1);
  }
  function bay(b) {
    var tags = Object.keys(s.map).filter(function (k) { return s.map[k] === b.tool; }).map(function (k) {
      var f = s.filaments[k] || {};
      return '<span class="tag" style="background:' + esc(f.color) + ';color:' + (light(f.color) ? "#000" : "#fff") + '">T' + (+k + 1) + '</span>';
    }).join("");
    var loaded = b.ready && b.material, cls = "bay" + (loaded ? "" : " empty") + (loaded && sel !== null ? " pickable" : "") + (b.tool === s.current ? " active" : "");
    return '<div class="' + cls + '" data-tool="' + b.tool + '" title="' + esc(b.name) + (b.tool === s.current ? " · " + esc(s.text.in_use) : "") +
      (loaded && b.remaining != null ? " · " + Math.round(b.remaining) + "% " + esc(s.text.left) : "") + '">' +
      '<div class="tags">' + tags + '</div>' + spool(b.color, !loaded, loaded ? b.remaining : null) +
      '<div class="n">' + (b.unit < 0 ? "E" : b.local + 1) + '</div>' +
      '<div class="mat">' + esc(loaded ? b.material : s.text.empty) + '</div>' +
      '<div class="nm">' + esc(loaded ? b.name : "") + '</div></div>';
  }
  function render() {
    var t = s.text;
    ["title", "refresh", "propose", "pick"].forEach(function (id) { document.getElementById(id).textContent = t[id]; });
    document.getElementById("warn").textContent = s.warning || "";
    var units = document.getElementById("units"), fils = document.getElementById("fils");
    s.bays = {};
    s.units.forEach(function (u) { u.slots.forEach(function (b) { s.bays[b.tool] = b; }); });
    if (s.external) s.bays[s.external.tool] = s.external;
    units.innerHTML = s.units.map(function (u) {
      var info = [];
      if (u.temp != null) info.push(Math.round(u.temp) + "°C");
      if (u.drying) info.push(t.drying);
      if (!u.connected) info.push(t.offline);
      return '<div class="unit' + (s.ace_on ? "" : " off") + '"><div class="uhead"><span>' + t.unit + " " + (u.unit + 1) +
        '</span><small>' + esc(info.join(" · ")) + '</small></div><div class="bays">' + u.slots.map(bay).join("") + '</div></div>';
    }).join("") + (s.external && !s.ace_on ? '<div class="unit"><div class="uhead"><span>' + esc(t.external) +
      '</span><small>' + esc(t.ace_off) + '</small></div><div class="bays one">' + bay(s.external) + '</div></div>' : "");
    fils.innerHTML = s.filaments.map(function (f, i) {
      var slot = s.map[i], check = s.check[i] || "auto";
      return '<div class="fil' + (sel === i ? " sel" : "") + '" data-i="' + i + '"><span class="sw" style="background:' + esc(f.color) + '"></span>' +
        '<span class="fname" title="' + esc(f.name) + '"><b>T' + (i + 1) + '</b> ' + esc(f.name) + ' <small>(' + esc(f.type) + ')</small>' +
        (t[check] ? '<span class="chk ' + check + '">' + esc(t[check]) + '</span>' : "") + '</span>' +
        '<span class="dest">→ ' + esc(slot == null ? t.auto : slotLabel(slot)) + '</span>' +
        (slot == null ? "" : '<button class="clr" data-clear="' + i + '" title="' + esc(t.auto) + '">✕</button>') + '</div>';
    }).join("");
    Array.prototype.forEach.call(fils.querySelectorAll(".fil"), function (el) {
      el.addEventListener("click", function (ev) {
        var clear = ev.target.getAttribute("data-clear");
        if (clear !== null) { delete s.map[clear]; send(); ev.stopPropagation(); return; }
        var i = +el.getAttribute("data-i"); sel = sel === i ? null : i; render();
      });
    });
    Array.prototype.forEach.call(units.querySelectorAll(".bay"), function (el) {
      el.addEventListener("click", function () {
        if (sel === null || el.classList.contains("empty")) return;
        s.map[sel] = +el.getAttribute("data-tool");
        var next = s.filaments.findIndex(function (f, i) { return s.map[i] == null; });
        sel = next < 0 ? null : next; send();
      });
    });
    var done = s.filaments.filter(function (f, i) { return s.map[i] != null; }).length;
    document.getElementById("status").textContent = s.error || (s.printer + " · " + done + "/" + s.filaments.length + " " + t.chosen);
    renderRunout();
  }
  function renderRunout() {
    var t = s.text, r = s.runout, box = document.getElementById("runout");
    if (!r) { box.innerHTML = ""; return; }
    var html = '<h4>' + esc(t.runout) + '</h4><label class="swap"><input type="checkbox" id="swap"' +
      (r.swap ? " checked" : "") + '> ' + esc(t.swap) + '</label>';
    if (!r.groups.length) html += '<p class="muted">' + esc(t.no_groups) + '</p>';
    html += r.groups.map(function (g, gi) {
      return '<div class="grp"><div class="ghead"><span class="sw" style="background:' + esc(g.color) + '"></span>' +
        esc(g.material) + ' <small>' + esc(t[g.strategy] || g.strategy) + '</small></div>' +
        g.slots.map(function (tool, i) {
          var b = s.bays[tool] || {};
          return '<div class="ro"><b>' + (i + 1) + '.</b><span class="sw" style="background:' + esc(b.color) + '"></span>' +
            '<span class="l">' + esc(slotLabel(tool)) + ' ' + esc(b.name || "") + '</span>' +
            '<button data-g="' + gi + '" data-i="' + i + '" data-d="-1"' + (i === 0 ? " disabled" : "") + '>&#9650;</button>' +
            '<button data-g="' + gi + '" data-i="' + i + '" data-d="1"' + (i === g.slots.length - 1 ? " disabled" : "") + '>&#9660;</button></div>';
        }).join("") + (g.strategy === "manual_order" ? '<button class="auto" data-auto="' + gi + '">' + esc(t.auto_order) + '</button>' : "") + '</div>';
    }).join("");
    box.innerHTML = html;
    document.getElementById("swap").addEventListener("change", function (ev) {
      orca.postMessage({ command: "runout_swap", enable: ev.target.checked });
    });
    Array.prototype.forEach.call(box.querySelectorAll("button[data-d]"), function (el) {
      el.addEventListener("click", function () {
        var g = r.groups[+el.getAttribute("data-g")], i = +el.getAttribute("data-i"), j = i + (+el.getAttribute("data-d"));
        var order = g.slots.slice(), x = order[i]; order[i] = order[j]; order[j] = x;
        orca.postMessage({ command: "runout_order", slots: order, manual: true });
      });
    });
    Array.prototype.forEach.call(box.querySelectorAll("button[data-auto]"), function (el) {
      el.addEventListener("click", function () {
        orca.postMessage({ command: "runout_order", slots: r.groups[+el.getAttribute("data-auto")].slots, manual: false });
      });
    });
  }
  function send() { orca.postMessage({ command: "set", map: s.map }); }
  orca.onMessage(function (msg) {
    if (msg && msg.command === "state") { s = msg; var m = {}; Object.keys(s.map || {}).forEach(function (k) { m[+k] = s.map[k]; }); s.map = m; render(); }
  });
  document.getElementById("refresh").addEventListener("click", function () { orca.postMessage({ command: "refresh" }); });
  document.getElementById("propose").addEventListener("click", function () { sel = null; orca.postMessage({ command: "propose" }); });
  orca.postMessage({ command: "refresh" });
})();
</script>
"""


def _language():
    try:
        info = orca.host.app_info()
        lang = info.get("language") if isinstance(info, dict) else getattr(info, "language", "")
        return "it" if str(lang or "").lower().startswith("it") else "en"
    except Exception:
        return "en"


# Lifecycle events that run on the GUI thread (slicing's other events run on a worker).
FOLLOW_EVENTS = ("PresetSelected", "PresetSaved", "ProjectOpened", "NewProject", "PlateSelected")
SLICED = "SlicingJobComplete"


class AceProPanel(_ScriptBase):
    """The ACE slots panel. Opens at start-up and after every slice for a
    printer using the ACE Pro Slots agent, hides for any other printer; a
    panel closed by hand stays closed until the next slice or printer switch."""

    panel = None
    _runout_order = ()
    _printer = None
    _closed_by_user = False

    def get_name(self):
        return PANEL_NAME

    def get_default_config(self):
        return {"auto_open": True}

    def _auto_open(self):
        try:
            return bool(json.loads(self.get_config()).get("auto_open", True))
        except Exception:
            return True

    def on_load(self):
        # create_dock_panel waits for the main window; the page then sends
        # "refresh", which hides the panel if this printer is not ours (the
        # preset bundle may not be ready yet at load time).
        if self._auto_open():
            try:
                printer = orca.host.preset_bundle().current_printer_preset()
                if not is_our_printer(printer):
                    return
            except Exception:
                pass
            self._open()

    def on_lifecycle_event(self, event, ctx):
        name = getattr(event, "name", str(event)).split(".")[-1]
        if name not in FOLLOW_EVENTS and name != SLICED:
            return
        if threading.current_thread() is not threading.main_thread():
            return
        if name == SLICED and getattr(getattr(ctx, "code", None), "name", "Ok") != "Ok":
            return
        try:
            printer = orca.host.preset_bundle().current_printer_preset()
            switched = printer.name != self._printer
            self._printer = printer.name
            is_open = self.panel is not None and self.panel.is_open()
            if not is_our_printer(printer):
                if is_open:
                    self.panel.hide()
                return
            if is_open:
                self.panel.show()
                self._post_state()
            elif self._auto_open() and (name == SLICED or switched or not self._closed_by_user):
                self._open()
        except Exception as exc:  # a lifecycle hook must never break OrcaSlicer
            log("panel event %s: %s", name, exc)

    def execute(self):
        self._open()
        return orca.ExecutionResult.success("ACE Pro slots panel open")

    def _open(self):
        if self.panel is not None and self.panel.is_open():
            self.panel.show()
            self._post_state()
            return
        self._closed_by_user = False
        self.panel = orca.host.ui.create_dock_panel(
            html=PANEL_HTML, title="ACE Pro", width=340, height=460,
            on_message=self.on_message, on_close=self.on_close, dock="right")

    def on_close(self):
        self.panel = None
        self._closed_by_user = True

    def _project(self):
        bundle = orca.host.preset_bundle()
        printer = bundle.current_printer_preset()
        names = [str(n) for n in bundle.current_filament_preset_names()]
        colors = config_list(bundle.full_config_value("filament_colour"))
        types = config_list(bundle.full_config_value("filament_type"))
        return printer, [{"name": n, "color": hex_color(colors[i]) if i < len(colors) else "",
                          "type": types[i] if i < len(types) else ""} for i, n in enumerate(names)]

    def _post_state(self, propose=False):
        text = TEXT[_language()]
        msg = {"command": "state", "text": text, "printer": "", "filaments": [], "units": [],
               "external": None, "ace_on": True, "current": -1, "map": {}, "check": {}}
        try:
            printer, filaments = self._project()
            msg["printer"], msg["filaments"] = printer.name, filaments
            if not is_our_printer(printer):
                if self.panel is not None:
                    self.panel.hide()
                return
            try:
                pipeline = orca.host.preset_bundle().full_config_value("slicing_pipeline_plugin")
            except Exception:  # option unknown to this OrcaSlicer
                pipeline = None
            if pipeline is not None and not any(GCODE_MAP_NAME in p for p in config_list(pipeline)):
                msg["warning"] = text["no_pipeline"]
            client = client_for(printer)
            if client is None:
                msg["error"] = text["no_host"]
            else:
                status = client.ace_status()
                ace = status.get("ace") or {}
                units = ace_units(status)
                external = external_slot(status)
                ace_on = bool(ace.get("ace_pro_enabled", True))
                slots = [s for u in units for s in u["slots"]] if ace_on else ([external] if external else [])
                names = [f["name"] for f in filaments]
                choice = stored_choice()
                ready = {s["tool"] for s in slots if s["ready"]}
                if propose or choice["printer"] != printer.name or choice["filaments"] != names:
                    mapping = propose_map(filaments, slots)
                else:
                    mapping = {t: s for t, s in choice["map"].items() if s in ready}
                store_choice(printer.name, names, mapping)
                self._runout_order = list(ace.get("runout_order") or [])
                msg["runout"] = {"swap": bool(ace.get("endless_spool_enabled")),
                                 "groups": [{"material": g.get("material", ""), "color": hex_color(g.get("color")),
                                             "slots": list(g.get("slots") or []), "strategy": g.get("strategy", "")}
                                            for g in ace.get("runout_groups") or []]}
                msg.update(units=units, external=external, ace_on=ace_on,
                           current=ace.get("current_index", -1),
                           map={str(t): s for t, s in mapping.items()},
                           check={str(t): c for t, c in check_map(filaments, mapping, slots).items()})
        except Exception as exc:
            log("panel: %s", exc)
            msg["error"] = str(exc)
        if self.panel is not None:
            self.panel.post(msg)

    def on_message(self, message):
        command = (message or {}).get("command")
        if command in ("refresh", "propose"):
            self._post_state(propose=command == "propose")
        elif command in ("runout_swap", "runout_order"):
            try:
                printer, _ = self._project()
                client = client_for(printer)
                if client is not None and is_our_printer(printer):
                    if command == "runout_swap":
                        script = "ACE_ENABLE_ENDLESS_SPOOL" if message.get("enable") else "ACE_DISABLE_ENDLESS_SPOOL"
                    else:
                        script = runout_order_script(merged_runout_order(
                            self._runout_order, message.get("slots") or [], bool(message.get("manual"))))
                    log("runout: %s", script)
                    client.gcode(script, timeout=10.0)
            except Exception as exc:
                log("panel: %s", exc)
            self._post_state()
        elif command == "set":
            try:
                printer, filaments = self._project()
                store_choice(printer.name, [f["name"] for f in filaments],
                             {int(t): int(s) for t, s in (message.get("map") or {}).items()})
            except Exception as exc:
                log("panel: %s", exc)
            self._post_state()


class AceProGcodeMap(_SlicingBase):
    """Writes the panel's choice into the exported G-code (never touches the UI: worker thread)."""

    def get_name(self):
        return GCODE_MAP_NAME

    def execute(self, ctx):
        if ctx.step != orca.slicing.Step.psGCodePostProcess or not ctx.gcode_path:
            return orca.ExecutionResult.success()
        try:
            line, note = map_for_export(ctx.gcode_path, config_text(ctx.config_value("printer_settings_id")),
                                        config_list(ctx.config_value("filament_settings_id")))
            if line:
                write_map_line(ctx.gcode_path, line)
        except Exception as exc:  # never break an export
            note = "not written: %s" % exc
        log("G-code map: %s", note)
        return orca.ExecutionResult.success("ACE Pro: " + note)


if orca is not None:
    @orca.plugin
    class AceProSlots(orca.base):
        def register_capabilities(self):
            try:  # the agent polls Moonraker from its own thread; asked once at install
                orca.request_permissions(threading=True)
            except Exception as exc:  # older OrcaSlicer: asked at the first thread instead
                log("request_permissions: %s", exc)
            orca.register_capability(AceProAgent)
            orca.register_capability(AceProPanel)
            orca.register_capability(AceProGcodeMap)
