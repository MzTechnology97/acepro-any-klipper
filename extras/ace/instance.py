"""
AceInstance: Manages a single physical ACE Pro unit.
"""

import logging
import time
import json
import copy
from .config import (
    FeedAbortedByFirmware,
    park_pull_length,
    INSTANCE_MANAGERS,
    SLOTS_PER_ACE,
    AceSlotStateMachineState,
    SENSOR_RDM,
    SENSOR_TOOLHEAD,
    FEEDER_ACE,
    FEEDER_EXTRUDER,
    FILAMENT_STATE_SPLITTER,
    FILAMENT_STATE_TOOLHEAD,
    FILAMENT_STATE_NOZZLE,
    SLOT_PARK_STATE_UNKNOWN,
    SLOT_PARK_STATE_PARKED,
    SLOT_PARK_STATE_LOADED,
    SLOT_PARK_STATES,
    RFID_STATE_NO_INFO,
    RFID_STATE_IDENTIFIED,
    MAX_RETRIES,
    get_tool_offset,
    get_ace_instance_and_slot_for_tool,
    create_inventory,
    create_status_dict,
    normalize_ace_slot_state,
)
from .protocol import create_protocol_adapter, normalize_protocol_name, resolve_protocol_name
from .serial_manager import AceSerialManager
from .intake_gated import STRATEGY_SENSOR_PUSH

# After a stop_feed_assist the ACE's reported status is trusted only this
# much later.
FEED_ASSIST_STOP_SETTLE_S = 1.0
# A retract stops on "slot empty" only once the slot has stayed empty this long
# (the ACE reports a ~1 s empty blip mid-retract on the SV08).
RETRACT_EMPTY_CONFIRM_S = 1.5


