"""Tests of the OrcaSlicer printer agent in orca_plugin/spool_toolhead_mapper.py (ACE Pro), OrcaSlicer stubbed.

Ported from K2-OpenHost's tools/orcaslicer/test_k2_openhost_cfs.py (build_ams, tray_info_idx, slot map, print start).
"""
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def _load_plugin():
    orca = types.ModuleType("orca")

    class _Base:  # stand-ins for Orca's capability base classes
        pass

    orca.script = types.SimpleNamespace(ScriptPluginCapabilityBase=_Base)
    orca.slicing = types.SimpleNamespace(SlicingPipelineCapabilityBase=_Base,
                                         Step=types.SimpleNamespace(psGCodePostProcess=1))
    orca.plugin = lambda c: c
    orca.base = object
    orca.host = types.SimpleNamespace()
    orca.ExecutionResult = types.SimpleNamespace(success=lambda *a: a)
    orca.register_capability = lambda c: None
    saved = sys.modules.get("orca")
    sys.modules["orca"] = orca
    try:
        spec = importlib.util.spec_from_file_location(
            "stm_agent", os.path.join(HERE, "..", "orca_plugin", "spool_toolhead_mapper.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        if saved is None:
            sys.modules.pop("orca", None)
        else:
            sys.modules["orca"] = saved
    return module


m = _load_plugin()
m.LOG_FILE = os.path.join(tempfile.mkdtemp(), "agent.log")   # keep the user's ~/.spool_toolhead_mapper.log clean

# Two ACE units as the driver publishes them (ace_instance_<n>.slots[]).
STATUS = {
    "ace_instance_0": {"slots": [
        {"index": 0, "tool": 0, "status": "ready", "color": [0, 0, 0], "material": "PETG", "temp": 250,
         "name": "Sunlu PETG Black", "brand": "Sunlu", "sku": "SL-PETG-BK", "orca_filament_id": "OFlibPETG",
         "source": "library", "rfid": 0},
        {"index": 1, "tool": 1, "status": "ready", "color": [177, 190, 198], "material": "PLA", "temp": 215,
         "orca_filament_id": "OFgenPLA", "source": "manual"},
        {"index": 2, "tool": 2, "status": "empty", "color": [0, 0, 0], "material": ""},
        {"index": 3, "tool": 3, "status": "ready", "color": [255, 0, 0], "material": "ASA", "temp": 0},
    ]},
    "ace_instance_1": {"slots": [
        {"index": 1, "tool": 5, "status": "ready", "color": [0, 255, 0], "material": "PLA", "temp": 210,
         "orca_filament_id": "OFgenPLA"},
    ]},
}
SPOOLS = m.spools_from_status(STATUS, 2)


class PureHelpers(unittest.TestCase):
    def test_spools_carry_the_filament_library_fields(self):
        self.assertEqual(SPOOLS[0]["orca_filament_id"], "OFlibPETG")
        self.assertEqual((SPOOLS[0]["name"], SPOOLS[0]["brand"], SPOOLS[0]["sku"]),
                         ("Sunlu PETG Black", "Sunlu", "SL-PETG-BK"))
        self.assertEqual(SPOOLS[3]["orca_filament_id"], "")

    def test_ams_block_uses_the_printer_filament_ids(self):
        ams = m.build_ams(SPOOLS)
        self.assertEqual(ams["ams_exist_bits"], "3")       # ACE 0 and ACE 1
        self.assertEqual(ams["tray_exist_bits"], "2B")     # trays 0, 1, 3 and 5
        trays = ams["ams"][0]["tray"]
        self.assertEqual([t["tray_info_idx"] for t in trays], ["OFlibPETG", "OFgenPLA", "", "ACE_ASA"])
        self.assertEqual(trays[1]["tray_color"], "B1BEC6FF")
        self.assertEqual(trays[0]["tray_sub_brands"], "Sunlu PETG Black")
        self.assertEqual(trays[1]["tray_sub_brands"], "PLA")   # no library name: the material
        self.assertEqual(trays[0]["nozzle_temp_max"], "250")
        self.assertNotIn("nozzle_temp_max", trays[3])          # temp 0 is not sent
        self.assertEqual(trays[2]["tray_slot_placeholder"], "1")

    def test_second_ace_is_ams_unit_one(self):
        unit = m.build_ams(SPOOLS)["ams"][1]
        self.assertEqual(unit["id"], "1")
        self.assertEqual(len(unit["tray"]), 4)
        self.assertEqual(unit["tray"][1]["tray_info_idx"], "OFgenPLA")
        self.assertEqual(unit["tray"][1]["tray_color"], "00FF00FF")
        self.assertEqual(m.build_ams([]), {"ams": [], "ams_exist_bits": "0", "tray_exist_bits": "0"})

    def test_tray_info_idx_fallback(self):
        self.assertEqual(m.tray_info_idx({"orca_filament_id": " OFx ", "material": "PLA"}), "OFx")
        self.assertEqual(m.tray_info_idx({"material": "petg-cf"}), "ACE_PETG-CF")
        self.assertEqual(m.tray_info_idx({}), "ACE_UNKNOWN")
        self.assertEqual(m.normalize_color("#b1bec6"), "B1BEC6FF")
        self.assertEqual(m.normalize_color("nope"), "00000000")

    def test_status_message(self):
        status = {"print_stats": {"state": "printing", "filename": "a.gcode",
                                  "total_duration": 600, "print_duration": 300},
                  "virtual_sdcard": {"progress": 0.5},
                  "extruder": {"temperature": 220.0, "target": 220.0},
                  "toolhead": {"homed_axes": "xyz"}}
        msg = m.build_status(status, "Sovol_SV08", {"ams": []})["print"]
        self.assertEqual(msg["gcode_state"], "RUNNING")
        self.assertEqual(msg["mc_percent"], 50)
        self.assertEqual(msg["mc_remaining_time"], 5)
        self.assertEqual(msg["home_flag"], 7)
        self.assertEqual(msg["printer_type"], "Sovol_SV08")
        self.assertIn("ams", msg)
        self.assertEqual(msg["sequence_id"], "0")
        self.assertNotIn("ams", m.build_status({}, "", None)["print"])

    def test_slot_map_from_print_dialog(self):
        self.assertEqual(m.parse_slot_map("[1,-1,3]", "", [0, 1, 2, 3]), {0: 1, 2: 3})
        self.assertEqual(m.parse_slot_map("[254,9]", "", [0, 1, 2, 3]), {})   # external spool, unknown tray
        pairs = json.dumps([{"ams_id": 0, "slot_id": 2}, {"ams_id": 255, "slot_id": 0}])
        self.assertEqual(m.parse_slot_map("", pairs, [0, 1, 2, 3]), {0: 2})
        self.assertEqual(m.parse_slot_map("garbage", "", [0]), {})

    def test_dialog_tray_becomes_the_ace_tool(self):
        spools = [dict(s) for s in SPOOLS]
        spools[5]["tool"] = 9   # tray 5 (ACE 1 slot 1) is whatever tool the printer reports for it
        self.assertEqual(m.dialog_tool_map("[1,5]", "", spools), {0: 1, 1: 9})
        self.assertEqual(m.dialog_tool_map("[12]", "", spools), {})

    def test_tool_map_script(self):
        script, error = m.tool_map_script("a.gcode", {0: 1, 1: 5, 2: 0}, [0, 1])
        self.assertIsNone(error)
        self.assertEqual(script, "ACE_SET_TOOL_MAP MAP=0:1,1:5 FILE=a.gcode")
        self.assertEqual(m.tool_map_script("my part.gcode", {0: 0}, [0])[0],
                         'ACE_SET_TOOL_MAP MAP=0:0 FILE="my part.gcode"')
        script, error = m.tool_map_script("a.gcode", {0: 1}, [0, 2])
        self.assertIsNone(script)
        self.assertIn("T2", error)

    def test_addresses_and_names(self):
        self.assertEqual(m.agent_base("192.168.1.50", "7125"), "http://192.168.1.50:7125")
        self.assertEqual(m.agent_base("192.168.1.50:7125", "80"), "http://192.168.1.50:7125")
        self.assertEqual(m.agent_base("sv08.local", "", True), "https://sv08.local")
        self.assertEqual(m.agent_base(""), "")
        self.assertEqual(m.safe_filename(r"C:\tmp\plate 1.gcode"), "plate 1.gcode")
        self.assertEqual(m.safe_filename("../x;y"), "x_y.gcode")


class FakeMoonraker:
    """Replaces the plugin's HTTP helpers for one test."""

    def __init__(self, test):
        self.posts, self.uploads = [], []
        for name in ("_http_post", "upload_gcode", "_query", "fetch_spools_ace", "_http_get"):
            original = getattr(m, name)
            test.addCleanup(setattr, m, name, original)
        m._http_post = lambda url, body, api_key="", timeout=3.0: self.posts.append((url, body)) or "{}"
        m.upload_gcode = self.upload
        m._query = lambda base, objects, api_key="", timeout=3.0: {"print_stats": {"state": "standby"}}
        m.fetch_spools_ace = lambda base, api_key="", timeout=3.0: (SPOOLS, {})

    def upload(self, base, path, filename, api_key="", progress=None, cancelled=None):
        self.uploads.append(filename)
        if progress:
            progress(100)
        return True

    def scripts(self):
        return [body["script"] for url, body in self.posts if url.endswith("/printer/gcode/script")]


def make_agent():
    agent = m.AcePrinterAgent()
    agent._base = "http://sv08:7125"
    agent._spools = SPOOLS
    agent.get_config = lambda: json.dumps(m.AGENT_DEFAULTS)
    return agent


def params(path, mapping="[1,5]", use_ams=True):
    return types.SimpleNamespace(dst_file="", filename=path, task_name="plate", task_use_ams=use_ams,
                                 ams_mapping=mapping, ams_mapping2="")


class Agent(unittest.TestCase):
    def setUp(self):
        self.moonraker = FakeMoonraker(self)
        handle, self.path = tempfile.mkstemp(suffix=".gcode")
        os.write(handle, b"; header\nACE_SET_TOOL_MAP MAP=0:3 FILE=x.gcode KEEP_EXISTING=1\nG28\nT0\nT1\n")
        os.close(handle)
        self.stages = []

    def tearDown(self):
        os.unlink(self.path)

    def update(self, stage, code, msg):
        self.stages.append(stage)

    def test_poll_sends_ams_printer_type_once_and_a_sequence_id_each_time(self):
        agent = make_agent()
        sent = []
        agent._dev_id = "sv08"
        agent._callbacks["message"] = lambda dev_id, text: sent.append(json.loads(text)["print"])
        agent._model_id = "Sovol_SV08"
        agent._poll(force_ams=False)
        agent._poll(force_ams=False)
        agent.fetch_filament_info("sv08", None)    # Sync: the trays are sent again
        self.assertEqual(sent[0]["printer_type"], "Sovol_SV08")
        self.assertNotIn("printer_type", sent[1])
        self.assertEqual([s["sequence_id"] for s in sent], ["1", "2", "3"])
        self.assertEqual(sent[0]["ams"]["ams"][0]["tray"][0]["tray_info_idx"], "OFlibPETG")
        self.assertNotIn("ams", sent[1])           # unchanged trays are not repeated
        self.assertIn("ams", sent[2])

    def test_poll_without_ace_sends_status_only(self):
        def no_ace(base, api_key="", timeout=3.0):
            raise RuntimeError("printer has no ACE driver object ('ace')")
        m.fetch_spools_ace = no_ace
        agent = make_agent()
        sent = []
        agent._dev_id = "sv08"
        agent._callbacks["message"] = lambda dev_id, text: sent.append(json.loads(text)["print"])
        agent._poll(force_ams=True)
        self.assertEqual(sent[0]["gcode_state"], "IDLE")
        self.assertNotIn("ams", sent[0])

    def test_mapped_start_sets_the_tool_map_then_starts(self):
        code = make_agent().start_local_print(params(self.path), self.update, None)
        self.assertEqual(code, m.SUCCESS)
        name = self.moonraker.uploads[0]
        self.assertEqual(self.moonraker.scripts(), ["ACE_SET_TOOL_MAP MAP=0:1,1:5 FILE=%s" % m.gcode_param(name)])
        self.assertEqual(self.moonraker.posts[-1], ("http://sv08:7125/printer/print/start", {"filename": name}))
        self.assertEqual(self.stages[-1], m.STAGE_FINISHED)

    def test_without_ams_the_file_starts_as_written(self):
        code = make_agent().start_local_print(params(self.path, use_ams=False), self.update, None)
        self.assertEqual(code, m.SUCCESS)
        self.assertEqual(self.moonraker.scripts(), [])
        self.assertEqual(self.moonraker.posts[-1][0], "http://sv08:7125/printer/print/start")

    def test_unmapped_used_tool_is_not_started(self):
        code = make_agent().start_local_print(params(self.path, mapping="[1]"), self.update, None)
        self.assertEqual(code, m.ERR_START_FAILED)
        self.assertEqual(self.moonraker.posts, [])
        self.assertEqual(self.stages[-1], m.STAGE_ERROR)

    def test_missing_file(self):
        code = make_agent().start_local_print(params(self.path + ".missing"), self.update, None)
        self.assertEqual(code, m.ERR_FILE_NOT_EXIST)

    def test_connection_is_retried_until_moonraker_answers(self):
        calls = []

        def server_info(url, api_key="", timeout=3.0):
            calls.append(url)
            if len(calls) == 1:  # first connection refused by the permission prompt
                raise OSError("audit permission required")
            return json.dumps({"result": {"machine_name": "sv08", "moonraker_version": "v0.9"}})
        m._http_get = server_info
        agent = make_agent()
        agent._dev_id = "192.168.1.50:7125"
        events = []
        agent.set_on_local_connect_fn(lambda state, dev, msg: events.append(state))
        self.assertFalse(agent._announce_connected())
        self.assertEqual(events, [])
        self.assertTrue(agent._announce_connected())
        self.assertEqual(events, [m.CONNECT_OK])
        self.assertEqual(agent._dev_name, "sv08")
        self.assertEqual(calls[-1], "http://sv08:7125/server/info")

    def test_device_commands(self):
        agent = make_agent()
        sent, scripts = [], []
        agent._dev_id = "192.168.1.50:7125"
        agent.set_on_local_message_fn(lambda dev, msg: sent.append(json.loads(msg)))
        agent._handle(json.dumps({"info": {"command": "get_version"}}))
        self.assertEqual(sent[-1]["info"]["command"], "get_version")
        agent._gcode_async = lambda script, reply=None: scripts.append(reply["print"] if reply else script)
        agent._handle(json.dumps({"print": {"command": "set_bed_temp", "temp": 60}}))
        agent._handle(json.dumps({"print": {"command": "stop"}}))
        agent._handle(json.dumps({"print": {"command": "gcode_line", "param": "M115"}}))
        self.assertEqual(scripts[:2], ["SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=60", "CANCEL_PRINT"])
        self.assertEqual(scripts[2]["sequence_id"], "0")


if __name__ == "__main__":
    unittest.main()