class AceInstance:
    """Manages a single physical ACE Pro unit with 4 slots."""

    # Defaults for slots that report ready but provide no metadata
    DEFAULT_MATERIAL = "Unknown"
    SPOOL_BLIP_S = 10.0  # loaded slot empty and back within this: same spool (see _loaded_blip_return)
    DEFAULT_COLOR = [0, 0, 0]
    DEFAULT_TEMP = 0

    # Feed assist restore retries: a freshly powered ACE spends time in RFID
    # identification (busy) - retry once per heartbeat (~1 Hz) up to this cap
    FEED_ASSIST_RESTORE_MAX_ATTEMPTS = 30

    # Consecutive FORBIDDEN rejections tolerated per incremental feed step
    # before aborting (FORBIDDEN = previous feed still executing; a long
    # streak means the device is genuinely refusing to feed)
    INCREMENTAL_FEED_FORBIDDEN_MAX = 5

    # Grace period (s) before a slot gear_err aborts a feed wait: _info
    # refreshes at 1 Hz, so right after starting a feed it may still hold a
    # stale error from a previous attempt (the feed command clears it on the
    # device). Firmware needs ~16-18s to declare an error, so 2s loses nothing.
    FEED_ERROR_GRACE_S = 2.0
    MAX_REFEEDS = 8  # SV08 local patch, see _feed_to_toolhead_with_extruder_assist

    # Material temperature defaults (from RFID tags)
    MATERIAL_TEMPS = {
        "PLA": 200,
        "PLA+": 210,
        "PLA Glow": 210,
        "PLA High Speed": 215,
        "PLA Marble": 205,
        "PLA Matte": 205,
        "PLA SE": 210,
        "PLA Silk": 215,
        "ABS": 240,
        "ASA": 245,
        "PETG": 235,
        "TPU": 210,
        "PVA": 185,
        "HIPS": 230,
        "PC": 260,
    }

    def __init__(
        self,
        instance_num,
        ace_config,
        printer,
        ace_enabled=True,
        protocol=None,
        active_protocol_name=None,
        serial_mgr=None,
        bus_session=None,
        target_usb_location=None,
    ):
        """
        Initialize ACE instance.

        Args:
            instance_num: Instance number (0, 1, 2, ...)
            ace_config: Configuration dict
            printer: Klipper printer object
            ace_enabled: Initial ACE Pro enabled state
            target_usb_location: Physical USB location this instance is
                bound to, as resolved from daisy-chain topology order by
                AceManager. Ignored when `serial_mgr` is already provided
                (shared-bus instances build their AceSerialManager elsewhere).
        """
        self.variables = {}
        self.SLOT_COUNT = SLOTS_PER_ACE
        self.instance_num = instance_num
        self.ace_config = ace_config  # Store for later access (e.g., rfid_temp_mode)
        self.baud = ace_config["baud"]
        self.printer = printer
        self.reactor = printer.get_reactor()
        self.gcode = printer.lookup_object("gcode")
        # SV08 local patch: park freshly preloaded spools behind the splitter (_schedule_preload_park)
        self._preload_park_slots = set()
        self._preload_rdm_before = {}
        self.gcode.register_command(
            f"_ACE_PARK_PRELOADED_{instance_num}", self._cmd_park_preloaded,
            desc="Internal (SV08 patch): retract a preloaded slot until the external sensor clears")
        self.gcode.register_command(
            f"_ACE_RETRACT_ASYNC_{instance_num}", self._cmd_retract_async,
            desc="Internal (SV08 patch): start an ACE retract without waiting (CUT_TIP park follow)")
        self.timeout_multiplier = ace_config["timeout_multiplier"]
        self.filament_runout_sensor_name_rdm = ace_config["filament_runout_sensor_name_rdm"]
        self.filament_runout_sensor_name_nozzle = ace_config["filament_runout_sensor_name_nozzle"]
        self.feed_speed = float(ace_config["feed_speed"])
        self.retract_speed = float(ace_config["retract_speed"])
        self.total_max_feeding_length = float(ace_config["total_max_feeding_length"])
        self._park_lengths = {
            "parkposition_to_toolhead_length":
                ace_config["parkposition_to_toolhead_length"],
            "toolhead_clear_length": ace_config.get("toolhead_clear_length", 20.),
        }
        # Until the manager knows better (a layout asked of the printer).
        self.apply_toolhead_paths(
            str(ace_config.get("toolhead_paths", "shared")).lower())
        self.toolchange_load_length = float(ace_config["toolchange_load_length"])
        self.parkposition_to_rdm_length = float(ace_config["parkposition_to_rdm_length"])
        self.rdm_overshoot_length = float(ace_config["rdm_overshoot_length"])
        self.rfid_scan_forward_loaded_mm = int(ace_config.get("rfid_scan_forward_loaded_mm", 0))
        self.incremental_feeding_length = float(ace_config["incremental_feeding_length"])
        self.incremental_feeding_speed = float(ace_config["incremental_feeding_speed"])
        self.extruder_feeding_length = float(ace_config["extruder_feeding_length"])
        self.extruder_feeding_speed = float(ace_config["extruder_feeding_speed"])
        self.load_buffer_preload_length = float(ace_config.get("load_buffer_preload_length", 0.))
        self.load_approach_length = float(ace_config.get("load_approach_length", 0.))
        self.load_rdm_to_toolhead = float(ace_config.get("spool_handoff_rdm_to_toolhead", 600.))
        self.runtime_host_stop_rewind_mm = int(ace_config.get("runtime_host_stop_rewind_mm", -1))
        self.runtime_auto_preload_mode = int(ace_config.get("runtime_auto_preload_mode", -1))
        self.runtime_input_loss_rewind_mm = int(ace_config.get("runtime_input_loss_rewind_mm", -1))
        self.runtime_rfid_spi_speed = int(ace_config.get("runtime_rfid_spi_speed", -1))
        self.runtime_cdc_tx = int(ace_config.get("runtime_cdc_tx", -1))
        self.diagnostics_live_interval = float(ace_config.get("diagnostics_live_interval", 0.))
        self.runtime_preload_mm = int(ace_config.get("runtime_preload_mm", -1))
        self.toolhead_slow_loading_speed = float(ace_config["toolhead_slow_loading_speed"])
        self.heartbeat_interval = float(ace_config["heartbeat_interval"])
        self.max_dryer_temperature = float(ace_config["max_dryer_temperature"])
        # Fast disconnect pause threshold (s); negative = auto (protocol
        # default: ACE1 30, ACE2 5), 0 disables. Resolved by the manager.
        self.disconnect_pause_timeout = float(
            ace_config.get("disconnect_pause_timeout", -1.0)
        )

        self.rfid_inventory_sync_enabled = ace_config.get("rfid_inventory_sync_enabled", True)
        self.feed_assist_active_after_ace_connect = ace_config.get(
            "feed_assist_active_after_ace_connect", True
        )
        self.stop_ace_on_shutdown = ace_config.get("stop_ace_on_shutdown", True)
        self.stop_dryer_on_shutdown = ace_config.get("stop_dryer_on_shutdown", False)

        # Not overridable per instance
        self.toolhead_full_purge_length = float(ace_config["toolhead_full_purge_length"])
        self.toolhead_load_retries = int(ace_config.get("toolhead_load_retries", 0))
        self.load_retry_retract_length = float(ace_config.get("load_retry_retract_length", 150.))
        self.toolhead_strategy = ace_config.get("toolhead_strategy", STRATEGY_SENSOR_PUSH)
        self.filament_intake_sensor_name = ace_config.get("filament_intake_sensor_name")
        self.intake_feed_speed = (
            float(ace_config.get("intake_feed_speed") or 0.) or self.feed_speed
        )
        self.intake_clear_length = float(ace_config.get("intake_clear_length", 15.))
        # Set by the manager once the printer's sensors exist, when
        # toolhead_strategy is intake_gated.
        self.transfer = None

        self.toolhead = None
        self._info = create_status_dict(self.SLOT_COUNT)
        # The initialized _info reports every slot 'empty'; True once a real
        # device status has been applied (see _status_update_callback)
        self._device_status_seen = False
        self.inventory = create_inventory(self.SLOT_COUNT)
        # Where each slot's filament was last left by the driver (see config.SLOT_PARK_STATES)
        self.slot_park_state = [SLOT_PARK_STATE_UNKNOWN] * self.SLOT_COUNT
        self._feed_assist_index = -1
        self._feed_assist_topology_position = None  # Track chain position (0, 1, 2...)
        self._feed_assist_stop_sent_at = 0.0  # reactor time of the last stop request
        self._pending_feed_assist_restore = -1  # Slot to restore after first heartbeat
        self._feed_assist_restore_attempts = 0  # Retry counter for busy-deferred restores
        self._assist_lost_streak = 0  # Consecutive heartbeats contradicting assist state (ACE2)
        self._pending_rfid_refresh = False  # Flag to refresh all RFID data after reconnect
        self._pending_rfid_refresh_slots = []  # Reconnect RFID refresh queue (throttled)
        self._last_retract_early_stopped = False  # Slot sensor confirmed empty during _retract() (or slot was already empty)
        self._dryer_active = False
        self._dryer_temperature = 0
        self._dryer_duration = 0
        self._pending_rfid_queries = set()  # Track slots with in-flight RFID queries
        self._rfid_state_seen = {}  # slot -> rfid state of the last status this session
        self._tag_seen = set()  # slots whose current spool showed a tag (rfid 1/2) since it went in
        self._tag_pass_key = None  # runtime key 16 last written (None = unknown, e.g. after a reset)
        self._absence_key = None   # runtime key 30: None = to write, else the value or "unsupported"
        self._absence_mm = None    # runtime key 31 accepted: mm pushed without filament before a loss
        self._profile_kept_loaded = set()  # emptied loaded slots whose profile waits for a new spool
        self._loaded_empty = {}  # loaded slot read empty -> (time, its inventory then)
        self._rfid_recheck_slots = set()  # inserted spools waiting for a tag re-query
        self._rfid_lease_sent = None  # Jobs2 host_idle lease: last value sent
        self.reactor.register_timer(self._rfid_lease_tick, self.reactor.NOW)
        self.status_failure_threshold = max(
            1,
            int(ace_config.get("status_failure_threshold", 4)),
        )
        self._status_failure_streak = 0
        self._status_recovery_in_progress = False

        self.status_debug_logging = bool(ace_config.get("status_debug_logging", False))
        self.supervision_enabled = bool(ace_config.get("ace_connection_supervision", True))
        self.configured_protocol_name = normalize_protocol_name(
            ace_config.get("protocol", "auto")
        )
        self.protocol_name = active_protocol_name or resolve_protocol_name(self.configured_protocol_name)
        self.protocol = protocol or create_protocol_adapter(self.protocol_name)
        self.transport_spec = self.protocol.get_transport_spec()
        self.bus_session = bus_session

        self.serial_mgr = serial_mgr or AceSerialManager(
            self.gcode,
            self.reactor,
            instance_num,
            ace_enabled=ace_enabled,
            status_debug_logging=self.status_debug_logging,
            supervision_enabled=self.supervision_enabled,
            protocol=self.protocol,
            target_usb_location=target_usb_location,
        )
        if not self.transport_spec.shared_bus:
            self.serial_mgr.set_heartbeat_callback(self._on_heartbeat_response)
        self.serial_mgr.set_on_connect_callback(self._on_ace_connect)
        self._dryer_start_logged = False  # prevent duplicate dryer start messages
        self._shared_bus_heartbeat_timer = None
        # Set by ace2_ota.Ace2FirmwareUpdater for the length of an IAP run:
        # a status poll interleaved with the image transfer is a request the
        # bootloader cannot answer, and its timeouts feed the disconnect logic.
        self.firmware_update_active = False

    @property
    def tool_offset(self):
        """Global tool number of this unit's slot 0. Looked up on use: the
        tool base is set at klippy:connect, after the instance exists."""
        return get_tool_offset(self.instance_num)

    def set_firmware_update_active(self, active):
        """Suspend (True) or resume (False) this box's shared-bus status polls."""
        self.firmware_update_active = bool(active)

    def rebind_transport(
        self,
        protocol,
        protocol_name,
        baud,
        serial_mgr=None,
        bus_session=None,
        target_usb_location=None,
    ):
        """Swap this instance's protocol/transport in place.

        Used by ``AceManager`` re-detection (``ACE_REDETECT``) to recover an
        instance that was mis-typed by an empty/incomplete startup USB scan -
        e.g. an instance frozen on ``ace1_json`` because its ACE2 RS-485 adapter
        enumerated late, leaving it unable to ever find its port.

        Only the protocol adapter, serial transport, bound bus session and baud
        change; instance identity is preserved so inventory, tool mapping,
        sensors and monitors that already reference this object stay valid.

        Callers must gate the *decision* to re-type on positive evidence
        (ACE2 ``DISCOVER_DEVICE`` confirming an unbound unit) - this method only
        performs the swap.
        """
        was_enabled = True
        if self.serial_mgr is not None:
            is_enabled = getattr(self.serial_mgr, "is_ace_pro_enabled", None)
            if callable(is_enabled):
                was_enabled = bool(is_enabled())

        self.protocol = protocol
        self.protocol_name = protocol_name
        self.transport_spec = protocol.get_transport_spec()
        self.baud = baud
        self.bus_session = bus_session
        self.serial_mgr = serial_mgr or AceSerialManager(
            self.gcode,
            self.reactor,
            self.instance_num,
            ace_enabled=was_enabled,
            status_debug_logging=self.status_debug_logging,
            supervision_enabled=self.supervision_enabled,
            protocol=self.protocol,
            target_usb_location=target_usb_location,
        )
        if not self.transport_spec.shared_bus:
            self.serial_mgr.set_heartbeat_callback(self._on_heartbeat_response)
        self.serial_mgr.set_on_connect_callback(self._on_ace_connect)

    def _prepare_request(self, request):
        """Normalize request and attach ACE2 shared-bus target when known."""
        prepared_request = self.protocol.normalize_request(request)
        if not self.transport_spec.shared_bus or self.bus_session is None:
            return prepared_request

        command_name = str(prepared_request.get("command", "")).strip().upper()
        if command_name in {"DISCOVER_DEVICE", "ASSIGN_DEVICE_ID"}:
            return prepared_request

        device = self.bus_session.get_device_for_instance(self.instance_num)
        if device is None or device.device_id is None:
            raise RuntimeError(
                f"ACE[{self.instance_num}]: Shared-bus request '{command_name or 'UNKNOWN'}' "
                "requires an assigned target device_id"
            )

        prepared_request["target_device_id"] = device.device_id
        return prepared_request

    @property
    def manager(self):
        """Get the AceManager instance for this ACE unit."""
        return INSTANCE_MANAGERS.get(self.instance_num)

    def capture_diagnostics(self, reason):
        """SV08: read the OpenACE feed assist event history and snapshot into
        klippy.log (only on firmware that advertises them; never raises)."""
        try:
            diag = getattr(self, "_assist_diag", None)
            if diag is None:
                from .assist_diag import AssistDiagnostics
                diag = self._assist_diag = AssistDiagnostics(self)
            return diag.capture(reason)
        except Exception as e:
            logging.warning(f"ACE[{self.instance_num}]: diagnostics capture error: {e}")
            return False

    RUNTIME_RETRY_S = 10.0
    RUNTIME_APPLY_HOLD_S = 20.0  # longest a reconnect holds the assist restore for the settings
    RUNTIME_PRINT_HOLD_S = 6.0   # the same in a print, where the extruder is waiting for the ACE
    RUNTIME_HOMING_S = 40.0      # settings repeated this long while the ACE is not ready yet
    RUNTIME_ASSIST_PAUSE_S = 2.0  # assist stop to settings write
    RUNTIME_RETRIES = 5

    def apply_runtime_settings(self, attempt=0):
        """SV08: write the configured OpenACE RAM-only settings again, since the ACE
        forgets them on every reset (preload_mm, unwind1a host_stop_rewind_mm,
        preloadmode1a auto_preload_mode). Never raises; a refusal (busy, e.g. assist
        restored mid-print) leaves the firmware value.
        Automatic preload on (mode 1/2) with a configured preload_mm: it is switched
        off first and back on only once the ACE has taken preload_mm, which it refuses
        while an insertion is pending (2026-12-01: mode 2 got in, 350 mm did not, and
        a new spool would have been pushed the stock 650 mm, past the splitter)."""
        try:
            from .assist_diag import preload_mode_supported, runtime_keys
            info = getattr(self.serial_mgr, "device_info", None)
            keys = runtime_keys(info)
            value = self.runtime_setting
            mode = value("auto_preload_mode") if "auto_preload_mode" in keys else -1
            notes = []
            if mode >= 0 and not preload_mode_supported(mode, info):
                notes.append(f"auto_preload_mode {mode} needs preloadmode2a, using 2")
                mode = 2
            preload = value("preload_mm") if "preload_mm" in keys else -1
            writes = [(name, v) for name, v in (
                ("preload_mm", preload),
                *((n, value(n)) for n in ("insertion_filter_ms", "assist_segment_mm", "assist_speed",
                                          "host_stop_rewind_mm", "input_loss_rewind_mm",
                                          "rfid_spi_speed", "cdc_tx")))
                if v >= 0 and name in keys]
            gated = mode > 0 and preload >= 0
            if gated:
                writes.insert(0, ("auto_preload_mode", 0))
            elif mode >= 0:
                writes.append(("auto_preload_mode", mode))
            if not writes:
                self._runtime_apply_until = 0.
                return False
            diag = getattr(self, "_assist_diag", None)
            if diag is None:
                from .assist_diag import AssistDiagnostics
                diag = self._assist_diag = AssistDiagnostics(self)

            retry = attempt < self.RUNTIME_RETRIES
            retry_note = f", retrying in {self.RUNTIME_RETRY_S:.0f} s" if retry else ""

            def schedule_retry():
                if retry:
                    self.reactor.register_callback(
                        lambda e: self.apply_runtime_settings(attempt + 1),
                        self.reactor.monotonic() + self.RUNTIME_RETRY_S)

            def pause_assist(lines):
                # Outside a print the ACE keeps assisting the loaded slot across a host
                # restart and refuses every setting while it does: stop it once, write
                # again, and let the heartbeat restore it (held until the write is done).
                slot = getattr(self, "_feed_assist_index", -1)
                if slot < 0:  # host restart: the ACE still assists the slot queued for restore
                    slot = getattr(self, "_pending_feed_assist_restore", -1)
                hold = getattr(self, "_runtime_apply_until", 0.)
                now = self.reactor.monotonic() if hold else 0.
                if hold and not self.is_ready() and now < getattr(self, "_runtime_apply_latest", 0.):
                    # no assist can start before the ACE is ready: holding on costs nothing
                    hold = self._runtime_apply_until = max(hold, now + 1.0)
                if (now < hold
                        and any(": busy" in line for line in lines)
                        and not any("feed assist owns the unit" in line for line in lines)):
                    # still homing after its reset: again while the assist restore is held
                    self.reactor.register_callback(
                        lambda e: self.apply_runtime_settings(attempt), now + 0.5)
                    return True
                if (attempt or slot < 0 or self._is_printing_or_paused()
                        or not any("feed assist owns the unit" in line for line in lines)):
                    return False
                self._feed_assist_index = slot
                if not self._send_feed_assist_stop(slot):
                    return False
                self._pending_feed_assist_restore = slot
                self._feed_assist_restore_attempts = 0
                self._runtime_apply_until = self.reactor.monotonic() + self.RUNTIME_APPLY_HOLD_S
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: feed assist on slot {slot} paused to write the runtime settings")
                self.reactor.register_callback(
                    lambda e: self.apply_runtime_settings(attempt + 1),
                    self.reactor.monotonic() + self.RUNTIME_ASSIST_PAUSE_S)
                return True

            def report(lines):
                if pause_assist(lines):
                    return
                self._runtime_apply_until = 0.
                lines = notes + lines
                # mode 3 is refused while a preload is queued or an insertion pending
                if mode >= 0 and f"auto_preload_mode={mode}: ok" not in lines:
                    lines.append(f"auto_preload_mode {mode} not accepted{retry_note}")
                    schedule_retry()
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: runtime setting from the config: " + "; ".join(lines))

            def then_enable(lines):
                if f"preload_mm={preload}: ok" in lines:
                    diag.runtime_config([("auto_preload_mode", mode)], lambda more: report(lines + more))
                    return
                if pause_assist(lines):
                    return
                self._runtime_apply_until = 0.
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: runtime setting from the config: "
                    + "; ".join(notes + lines + ["automatic preload left off until preload_mm"
                                                 f" is accepted{retry_note}"]))
                schedule_retry()

            diag.runtime_config(writes, then_enable if gated else report)
            return True
        except Exception as e:
            self._runtime_apply_until = 0.
            logging.warning(f"ACE[{self.instance_num}]: runtime settings not applied: {e}")
            return False

    def _record_stat(self, name, amount=1):
        """SV08: add to the manager's usage counters; never raises."""
        try:
            mgr = self.manager
            if mgr is not None:
                mgr.record_stat(name, amount)
        except Exception:
            pass

    @property
    def state(self):
        """Shortcut to the centralised :class:`PersistentState`."""
        return self.manager.state

    RUNTIME_OVERRIDES_VAR = "ace_runtime_overrides"
    # runtime settings with a [ace] config option (runtime_<name>); the others come
    # only from values saved with ACE_RUNTIME_CONFIG SAVE=1
    RUNTIME_CONFIG_ATTRS = {"preload_mm": "runtime_preload_mm",
                            "host_stop_rewind_mm": "runtime_host_stop_rewind_mm",
                            "input_loss_rewind_mm": "runtime_input_loss_rewind_mm",
                            "auto_preload_mode": "runtime_auto_preload_mode",
                            "rfid_spi_speed": "runtime_rfid_spi_speed",
                            "cdc_tx": "runtime_cdc_tx"}

    def runtime_overrides(self):
        """Settings saved from Mainsail / ACE_RUNTIME_CONFIG SAVE=1 for this unit."""
        try:
            saved = self.manager.state.get(self.RUNTIME_OVERRIDES_VAR, {}) or {}
            return dict(saved.get(str(self.instance_num), {}) or {})
        except Exception:
            return {}

    def save_runtime_overrides(self, values):
        """values: {name: value}, None drops a saved value. Kept across restarts."""
        saved = dict(self.manager.state.get(self.RUNTIME_OVERRIDES_VAR, {}) or {})
        mine = dict(saved.get(str(self.instance_num), {}) or {})
        for name, v in values.items():
            if v is None:
                mine.pop(name, None)
            else:
                mine[name] = int(v)
        saved[str(self.instance_num)] = mine
        self.manager.state.set_and_save(self.RUNTIME_OVERRIDES_VAR, saved)

    def runtime_setting(self, name):
        """The value to write at connect: a saved one wins over the config; -1 = leave it."""
        saved = self.runtime_overrides()
        if name in saved:
            return int(saved[name])
        attr = self.RUNTIME_CONFIG_ATTRS.get(name)
        return int(getattr(self, attr, -1)) if attr else -1

    def _register_tool_macros(self):
        """Register T0-T3 (or T4-T7, etc.) macros for this instance."""
        try:
            for slot_idx in range(self.SLOT_COUNT):
                tool_num = self.tool_offset + slot_idx

                # Create closure to capture current slot_idx
                def make_tool_handler(idx):
                    def handler(gcmd):
                        gcmd.respond_info(
                            f"ACE: Tool change to T{tool_num} "
                            f"(slot {idx}, instance {self.instance_num})"
                        )
                    return handler

                desc = f"ACE tool macro - slot {slot_idx} of instance {self.instance_num}"
                self.gcode.register_command(f"T{tool_num}", make_tool_handler(slot_idx), desc=desc)

            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Registered tool macros "
                f"T{self.tool_offset}-T{self.tool_offset + self.SLOT_COUNT - 1}"
            )
        except Exception as e:
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Failed to register tool macros: {e}"
            )

    def send_request(self, request, callback):
        """Queue a normal request."""
        self.serial_mgr.send_request(
            self._prepare_request(request),
            callback,
        )

    def send_high_prio_request(self, request, callback):
        """Queue high-priority request."""
        self.serial_mgr.send_high_prio_request(
            self._prepare_request(request),
            callback,
        )

    def _send_shared_bus_heartbeat_request(self):
        """Send one targeted ACE2 status poll over shared transport."""
        if not self.transport_spec.shared_bus or not self.serial_mgr.is_connected():
            return
        if self.firmware_update_active:
            return

        request = self.protocol.build_get_status_request()
        self.send_high_prio_request(request, self._on_heartbeat_response)

    def _shared_bus_heartbeat_tick(self, eventtime):
        """Periodically poll one ACE2 logical instance on shared transport."""
        try:
            self._send_shared_bus_heartbeat_request()
        except Exception as exc:
            logging.warning(
                "ACE[%s]: Shared-bus heartbeat error: %s",
                self.instance_num,
                exc,
            )
        return eventtime + self.heartbeat_interval

    def start_shared_bus_heartbeat(self):
        """Start or refresh shared-bus status polling after bus init completes."""
        if not self.transport_spec.shared_bus:
            return

        self._send_shared_bus_heartbeat_request()
        if self._shared_bus_heartbeat_timer is None:
            self._shared_bus_heartbeat_timer = self.reactor.register_timer(
                self._shared_bus_heartbeat_tick,
                self.reactor.NOW,
            )

    def request_shared_bus_info_refresh(self):
        """Refresh device info through targeted ACE2 get_info after bus init."""
        if not self.transport_spec.shared_bus or not self.serial_mgr.is_connected():
            return

        request = self.protocol.build_get_info_request()
        self.send_high_prio_request(request, self.serial_mgr.handle_info_response)

    RFID_FIELDS = ("sku", "brand", "icon_type", "extruder_temp", "hotbed_temp", "diameter",
                   "total", "filament_length_m", "spool_weight_g", "current", "uid")

    PROFILE_FIELDS = ("filament_id", "source", "name", "custom_name", "orca_filament_id")

    def _has_profile(self, idx):
        inv = self.inventory[idx]
        return bool((inv.get("material") or "").strip() or inv.get("temp")
                    or any(inv.get("color") or []) or inv.get("filament_id") or inv.get("rfid"))

    def _clear_profile(self, idx):
        """Slot emptied: drop the whole profile (tag fields included)."""
        self._clear_rfid_fields(idx)
        inv = self.inventory[idx]
        for key in self.PROFILE_FIELDS:
            inv.pop(key, None)
        inv.update(material="", color=[0, 0, 0], temp=0)

    def _clear_rfid_fields(self, idx):
        """Drop the tag fields of a slot; material/color/temp stay for print continuity."""
        inv = self.inventory[idx]
        for key in self.RFID_FIELDS:
            inv.pop(key, None)
        inv["rfid"] = False
        if inv.get("source") == "rfid":   # the kept profile now describes an untagged spool
            inv["source"] = "library"
        self._pending_rfid_queries.discard(idx)

    def _handle_rfid_info_response(self, slot_idx, response):
        """Apply a get_filament_info response to the local inventory."""
        self._pending_rfid_queries.discard(slot_idx)

        if response and response.get("code") == 0 and "result" in response:
            result = response["result"]

            # Check if actual RFID tag is present (not just non-RFID spool)
            rfid_state = result.get("rfid", 0)

            # Don't overwrite manual data for non-RFID spools or empty slots.
            if rfid_state != RFID_STATE_IDENTIFIED:
                logging.info(
                    f"ACE[{self.instance_num}]: Slot {slot_idx} - No RFID tag (rfid={rfid_state}), "
                    f"skipping inventory update to preserve manual data; "
                    f"rfid_diag={result.get('rfid_diag')}"
                )
                return

            diag = result.get("rfid_diag")
            if isinstance(diag, dict) and diag.get("partial") is True:
                logging.info(f"ACE[{self.instance_num}]: Slot {slot_idx} partial RFID; "
                             f"preserving inventory; rfid_diag={diag}")
                return

            sku = result.get("sku", "")
            brand = result.get("brand", "")
            material = result.get("type", "")
            icon_type = result.get("icon_type")
            colors_array = result.get("colors")
            rfid_color = None
            if colors_array and len(colors_array) > 0:
                first_color = (
                    colors_array[0]
                    if isinstance(colors_array[0], (list, tuple))
                    else colors_array
                )
                if len(first_color) >= 3:
                    rfid_color = [first_color[0], first_color[1], first_color[2]]
            else:
                direct_color = result.get("color")
                if (direct_color and len(direct_color) >= 3
                        and any(component > 0 for component in direct_color[:3])):
                    rfid_color = [direct_color[0], direct_color[1], direct_color[2]]
            extruder_temp = result.get("extruder_temp", {})
            hotbed_temp = result.get("hotbed_temp", {})
            diameter = result.get("diameter")
            total = result.get("total")
            current = result.get("current")

            temp_min = extruder_temp.get("min", 0)
            temp_max = extruder_temp.get("max", 0)
            temp_mode = self.ace_config.get("rfid_temp_mode", "average")

            # Some RFID reads come back "identified" but with no actual
            # temperature/material payload (e.g. a blank/unreadable tag).
            # Only compute a usable temp when we have real data to derive it
            # from - otherwise leave any existing (e.g. manually-set) temp
            # alone instead of clobbering it with a bogus 0/default value.
            have_temp_data = True
            if temp_min > 0 or temp_max > 0:
                if temp_mode == "min" and temp_min > 0:
                    rfid_temp = temp_min
                elif temp_mode == "max" and temp_max > 0:
                    rfid_temp = temp_max
                elif temp_min > 0 and temp_max > 0:
                    rfid_temp = (temp_min + temp_max) // 2
                elif temp_max > 0:
                    rfid_temp = temp_max
                else:
                    rfid_temp = temp_min
            elif material and material in self.MATERIAL_TEMPS:
                rfid_temp = self.MATERIAL_TEMPS[material]
            else:
                rfid_temp = self.DEFAULT_TEMP
                have_temp_data = False

            if 0 <= slot_idx < self.SLOT_COUNT:
                inv = self.inventory[slot_idx]
                inv["rfid"] = True   # also when the read came from a re-query
                logging.info(f"ACE[{self.instance_num}]: Slot {slot_idx} rfid_diag={result.get('rfid_diag')}")

                if material:
                    inv["material"] = material

                old_temp = inv.get("temp", 0)
                if have_temp_data and rfid_temp != old_temp:
                    inv["temp"] = rfid_temp
                elif not have_temp_data:
                    # Preserve existing temp (e.g. manually set via dashboard)
                    # instead of zeroing it out with no usable RFID data.
                    rfid_temp = old_temp

                if rfid_color:
                    inv["color"] = rfid_color

                if sku:
                    inv["sku"] = sku
                if brand:
                    inv["brand"] = brand
                if icon_type is not None:
                    inv["icon_type"] = icon_type
                if extruder_temp:
                    inv["extruder_temp"] = extruder_temp
                if hotbed_temp:
                    inv["hotbed_temp"] = hotbed_temp
                if diameter is not None:
                    inv["diameter"] = diameter
                if total is not None:
                    inv["total"] = total
                if current is not None:
                    inv["current"] = current
                # OpenACE stage C: real tag length/weight (stock total=330 is a constant)
                for key in ("filament_length_m", "spool_weight_g", "uid"):
                    if result.get(key):
                        inv[key] = result[key]
                    else:
                        inv.pop(key, None)
                # OpenACE uidmove: a tag read on this slot is no longer on any other slot
                # (the firmware cleared the old record, event 69)
                uid = inv.get("uid")
                for other in range(self.SLOT_COUNT):
                    if uid and other != slot_idx and self.inventory[other].get("uid") == uid:
                        self._clear_rfid_fields(other)
                        self.gcode.respond_info(f"ACE[{self.instance_num}]: tag {uid} moved from "
                                                f"slot {other} to slot {slot_idx}: slot {other} tag data cleared")

                # The library profile of this SKU wins over the tag's own fields
                # (a Bambu tag often arrives with only its SKU).
                library = getattr(self.manager, "filament_library", None) if self.manager else None
                if library is not None:
                    profile = self.manager.library_resolve_tag(
                        self, slot_idx, sku, material, rfid_color, brand,
                        rfid_temp if have_temp_data else None)
                    if profile is not None:
                        rfid_temp = inv.get("temp", rfid_temp)
                        rfid_color = inv.get("color") or rfid_color

                color_str = (
                    f"RGB({rfid_color[0]},{rfid_color[1]},{rfid_color[2]})"
                    if rfid_color else "none"
                )
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Slot {slot_idx} RFID full data -> "
                    f"sku={sku}, temp={rfid_temp}°C (min={temp_min}, max={temp_max}), "
                    f"color={color_str}, hotbed={hotbed_temp}, brand={brand}"
                )

                if self.manager:
                    self.manager._sync_inventory_to_persistent(self.instance_num, flush=False)
        else:
            msg = response.get("msg", "Unknown") if response else "No response"
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: get_filament_info failed for slot {slot_idx}: {msg}"
            )

    def handle_shared_bus_filament_info_response(self, response):
        """Replay a late shared-bus get_filament_info reply if the slot is still pending."""
        if not self.transport_spec.shared_bus:
            return False

        result = response.get("result") or {}
        slot_idx = result.get("index")
        if not isinstance(slot_idx, int) or slot_idx not in self._pending_rfid_queries:
            return False

        self._handle_rfid_info_response(slot_idx, response)
        return True

    def _hurry(self):
        """A wait is watching the ACE status: poll it fast meanwhile."""
        hurry = getattr(getattr(self, "serial_mgr", None), "hurry", None)
        if callable(hurry):
            hurry()

    def _log_wait(self, what, seconds):
        logging.info(f"ACE[{self.instance_num}]: waited {seconds:.2f}s for {what}")

    def wait_ready(self, on_wait_cycle=None, timeout_s=60.0):
        """Wait for ACE unit to be ready with a hard timeout."""
        waited = 0.0
        interval = 0.1
        total_wait = 0.0
        started = self.reactor.monotonic()

        while self._info.get("status") != "ready":
            self._hurry()
            self.reactor.pause(self.reactor.monotonic() + interval)
            waited += interval
            total_wait += interval

            if waited >= 25.0:
                self.send_high_prio_request(
                    request=self.protocol.build_get_status_request(),
                    callback=self._status_update_callback
                )
                waited = 0.0

            if on_wait_cycle is not None:
                on_wait_cycle()

            if total_wait >= timeout_s:
                raise TimeoutError(
                    f"ACE[{self.instance_num}]: wait_ready timed out after {timeout_s:.0f}s"
                )
        if total_wait:
            self._log_wait("ready", self.reactor.monotonic() - started)

    def is_ready(self):
        """Check if ACE is ready."""
        return self._info.get("status") == "ready"

    def _update_feed_assist(self, slot_index):
        """Update feed assist state: enable if slot >= 0, disable if -1."""
        if slot_index == -1:
            self._disable_feed_assist(slot_index)
        else:
            self._enable_feed_assist(slot_index)

    def set_slot_park_state(self, slot, state):
        """Record where a slot's filament was last left by the driver.

        Every feed/retract request marks the slot "unknown"; only a completed,
        sensor-verified operation marks it "parked" or "loaded" afterwards.
        """
        if state not in SLOT_PARK_STATES:
            raise ValueError(f"Invalid slot park state: {state}")
        if 0 <= slot < self.SLOT_COUNT and self.slot_park_state[slot] != state:
            logging.info(
                f"ACE[{self.instance_num}]: slot {slot} park_state "
                f"{self.slot_park_state[slot]} -> {state}"
            )
            self.slot_park_state[slot] = state

    def _get_current_feed_assist_index(self):
        """Get the current feed assist slot index (-1 if disabled)."""
        return self._feed_assist_index

    def _is_slot_empty(self, slot_index):
        """Return True if ACE reports the given slot as empty."""
        for slot in self._info.get("slots", []):
            if slot.get("index") == slot_index:
                slot_status = normalize_ace_slot_state(slot.get("status"))
                return slot_status == AceSlotStateMachineState.EMPTY.value
        return False

    def _get_slot_feed_error(self, slot_index):
        """Return the firmware-reported slot error detail, or None.

        ACE2 reports a per-slot error state ("gear_err") when a commanded
        feed cannot make progress, with the fault in status_detail
        (feed_error/rollback_error/assist_error/preload_error/stuck_error/
        tangled_error/motor_error).  The state list has gear_err for ACE1
        too, but no ACE1 has been seen reporting it; there a blocked feed
        runs into the sensor timeout instead.
        On ACE2 the firmware aborts a blocked feed by itself after ~18 s —
        polling this during sensor waits turns a minutes-long blind timeout
        into a fast, precise failure.
        """
        for slot in self._info.get("slots", []):
            if slot.get("index") == slot_index:
                status = normalize_ace_slot_state(slot.get("status"))
                if status == AceSlotStateMachineState.GEAR_ERR.value:
                    return slot.get("status_detail") or status
                return None
        return None

    def _is_printing_or_paused(self):
        """Check if printer is in a printing or paused state.

        Returns:
            bool: True if printing or paused, False otherwise
        """
        print_stats = self.printer.lookup_object("print_stats", None)
        if not print_stats:
            return False

        try:
            stats = print_stats.get_status(self.reactor.monotonic())
            state = (stats.get("state") or "").lower()
            return state in ["printing", "paused"]
        except Exception:
            return False

    def _enable_feed_assist(self, slot_index):
        """Enable feed assist for smooth filament loading."""
        self._feed_assist_index = slot_index
        self._fa_enabled_at = self.reactor.monotonic()  # see _reconcile_reported_feed_assist
        self._feed_assist_topology_position = self.serial_mgr.get_usb_topology_position()

        def callback(response):
            if self._feed_assist_start_accepted(response):
                armed = (response.get("result") or {}).get("armed")
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Feed assist enabled on slot {slot_index}"
                    # fa_arm_status firmware: accepted while the selector still moves
                    + (" (accepted, selector still moving - not armed yet)" if armed is False else "")
                )
                self.state.set(
                    f"ace_feed_assist_index_{self.instance_num}",
                    slot_index
                )
            elif response and response.get("code") == 0:
                # SV08: refused although code 0 - not armed; retry through the
                # pending restore once the ACE is ready again
                if self._feed_assist_index == slot_index:
                    self._feed_assist_index = -1
                self._pending_feed_assist_restore = slot_index
                self._feed_assist_restore_attempts = 0
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Feed assist on slot {slot_index} refused by"
                    f" the ACE ({response.get('msg') or 'no message'}) - retrying when ready"
                )
                self.capture_diagnostics("feed assist refused")
            else:
                msg = response.get("msg", "Unknown") if response else ""
                logging.warning(
                    f"ACE[{self.instance_num}]: Feed assist enable failed: {msg}"
                )

        self.wait_ready()
        request = self.protocol.build_start_feed_assist_request(slot_index)
        self.send_request(request, callback)
        # ACE1: stays 'ready' during feed assist, so wait confirms the command was processed.
        # ACE2: transitions to 'busy' the moment feed assist starts and never returns to
        # 'ready' until STOP_FEED_ASSIST is received.  Calling wait_ready() here on ACE2
        # would block forever.
        if not self.protocol.feed_assist_causes_busy():
            self.wait_ready()

    def _await_feed_assist_armed(self, slot_index, timeout_s=15.0):
        """SV08: wait until the ACE reports feed assist armed (fa_arm_status firmware).
        The ACE accepts the start while its selector still moves and pushes only once
        armed; an extruder pull before that drains the buffer and tensions the filament
        against the Orbiter, tripping its tangle switch. Other firmware: no wait."""
        end = time.time() + timeout_s
        while True:
            fa = self._info.get("feed_assist")
            if not isinstance(fa, dict):
                return True
            if fa.get("armed") or fa.get("phase") in ("armed_wait_buffer", "commanded_push"):
                self._log_wait(f"slot {slot_index} assist armed", timeout_s - (end - time.time()))
                return True
            if time.time() >= end:
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: feed assist on slot {slot_index} not armed after "
                    f"{timeout_s:.0f}s (phase {fa.get('phase')}), going on")
                return False
            self._hurry()
            self.dwell(0.1)

    def _await_filament_released(self, slot_index, timeout_s=10.0):
        """SV08: wait until the ACE has finished the feed assist stop (rewind, selector
        back to free) on two fresh status reports, so the extruder moves the filament
        without the ACE gripping it (tip forming). The stop wait trusts the cached
        'ready' the ACE reports before it starts its rewind. With the OpenACE live
        snapshot (diagnostics_live_interval) the selector must also read neutral, Z0."""
        started_m = self.reactor.monotonic()
        end = started_m + timeout_s
        started = time.time()
        last, good = self._info, 0  # the cached reply may predate the stop

        def selector_free():
            snap = getattr(getattr(self, "_assist_diag", None), "snapshot", None)
            if not isinstance(snap, dict) or "selector" not in snap:
                return True  # shortcut: no live snapshot, the status reply alone decides
            # the selector reaches Z0 before the cleanup rewind: assist_stop_complete
            # (when the firmware reports it) covers the rewind too
            return (snap.get("time", 0) > started and list(snap["selector"]) == [0, 0]
                    and snap.get("assist_stop_complete") is not False)
        while True:
            info = self._info
            if info is not last:  # every status reply replaces _info
                last = info
                slots = info.get("slots") or []
                slot_status = slots[slot_index].get("status") if slot_index < len(slots) else None
                fa = info.get("feed_assist")
                fa_off = not isinstance(fa, dict) or fa.get("phase") in (None, "off")
                free = (info.get("status") == "ready" and fa_off
                        and slot_status not in ("shifting", "unwinding", "feeding"))
                good = good + 1 if free else 0
            if good >= 2 and selector_free():
                self._log_wait(f"slot {slot_index} released", self.reactor.monotonic() - started_m)
                return True
            if self.reactor.monotonic() >= end:
                snap = getattr(getattr(self, "_assist_diag", None), "snapshot", None) or {}
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: slot {slot_index} not confirmed released after "
                    f"{timeout_s:.0f}s (status {self._info.get('status')}, selector "
                    f"{snap.get('selector', 'unknown')}), going on")
                return False
            self._hurry()
            self.reactor.pause(self.reactor.monotonic() + 0.1)

    def _disable_feed_assist(self, slot_index):
        """Disable feed assist and wait until the ACE has stopped."""
        if self._send_feed_assist_stop(slot_index):
            self._await_feed_assist_stopped()

    def _send_feed_assist_stop(self, slot_index):
        """Ask the ACE to stop assisting slot_index; returns whether there
        was anything to stop. The filament must not be moved before
        _await_feed_assist_stopped() has returned - a caller with other
        work to do first sends, does it, then waits."""
        if slot_index < 0:
            # Feed assist is never active on a negative slot index; nothing to disable.
            # This guards against callers that pass _feed_assist_index directly when
            # feed assist was already off (-1), which would otherwise bypass the check
            # below and send a spurious STOP_FEED_OR_ROLLBACK command.
            return False
        if self._feed_assist_index != slot_index:
            logging.warning(
                f"ACE[{self.instance_num}]: Feed assist not active on slot {slot_index}"
            )
            return False

        self._feed_assist_index = -1
        self._feed_assist_topology_position = None

        def callback(response):
            if response and response.get("code") == 0:
                logging.info(
                    f"ACE[{self.instance_num}]: Feed assist disabled for slot {slot_index}"
                )
                self.state.set(
                    f"ace_feed_assist_index_{self.instance_num}",
                    -1
                )
            else:
                msg = response.get("msg", "Unknown") if response else ""
                logging.warning(
                    f"ACE[{self.instance_num}]: Feed assist disable failed: {msg}"
                )

        # ACE1: stays 'ready' during feed assist, so this pre-send wait guards against
        # sending STOP while the device is processing something else.
        # ACE2: is 'busy' *because* feed assist is active.  The only way to make it ready
        # again is to send STOP_FEED_ASSIST, so waiting for 'ready' first is a deadlock.
        if not self.protocol.feed_assist_causes_busy():
            self.wait_ready()
        request = self.protocol.build_stop_feed_assist_request(slot_index)
        self.send_request(request, callback)
        self._feed_assist_stop_sent_at = self.reactor.monotonic()
        return True

    def _await_feed_assist_stopped(self):
        """Wait out a _send_feed_assist_stop(): FEED_ASSIST_STOP_SETTLE_S
        since the send, then (ACE1) until the ACE reports ready."""
        settle_left = (self._feed_assist_stop_sent_at + FEED_ASSIST_STOP_SETTLE_S
                       - self.reactor.monotonic())
        if settle_left > 0:
            self.dwell(settle_left)
        # ACE2: the device only leaves 'busy' once it has processed STOP_FEED_ASSIST,
        # and the cached status is refreshed via the 1 Hz heartbeat.  If a heartbeat
        # times out around print-end, wait_ready() can stall for up to 60s before
        # giving up
        if not self.protocol.feed_assist_causes_busy():
            self.wait_ready()

    def stop_activity_on_shutdown(self):
        """Best-effort stop of ACE-side activity after a Klipper shutdown.

        Called from the klippy:shutdown handler (M112 / emergency stop, fatal
        MCU error). A shutdown halts every Klipper MCU, but the ACE is not one
        of them: an active feed assist keeps pushing filament into a toolhead
        that no longer extrudes, and a feed/retract already sent keeps running
        to its full length.

        Runs in shutdown state, so it only queues high-priority requests (the
        serial writer timer keeps running): no wait_ready(), no dwell(), no
        G-code. Never raises.

        Returns:
            list: Short descriptions of what was asked to stop.
        """
        if not self.stop_ace_on_shutdown:
            return []
        try:
            if not self.serial_mgr.is_connected():
                return []
        except Exception:
            return []

        actions = []

        fa_slot = self._feed_assist_index
        if fa_slot >= 0:
            actions.append((
                f"feed assist on slot {fa_slot}",
                lambda: self.protocol.build_stop_feed_assist_request(fa_slot),
            ))
            self._feed_assist_index = -1
            self._feed_assist_topology_position = None
            # The print is over after a shutdown: do not restore feed assist on
            # the reconnect that follows FIRMWARE_RESTART. The next tool
            # selection re-enables it as usual.
            self.state.set(f"ace_feed_assist_index_{self.instance_num}", -1)

        for slot in self._info.get("slots", []):
            idx = slot.get("index")
            if not isinstance(idx, int) or idx == fa_slot:
                continue
            status = normalize_ace_slot_state(slot.get("status"))
            if status == AceSlotStateMachineState.FEEDING.value:
                actions.append((
                    f"feed on slot {idx}",
                    lambda i=idx: self.protocol.build_stop_feed_filament_request(i),
                ))
            elif status == AceSlotStateMachineState.UNWINDING.value:
                actions.append((
                    f"retract on slot {idx}",
                    lambda i=idx: self.protocol.build_stop_unwind_filament_request(i),
                ))

        if self.stop_dryer_on_shutdown:
            dryer = self._info.get("dryer_status") or self._info.get("dryer") or {}
            if self._dryer_active or dryer.get("status") == "drying":
                self._dryer_active = False
                actions.append(("dryer", self.protocol.build_stop_drying_request))

        stopped = []
        for what, build_request in actions:
            def callback(response, what=what):
                if response and response.get("code") == 0:
                    logging.info(
                        f"ACE[{self.instance_num}]: Shutdown - {what} stopped"
                    )
                else:
                    msg = response.get("msg", "Unknown") if response else "no response"
                    logging.warning(
                        f"ACE[{self.instance_num}]: Shutdown - stopping {what} failed: {msg}"
                    )
            try:
                self.send_high_prio_request(build_request(), callback)
                stopped.append(what)
            except Exception:
                logging.exception(
                    f"ACE[{self.instance_num}]: Shutdown - could not queue stop of {what}"
                )

        return stopped

    def _ensure_feed_assist_off_for_motion(self, slot, action):
        """Disable any active feed assist before a FEED/RETRACT command.

        ACE2 stays 'busy' the whole time feed assist is active and silently
        ignores feed/retract commands for ANY slot on the same device
        (recovery cycling does nothing while assist is active on another
        slot, and wait_ready() stalls too).
        Callers historically disabled assist only for the slot they were
        about to move, which no-ops in _disable_feed_assist when the assist
        is on a different slot. This guard runs in every motion primitive
        so no call path can send motion into a device blocked by assist.
        """
        active = self._feed_assist_index
        if active < 0:
            return
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: Feed assist active on slot {active} - "
            f"disabling before {action} on slot {slot}"
        )
        self._disable_feed_assist(active)

    def _feed(self, slot, length, speed, callback=None):
        """Feed filament from slot."""
        self._ensure_feed_assist_off_for_motion(slot, "feed")
        self.set_slot_park_state(slot, SLOT_PARK_STATE_UNKNOWN)
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: _feed() -> slot={slot}, "
            f"length={length}mm, speed={speed}mm/s"
        )

        if callback is None:
            def callback(response):
                if response and response.get("msg") == "FORBIDDEN":
                    msg = f"ACE[{self.instance_num}]: Feed forbidden"
                    self.gcode.respond_info(f"{msg}: {response}")
                elif response and response.get("code", 0) != 0:
                    msg = f"ACE[{self.instance_num}]: Feed error: {response.get('msg')}"
                    self.gcode.respond_info(msg)

        request = self.protocol.build_feed_filament_request(slot, length, speed)
        self.gcode.respond_info(f"ACE[{self.instance_num}]: Sending request: {request}")
        self.send_request(request, callback)

    def _stop_feed(self, slot):
        """Stop feeding filament."""
        def callback(response):
            if response and response.get("code") != 0:
                msg = response.get("msg", "Unknown error")
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Stop feed error: {msg}"
                )
            elif response:
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Stop feed successful: {response}"
                )

        request = self.protocol.build_stop_feed_filament_request(slot)
        self.send_high_prio_request(request, callback)

    def _make_sensor_trigger_monitor(self, sensor_type):
        """
        Create a sensor trigger time monitor callback.

        Args:
            sensor_type: SENSOR_TOOLHEAD or SENSOR_RDM
            expected_length: Expected retraction distance (mm)
            expected_speed: Expected retraction speed (mm/s)

        Returns:
            Callable that monitors sensor state changes and returns timing data
        """
        state_data = {
            "start_time": None,
            "trigger_time": None,
            "initial_state": None,
            "call_count": 0
        }

        def monitor():
            state_data["call_count"] += 1
            current_state = self.manager.get_switch_state(sensor_type)

            # First call - record initial state and start time
            if state_data["start_time"] is None:
                state_data["start_time"] = time.time()
                state_data["initial_state"] = current_state
                return

            # Sensor state changed - record trigger time
            if state_data["trigger_time"] is None and current_state != state_data["initial_state"]:
                state_data["trigger_time"] = time.time()

        # Return both the monitor function and the state data
        monitor.get_timing = lambda: (
            state_data["trigger_time"] - state_data["start_time"]
            if state_data["trigger_time"] and state_data["start_time"]
            else None
        )
        monitor.get_call_count = lambda: state_data["call_count"]
        monitor.state_data = state_data

        return monitor

    def _retract(self, slot, length, speed, on_retract_started=None, on_wait_for_ready=None, early_stop_callback=None):
        """
        Retract filament from slot with automatic retry on FORBIDDEN errors.

        Args:
            slot: Local slot index (0-3)
            length: Distance to retract (mm)
            speed: Retract speed (mm/s)

        Returns:
            dict: Response from ACE

        Raises:
            ValueError: If retraction fails after all retries
        """
        if length <= 0:
            # The ACE takes a negative length as "keep pulling".
            self._last_retract_early_stopped = True
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Retract skipped - nothing to pull "
                f"on slot {slot} (length {length}mm)"
            )
            return {"code": 0, "msg": "Retract skipped: no length"}

        max_retries = MAX_RETRIES
        retry_delay_s = 2.0

        # Must run BEFORE wait_ready(): with assist active, ACE2 is 'busy'
        # by design and wait_ready() would stall without this.
        self._ensure_feed_assist_off_for_motion(slot, "retract")
        self.set_slot_park_state(slot, SLOT_PARK_STATE_UNKNOWN)

        self.wait_ready()
        self._last_retract_early_stopped = False

        # If the slot already reports empty, there is nothing to retract.
        if self._is_slot_empty(slot):
            self._last_retract_early_stopped = True
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Retract skipped - slot {slot} is empty"
            )
            return {"code": 0, "msg": "Retract skipped: slot empty"}

        for attempt in range(1, max_retries + 1):
            ace_status_before = self._info.get('status', 'unknown')
            retract_start_time = time.time()
            # One stop per retract: "triggered" is the slot-empty stop,
            # "reason" the early_stop_callback's.
            early_stop_state = {"triggered": False, "elapsed": None, "reason": None, "empty_since": None}

            if attempt > 1:
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: _retract() attempt {attempt}/{max_retries}:\n"
                    f"  Slot: {slot}\n"
                    f"  Length: {length}mm\n"
                    f"  Speed: {speed}mm/s\n"
                    f"  ACE status before: {ace_status_before}"
                )

            request = self.protocol.build_unwind_filament_request(slot, length, speed)

            response_container = {"response": None, "done": False}

            def check_slot_empty():
                if early_stop_state["triggered"] or early_stop_state["reason"]:
                    return
                # SV08: during a retract the ACE can report the slot empty for ~1 s and
                # then ready again; only a lasting empty means the filament is out.
                if not self._is_slot_empty(slot):
                    early_stop_state["empty_since"] = None
                    return
                now = time.time()
                if early_stop_state["empty_since"] is None:
                    early_stop_state["empty_since"] = now
                if now - early_stop_state["empty_since"] >= RETRACT_EMPTY_CONFIRM_S:
                    early_stop_state["triggered"] = True
                    self._last_retract_early_stopped = True
                    early_stop_state["elapsed"] = time.time() - retract_start_time
                    self.gcode.respond_info(
                        f"ACE[{self.instance_num}]: Retract stopped after "
                        f"{early_stop_state['elapsed']:.2f}s - slot {slot} reports empty"
                    )
                    self._stop_retract(slot)

            def callback(response):
                response_container["response"] = response
                response_container["done"] = True

            self.send_request(request, callback)

            timeout = time.time() + 5.0
            while not response_container["done"] and time.time() < timeout:
                self.reactor.pause(self.reactor.monotonic() + 0.1)

            response = response_container["response"]
            ace_status_after = self._info.get('status', 'unknown')

            if not response:
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: _retract() attempt {attempt}/{max_retries} - "
                    f"No response from ACE"
                )
                if attempt < max_retries:
                    self.gcode.respond_info(
                        f"ACE[{self.instance_num}]: Waiting {retry_delay_s}s before retry..."
                    )
                    self.reactor.pause(self.reactor.monotonic() + retry_delay_s)
                    continue
                else:
                    raise ValueError(
                        f"ACE[{self.instance_num}]: Retract failed - no response after "
                        f"{max_retries} attempts. Check ACE connection"
                    )

            result_code = response.get('code', -1)
            result_msg = response.get('msg', 'unknown')

            if result_code == 0 and result_msg != 'FORBIDDEN':
                # self.gcode.respond_info(
                #     f"ACE[{self.instance_num}]: _retract() command accepted on attempt {attempt}"
                # )

                # Execute callback immediately after retract command accepted
                if on_retract_started is not None:
                    try:
                        on_retract_started()
                    except Exception as cb_error:
                        self.gcode.respond_info(
                            f"ACE[{self.instance_num}]: Retract started callback error: {cb_error}"
                        )

                expected_time_s = length / speed
                dwell_time_s = expected_time_s

                # Waiting 1/4 of the expected time before waiting for ready to avoid any
                # timing issues with the ACE reporting ready inbetween gear shifting
                # Call callback during dwell in case sensor changes early
                dwell_end = time.time() + (dwell_time_s)
                while time.time() < dwell_end:
                    if on_wait_for_ready is not None:
                        on_wait_for_ready()
                    check_slot_empty()
                    if early_stop_state["triggered"]:
                        self.wait_ready()
                        return {"code": 0, "msg": "Retract stopped early: slot empty"}
                    if early_stop_callback is not None:
                        stop_reason = early_stop_callback()
                        if stop_reason:
                            self._stop_retract(slot)
                            self.wait_ready()
                            return {"code": 0, "msg": f"Retract stopped early: {stop_reason}"}
                    self.reactor.pause(self.reactor.monotonic() + 0.2)

                def wait_cycle():
                    if on_wait_for_ready is not None:
                        on_wait_for_ready()
                    check_slot_empty()
                    if (early_stop_callback is None or early_stop_state["triggered"]
                            or early_stop_state["reason"]):
                        return
                    stop_reason = early_stop_callback()
                    if stop_reason:
                        early_stop_state["reason"] = stop_reason
                        self._stop_retract(slot)

                self.wait_ready(on_wait_cycle=wait_cycle)

                if early_stop_state["triggered"]:
                    return {"code": 0, "msg": "Retract stopped early: slot empty"}
                if early_stop_state["reason"]:
                    return {"code": 0,
                            "msg": f"Retract stopped early: {early_stop_state['reason']}"}

                return response

            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Retract rejected - Attempt {attempt}/{max_retries}\n"
                f"  Response Code: {result_code}\n"
                f"  Response Message: '{result_msg}'\n"
                f"  Slot: {slot}\n"
                f"  Length: {length}mm\n"
                f"  Speed: {speed}mm/s\n"
                f"  ACE status before: {ace_status_before}\n"
                f"  ACE status after: {ace_status_after}"
            )

            if attempt < max_retries:
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Waiting {retry_delay_s}s for ACE to finish..."
                )
                self.reactor.pause(self.reactor.monotonic() + retry_delay_s)

                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Verifying ACE is ready for retry {attempt + 1}..."
                )
                # SV08: after the tip forming park retract the ACE re-parks the slot and
                # stays busy ~20 s, longer than the retry budget; retry once it is ready.
                try:
                    self.wait_ready(timeout_s=30.0)
                except TimeoutError:
                    pass  # the next attempt reports the refusal
            else:
                total_wait = max_retries * retry_delay_s
                raise ValueError(
                    f"ACE[{self.instance_num}]: Retract failed after {max_retries} attempts\n"
                    f"  Final Code: {result_code}\n"
                    f"  Final Message: '{result_msg}'\n"
                    f"  Slot: {slot}\n"
                    f"  Length: {length}mm\n"
                    f"  Speed: {speed}mm/s\n"
                    f"  Total wait time: {total_wait}s\n"
                    f"  Final ACE status: {ace_status_after}"
                )

        raise ValueError(
            f"ACE[{self.instance_num}]: Retract logic error - exhausted retries without exception"
        )

    def _stop_retract(self, slot):
        """Stop retracting filament."""
        def callback(response):
            if response and response.get("code") != 0:
                msg = response.get("msg", "Unknown error")
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Stop retract error: {msg}"
                )
            elif response:
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Stop retract successful: {response}"
                )

        request = self.protocol.build_stop_unwind_filament_request(slot)
        self.send_request(request, callback)

    def _feed_to_toolhead_with_extruder_assist(self, local_slot, feed_length, feed_speed,
                                               extruder_feeding_length, extruder_feeding_speed):
        """
        Feed filament to toolhead using ACE feed + extruder assist.

        Starts ACE feed, polls toolhead sensor until triggered (or timeout),
        then slows to extruder_feeding_speed and drives the extruder to seat
        the filament, finally switches to feed_assist mode.

        Args:
            local_slot: Slot index to feed from
            feed_length: Total length to feed (mm)
            feed_speed: Initial ACE feed speed (mm/s)
            extruder_feeding_length: Extruder assist distance (mm)
            extruder_feeding_speed: Slow speed for final extruder push (mm/s)

        Returns:
            float: Extruder distance pushed during assist

        Raises:
            ValueError: If feed command fails or sensor times out
        """
        self._disable_feed_assist(local_slot)
        self.execute_feed_with_retries(local_slot, feed_length, feed_speed)

        expected_time = feed_length / feed_speed
        timeout_s = expected_time * self.timeout_multiplier

        # Coordinated extruder nudges during ACE feed
        start_time = time.time()
        # SV08 local patch: the ACE buffer stops the feed when the tip meets
        # the BTT SFS lever; a fresh feed command gets it through.
        refeeds = 0
        ready_since = None
        # SV08: at 70 mm/s the tip ran into the still Orbiter before the slowdown came, and
        # the ACE ground against it. Timed from the external sensor, slow down just before.
        approach = getattr(self, "load_approach_length", 0.)
        rdm_mm = getattr(self, "load_rdm_to_toolhead", 0.)
        # timed from the tip reaching the external sensor: on a retry it may already be past it
        watch_rdm = (0 < approach < rdm_mm and self.manager.has_rdm_sensor()
                     and not self.manager.get_switch_state(SENSOR_RDM))
        rdm_at = slowed_at = None

        while not self.manager.get_switch_state(SENSOR_TOOLHEAD):
            now = time.time()
            if watch_rdm and slowed_at is None:
                if rdm_at is None and self.manager.get_switch_state(SENSOR_RDM):
                    rdm_at = now
                if rdm_at is not None and now - rdm_at >= (rdm_mm - approach) / feed_speed:
                    if self._change_feed_speed(local_slot, extruder_feeding_speed):
                        slowed_at = now
                        self.gcode.respond_info(
                            f"ACE[{self.instance_num}]: {approach:g} mm before the toolhead sensor, "
                            f"slowing to {extruder_feeding_speed:g} mm/s")
                    else:
                        watch_rdm = False  # the firmware refused: carry on as before
            # Fail fast on the firmware's own verdict: the device aborts a
            # blocked feed itself (slot -> gear_err) long before our sensor
            # timeout - don't wait blind, and don't grind with the extruder.
            if now - start_time > self.FEED_ERROR_GRACE_S:
                slot_error = self._get_slot_feed_error(local_slot)
                if slot_error is not None:
                    self._stop_feed(local_slot)
                    raise FeedAbortedByFirmware(
                        f"ACE[{self.instance_num}]: Firmware aborted the feed on "
                        f"slot {local_slot}: {slot_error}. Filament cannot "
                        f"advance - check spool, slot outlet and filament path."
                    )
            if now - start_time > self.FEED_ERROR_GRACE_S and self._info.get("status") == "ready":
                ready_since = ready_since or now
                if now - ready_since > 1.5 and refeeds < self.MAX_REFEEDS:
                    refeeds += 1
                    self._record_stat("refeeds")
                    self.gcode.respond_info(
                        f"ACE[{self.instance_num}]: feed stopped before the toolhead sensor, "
                        f"feeding again ({refeeds}/{self.MAX_REFEEDS})"
                    )
                    self.execute_feed_with_retries(
                        local_slot, feed_length, extruder_feeding_speed if slowed_at else feed_speed)
                    start_time = time.time()
                    ready_since = None
                    continue
            else:
                ready_since = None
            if now - start_time > timeout_s:
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Feed timeout for {feed_length}mm after {timeout_s} seconds"
                )
                break
            self.dwell(0.1)

        if rdm_at is not None and self.manager.get_switch_state(SENSOR_TOOLHEAD):
            # What the external sensor -> toolhead sensor path measured, to tune the lengths
            end = time.time()
            fast = (slowed_at or end) - rdm_at
            slow = end - slowed_at if slowed_at else 0.
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: toolhead sensor {fast + slow:.1f} s after the external "
                f"sensor, about {fast * feed_speed + slow * extruder_feeding_speed:.0f} mm "
                f"({slow:.1f} s slow)")

        # Final sanity check
        if not self.manager.get_switch_state(SENSOR_TOOLHEAD):
            # Last chance to honor the firmware verdict before the extruder
            # assist phase: grinding the extruder against a blocked path for
            # 60s can chew the filament and leave fragments in the toolhead.
            slot_error = self._get_slot_feed_error(local_slot)
            if slot_error is not None:
                raise FeedAbortedByFirmware(
                    f"ACE[{self.instance_num}]: Firmware aborted the feed on "
                    f"slot {local_slot}: {slot_error}. Skipping extruder "
                    f"assist - filament cannot advance."
                )
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Toolhead sensor not triggered after feed. "
                f"Running extruder assist for up-to 60s..."
            )
            self._stop_feed(local_slot)   # a slowed feed outlives the timeout
            self._enable_feed_assist(local_slot)

            timeout = time.time() + 60.0
            while not self.manager.get_switch_state(SENSOR_TOOLHEAD) and time.time() < timeout:
                self.dwell(1)
            self._disable_feed_assist(local_slot)

            if not self.manager.get_switch_state(SENSOR_TOOLHEAD):
                raise ValueError(
                    f"ACE[{self.instance_num}]: Feeding filament to toolhead failed. "
                    f"Toolhead filament sensor is not triggering. Filament may be jammed."
                )
            else:
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Toolhead sensor finally triggered after "
                    f"running feed-assist for 60s. Continuing..."
                )
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: Slowing feedspeed down {extruder_feeding_speed:.2f} for toolhead load"
        )

        max_speed_change_retries = 3
        speed_changed = False
        while not speed_changed and (max_speed_change_retries > 0):
            speed_changed = self._change_feed_speed(local_slot, extruder_feeding_speed)
            self.dwell(delay=0.2)
            max_speed_change_retries -= 1

        if not speed_changed:
            self._stop_feed(local_slot)
            raise ValueError(
                f"ACE[{self.instance_num}]: Failed to change feed speed to "
                f"{extruder_feeding_speed}mm/s after multiple attempts"
            )

        # The ACE pushed alone up to here; from the sensor on the extruder
        # pulls, so its path has to be on this tool now. After the slowdown:
        # a selector takes a moment, and the ACE keeps pushing meanwhile.
        self.manager.route_to_tool(self.tool_offset + local_slot)

        if self.load_buffer_preload_length > 0:
            # SV08: the tip is at the Orbiter's gears, which do not turn yet; the ACE pushes on
            # alone so its buffer stores slack before the extruder takes over. If the ACE then
            # lags the extruder (seen 3 s into the 80 mm move), the buffer spring gives instead
            # of the filament tensioning against the Orbiter and tripping its tangle switch.
            # The ACE stops by itself once its buffer is full.
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: filling the ACE buffer "
                f"({self.load_buffer_preload_length:g} mm, extruder holding)")
            self.dwell(self.load_buffer_preload_length / extruder_feeding_speed)
        self._extruder_move(extruder_feeding_length, extruder_feeding_speed, wait_for_move_end=True)
        self._stop_feed(local_slot)
        self.wait_ready()
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: Switching from feeding to feed_assist mode"
        )
        self._enable_feed_assist(local_slot)
        # _enable_feed_assist already contains its own post-send wait_ready() (guarded by
        # feed_assist_causes_busy), so a second wait here is redundant for ACE1 and would
        # deadlock on ACE2.
        # The extruder pulls on alone next (sensor -> nozzle): only once the ACE follows.
        self._await_feed_assist_armed(local_slot)

        return self.extruder_feeding_length

    def execute_feed_with_retries(self, local_slot, feed_length, feed_speed):
        max_retries = MAX_RETRIES
        for attempt in range(max_retries):
            response = self.feed_filament_with_wait_for_response(local_slot, feed_length, feed_speed)

            if response.get("code") == 0:
                break
            elif response.get("msg") == "FORBIDDEN" and attempt < max_retries - 1:
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Feed FORBIDDEN, waiting 1s before retry "
                    f"(attempt {attempt + 1}/{max_retries})..."
                )
                self.dwell(delay=1.0)
            else:
                raise ValueError(
                    f"ACE[{self.instance_num}]: Feed failed: {response.get('msg')}"
                )

    def apply_toolhead_paths(self, toolhead_paths):
        """Set the pull from the toolhead back to where an unloaded
        filament rests. The attribute is named after the shared layout's
        config key; with a tube per tool it is toolhead_clear_length."""
        self.parkposition_to_toolhead_length = park_pull_length(
            self._park_lengths, toolhead_paths)

    def load_feeder(self):
        """Who brings a filament to the toolhead sensor on a load, for
        AceManager.route_to_tool: the extruder pulls it there with the
        intake-gated strategy, the ACE pushes it there otherwise."""
        return FEEDER_EXTRUDER if self.transfer is not None else FEEDER_ACE

    def _feed_filament_into_toolhead(self, tool, check_pre_condition=True):
        """Feed filament from slot to toolhead sensor, then extruder to nozzle."""
        self.wait_ready()
        local_slot = tool - self.tool_offset

        if local_slot < 0 or local_slot >= self.SLOT_COUNT:
            raise ValueError(f"Tool {tool} not managed by this ACE instance.")

        if check_pre_condition:
            has_rdm = self.manager.has_rdm_sensor()

            if has_rdm and self.manager.get_switch_state(SENSOR_RDM):
                raise ValueError("Cannot feed, filament stuck in RMS")

            if self.manager.get_switch_state(SENSOR_TOOLHEAD):
                raise ValueError("Cannot feed, filament in nozzle")

        attempts = 1 + self.toolhead_load_retries
        # A failed attempt's pull-back below ends the park.
        parked = self.transfer is not None and self.manager.is_parked(tool)
        push_through = (self.manager.runout_reload_length_for(tool)
                        if self.transfer is not None else 0.)
        for attempt in range(1, attempts + 1):
            try:
                if self.transfer is not None:
                    self.transfer.load(local_slot, parked=parked and attempt == 1,
                                       push_through=push_through)
                else:
                    self._feed_to_toolhead_with_extruder_assist(
                        local_slot,
                        self.toolchange_load_length,
                        self.feed_speed,
                        self.extruder_feeding_length,
                        self.extruder_feeding_speed
                    )
                break
            except FeedAbortedByFirmware as e:
                # Still in the gears, nothing pushed: pulling back would only
                # lose the grip (a stall within the first 150 mm did).
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Exception during feed to toolhead: {e}, "
                    f"the ACE stopped the feed itself - filament stays in its gears"
                )
                if attempt == attempts:
                    raise
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Retrying the load of T{tool} "
                    f"(attempt {attempt + 1} of {attempts})"
                )
                self.manager.route_to_tool(tool, self.load_feeder())
            except Exception as e:
                # each attempt pulls further back: 30 mm never freed a jam behind the splitter (2026-12-09)
                back = self.load_retry_retract_length * attempt
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Exception during feed to toolhead: {e}, "
                    f"retracting filament {back:g}mm back in case it got squished and stuck "
                    f"in the filament-hub"
                )
                if self.transfer is not None:
                    # The gear may hold the filament: free it for the ACE.
                    self.manager.route_to_tool(tool, FEEDER_ACE)
                else:
                    # the feed runs its whole length whatever the tip meets
                    self._stop_feed(local_slot)
                self._retract(local_slot, back, self.retract_speed)
                if attempt == attempts:
                    raise
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Retrying the load of T{tool} "
                    f"(attempt {attempt + 1} of {attempts})"
                )
                # The failed attempt may have left the printer's path set up
                # differently.
                self.manager.route_to_tool(tool, self.load_feeder())

        self.state.set(
            "ace_filament_pos",
            FILAMENT_STATE_TOOLHEAD
        )

        self.gcode.run_script_from_command("G92 E0")
        # The push from the toolhead sensor to the nozzle is the start of the purge.
        if hasattr(self.manager, "set_phase"):
            self.manager.set_phase("purge")
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: Feeding from sensor to nozzle..."
        )

        self._extruder_move(
            self.toolhead_full_purge_length,
            self.toolhead_slow_loading_speed
        )

        toolhead = self.printer.lookup_object('toolhead')
        toolhead.wait_moves()

        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: Feeding from sensor to nozzle "
            f"({self.toolhead_full_purge_length}mm) finished"
        )
        self.state.set(
            "ace_filament_pos", FILAMENT_STATE_NOZZLE
        )
        self.set_slot_park_state(local_slot, SLOT_PARK_STATE_LOADED)

        return self.toolhead_full_purge_length

    def _change_retract_speed(self, slot, retract_speed):
        """
        Request to update active retract speed while unwind command is running.

        Returns:
            bool: True if firmware acknowledged, False otherwise
        """
        logging.info(
            f"ACE[{self.instance_num}]: Requesting retract speed change to "
            f"{retract_speed}mm/s (slot {slot})"
        )

        request = self.protocol.build_update_unwinding_speed_request(slot, retract_speed)
        response_container = {"response": None}

        def callback(response):
            response_container["response"] = response

        try:
            self.send_request(request, callback)
        except Exception as exc:
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Retract speed change request error: {exc}"
            )
            return False

        timeout = time.time() + 3.0
        while response_container["response"] is None and time.time() < timeout:
            self.dwell(0.05)

        response = response_container["response"]
        if not response:
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Retract speed change returned no response"
            )
            return False

        code = response.get("code", -1)
        msg = response.get("msg", "Unknown")
        if code != 0:
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Retract speed change failed: "
                f"code={code}, msg='{msg}'"
            )
            return False

        return True

    def _change_feed_speed(self, slot, feed_speed):
        """
        Request to update active feed speed while feeding is running.

        Returns:
            bool: True if firmware acknowledged, False otherwise
        """
        logging.info(
            f"ACE[{self.instance_num}]: Requesting feed speed change to "
            f"{feed_speed}mm/s (slot {slot})"
        )

        request = self.protocol.build_update_feeding_speed_request(slot, feed_speed)
        response_container = {"response": None}

        def callback(response):
            response_container["response"] = response

        try:
            self.send_request(request, callback)
        except Exception as exc:
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Feed speed change request error: {exc}"
            )
            return False

        timeout = time.time() + 1.0
        while response_container["response"] is None and time.time() < timeout:
            self.dwell(0.05)

        response = response_container["response"]
        if not response:
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Feed speed change returned no response"
            )
            return False

        code = response.get("code", -1)
        msg = response.get("msg", "Unknown")
        if code != 0:
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Feed speed change failed: "
                f"code={code}, msg='{msg}'"
            )
            return False

        return True

    def feed_filament_with_wait_for_response(self, slot, length, speed):
        """
        Synchronously feed filament and wait for response.

        Returns:
            dict: Response from ACE
        """
        self._ensure_feed_assist_off_for_motion(slot, "feed (sync)")
        self.set_slot_park_state(slot, SLOT_PARK_STATE_UNKNOWN)
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: feed_filament_with_wait_for_response() -> slot={slot}, "
            f"length={length}mm, speed={speed}mm/s"
        )

        response_container = {"response": None, "done": False}

        def callback(response):
            response_container["response"] = response
            response_container["done"] = True
            # if response:
            #     code = response.get("code", -1)
            #     msg = response.get("msg", "Unknown")
            #     self.gcode.respond_info(
            #         f"ACE[{self.instance_num}]: feed_filament_with_wait_for_response() response -> "
            #         f"code={code}, msg='{msg}'"
            #     )

        request = self.protocol.build_feed_filament_request(slot, length, speed)
        # self.gcode.respond_info(
        #     f"ACE[{self.instance_num}]: Sending sync request: {request}"
        # )

        self.wait_ready()
        self.send_request(request, callback)

        timeout = time.time() + 10.0
        poll_count = 0
        while not response_container["done"] and time.time() < timeout:
            self.dwell(delay=0.2)
            poll_count += 1

        if not response_container["done"]:
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: feed_filament_with_wait_for_response() TIMEOUT after "
                f"{poll_count * 0.2:.1f}s - no response received"
            )
            return {"code": -1, "msg": "Feed command timeout - no response"}

        final_response = response_container["response"] or {"code": -1, "msg": "No response"}
        logging.info(
            f"ACE[{self.instance_num}]: feed_filament_with_wait_for_response() completed -> "
            f"slot={slot}, length={length}mm, result_code={final_response.get('code')}"
        )

        return final_response

    def _wait_for_condition(self, condition_fn, timeout_s, poll_interval=0.02):
        """
        Poll condition_fn until it returns True or timeout expires.

        Returns:
            float | None: Time (s) until condition met, or None on timeout
        """
        start = time.time()
        deadline = start + timeout_s

        while time.time() < deadline:
            if condition_fn():
                return time.time() - start
            self.dwell(poll_interval)

        return None

    # --- SV08 local patch: park preloaded spools behind the splitter ---------------
    # The ACE firmware preloads an inserted spool by a fixed distance. On the SV08
    # (about 700 mm ACE -> splitter) it ends past the splitter and the external
    # (RDM) sensor, blocking the shared tube. With no tool loaded, pull that slot
    # back until the RDM sensor clears, then rdm_overshoot_length more.
    PRELOAD_PARK_DELAY_S = 3.0
    PRELOAD_PARK_MAX_TRIES = 40  # x PRELOAD_PARK_DELAY_S while the ACE is still preloading
    PRELOAD_PARK_MAX_LENGTH = 1200.0  # mm pulled at most before the RDM sensor clears

    def _preload_rdm_state(self):
        """True when the RDM or the toolhead sensor already sees filament."""
        try:
            mgr = self.manager
            if not mgr:
                return False
            rdm = mgr.has_rdm_sensor() and mgr.get_instant_switch_state(SENSOR_RDM)
            return bool(rdm or mgr.get_instant_switch_state(SENSOR_TOOLHEAD))
        except Exception:
            return False

    def _note_preload_start(self, slot):
        # every insertion records afresh: a value left by an earlier insertion (never parked)
        # once blamed this slot for another slot's tip at the RDM sensor
        self._preload_rdm_before[slot] = self._preload_rdm_state()

    def _schedule_preload_park(self, slot):
        if slot in self._preload_park_slots:
            return
        # Filament already in the RDM or toolhead sensor before this spool arrived: not this slot's.
        if self._preload_rdm_before.pop(slot, self._preload_rdm_state()):
            return
        self._preload_park_slots.add(slot)
        tries = {"n": 0}

        def check(eventtime):
            try:
                mgr = self.manager
            except Exception:
                mgr = None
            if (mgr is None or not mgr.has_rdm_sensor() or self._manager_toolchange_in_progress()
                    or mgr.state.get("ace_current_index", -1) != -1):
                self._preload_park_slots.discard(slot)
                return self.reactor.NEVER
            slots = self._info.get("slots") or []
            slot_status = slots[slot].get("status") if slot < len(slots) else None
            if self._info.get("status") != "ready" or slot_status != "ready":
                tries["n"] += 1
                if tries["n"] <= self.PRELOAD_PARK_MAX_TRIES:
                    return eventtime + self.PRELOAD_PARK_DELAY_S
                self._preload_park_slots.discard(slot)
                return self.reactor.NEVER
            self._preload_park_slots.discard(slot)
            if mgr.get_instant_switch_state(SENSOR_RDM):
                self.reactor.register_callback(lambda e: self._run_preload_park(slot))
            return self.reactor.NEVER

        self.reactor.register_timer(check, self.reactor.monotonic() + self.PRELOAD_PARK_DELAY_S)

    def _cmd_retract_async(self, gcmd):
        """Start an unwind on the ACE and return at once, so the extruder move that follows
        in the macro runs together with it (CUT_TIP final park retract)."""
        slot = gcmd.get_int("SLOT", minval=0, maxval=self.SLOT_COUNT - 1)
        length = gcmd.get_float("LENGTH", above=0.)
        speed = gcmd.get_float("SPEED", self.retract_speed, above=0.)
        if self._is_slot_empty(slot):
            return
        if self._feed_assist_index == slot:
            self._disable_feed_assist(slot)
        request = self.protocol.build_unwind_filament_request(slot, int(round(length)), int(round(speed)))
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: slot {slot} follows the tip forming park retract "
            f"({length:.0f} mm at {speed:.0f} mm/s)")
        def refused(response):
            if not response or response.get("code") != 0 or response.get("msg") == "FORBIDDEN":
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: slot {slot} did NOT follow the tip forming retract "
                    f"(ACE replied {response.get('msg') if response else 'nothing'})")

        self.send_request(request, refused)

    def _run_preload_park(self, slot):
        try:
            self.gcode.run_script(f"_ACE_PARK_PRELOADED_{self.instance_num} SLOT={slot}")
        except Exception as e:
            logging.exception("ACE preload park failed")
            self.gcode.respond_info(f"ACE[{self.instance_num}]: preload park of slot {slot} failed: {e}")

    def _cmd_park_preloaded(self, gcmd):
        slot = gcmd.get_int("SLOT", minval=0, maxval=self.SLOT_COUNT - 1)
        mgr = self.manager
        if self._manager_toolchange_in_progress() or mgr.state.get("ace_current_index", -1) != -1:
            gcmd.respond_info(f"ACE[{self.instance_num}]: preload park of slot {slot} skipped: a tool is loaded")
            return
        if not mgr.get_instant_switch_state(SENSOR_RDM):
            return
        gcmd.respond_info(
            f"ACE[{self.instance_num}]: slot {slot} was preloaded past the external sensor, pulling it back "
            f"behind the splitter (distance past the sensor = RDM clear time x {self.retract_speed:.0f} mm/s)")
        ok = self.rmd_triggered_unload_slot(mgr, slot, length=self.PRELOAD_PARK_MAX_LENGTH,
                                            overshoot_length=self.rdm_overshoot_length)
        if ok:
            self.set_slot_park_state(slot, SLOT_PARK_STATE_PARKED)
        gcmd.respond_info(f"ACE[{self.instance_num}]: slot {slot} " +
                          ("parked behind the splitter" if ok else "NOT parked: the external sensor did not clear"))

    def rmd_triggered_unload_slot(self, manager, slot, length, overshoot_length):
        """Unload slot with RDM sensor monitoring during retraction.

        One retract of length + overshoot_length, monitored through
        _retract(early_stop_callback=...): it is stopped overshoot_length
        after the RDM clears, timed at the retract speed (the ACE reports no
        position). One command, because a stop and a second retract make
        the ACE disengage and engage its gears again. When the move ends
        before the overshoot has run, the whole overshoot follows as a
        retract of its own. The clear time reported counts from the ACE's
        acceptance of the retract, so it measures the pull alone: before
        it, _retract waits for the ACE's ready, which an ACE2 only reports
        once its feed assist stop has gone through.

        Args:
            manager: AceManager instance (for sensor access)
            slot: Local slot index (0-3)
            length: Maximum retract distance before the clear (mm)
            overshoot_length: Extra mm to retract after sensor clears
        Returns:
            True if sensor cleared and retract stopped, False on timeout
        """
        if not manager.has_rdm_sensor():
            return False

        f_index = self._get_current_feed_assist_index()
        self._disable_feed_assist(slot)

        # Shared state for the callback
        rdm_state = {
            "cleared": False,
            "clear_time": None,
            "overshoot_done": False,
            "start_time": time.time(),
            "last_log": 0,
        }

        def rdm_early_stop_check():
            """Called every ~200ms from _retract()'s dwell loop.
            Returns a truthy string to trigger early stop, or None to continue."""
            elapsed = time.time() - rdm_state["start_time"]

            rdm_has_filament = manager.get_instant_switch_state(SENSOR_RDM)

            # Log sensor state every 2 seconds
            if elapsed - rdm_state["last_log"] >= 2.0:
                state_str = "TRIGGERED" if rdm_has_filament else "CLEAR"
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: [{elapsed:.1f}s] RDM={state_str}"
                )
                rdm_state["last_log"] = elapsed

            if not rdm_has_filament and not rdm_state["cleared"]:
                rdm_state["cleared"] = True
                rdm_state["clear_time"] = elapsed

                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: RDM CLEAR after {elapsed:.1f}s — "
                    f"applying {overshoot_length}mm overshoot"
                )

            if rdm_state["cleared"] and not rdm_state["overshoot_done"]:
                past_clear_s = elapsed - rdm_state["clear_time"]
                if past_clear_s >= overshoot_length / self.retract_speed:
                    rdm_state["overshoot_done"] = True
                    return (f"RDM clear at {rdm_state['clear_time']:.1f}s "
                            f"plus {overshoot_length}mm overshoot")

            return None

        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: RDM-triggered unload — "
            f"slot {slot}, max {length}mm @ {self.retract_speed}mm/s, "
            f"overshoot {overshoot_length}mm"
        )

        def pull_started():
            rdm_state["start_time"] = time.time()

        try:
            result = self._retract(
                slot, length + overshoot_length, self.retract_speed,
                on_retract_started=pull_started,
                early_stop_callback=rdm_early_stop_check,
            )
            # The RDM may clear too late for the move to hold the overshoot
            # (Kobra X: the path back to the RDM is about as long as
            # `length`). How far it got past the clear is a guess from the
            # time, and a short tip blocks the next slot in the merge, so
            # the whole overshoot follows.
            if rdm_state["cleared"] and not rdm_state["overshoot_done"]:
                self._retract(slot, overshoot_length, self.retract_speed)
        except Exception as e:
            self._stop_retract(slot)
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Retract error: {e}"
            )
            self._restore_assist_after_unload(manager, f_index)
            # If the sensor already cleared, the physical unload succeeded
            # even if wait_ready timed out afterward. The end position is
            # unconfirmed though, so park_state stays unknown.
            return rdm_state["cleared"]

        self._restore_assist_after_unload(manager, f_index)

        # Slot was already empty before retraction started
        if result and "slot empty" in result.get("msg", ""):
            return True

        if rdm_state["cleared"]:
            total = time.time() - rdm_state["start_time"]
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: RMD triggered unload slot {slot} "
                f"completed in {total:.1f}s "
                f"(sensor cleared at {rdm_state['clear_time']:.1f}s)"
            )
            self.set_slot_park_state(slot, SLOT_PARK_STATE_PARKED)
            return True
        else:
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: RDM triggered unload — "
                f"sensor never cleared during {length}mm retract!"
            )
            return False

    def _restore_assist_after_unload(self, manager, f_index):
        """Restore the feed assist captured before an RDM-monitored retract.

        Standalone unloads (runout recovery, operator unload of a parked
        slot) must give back the assist they took — on ACE1 the single gear
        assembly serves all four slots, so the retract necessarily stole it
        from the printing slot.  During a toolchange the orchestration owns
        assist state: the new tool's load enables its own assist, and
        re-arming the OLD tool's here runs a second assist in parallel
        with the still-loaded previous tool's, which can drive two units
        pushing filament into one toolhead.  Strict `is True` so mock
        managers in tests (whose attributes are truthy Mocks) keep the
        standalone behavior.
        """
        if getattr(manager, "toolchange_in_progress", False) is True:
            if f_index is not None and f_index >= 0:
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Not restoring feed assist on "
                    f"slot {f_index} after unload - toolchange in progress "
                    f"owns assist state"
                )
            return
        self._update_feed_assist(f_index)

    def _manager_toolchange_in_progress(self):
        """True only while a real toolchange is running (strict-bool).

        The registry-backed ``manager`` property may be absent or a test
        mock; anything but a literal ``True`` counts as "no toolchange".
        """
        try:
            mgr = self.manager
        except Exception:
            return False
        return getattr(mgr, "toolchange_in_progress", False) is True

    def _manager_owns_assist_state(self):
        """True while the manager decides which tool's assist may run: a
        toolchange is running, or startup validation may still reset the
        persisted current tool (strict-bool, like the helper above)."""
        if self._manager_toolchange_in_progress():
            return True
        try:
            mgr = self.manager
        except Exception:
            return False
        return getattr(mgr, "startup_validation_in_progress", False) is True

    def _smart_unload_slot(self, slot, length=100, on_retract_started=None):
        """
        Fixed-length retraction with optional sensor validation.

        **SIMPLIFIED MODE:**
        - Always retracts exactly 'length' mm (ignores overshoot_length)
        - No sensor polling during retraction
        - RDM sensor used only for post-retraction validation (if available)

        Args:
            slot: Slot index to retract from
            length: Retraction length in mm (exact distance)
            on_retract_started: Optional callback after retract starts

        Returns:
            bool: True if retraction completed successfully

        Raises:
            ValueError: If path still blocked after retraction (RDM available only)
        """
        has_rdm = self.manager.has_rdm_sensor()

        timeout_seconds = (length / self.retract_speed) * self.timeout_multiplier

        mode_str = "with RDM validation" if has_rdm else "toolhead-only mode"
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: Fixed-length unload slot {slot} ({mode_str}):\n"
            f"  Length: {length}mm\n"
            f"  Speed: {self.retract_speed}mm/s\n"
            f"  Timeout: {timeout_seconds:.1f}s"
        )

        try:
            self._disable_feed_assist(slot)

            # Create sensor monitor for toolhead sensor (primary sensor for retraction)
            sensor_monitor = self._make_sensor_trigger_monitor(
                SENSOR_TOOLHEAD
            )

            start_time = time.time()

            # Start retraction with sensor monitoring
            self._retract(
                slot,
                length,
                self.retract_speed,
                on_retract_started,
                on_wait_for_ready=sensor_monitor
            )

            elapsed_s = time.time() - start_time
            sensor_trigger_time = sensor_monitor.get_timing()
            call_count = sensor_monitor.get_call_count()
            expected_time = length / self.retract_speed

            # Log retraction results with timing data
            if sensor_trigger_time is not None:
                sensor_efficiency = (sensor_trigger_time / expected_time * 100) if expected_time > 0 else 0
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Retraction completed in {elapsed_s:.2f}s "
                    f"(sensor: {sensor_trigger_time:.2f}s, {sensor_efficiency:.1f}% of expected, "
                    f"{call_count} polls)"
                )

                if sensor_efficiency > 90:
                    extra_length = self.parkposition_to_toolhead_length
                    extra_speed = self.retract_speed / 2
                    self.gcode.respond_info(
                        f"ACE[{self.instance_num}]: Suspicious late sensor trigger - "
                        f"Retracting extra parkposition_to_toolhead_length to ensure clear path: "
                        f"(Length: {extra_length:.2f}mm, "
                        f"{extra_speed:.1f}mm/s)"
                    )

                    self._retract(
                        slot,
                        extra_length,
                        extra_speed
                    )

            else:
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Retraction completed in {elapsed_s:.2f}s "
                    f"(sensor did not change state, {call_count} polls)"
                )

            # Give klipper time to process any pending state changes and avoid reporting not updated sensor state
            self.dwell(1)
            # Consistency check: Validate with sensors (if RDM available)
            toolhead_clear = not self.manager.get_switch_state(SENSOR_TOOLHEAD)

            if has_rdm:
                rdm_clear = not self.manager.get_switch_state(SENSOR_RDM)
                path_clear = toolhead_clear and rdm_clear

                if path_clear:
                    self.gcode.respond_info(
                        f"ACE[{self.instance_num}]: ✓ Path clear (both sensors)"
                    )
                    if not self._last_retract_early_stopped:
                        self.set_slot_park_state(slot, SLOT_PARK_STATE_PARKED)
                    return True
                else:
                    if not self.rmd_triggered_unload_slot(self.manager, slot, length, self.parkposition_to_rdm_length):
                        slot_status = self.inventory[slot].get("status", "unknown")
                        raise ValueError(
                            "ACE[%d]: ✗ Retraction failed - path still blocked after %.1fmm\n"
                            "  Slot: %d\n"
                            "  Spool status: %s\n"
                            "  Time: %.2fs\n"
                            "  RDM sensor: %s\n"
                            "  Toolhead sensor: %s\n"
                            "  → Manual intervention required"
                            % (
                                self.instance_num,
                                float(length),
                                slot,
                                slot_status,
                                float(elapsed_s),
                                "BLOCKED" if not rdm_clear else "clear",
                                "BLOCKED" if not toolhead_clear else "clear",
                            )
                        )
                    else:
                        self.gcode.respond_info(
                            f"ACE[{self.instance_num}]: ✓ RDM-triggered unload succeeded"
                        )
                        return True
            else:
                # No RDM - validate with toolhead sensor only
                if toolhead_clear:
                    self.gcode.respond_info(
                        f"ACE[{self.instance_num}]: ✓ Toolhead sensor clear"
                    )
                    if not self._last_retract_early_stopped:
                        self.set_slot_park_state(slot, SLOT_PARK_STATE_PARKED)
                    return True
                else:
                    self.gcode.respond_info(
                        "ACE[%d]: ⚠ WARNING - Toolhead sensor still triggered after %.1fmm retraction\n"
                        "  This may indicate:\n"
                        "  - Insufficient retraction length\n"
                        "  - Filament stuck in path\n"
                        "  - Sensor malfunction\n"
                        "  Proceeding anyway (no RDM sensor for validation)"
                        % (self.instance_num, float(length))
                    )
                    return False
        except ValueError as e:
            # Validation error - already logged
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Smart unload validation failed: {e}"
            )
            try:
                self._stop_retract(slot)
            except Exception:
                pass
            raise

        except Exception as e:
            # Unexpected error
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Unexpected error during unload: {e}"
            )
            try:
                self._stop_retract(slot)
            except Exception:
                pass
            raise

    RFID_RECHECK_DELAY_S = 2.0
    RFID_RECHECK_MAX_TRIES = 30  # x RFID_RECHECK_DELAY_S while the ACE is still preloading

    def _schedule_rfid_recheck(self, slot_idx):
        """Once the ACE is idle after an insertion, ask get_filament_info for the
        tag: the status may never flag a tag read late, and the old profile
        would then stay on the new spool."""
        if slot_idx in self._rfid_recheck_slots:
            return
        self._rfid_recheck_slots.add(slot_idx)
        tries = {"n": 0}

        def check(eventtime):
            inv = self.inventory[slot_idx]
            if (inv.get("status") != "ready" or inv.get("rfid")
                    or not self.rfid_inventory_sync_enabled):
                self._rfid_recheck_slots.discard(slot_idx)
                return self.reactor.NEVER
            slots = self._info.get("slots") or []
            slot_status = slots[slot_idx].get("status") if slot_idx < len(slots) else None
            tries["n"] += 1
            if ((self._info.get("status") != "ready" or slot_status != "ready")
                    and tries["n"] < self.RFID_RECHECK_MAX_TRIES):
                return eventtime + self.RFID_RECHECK_DELAY_S
            self._rfid_recheck_slots.discard(slot_idx)
            self._query_rfid_full_data(slot_idx)
            return self.reactor.NEVER

        self.reactor.register_timer(check, self.reactor.monotonic() + self.RFID_RECHECK_DELAY_S)

    def _query_rfid_full_data(self, slot_idx):
        """
        Query full RFID tag data via get_filament_info.

        This gets the complete RFID data including:
        - extruder_temp: {min, max}
        - hotbed_temp: {min, max}
        - colors (RGBA array)
        - icon_type
        - diameter, total, current
        """
        # Prevent duplicate queries while one is in-flight
        if slot_idx in self._pending_rfid_queries:
            return
        self._pending_rfid_queries.add(slot_idx)

        def rfid_callback(response):
            self._handle_rfid_info_response(slot_idx, response)

        request = self.protocol.build_get_filament_info_request(slot_idx)
        self.send_request(request, rfid_callback)

    def start_drying(self, temperature, duration, callback=None):
        """Start the ACE dryer using the active protocol adapter."""
        self._dryer_active = True
        self._dryer_temperature = temperature
        self._dryer_duration = duration

        request = self.protocol.build_start_drying_request(temperature, duration)
        self.send_request(request, callback or (lambda response: None))

    def stop_drying(self, callback=None):
        """Stop the ACE dryer using the active protocol adapter."""
        self._dryer_active = False
        self._dryer_temperature = 0
        self._dryer_duration = 0

        request = self.protocol.build_stop_drying_request()
        self.send_request(request, callback or (lambda response: None))

    def _emit_inventory_update(self):
        """Emit JSON inventory update for KlipperScreen."""
        try:
            slots_out = []
            for i in range(self.SLOT_COUNT):
                inv = self.inventory[i]
                slot_data = {
                    "status": inv.get("status"),
                    "color": inv.get("color"),
                    "material": inv.get("material"),
                    "temp": inv.get("temp"),
                    "rfid": inv.get("rfid", False),
                }
                # Include optional RFID metadata fields if present
                for key in [
                    "sku",
                    "brand",
                    "icon_type",
                    "rgba",
                    "extruder_temp",
                    "hotbed_temp",
                    "diameter",
                    "total",
                        "filament_length_m", "spool_weight_g",
                        "current"]:
                    if key in inv:
                        slot_data[key] = inv[key]
                slots_out.append(slot_data)
            self.gcode.respond_info("// " + json.dumps({"instance": self.instance_num, "slots": slots_out}))
        except Exception:
            pass

    def _stop_assist_on_empty(self, slot):
        """SV08: feed assist off on a slot the ACE reports empty. Sent without
        waiting (we are inside the status callback)."""
        self._feed_assist_index = -1
        self._feed_assist_topology_position = None
        self._assist_off_empty = slot
        self.state.set(f"ace_feed_assist_index_{self.instance_num}", -1)
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: slot {slot} ran out - feed assist off"
            f" (nothing left to push)")
        self.send_request(self.protocol.build_stop_feed_assist_request(slot),
                          lambda response: None)
        self._feed_assist_stop_sent_at = self.reactor.monotonic()

    def _log_device_state_change(self, info):
        """SV08: one klippy.log line whenever the device action or a slot status
        changes, so incidents (a preload mid-print, assist drops) can be put in
        order afterwards. Feed assist slot and count go along as context."""
        sig = (info.get("status"), info.get("action"),
               tuple((s.get("index"), s.get("status")) for s in info.get("slots") or []))
        if sig == getattr(self, "_last_device_sig", None):
            return
        self._last_device_sig = sig
        logging.info(
            f"ACE[{self.instance_num}]: device {sig[0]}/{sig[1]}, slots "
            + " ".join(f"{i}:{st}" for i, st in sig[2])
            + f", assist slot {self._feed_assist_index}"
            f" count {info.get('feed_assist_count')}")

    def _is_loaded_tool(self, idx):
        """The slot feeding the toolhead: the current tool's, or the next spool's
        while a handoff pushes it behind the old tail."""
        return (self.manager is not None and (self.manager.state.get(
            "ace_current_index", -1) == self.tool_offset + idx or self._is_handoff_spool(idx)))

    def _is_handoff_spool(self, idx):
        """True while a spool handoff pushes this slot: ace_current_index still names
        the spool that ran out, until the joint is through the toolhead."""
        handoff = getattr(getattr(self, "manager", None), "spool_handoff", None)
        return handoff is not None and handoff.is_incoming(self, idx) is True

    def _is_outgoing_spool(self, idx):
        """True while a spool handoff replaces this slot's spool."""
        handoff = getattr(getattr(self, "manager", None), "spool_handoff", None)
        return handoff is not None and handoff.is_outgoing(self, idx) is True

    def _note_loaded_empty(self, idx):
        """SV08: the loaded tool's slot reads empty: keep what it was, in case it is back
        at once (a taut strand lifts the input sensor; a spool end does not come back)."""
        if self._is_loaded_tool(idx):
            self._loaded_empty[idx] = [self.reactor.monotonic(), dict(self.inventory[idx]),
                                       self._rdm_reads_filament()]

    def _rdm_reads_filament(self):
        mgr = self.manager
        return bool(mgr is not None and mgr.has_rdm_sensor() and mgr.get_switch_state(SENSOR_RDM))

    def _track_loaded_empty_rdm(self):
        """A spool end drags its tail past the external sensor: once that sensor reads
        empty, the loaded slot's return is no longer proof of the same spool."""
        if any(e[2] for e in self._loaded_empty.values()) and not self._rdm_reads_filament():
            for e in self._loaded_empty.values():
                e[2] = False

    def _loaded_blip_return(self, idx, old_status, new_status):
        """The loaded tool's slot is not empty again and is still loaded: the same spool,
        if it came back within SPOOL_BLIP_S (nobody swaps one that fast) or the external
        sensor read filament the whole time (the input sensor drops on a strand at rest,
        a spool end clears the external sensor). Returns its saved inventory."""
        empty = AceSlotStateMachineState.EMPTY.value
        if old_status != empty or new_status == empty or idx not in self._loaded_empty:
            return None
        self._track_loaded_empty_rdm()
        at, saved, rdm_held = self._loaded_empty.pop(idx)
        gone = self.reactor.monotonic() - at
        if (gone > self.SPOOL_BLIP_S and not rdm_held) or not self._is_loaded_tool(idx):
            return None
        self._profile_kept_loaded.discard(idx)
        self._set_tag_seen(idx, bool(saved.get("rfid")))
        saved = {k: v for k, v in saved.items() if k != "status"}
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: slot {idx} back after {gone:.1f} s without filament at its"
            f" input - same spool, profile and remaining kept (material={saved.get('material')})")
        return saved

    def _rfid_hold_empty(self, idx, old_status, new_status):
        """Jobs2h: an empty seen while an RFID scan moves the filament is not
        confirmed (stock presence monitor blips); the scan result decides it.
        The loaded tool is never held: scans keep it stationary."""
        token = getattr(self, "_rfid_job_token", None)
        empty = AceSlotStateMachineState.EMPTY.value
        if token is None or new_status != empty or old_status == empty:
            return False
        if (self.manager is not None and self.manager.state.get(
                "ace_current_index", -1) == self.tool_offset + idx):
            return False
        held = getattr(self, "_rfid_empty_held", None)
        if not held or held[0] is not token:
            held = self._rfid_empty_held = (token, set())
        if idx not in held[1]:
            held[1].add(idx)
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: slot {idx} letto vuoto durante la scansione RFID: "
                f"non confermato, decide il risultato della scansione")
        return True

    def _status_update_callback(self, response):
        """Handle status updates from ACE hardware."""
        self._load_tag_seen()
        inventory_changed = False
        feed_assist_was_active = self._feed_assist_index
        filament_loaded = False

        # LOG RAW status RESPONSE (only slots data for readability)
        # if response and "result" in response:
        #     slots_data = response.get("result", {}).get("slots", [])
        #     if slots_data:
        #         for slot in slots_data:
        #             idx = slot.get("index")
        #             rfid_val = slot.get("rfid")
        #             status_val = slot.get("status")
        #             self.gcode.respond_info(
        #                 f"ACE[{self.instance_num}]: Slot {idx} status RAW -> rfid={rfid_val}, status={status_val}"
        #             )

        if response and "result" in response:
            self._info = response["result"]
            self._log_device_state_change(self._info)
            # _info now reflects real device state (the initialized default
            # reports every slot 'empty') — gates skipping actions on
            # device-reported emptiness may trust it from here on.
            self._device_status_seen = True
            self._track_loaded_empty_rdm()

            # Handle pending RFID refresh after reconnect
            if self._pending_rfid_refresh:
                self._pending_rfid_refresh = False
                if self.rfid_inventory_sync_enabled:
                    # Query slots sequentially to avoid post-reconnect request bursts
                    # that can push responses beyond timeout and look unsolicited.
                    self._pending_rfid_refresh_slots = list(range(self.SLOT_COUNT))

            if (
                self.rfid_inventory_sync_enabled
                and self._pending_rfid_refresh_slots
                and not self._pending_rfid_queries
            ):
                slot_idx = self._pending_rfid_refresh_slots.pop(0)
                logging.info(
                    f"ACE[{self.instance_num}]: Reconnect - querying RFID data for slot {slot_idx}"
                )
                self._query_rfid_full_data(slot_idx)

            slots = self._info.get("slots", [])
            for slot in slots:
                idx = slot.get("index")
                if idx is not None and 0 <= idx < self.SLOT_COUNT:
                    # Get saved metadata (material/color/temp)
                    saved_color = self.inventory[idx].get("color", [0, 0, 0])
                    saved_material = self.inventory[idx].get("material", "")
                    saved_temp = self.inventory[idx].get("temp", 0)
                    saved_rfid = self.inventory[idx].get("rfid", False)

                    updated_color = saved_color
                    updated_material = saved_material
                    updated_temp = saved_temp
                    updated_rfid = None  # Will be set based on transition or status

                    # Get current states
                    old_status = self.inventory[idx].get("status")
                    new_status = normalize_ace_slot_state(
                        slot.get("status"),
                        default=AceSlotStateMachineState.EMPTY.value,
                    )
                    if self._rfid_hold_empty(idx, old_status, new_status):
                        continue

                    # Detect state changes
                    if old_status != new_status:
                        inventory_changed = True
                        # A spool was inserted or ran out: whatever position we
                        # knew for this slot no longer applies. Motion states
                        # (shifting/feeding/unwinding) are not spool changes:
                        # every commanded move walks the slot through them,
                        # and an ACE 2 reports shifting for as long as feed
                        # assist is on. Those moves are covered by the hooks
                        # in _feed()/_retract().
                        if (
                            old_status == AceSlotStateMachineState.EMPTY.value
                            or new_status == AceSlotStateMachineState.EMPTY.value
                        ):
                            self.set_slot_park_state(idx, SLOT_PARK_STATE_UNKNOWN)

                        # ANY slot reaching ready means a (pre)load cycle just
                        # finished - the ACE hardware disables feed assist
                        # while gearing another slot. The 1 Hz heartbeat
                        # usually samples the intermediate preload/identifying
                        # states, so the empty→ready case below almost never
                        # matches directly (inserting a spool into T0 mid-print
                        # silently kills feed assist on the printing T1).
                        # Trigger the restore on any transition into ready
                        # instead - of another slot: enabling assist makes
                        # the assisted slot itself report 'shifting' for a
                        # second, and its return to ready is that enable.
                        if (new_status == AceSlotStateMachineState.READY.value
                                and idx != feed_assist_was_active):
                            filament_loaded = True

                        # SV08: the assisted slot ran out - assist on an empty slot only
                        # spins the feeder; a slot that reads ready again while it is
                        # still the loaded tool gets its assist back.
                        if (new_status == AceSlotStateMachineState.EMPTY.value
                                and idx == self._feed_assist_index):
                            self._stop_assist_on_empty(idx)
                        elif (new_status == AceSlotStateMachineState.READY.value
                                and idx == getattr(self, "_assist_off_empty", -1)):
                            self._assist_off_empty = -1
                            # not the spool a handoff is replacing: it would overwrite
                            # the restore queued for the incoming one
                            if self._is_loaded_tool(idx) and not self._is_outgoing_spool(idx):
                                self._pending_feed_assist_restore = idx
                                self._feed_assist_restore_attempts = 0

                        # SV08: the loaded tool read empty for a moment and is back: same spool
                        blip = self._loaded_blip_return(idx, old_status, new_status)
                        if blip is not None:
                            self.inventory[idx].update(blip)
                            updated_material = saved_material = blip.get("material", "")
                            updated_color = blip.get("color", [0, 0, 0])
                            updated_temp = blip.get("temp", 0)
                            updated_rfid = bool(blip.get("rfid"))

                        # SV08 local patch: a spool just inserted is preloaded by the ACE
                        # firmware, which can push it past the splitter.
                        if (blip is None and old_status == AceSlotStateMachineState.EMPTY.value
                                and new_status != AceSlotStateMachineState.EMPTY.value):
                            self._note_preload_start(idx)
                            # the profile kept for the loaded tool's runout belongs to the old spool
                            if idx in self._profile_kept_loaded:
                                self._profile_kept_loaded.discard(idx)
                                self._clear_profile(idx)
                                updated_material, updated_color, updated_temp = "", [0, 0, 0], 0
                            # a spool was inserted: endless spool may use it again
                            try:
                                self.manager.endless_spool.clear_unusable(self.tool_offset + idx)
                            except Exception:
                                pass
                            # SV08: and its remaining starts over (full, or unknown for a tagged spool)
                            try:
                                self.manager.spool_remaining.on_spool_inserted(self.tool_offset + idx)
                            except Exception:
                                logging.exception("ACE: spool remaining reset failed")
                        if new_status == AceSlotStateMachineState.READY.value and old_status in (
                                AceSlotStateMachineState.EMPTY.value,
                                AceSlotStateMachineState.PRELOAD.value,
                                AceSlotStateMachineState.IDENTIFYING.value) and (
                                getattr(self, "_rfid_job_token", None) is None):
                            # RFID scan: the firmware returns the filament to its own park
                            self._schedule_preload_park(idx)

                        # Log the state transition
                        if blip is not None:
                            pass   # _loaded_blip_return said it
                        elif (
                            old_status == AceSlotStateMachineState.EMPTY.value
                            and new_status == AceSlotStateMachineState.READY.value
                        ):
                            # Check if the new spool is non-RFID (RFID_STATE_NO_INFO = 0)
                            rfid_state = slot.get("rfid")
                            if rfid_state == RFID_STATE_NO_INFO and saved_rfid:
                                # RFID → non-RFID transition: clear RFID-specific fields only
                                # (User may have replaced empty RFID spool with matching non-RFID spool)
                                # Keep material/color/temp for print continuity
                                updated_rfid = False
                                # Clear all optional RFID-specific fields from inventory
                                for key in [
                                    "sku",
                                    "brand",
                                    "icon_type",
                                    "extruder_temp",
                                    "hotbed_temp",
                                    "diameter",
                                    "total",
                                        "filament_length_m", "spool_weight_g",
                                        "current"]:
                                    self.inventory[idx].pop(key, None)
                                # The kept profile now describes an untagged spool
                                if self.inventory[idx].get("source") == "rfid":
                                    self.inventory[idx]["source"] = "library"
                                # Clear query state
                                self._pending_rfid_queries.discard(idx)
                                self.gcode.respond_info(
                                    f"ACE[{self.instance_num}]: Slot {idx} RFID→non-RFID swap detected -> "
                                    f"empty → ready (clearing RFID fields, preserving material={saved_material})"
                                )
                            else:
                                # RFID spool (identifying/identified) OR same non-RFID refilled: preserve metadata
                                self.gcode.respond_info(
                                    f"ACE[{self.instance_num}]: Slot {idx} auto-restored: "
                                    f"empty → ready (material={saved_material})"
                                )
                            # A new spool: if its tag is read only after the preload, it
                            # must still replace the previous spool's profile.
                            if self.rfid_inventory_sync_enabled and rfid_state != RFID_STATE_IDENTIFIED:
                                self._schedule_rfid_recheck(idx)

                        elif (
                            old_status == AceSlotStateMachineState.READY.value
                            and new_status == AceSlotStateMachineState.EMPTY.value
                        ):
                            self.gcode.respond_info(
                                f"ACE[{self.instance_num}]: Slot {idx} marked empty "
                                f"(was: material={saved_material})"
                            )

                    # If slot is empty, clear RFID marker and metadata
                    if new_status == AceSlotStateMachineState.EMPTY.value:
                        if old_status != new_status:
                            self._note_loaded_empty(idx)   # before the fields below are dropped
                        updated_rfid = False
                        # the runout of the loaded tool still has to match its brand
                        if not (idx in self._profile_kept_loaded or self._is_loaded_tool(idx)):
                            self.inventory[idx].pop("brand", None)
                        # Clear all optional RFID fields
                        for key in [
                            "sku",
                            "icon_type",
                            "extruder_temp",
                            "hotbed_temp",
                            "diameter",
                            "total",
                                "filament_length_m", "spool_weight_g",
                                "current"]:
                            self.inventory[idx].pop(key, None)
                        self._pending_rfid_queries.discard(idx)
                        self._set_tag_seen(idx, False)   # the next spool must show its own tag

                        # SV08: a removed spool takes its profile with it; the slot stays without
                        # one until a tagged spool brings its own. The loaded tool keeps it for
                        # endless spool (runout match) and loses it when a spool is inserted.
                        if old_status != new_status:
                            loaded = self._is_loaded_tool(idx)
                            if loaded:
                                self._profile_kept_loaded.add(idx)
                            elif self._has_profile(idx):
                                self._clear_profile(idx)
                                updated_material, updated_color, updated_temp = "", [0, 0, 0], 0
                                self.gcode.respond_info(
                                    f"ACE[{self.instance_num}]: Slot {idx} empty: profile removed")

                        # Authoritative check: if this slot is recorded as the
                        # active/loaded tool (ace_current_index) but the ACE
                        # hardware itself reports it empty, the persisted
                        # state is stale - clear it. Catches cases the
                        # sensor-only startup validation can miss entirely
                        # (e.g. wrong physical unit bound to this instance).
                        if self.manager:
                            self.manager.reconcile_stale_current_index(
                                self.tool_offset + idx,
                                reason=(
                                    f"ACE[{self.instance_num}] slot {idx} "
                                    f"status update"
                                ),
                            )

                    # Handle RFID tag detection - only query get_filament_info, don't use status metadata
                    elif new_status == AceSlotStateMachineState.READY.value:
                        rfid_state = slot.get("rfid")
                        prev_rfid_state = self._rfid_state_seen.get(idx)
                        self._rfid_state_seen[idx] = rfid_state
                        if rfid_state == RFID_STATE_IDENTIFIED:
                            # only 2 proves a tag (Bambu too): the ACE reports 1 for a scan that found none
                            self._set_tag_seen(idx, True)

                        # When RFID sync enabled: only use data from get_filament_info callback
                        # Don't read material/color/sku from get_status - it may be stale
                        if self.rfid_inventory_sync_enabled and rfid_state == RFID_STATE_IDENTIFIED:
                            # Query on RFID state transition (false → detected)
                            # Skip if query is already in-flight
                            query_pending = idx in self._pending_rfid_queries

                            if not saved_rfid and not query_pending:
                                updated_rfid = True
                                # Query get_filament_info - callback will populate all metadata
                                self._query_rfid_full_data(idx)
                                self.gcode.respond_info(
                                    f"ACE[{self.instance_num}]: Slot {idx} RFID detected -> "
                                    f"querying get_filament_info..."
                                )
                                inventory_changed = True
                            else:
                                # RFID already detected - keep existing data
                                if updated_rfid is None:
                                    updated_rfid = saved_rfid
                        elif (self.rfid_inventory_sync_enabled and rfid_state == RFID_STATE_NO_INFO
                              and saved_rfid and old_status == AceSlotStateMachineState.READY.value
                              and prev_rfid_state == RFID_STATE_IDENTIFIED):
                            # OpenACE uidmove: the firmware cleared this slot's record (its tag was
                            # read on another slot, event 69): drop the stale tag data. Only on a
                            # 2 -> 0 seen this session, so a reconnect that reports 0 keeps the data.
                            self._clear_rfid_fields(idx)
                            updated_rfid = False
                            inventory_changed = True
                            self.gcode.respond_info(
                                f"ACE[{self.instance_num}]: Slot {idx} tag record cleared by the ACE "
                                f"(tag moved to another slot): tag data dropped")
                        else:
                            # RFID sync disabled or no RFID: keep inventory as source of truth
                            if updated_rfid is None:
                                updated_rfid = saved_rfid

                        # If still missing metadata, fall back to defaults for ready slots
                        missing_material = not updated_material.strip()
                        missing_temp = updated_temp <= 0
                        missing_color = (
                            not updated_color
                            or len(updated_color) < 3
                            or all(c == 0 for c in updated_color[:3])
                        )

                        # When RFID sync is disabled AND the slot reports RFID data (rfid_state != RFID_STATE_NO_INFO),
                        # do not auto-fill defaults; leave values as-is to satisfy "ignore RFID data".
                        allow_default_fill = not (
                            not self.rfid_inventory_sync_enabled and rfid_state not in (
                                None, RFID_STATE_NO_INFO))

                        # Never overwrite with defaults while an RFID query is in-flight;
                        # the callback will populate the real data when it arrives.
                        rfid_query_in_flight = idx in self._pending_rfid_queries

                        if allow_default_fill and not rfid_query_in_flight and (missing_material or missing_temp):
                            # Check if we're actually changing anything before setting inventory_changed
                            needs_update = False
                            if missing_material and updated_material != self.DEFAULT_MATERIAL:
                                updated_material = self.DEFAULT_MATERIAL
                                needs_update = True
                            elif missing_material:
                                updated_material = self.DEFAULT_MATERIAL

                            if missing_temp and updated_temp != self.DEFAULT_TEMP:
                                updated_temp = self.DEFAULT_TEMP
                                needs_update = True
                            elif missing_temp:
                                updated_temp = self.DEFAULT_TEMP

                            if missing_color and updated_color != self.DEFAULT_COLOR:
                                updated_color = list(self.DEFAULT_COLOR)
                                needs_update = True
                            elif missing_color:
                                updated_color = list(self.DEFAULT_COLOR)

                            if needs_update:
                                inventory_changed = True
                                self.gcode.respond_info(
                                    f"ACE[{self.instance_num}]: Slot {idx} ready with no metadata -> "
                                    f"defaulting to {updated_material} {updated_temp}C, color {updated_color}"
                                )
                    else:
                        # Don't overwrite updated_rfid if it was already set
                        if updated_rfid is None:
                            updated_rfid = saved_rfid

                    # Final safety check: ensure updated_rfid has a value
                    if updated_rfid is None:
                        updated_rfid = saved_rfid

                    # Only write to inventory if values actually changed
                    inv = self.inventory[idx]
                    if (inv.get("status") != new_status or
                        inv.get("color") != updated_color or
                        inv.get("material") != updated_material or
                        inv.get("temp") != updated_temp or
                            inv.get("rfid") != updated_rfid):
                        inv["status"] = new_status
                        inv["color"] = updated_color
                        inv["material"] = updated_material
                        inv["temp"] = updated_temp
                        inv["rfid"] = updated_rfid

        # Persist changes if any status changed (deferred; flushed at print end)
        if inventory_changed:
            if self.manager:
                self.manager._sync_inventory_to_persistent(self.instance_num, flush=False)

            # Emit inventory update for KlipperScreen
            # self._emit_inventory_update()

            # Restore feed assist if it was active before filament loading
            # (ACE hardware disables feed assist when loading filament on any
            # slot). Queue it via the retrying pending-restore path instead of
            # enabling directly: the slot reports ready BEFORE the preload
            # cycle really finishes, and ACE1 units can watchdog-reset their
            # USB during preload (Errno 5 write errors) - the queue waits for
            # a genuinely ready device and survives a reconnect in between.
            if filament_loaded and feed_assist_was_active >= 0:
                # ACE2 is excluded here on purpose: its work status is 'busy'
                # the whole time assist is active, so if assist survived the
                # slot load, a queued restore would retry wait_ready (5s
                # timeout each) against a busy-by-design device for the full
                # attempt budget. _reconcile_feed_assist_state() is the
                # authoritative ACE2 detector - it queues only when the
                # device provably dropped assist (status 'ready').  ACE1
                # stays 'ready' during assist and needs this event path.
                try:
                    ace2_like = self.protocol.feed_assist_causes_busy()
                except Exception:
                    ace2_like = False
                if not ace2_like and self._pending_feed_assist_restore < 0:
                    if self._manager_toolchange_in_progress():
                        # The toolchange owns assist state (it enables the
                        # new tool's assist after load) - a slot-ready
                        # restore here re-arms the OLD tool's assist in
                        # parallel.  Also silences the restore churn from a
                        # spool end flapping at the slot sensor mid-swap.
                        logging.info(
                            f"ACE[{self.instance_num}]: Slot-ready assist "
                            f"restore for slot {feed_assist_was_active} "
                            f"skipped - toolchange in progress"
                        )
                    else:
                        self.gcode.respond_info(
                            f"ACE[{self.instance_num}]: Queueing feed assist restore on "
                            f"slot {feed_assist_was_active} after automatic disable "
                            f"during slot loading"
                        )
                        self._pending_feed_assist_restore = feed_assist_was_active
                        self._feed_assist_restore_attempts = 0

    RFID_LEASE_PERIOD_S = 0.3  # Jobs2 lease TTL is 1 s nominal

    def _rfid_host_idle(self):
        """Host truth for the Jobs2 scan lease: no print, toolchange, assist or update."""
        if (self.firmware_update_active or self._is_printing_or_paused()
                or self._feed_assist_index >= 0):
            return False
        mgr = getattr(self, "manager", None)
        return mgr is None or mgr.state.get("ace_target_index", -1) == -1

    def _rfid_lease_tick(self, eventtime):
        """Renew host_idle=1 while truly idle; send host_idle=0 once otherwise (fail-closed)."""
        try:
            from .commands import _rfid_segment_jobs
            if not self.serial_mgr.is_connected() or not _rfid_segment_jobs(self):
                self._rfid_lease_sent = None
                return eventtime + 1.
            if getattr(self, "_rfid_lease_unavailable", False):
                # scan_rfid answered "unavailable" (optional context not allocated): back off
                self._rfid_lease_unavailable = False
                self._rfid_lease_sent = None
                return eventtime + 60.
            idle = 1 if self._rfid_host_idle() else 0
            if idle or self._rfid_lease_sent != 0:
                def reply(response):
                    if (response or {}).get("code") == 2:
                        self._rfid_lease_unavailable = True
                self.send_request(self.protocol.build_debug_request(
                    "scan_rfid", {"host_idle": idle}), reply)
                self._rfid_lease_sent = idle
        except Exception as e:
            logging.warning(f"ACE[{self.instance_num}]: RFID lease error: {e}")
        return eventtime + self.RFID_LEASE_PERIOD_S

    TELEMETRY_PERIOD_S = 2.
    TAG_PASS_PERIOD_S = 1.

    def _maybe_poll_tag_passes(self):
        # SV08: OpenACE R3 tag passes count the revolutions of the printing spool
        remaining = getattr(self.manager, "spool_remaining", None) if self.manager else None
        info = getattr(self.serial_mgr, "device_info", None) or {}
        if remaining is None or not info.get("fa_rfid_tag_passes") or self.firmware_update_active:
            return
        slot = remaining.tag_pass_slot(self.instance_num)
        now = self.reactor.monotonic()
        if slot is None or slot not in self._tag_seen or now < getattr(self, "_tag_pass_next_poll", 0):
            return
        self._tag_pass_next_poll = now + self.TAG_PASS_PERIOD_S
        tool = self.tool_offset + slot
        def reply(response):
            result = (response or {}).get("result")
            if (response or {}).get("code") != 0 or not isinstance(result, dict):
                return
            if result.get("ring") and result.get("slot") == slot:
                remaining.on_tag_passes(tool, result, self.reactor.monotonic())
        self.send_request(self.protocol.build_debug_request("scan_rfid", {"tag_passes": 1}), reply)

    TAG_PASS_KEY = 16
    TAG_PASS_PERIOD_MS = 250   # the firmware boot value
    TAG_SEEN_VAR = "ace_tag_slots"

    def _load_tag_seen(self):
        """Tagged slots survive a Klipper restart or an ACE power cycle: the ACE forgets a
        tag until it reads it again. shortcut: a spool swapped while the ACE was off keeps
        the old flag until it leaves its slot (costs only useless or missing polls)."""
        if getattr(self, "_tag_seen_loaded", False) or self.manager is None:
            return
        self._tag_seen_loaded = True
        saved = (self.manager.state.get(self.TAG_SEEN_VAR, {}) or {}).get(str(self.instance_num), [])
        self._tag_seen |= {int(s) for s in saved}

    def _set_tag_seen(self, idx, seen):
        if (idx in self._tag_seen) == seen:
            return
        (self._tag_seen.add if seen else self._tag_seen.discard)(idx)
        if self.manager is not None:
            saved = dict(self.manager.state.get(self.TAG_SEEN_VAR, {}) or {})
            saved[str(self.instance_num)] = sorted(self._tag_seen)
            self.manager.state.set_and_save(self.TAG_SEEN_VAR, saved)

    def _sync_tag_pass_key(self):
        """SV08: during a print the ACE polls the printed slot's reader about every 300 ms
        (R3 tag passes, runtime key 16). Keep that only when the slot's spool showed a tag;
        outside a print it stays on, so loads can still find a new spool's tag."""
        info = getattr(self.serial_mgr, "device_info", None) or {}
        if not info.get("fa_rfid_tag_passes") or self.firmware_update_active:
            return
        now = self.reactor.monotonic()
        if now < getattr(self, "_tag_pass_key_retry_at", 0):
            return
        want = self.TAG_PASS_PERIOD_MS
        if self._is_printing_or_paused():
            tool = self.manager.state.get("ace_current_index", -1) if self.manager else -1
            ace, slot = get_ace_instance_and_slot_for_tool(tool)
            if ace is not self or slot not in self._tag_seen:
                want = 0
        if want == self._tag_pass_key:
            return
        self._tag_pass_key = want
        def reply(response):
            if (response or {}).get("code") != 0:
                self._tag_pass_key = None
                self._tag_pass_key_retry_at = self.reactor.monotonic() + 30.
                logging.info(f"ACE[{self.instance_num}]: tag pass key {want} refused: {response}")
        logging.info(f"ACE[{self.instance_num}]: RFID tag passes during print "
                     f"{'on' if want else 'off'} (runtime key 16 = {want})")
        self.send_request(self.protocol.build_debug_request(
            "runtime_config", {"key": self.TAG_PASS_KEY, "value": want}), reply)

    ABSENCE_KEY = 30
    # Firmware boot value 2000, max 10000. A strand at rest can leave the sensor until the next
    # push moves it, so this must outlast the gap between pushes (6.3 s seen: 5000 was too short).
    ABSENCE_MS = 10000

    def _sync_absence_key(self):
        """SV08: how long a slot's input sensor may read empty before the ACE stops the
        feed assist (OpenACE f2325fa runtime key 30, RAM only: set again after every reset).
        Older firmware refuses the key: then it is not asked again until the next reset."""
        if self._absence_key is not None or self.firmware_update_active:
            return
        if self.reactor.monotonic() < getattr(self, "_absence_key_retry_at", 0):
            return
        want = self.ABSENCE_MS
        self._absence_key = want
        def reply(response):
            response = response or {}
            if response.get("code") == 0:
                logging.info(f"ACE[{self.instance_num}]: input loss timeout {want} ms (runtime key 30)")
                self._sync_absence_mm()
            elif response.get("msg") == "invalid key or value":
                self._absence_key = "unsupported"
                logging.info(f"ACE[{self.instance_num}]: firmware has no runtime key 30,"
                             f" input loss timeout stays 2000 ms")
            else:
                self._absence_key = None
                self._absence_key_retry_at = self.reactor.monotonic() + 30.
                logging.info(f"ACE[{self.instance_num}]: runtime key 30 = {want} refused: {response}")
        self.send_request(self.protocol.build_debug_request(
            "runtime_config", {"key": self.ABSENCE_KEY, "value": want}), reply)

    ABSENCE_MM_KEY = 31
    # OpenACE b2935e2: the input-loss stop counts only filament pushed while the input reads
    # empty (17 mm per push); a strand at rest never times out. Key 30 then caps push time only.
    ABSENCE_MM = 50

    def _sync_absence_mm(self):
        """Sent after key 30 is accepted (so again after every reset). Older firmware
        refuses key 31 and keeps the time-based stop."""
        want = self.ABSENCE_MM
        self._absence_mm = None
        def reply(response):
            response = response or {}
            if response.get("code") == 0:
                self._absence_mm = want
                logging.info(f"ACE[{self.instance_num}]: input loss after {want} mm pushed"
                             f" without filament (runtime key 31)")
            else:
                logging.info(f"ACE[{self.instance_num}]: runtime key 31 = {want} refused:"
                             f" {response.get('msg')}, input loss stays time-based")
        self.send_request(self.protocol.build_debug_request(
            "runtime_config", {"key": self.ABSENCE_MM_KEY, "value": want}), reply)

    def _maybe_poll_telemetry(self):
        # SV08: OpenACE Jobs2r7 get_telemetry (dryer NTCs at 0.1 C, heater mode/duty, loop gap)
        info = getattr(self.serial_mgr, "device_info", None) or {}
        level = info.get("fa_telemetry")   # 1 = r7, 2 = r8 (mcu_temp opt-in)
        if not isinstance(level, int) or level < 1 or self.firmware_update_active:
            return
        now = self.reactor.monotonic()
        if now < getattr(self, "_telemetry_next_poll", 0):
            return
        self._telemetry_next_poll = now + self.TELEMETRY_PERIOD_S
        def reply(response):
            result = (response or {}).get("result")
            if (response or {}).get("code") == 0 and isinstance(result, dict):
                self._telemetry = result
                self._maybe_enable_mcu_temp(level, result, now)
        self.send_request(self.protocol.build_debug_request("get_telemetry", {}), reply)

    def _maybe_enable_mcu_temp(self, level, telemetry, now):
        # r8 key 15 is RAM-only (off after every ACE reboot): turn it back on when a
        # temperature_ace sensor reads mcu_temp_x10, never after the firmware's own auto-off
        if (level < 2 or not getattr(self, "want_mcu_temp", False)
                or telemetry.get("mcu_temp_enable") != 0 or telemetry.get("mcu_temp_auto_off")
                or now < getattr(self, "_mcu_temp_next_enable", 0)):
            return
        self._mcu_temp_next_enable = now + 30.
        logging.info(f"ACE[{self.instance_num}]: enabling GD32 temperature (runtime key 15)")
        self.send_request(self.protocol.build_debug_request(
            "runtime_config", {"key": 15, "value": 1}), lambda response: None)

    def _maybe_poll_rfid_jobs(self):
        info = getattr(self.serial_mgr, "device_info", None) or {}
        if (info.get("fa_rfid_scan_jobs") not in (1, "1", True)
                or not self.rfid_inventory_sync_enabled
                or self.firmware_update_active
                or self._is_printing_or_paused()
                or self._feed_assist_index >= 0
                or self._info.get("status") != "ready"
                or getattr(self, "_rfid_job_token", None) is not None):
            return
        now = self.reactor.monotonic()
        if now < getattr(self, "_rfid_jobs_next_poll", 0):
            return
        self._rfid_jobs_next_poll = now + 5.
        from .commands import _rfid_jobs_result, _rfid_jobs_refresh
        def reply(response):
            if getattr(self, "_rfid_job_token", None) is not None:
                return
            result = _rfid_jobs_result(response)
            if result is None:
                return
            previous = getattr(self, "_rfid_job_status", {})
            self._rfid_job_status = result
            if (not result["pending_mask"] and not result["active_slot_plus1"]
                    and result != previous):
                _rfid_jobs_refresh(self, result)
        self.send_request(self.protocol.build_debug_request("scan_rfid", {}), reply)

    def _on_heartbeat_response(self, response):
        """Handle heartbeat response."""
        if response is None:
            self._record_status_failure("no response")
            return

        if response.get("code") == 0 and "result" in response:
            self._reset_status_failure_tracking()
            self._status_update_callback(response)

            # Detect device-side feed assist loss (ACE2) and queue a restore
            self._reconcile_feed_assist_state()
            try:
                self._check_input_loss()
            except Exception as e:
                logging.warning(f"ACE[{self.instance_num}]: input loss check failed: {e}")
            self._maybe_live_diagnostics()
            self._maybe_poll_rfid_jobs()
            self._maybe_poll_telemetry()
            self._maybe_poll_tag_passes()
            self._sync_tag_pass_key()
            self._sync_absence_key()

            # Restore pending feed assist after first successful heartbeat
            self._maybe_restore_pending_feed_assist()
        else:
            msg = response.get("msg", "Unknown error")
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Heartbeat response error: {msg}"
            )
            self._record_status_failure(str(msg))

    def _reset_status_failure_tracking(self):
        """Clear heartbeat/status failure tracking after successful communication."""
        self._status_failure_streak = 0
        self._status_recovery_in_progress = False

    def _record_status_failure(self, reason):
        """Track one failed heartbeat/status response and trigger reconnect if needed."""
        self._status_failure_streak += 1
        if self._status_failure_streak < self.status_failure_threshold:
            return
        if self._status_recovery_in_progress:
            return

        self._status_recovery_in_progress = True
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: Heartbeat/status failed "
            f"{self._status_failure_streak} times ({reason}) - reconnecting"
        )

        reconnect = getattr(self.serial_mgr, "reconnect", None)
        if callable(reconnect):
            try:
                reconnect()
                return
            except Exception as exc:
                logging.warning(
                    "ACE[%s]: reconnect() after status failures failed: %s",
                    self.instance_num,
                    exc,
                )

        disconnect = getattr(self.serial_mgr, "disconnect", None)
        if callable(disconnect):
            try:
                disconnect()
                return
            except Exception as exc:
                logging.warning(
                    "ACE[%s]: disconnect() after status failures failed: %s",
                    self.instance_num,
                    exc,
                )

        # No recovery path ran: let the next failed poll try again.
        self._status_recovery_in_progress = False

    def _reconcile_feed_assist_state(self):
        """Detect device-side feed assist loss and queue a restore (ACE2).

        On ACE2 the device stays 'busy' the whole time feed assist is active
        - a 'ready' work status while the driver believes assist is on means
        the firmware dropped it (e.g. while preloading a freshly inserted
        spool on another slot). Two consecutive
        contradicting heartbeats guard against a stale sample right after
        enabling. ACE1 has no equivalent signal (work status stays 'ready'
        during assist) and relies on the slot-ready restore path in
        _status_update_callback instead.
        """
        if self._feed_assist_index < 0:
            self._assist_lost_streak = 0
            return
        if self._pending_feed_assist_restore >= 0:
            return  # restore already queued
        try:
            ace2 = self.protocol.feed_assist_causes_busy()
        except Exception:
            return
        if not ace2:
            self._reconcile_ace1_feed_assist()  # SV08 local patch
            return

        # A device-side assist drop on an EMPTY slot is not a loss to repair
        # - the spool ran out (endless-spool tail case).  Restoring assist
        # onto an empty slot just pokes the firmware's starved retry cycling
        # (~4 s pump ramps, forever, with the work status toggling
        # busy/ready - which is exactly what feeds this reconcile check).
        # The slot-ready restore path in _status_update_callback re-arms
        # assist when the slot is refilled.
        if (getattr(self, "_device_status_seen", False)
                and self._is_slot_empty(self._feed_assist_index)):
            self._assist_lost_streak = 0
            return

        if self._info.get("status") != "ready":
            self._assist_lost_streak = 0
            return

        self._assist_lost_streak += 1
        if self._assist_lost_streak < 2:
            return

        self._assist_lost_streak = 0
        slot = self._feed_assist_index
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: Feed assist on slot {slot} was dropped "
            f"by the device (work status 'ready' while assist expected) - restoring"
        )
        self._pending_feed_assist_restore = slot
        self._feed_assist_restore_attempts = 0

    # SV08 local patch: ACE1 feed assist watchdog. ACE1 reports no 'busy' while assisting, but
    # its feed_assist_count only grows while it assists. While printing, if the extruder pushed
    # more than ACE1_ASSIST_STALL_MM of filament and the count did not move, the device dropped
    # assist: queue the same restore the driver uses after a reconnect.
    ACE1_ASSIST_STALL_MM = 300.0
    # SV08: with OpenACE the assist is known to be armed, so a count that does not move while
    # the extruder pushes this much means the filament itself is stuck (clogged nozzle, jam).
    FILAMENT_STALL_MM = 150.0
    ARMED_PHASES = ("armed_wait_buffer", "commanded_push")
    FA_ARMING_S = 15.0   # as _await_feed_assist_armed

    def _reconcile_ace1_feed_assist(self):
        slot = self._feed_assist_index
        fa = self._info.get("feed_assist")
        if isinstance(fa, dict):
            self._reconcile_reported_feed_assist(slot, fa)
            if fa.get("phase") not in self.ARMED_PHASES:
                self._ace1_fa_base = None
                return
            handoff = getattr(self.manager, "spool_handoff", None)
            if handoff is not None and handoff.is_active():
                self._ace1_fa_base = None   # the old tail is still being printed
                return
            logic = getattr(self.manager, "logic", None)
            if callable(logic) and logic("stall_pause") is False:
                self._ace1_fa_base = None   # switched off in Mainsail
                return
        count = self._info.get("feed_assist_count")
        if count is None or self._is_slot_empty(slot):
            self._ace1_fa_base = None
            return
        try:
            state = self.printer.lookup_object("print_stats").get_status(
                self.reactor.monotonic())["state"]
        except Exception:
            state = None
        if state != "printing" or self._manager_toolchange_in_progress():
            self._ace1_fa_base = None
            return
        try:
            extruder = self.printer.lookup_object("toolhead").get_extruder()
            mcu = self.printer.lookup_object("mcu")
            e_pos = extruder.find_past_position(mcu.estimated_print_time(self.reactor.monotonic()))
        except Exception:
            return
        base = getattr(self, "_ace1_fa_base", None)
        if base is None or base[0] != slot or base[1] != count:
            self._ace1_fa_base = (slot, count, e_pos)
            return
        limit = self.FILAMENT_STALL_MM if isinstance(fa, dict) else self.ACE1_ASSIST_STALL_MM
        if e_pos - base[2] < limit:
            return
        self._ace1_fa_base = None
        if isinstance(fa, dict):
            self._pause_filament_stalled(slot, e_pos - base[2])
            return
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: feed assist on slot {slot} not working (count {count} "
            f"unchanged over {e_pos - base[2]:.0f} mm extruded) - restoring")
        self.capture_diagnostics("feed assist stalled")
        self._pending_feed_assist_restore = slot
        self._feed_assist_restore_attempts = 0

    def _pause_filament_stalled(self, slot, mm):
        tool = self.tool_offset + slot
        msg = (f"T{tool} filament is not moving: the ACE did not push once over {mm:.0f} mm"
               f" extruded (clogged nozzle or jammed filament)")
        self.gcode.respond_info(f"ACE[{self.instance_num}]: {msg} - pausing")
        self.capture_diagnostics("filament stalled")
        pause_resume = self.printer.lookup_object("pause_resume", None)
        if pause_resume is not None:
            pause_resume.send_pause_command()   # stop the file now

        def later(_eventtime):
            try:
                self.gcode.run_script("PAUSE")
            except Exception as e:
                self.gcode.respond_info(f"ACE: PAUSE failed: {e}")
            notify = getattr(getattr(self.manager, "endless_spool", None), "notify", None)
            if callable(notify):
                notify("runout", "ACE filament stalled", f"Print paused: {msg}")
        self.reactor.register_callback(later)

    # SV08: OpenACE fa_arm_status firmware reports the assist phase and why it last
    # stopped, so a drop is seen directly instead of through feed_assist_count.
    def _reconcile_reported_feed_assist(self, slot, fa):
        if fa.get("phase") != "off" or self._manager_toolchange_in_progress():
            if fa.get("phase") != "off":
                self._fa_enabled_at = None
            self._fa_off_streak = 0
            self._fa_drop_handled = None
            return
        # Just enabled: the ACE still reports off, with the previous slot's stop reason
        # (a spool handoff read T3's presence_absent as a T0 drop). Not a drop until
        # the assist has been seen on, or the arming time is over.
        enabled_at = getattr(self, "_fa_enabled_at", None)
        if enabled_at is not None and self.reactor.monotonic() - enabled_at < self.FA_ARMING_S:
            return
        self._fa_off_streak = getattr(self, "_fa_off_streak", 0) + 1
        if self._fa_off_streak < 2:   # two heartbeats: not a sample taken while arming
            return
        reason = fa.get("last_stop_reason") or "unknown"
        if getattr(self, "_fa_drop_handled", None) == (slot, reason):
            return   # once per drop: a restore that keeps failing does not loop
        self._fa_drop_handled = (slot, reason)
        self._record_stat("assist_drops")
        self.capture_diagnostics(f"feed assist stopped: {reason}")
        tool = self.tool_offset + slot
        if self._is_slot_empty(slot) or (
                reason == "presence_absent" and not self._is_loaded_tool(slot)):
            # the spool left the ACE input: nothing to push, the runout path takes over
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: feed assist on T{tool} stopped - the ACE lost the"
                f" filament at its input (spool end or pulled strand)")
            return
        # presence_absent on the loaded tool (or the spool being handed off) whose slot still
        # reads full: the strand left the input sensor and came back. The restore below skips a
        # slot gone empty by then.
        now = self.reactor.monotonic()
        recent = [t for t in getattr(self, "_fa_auto_restores", []) if now - t < 120.0]
        if len(recent) >= 3:
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: feed assist on T{tool} stopped by the ACE again"
                f" ({reason}) - not restoring, it dropped 3 times in 2 minutes")
            return
        self._fa_auto_restores = recent + [now]
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: feed assist on T{tool} stopped by the ACE ({reason})"
            f" - restoring")
        self._pending_feed_assist_restore = slot
        self._feed_assist_restore_attempts = 0

    def _maybe_live_diagnostics(self):
        """SV08: read the OpenACE snapshot (Hall sensors, selector, motor) every
        diagnostics_live_interval s for Mainsail's live view; 0 = off. Quiet: no log."""
        interval = float(getattr(self, "diagnostics_live_interval", 0.) or 0.)
        if interval <= 0:
            return
        now = self.reactor.monotonic()
        if now - getattr(self, "_live_diag_last", -1e9) < interval:
            return
        self._live_diag_last = now
        try:
            diag = getattr(self, "_assist_diag", None)
            if diag is None:
                from .assist_diag import AssistDiagnostics
                diag = self._assist_diag = AssistDiagnostics(self)
            diag.live_snapshot()
        except Exception as e:
            logging.warning(f"ACE[{self.instance_num}]: live diagnostics failed: {e}")

    def _check_input_loss(self):
        """SV08: OpenACE fa_input_loss firmware keeps the last input loss it confirmed
        while assisting (_absence_key without filament). Report each new one once."""
        if "last_input_loss" not in self._info:
            return   # firmware without it, or a long reply that left it out
        loss = self._info.get("last_input_loss")
        key = (loss.get("slot"), loss.get("tick")) if isinstance(loss, dict) else None
        prev = getattr(self, "_input_loss_key", "unset")
        self._input_loss_key = key
        if prev == "unset" or key is None or key == prev:
            return   # first sample after connecting is history, not news
        self._record_stat("input_losses")
        absent_ms = getattr(self, "_absence_key", None)
        absent_mm = getattr(self, "_absence_mm", None)
        why = (f"{absent_mm} mm pushed without filament" if isinstance(absent_mm, int) else
               f"no filament for {(absent_ms if isinstance(absent_ms, int) else 2000) / 1000.:g} s")
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: the ACE lost T{self.tool_offset + key[0]}'s filament"
            f" at its input while assisting ({why})")
        self.capture_diagnostics("input loss")
        handoff = getattr(self.manager, "spool_handoff", None)
        if handoff is not None:
            handoff.on_input_loss(self.tool_offset + key[0], self, key[0])

    def _maybe_restore_pending_feed_assist(self):
        """
        Restore feed assist if pending after reconnect.

        Called after each successful heartbeat. A busy device (e.g. RFID
        identification after power-up) re-queues the restore and it is
        retried on subsequent heartbeats, up to
        FEED_ASSIST_RESTORE_MAX_ATTEMPTS.
        Only restores if reconnecting to same position in daisy chain (topology).
        """
        if self._pending_feed_assist_restore < 0:
            return

        # Defer while a toolchange runs - it owns assist state, and a
        # restore firing mid-toolchange re-arms an assist the toolchange
        # deliberately disabled.  Likewise during startup validation, which
        # may still reset the current tool the ownership check reads.  The
        # pending restore stays queued and re-evaluates on the next
        # heartbeat; the ownership check below then drops it if the
        # toolchange or validation made it stale.
        if self._manager_owns_assist_state():
            return
        # The ACE refuses runtime settings while assist owns the unit, so outside
        # a print the restore waits for apply_runtime_settings (capped by the deadline).
        if getattr(self, "_runtime_apply_until", 0.) > self.reactor.monotonic():
            return
        # An RFID scan owns the feed motor and selector; it restores assist itself.
        if getattr(self, "_rfid_job_token", None) is not None:
            return

        slot = self._pending_feed_assist_restore
        self._pending_feed_assist_restore = -1  # Clear before attempting

        # SV08: ace_current_index still names the spool that ran out during a handoff; its
        # restore would take the assist off the spool being queued behind it
        if self._is_outgoing_spool(slot):
            logging.info(f"ACE[{self.instance_num}]: no assist restore on slot {slot},"
                         f" the next spool is queued behind it")
            return

        # Never restore assist onto a slot the device reports empty - the
        # spool ran out and the firmware dropping assist there is correct
        # behavior, not a loss.  The slot-ready restore path re-queues when
        # the slot is refilled.  Gated on _device_status_seen: the
        # initialized _info defaults every slot to 'empty' and must not
        # suppress restores before the first real heartbeat.
        if (getattr(self, "_device_status_seen", False)
                and self._is_slot_empty(slot)):
            logging.info(
                f"ACE[{self.instance_num}]: Skipping feed assist restore on "
                f"slot {slot} - device reports it empty (spool ran out)"
            )
            return

        # Single-assist invariant (same rule as _on_ace_connect): assist
        # may only be restored for the slot holding the globally current
        # tool - anything else is stale state (e.g. left behind by a failed
        # toolchange) and restoring it runs a second assist in parallel
        # with the loaded tool's (two ACEs pushing filament into one
        # toolhead).  Fail-open when the state store is unavailable or
        # unparsable.
        current_tool = None
        try:
            current_tool = int(self.state.get("ace_current_index", -1))
        except Exception:
            current_tool = None
        if current_tool is not None:
            expected_ace, expected_slot = None, -1
            if current_tool >= 0:
                try:
                    expected_ace, expected_slot = (
                        get_ace_instance_and_slot_for_tool(current_tool)
                    )
                except Exception:
                    expected_ace, expected_slot = None, -1
            if ((expected_ace is not self or expected_slot != slot)
                    and not self._is_handoff_spool(slot)):
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: NOT restoring feed assist on "
                    f"slot {slot} - it does not belong to the current tool "
                    f"(T{current_tool}). Clearing stale assist state."
                )
                if self._feed_assist_index == slot:
                    self._feed_assist_index = -1
                    self._feed_assist_topology_position = None
                try:
                    self.state.set(
                        f"ace_feed_assist_index_{self.instance_num}", -1
                    )
                except Exception:
                    pass
                return

        # This runs inside the serial reader: waiting here for "ready" keeps the reply that
        # says "ready" from being read. Every such wait lost 5 s of assist and the tangle
        # switch then paused the print (12-17 three times, 12-22). Look again next heartbeat.
        if not self.is_ready():
            self._pending_feed_assist_restore = slot
            self._hurry()
            return

        self._feed_assist_restore_attempts += 1
        if self._feed_assist_restore_attempts > self.FEED_ASSIST_RESTORE_MAX_ATTEMPTS:
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Giving up feed assist restore on slot "
                f"{slot} after {self.FEED_ASSIST_RESTORE_MAX_ATTEMPTS} attempts - "
                f"re-enable manually with ACE_ENABLE_FEED_ASSIST"
            )
            return

        # Check if we're at the same position in the daisy chain
        current_position = self.serial_mgr.get_usb_topology_position()

        if self._feed_assist_topology_position is not None and current_position != self._feed_assist_topology_position:
            # Connected to different position in chain, don't restore
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Skipping feed assist restore - "
                f"different chain position (was: {self._feed_assist_topology_position}, "
                f"now: {current_position})"
            )
            self._feed_assist_index = -1  # Clear stale state
            self._feed_assist_topology_position = None
            return

        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: Restoring feed assist on slot {slot} "
            f"(chain position: {current_position})"
        )
        try:
            request = self.protocol.build_start_feed_assist_request(slot)
            self.send_request(
                request,
                lambda response: self._on_feed_assist_restore_response(response, slot)
            )
        except Exception as e:
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Failed to restore feed assist: {e}"
            )

    def _on_ace_connect(self):
        """
        Handle ACE connection/reconnection.

        Refreshes RFID data for all slots with detected tags to catch any
        spool changes that occurred while disconnected.

        Defers feed assist restoration and RFID refresh until after first
        successful status update to ensure connection is stable.
        """
        self._reset_status_failure_tracking()

        # Set flag to refresh RFID data on next status update
        # This ensures we have current data if spools were changed during disconnect
        self._pending_rfid_refresh = True
        self._pending_rfid_refresh_slots = []
        logging.info(
            f"ACE[{self.instance_num}]: Connected - will refresh RFID data after first status update"
        )

        if not self.feed_assist_active_after_ace_connect:
            logging.info(
                f"ACE[{self.instance_num}]: Connected - feed assist restoration disabled"
            )
            return

        # Check if feed assist was active before disconnect. After a klippy
        # restart the in-memory index is -1 even though assist was on before -
        # fall back to the persisted ace_feed_assist_index_<n> variable (which
        # was previously written but never read back, losing feed assist on
        # every klippy/FIRMWARE_RESTART mid-print).
        slot = self._feed_assist_index
        if slot < 0:
            try:
                slot = int(self.state.get(
                    f"ace_feed_assist_index_{self.instance_num}", -1
                ))
            except (TypeError, ValueError):
                slot = -1
            if 0 <= slot < self.SLOT_COUNT:
                logging.info(
                    f"ACE[{self.instance_num}]: Recovered persisted feed assist "
                    f"slot {slot} (klippy restart)"
                )
            else:
                slot = -1

        if slot >= 0:
            # Single-assist invariant: feed assist may only be restored for
            # the slot holding the globally current tool (ace_current_index).
            # At most ONE assist may exist across ALL instances - anything
            # else is stale state (e.g. left behind by a failed toolchange).
            # Restoring it would run a second assist in parallel with the
            # loaded tool's, and on ACE2 additionally block every
            # feed/retract command on that device.
            #
            # Fail-open: the invariant is only applied when ace_current_index
            # is positively readable as an int (-1 included: "no tool loaded"
            # makes any assist stale). If the state store is unavailable or
            # the value unparsable, keep the plain restore behavior rather
            # than destroying possibly-legitimate assist state.
            current_tool = None
            try:
                current_tool = int(self.state.get("ace_current_index", -1))
            except Exception:
                current_tool = None
            if current_tool is not None:
                expected_ace, expected_slot = None, -1
                if current_tool >= 0:
                    try:
                        expected_ace, expected_slot = (
                            get_ace_instance_and_slot_for_tool(current_tool)
                        )
                    except Exception:
                        expected_ace, expected_slot = None, -1
                if ((expected_ace is not self or expected_slot != slot)
                        and not self._is_handoff_spool(slot)):
                    self.gcode.respond_info(
                        f"ACE[{self.instance_num}]: NOT restoring feed assist "
                        f"on slot {slot} - it does not belong to the current "
                        f"tool (T{current_tool}). Clearing stale assist state."
                    )
                    self._feed_assist_index = -1
                    self._feed_assist_topology_position = None
                    self.state.set(
                        f"ace_feed_assist_index_{self.instance_num}", -1
                    )
                    slot = -1

        if slot >= 0:
            # Defer restoration until after first heartbeat confirms communication
            self._pending_feed_assist_restore = slot
            self._feed_assist_restore_attempts = 0
            logging.info(
                f"ACE[{self.instance_num}]: Connected - "
                f"will restore feed assist on slot {slot} after heartbeat"
            )
        else:
            logging.info(
                f"ACE[{self.instance_num}]: Connected - "
                f"no previous feed assist to restore"
            )
        # SV08: the event history survives a USB drop but not an ACE reset -
        # read it once get_info has told what the firmware supports
        # In a print too: the ACE refuses most settings once it assists, and a print after an
        # ACE reset then ran to its end on the stock values (2026-12-22).
        printing = self._is_printing_or_paused()
        self._runtime_apply_until = self.reactor.monotonic() + (
            self.RUNTIME_PRINT_HOLD_S if printing else self.RUNTIME_APPLY_HOLD_S)
        self._runtime_apply_latest = self.reactor.monotonic() + self.RUNTIME_HOMING_S
        self._tag_pass_key = None   # an ACE reset puts key 16 back to its boot value
        self._absence_key = None    # and key 30 (a reflash may have added it)
        self._absence_mm = None     # key 31 follows key 30
        latest = self.reactor.monotonic() + 5.0
        before = getattr(self, "_info", None)   # every status reply replaces it

        def apply(eventtime):
            if eventtime < latest and not (getattr(self.serial_mgr, "device_info", None)
                                           and self._info is not before and self.is_ready()):
                self.reactor.register_callback(apply, eventtime + 0.25)   # still booting
                return
            self.apply_runtime_settings()
        if printing:
            self.reactor.register_callback(apply, latest - 4.0)
        self.reactor.register_callback(
            lambda eventtime: (None if printing else self.apply_runtime_settings(),
                               self.capture_diagnostics("reconnected")), latest)

    def _feed_assist_start_accepted(self, response):
        """SV08: the ACE1 firmware answers start_feed_assist with code 0 even
        when it refuses (busy selector, not ready, slot not present): the
        refusal is only in msg ("FORBIDDEN", or "empty" for an empty slot -
        seen on the SV08's ACE). Only "success" means armed. See OpenACE
        docs/feed-assist-lifecycle.md."""
        if not response or response.get("code") != 0:
            return False
        try:
            if self.protocol.feed_assist_causes_busy():
                return True  # ACE2: its own contract, unchanged
        except Exception:
            pass
        return str(response.get("msg", "")).strip().lower() == "success"

    def _on_feed_assist_restore_response(self, response, slot):
        """Handle response from feed assist restoration after reconnect."""
        if self._feed_assist_start_accepted(response):
            # Restore bypasses _enable_feed_assist, so sync runtime state here.
            # Matters for the klippy-restart recovery path where the in-memory
            # index is still -1 (slot came from the persisted variable).
            self._feed_assist_index = slot
            self._feed_assist_topology_position = (
                self.serial_mgr.get_usb_topology_position()
            )
            self._feed_assist_restore_attempts = 0
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Feed assist restored on slot {slot}"
            )
            self._record_stat("feed_assist_restores")
        else:
            msg = response.get("msg", "Unknown") if response else "No response"
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Feed assist restoration failed: {msg}"
            )
            # Same retry budget as the busy-device path in
            # _maybe_restore_pending_feed_assist: retry on the next heartbeat.
            if (self._feed_assist_restore_attempts
                    < self.FEED_ASSIST_RESTORE_MAX_ATTEMPTS):
                self._pending_feed_assist_restore = slot

    def get_status(self, eventtime=None):
        """Return status dict for Klipper/Moonraker queries."""
        # Debug logging reserved for status_debug_logging; keep silent by default

        status = copy.deepcopy(self._info)
        status.pop("raw_fields", None)
        status["instance"] = self.instance_num
        status["protocol"] = self.protocol_name
        status["rfid_sync_enabled"] = bool(self.rfid_inventory_sync_enabled)
        status["rfid_job"] = dict(getattr(self, "_rfid_job_status", {}))
        status["rfid_job_results"] = list(getattr(self, "_rfid_slot_results", None) or [None] * 4)
        status["feed_assist_slot"] = self._get_current_feed_assist_index()
        status["max_dryer_temperature"] = self.max_dryer_temperature
        status["telemetry"] = dict(getattr(self, "_telemetry", None) or {})

        # Attach device info from last get_info response, if available
        device_info = getattr(self.serial_mgr, "device_info", {})
        if isinstance(device_info, dict):
            normalized_info = {}
            for key in ("model", "firmware", "boot_firmware", "structure_version"):
                if key in device_info and device_info[key] is not None:
                    normalized_info[key] = device_info[key]

            # ACE2 get_info currently reports version and boot_version keys.
            if "firmware" not in normalized_info and device_info.get("version"):
                normalized_info["firmware"] = device_info["version"]
            if "boot_firmware" not in normalized_info and device_info.get("boot_version"):
                normalized_info["boot_firmware"] = device_info["boot_version"]

            for key, value in normalized_info.items():
                status.setdefault(key, value)
            # SV08: OpenACE capabilities (feed assist diagnostics, watchdog, ...)
            status["firmware_features"] = {
                k: v for k, v in device_info.items()
                if k.startswith("fa_") or k == "preload_defer"}
        diag = getattr(self, "_assist_diag", None)
        status["diagnostics"] = diag.status() if diag is not None else {}
        status["runtime_saved"] = self.runtime_overrides()   # saved from Mainsail, over the config

        # Protocol-aware fallback label when the device does not report model metadata.
        if not status.get("model") and self.protocol_name == "ace2_proto":
            port_description = getattr(self.serial_mgr, "_port_description", None)
            if port_description:
                status["model"] = f"ACE2 ({port_description})"
            else:
                status["model"] = "ACE2 (Shared Bus)"
        # Attach connection info (port / usb path) for diagnostics
        port = getattr(self.serial_mgr, "serial_name", None) or getattr(self.serial_mgr, "_port", None)
        usb_path = getattr(self.serial_mgr, "_usb_location", None)
        if port:
            status.setdefault("usb_port", port)
        if usb_path:
            status.setdefault("usb_path", usb_path)

        # Expose UI-friendly slot inventory (material/color/temp/status/RFID metadata)
        # Keep the device-reported error detail from the raw status slots:
        # ACE2 reports a per-slot error family (129-135: feed/rollback/assist/
        # preload/stuck/tangled/motor error) that the inventory only sees
        # collapsed to "gear_err" — status_detail/status_code preserve which
        # fault it actually was for diagnostics and error handling.
        live_slots = {
            s.get("index"): s
            for s in (status.get("slots") or [])
            if isinstance(s, dict)
        }
        slots_out = []
        for i in range(self.SLOT_COUNT):
            inv = self.inventory[i]
            slot_data = {
                "index": i,
                "tool": self.tool_offset + i,
                "status": inv.get("status"),
                "color": inv.get("color"),
                "material": inv.get("material"),
                "temp": inv.get("temp"),
                "rfid": inv.get("rfid", False),
                "park_state": self.slot_park_state[i],
            }
            live = live_slots.get(i) or {}
            for key in ("status_detail", "status_code"):
                if key in live:
                    slot_data[key] = live[key]
            for key in [
                "sku",
                "brand",
                "icon_type",
                "rgba",
                "extruder_temp",
                "hotbed_temp",
                "diameter",
                "total",
                "filament_length_m", "spool_weight_g",
                "current",
                "custom_name",  # acepro-any-klipper: slicer preset name (ACE_SET_SLOT FILAMENT_SETTINGS_ID=)
                "filament_id", "source", "name", "orca_filament_id",  # filament library
            ]:
                if key in inv:
                    slot_data[key] = inv[key]
            library = getattr(self.manager, "filament_library", None) if self.manager else None
            if not slot_data.get("orca_filament_id") and inv.get("material") and library is not None:
                # no profile: OrcaSlicer's generic preset of the material
                slot_data["orca_filament_id"] = library.material_orca_id(inv["material"])
            slots_out.append(slot_data)

        status["slots"] = slots_out

        # Expose communication state machine for KlipperScreen connection indicator
        status["connection_state"] = getattr(self.serial_mgr, "connection_state", "unknown")

        return status

    def dwell(self, delay=1.0, verbose=False):
        """Sleep in reactor time."""
        start_time = time.time()
        currTs = self.reactor.monotonic()
        self.reactor.pause(currTs + delay)
        actual_delay = time.time() - start_time

        if verbose and delay > 0.5:  # Only log significant delays
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Dwell complete: "
                f"requested={delay:.2f}s, actual={actual_delay:.2f}s"
            )

    def _extruder_move(self, length, speed, wait_for_move_end=False):
        """Move extruder (relative) via motion planner, synchronously."""
        if length == 0:
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: _extruder_move() -> Skipping zero-length move"
            )
            return

        toolhead = self.printer.lookup_object('toolhead')
        cur_pos = list(toolhead.get_position())  # [X, Y, Z, E]

        new_pos = cur_pos[:]
        new_pos[3] += length

        toolhead.move(new_pos, speed)
        # This move bypasses G-code: without the reset the next G1 drives
        # the extruder back to the E position G-code still remembers.
        self.printer.lookup_object('gcode_move').reset_last_position()
        if wait_for_move_end:
            toolhead.wait_moves()

    def reset_persistent_inventory(self):
        """Reset persistent inventory to empty slots."""
        self.inventory = create_inventory(self.SLOT_COUNT)
        self.gcode.respond_info(
            f"ACE[{self.instance_num}]: Persistent inventory reset to empty"
        )

    def reset_feed_assist_state(self):
        """Reset feed assist state."""
        if self._feed_assist_index != -1:
            self._feed_assist_index = -1
            self.state.set(
                f"ace_feed_assist_index_{self.instance_num}",
                -1
            )

            self.gcode.respond_info(f"ACE[{self.instance_num}]: Feed assist state reset")

    def _feed_filament_to_verification_sensor(self, slot, target_sensor, feed_length):
        """
        Feed filament from slot until target sensor triggers.

        Args:
            slot: Slot index to feed from
            target_sensor: SENSOR_RDM or SENSOR_TOOLHEAD
            feed_length: Max feed distance to sensor (mm)

        Raises:
            ValueError: If feeding fails or sensors are in wrong state
        """
        target_sensor_name = "RDM" if target_sensor == SENSOR_RDM else "toolhead"

        logging.info(
            f"ACE[{self.instance_num}]: Feeding to {target_sensor_name} sensor "
            f"(length={feed_length}mm)"
        )

        self.wait_ready()

        # Pre-check: target sensor must be clear
        if self.manager.get_switch_state(target_sensor):
            raise ValueError(
                f"ACE[{self.instance_num}]: Cannot feed, filament already at {target_sensor_name} sensor"
            )

        # Start feeding
        self._feed(slot, feed_length, self.feed_speed)

        # Wait for target sensor to trigger
        expected_time = feed_length / self.feed_speed
        timeout_s = expected_time * self.timeout_multiplier
        start_time = time.time()

        while not self.manager.get_switch_state(target_sensor):
            elapsed = time.time() - start_time
            # Fail fast on the firmware's own verdict (slot -> gear_err)
            if elapsed > self.FEED_ERROR_GRACE_S:
                slot_error = self._get_slot_feed_error(slot)
                if slot_error is not None:
                    self._stop_feed(slot)
                    raise FeedAbortedByFirmware(
                        f"ACE[{self.instance_num}]: Firmware aborted the feed on "
                        f"slot {slot}: {slot_error}. Filament cannot advance - "
                        f"check spool, slot outlet and filament path."
                    )
            if elapsed > timeout_s:
                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Feed timeout after {timeout_s:.1f}s "
                    f"(target: {target_sensor_name})"
                )
                break
            self.dwell(0.01)

        self._stop_feed(slot)

        # Incremental feeding if sensor not reached
        accumulated_feed_length = feed_length

        if not self.manager.get_switch_state(target_sensor):
            forbidden_streak = 0

            while (not self.manager.get_switch_state(target_sensor) and
                   accumulated_feed_length < self.total_max_feeding_length):
                # Fail fast on the firmware's own verdict before pushing more
                slot_error = self._get_slot_feed_error(slot)
                if slot_error is not None:
                    self._stop_feed(slot)
                    raise ValueError(
                        f"ACE[{self.instance_num}]: Firmware aborted the feed on "
                        f"slot {slot}: {slot_error} (after {accumulated_feed_length}mm). "
                        f"Filament cannot advance - check spool, slot outlet and "
                        f"filament path."
                    )

                self.gcode.respond_info(
                    f"ACE[{self.instance_num}]: Incremental feed to {target_sensor_name} "
                    f"({self.incremental_feeding_length}mm at "
                    f"{self.incremental_feeding_speed}mm/s)"
                )

                # Send synchronously and check the verdict: the ACE rejects a
                # feed command while the previous feed is still executing
                # (FORBIDDEN). The old blind timer pacing (nominal move time
                # + 0.1s margin) overran regularly, and every rejected feed
                # was still counted as fed filament - the loop then hit
                # total_max_feeding_length hundreds of phantom mm before the
                # filament actually got there.
                response = self.feed_filament_with_wait_for_response(
                    slot, self.incremental_feeding_length,
                    self.incremental_feeding_speed
                )
                if response and response.get("msg") == "FORBIDDEN":
                    forbidden_streak += 1
                    if forbidden_streak >= self.INCREMENTAL_FEED_FORBIDDEN_MAX:
                        self._stop_feed(slot)
                        raise ValueError(
                            f"ACE[{self.instance_num}]: Feed rejected (FORBIDDEN) "
                            f"{forbidden_streak} times in a row on slot {slot} - "
                            f"device refuses to feed, aborting"
                        )
                    self.gcode.respond_info(
                        f"ACE[{self.instance_num}]: Feed deferred (FORBIDDEN - "
                        f"previous feed still running), retrying "
                        f"({forbidden_streak}/{self.INCREMENTAL_FEED_FORBIDDEN_MAX})"
                    )
                    self.dwell(0.5)
                    continue

                # Non-FORBIDDEN errors keep the old count-and-continue
                # semantics: not counting them could loop forever, and the
                # sensor/max-length checks above remain the safety net.
                forbidden_streak = 0
                accumulated_feed_length += self.incremental_feeding_length

                self.dwell((self.incremental_feeding_length / self.incremental_feeding_speed) + 0.1)

            if not self.manager.get_switch_state(target_sensor):
                raise ValueError(
                    f"ACE[{self.instance_num}]: Fed {accumulated_feed_length}mm, "
                    f"but {target_sensor_name} sensor not triggered"
                )

            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Filament reached {target_sensor_name} sensor after feeding "
                f"{accumulated_feed_length}mm. Consider updating 'feed_length' if needed."
            )

        self.wait_ready()

        # Set final filament position state
        if target_sensor == SENSOR_RDM:
            self.state.set(
                "ace_filament_pos",
                FILAMENT_STATE_SPLITTER
            )
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Filament position set to splitter (at RDM)"
            )
        else:
            self.state.set(
                "ace_filament_pos",
                FILAMENT_STATE_TOOLHEAD
            )
            self.gcode.respond_info(
                f"ACE[{self.instance_num}]: Filament position set to toolhead"
            )
