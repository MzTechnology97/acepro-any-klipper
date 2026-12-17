"""
EndlessSpool: Handles endless spool filament matching logic.

Responsibilities:
- Find exact material/color matches across all slots
- No pause/resume logic (manager owns that)
- No jam detection (removed)

Integration:
- Called from: AceManager._handle_runout_detected()
"""

import logging
from .config import (
    ACE_INSTANCES,
    SENSOR_TOOLHEAD,
    SLOTS_PER_ACE,
    get_instance_from_tool,
    get_local_slot,
    get_tool_offset,
    slot_label,
)


class EndlessSpool:
    """Endless spool matching logic only."""

    def __init__(self, printer, gcode, manager):
        """
        Initialize endless spool handler.

        Args:
            printer: Klipper printer object
            gcode: Klipper gcode object
            manager: AceManager instance
        """
        self.printer = printer
        self.gcode = gcode
        self.manager = manager
        self.reactor = printer.get_reactor()
        # SV08: spools that failed to feed (an empty spool whose end is still in
        # the slot reads 'ready'), skipped until refilled or the print ends.
        self._unusable = set()

    def mark_unusable(self, tool):
        if tool is not None and tool >= 0 and tool not in self._unusable:
            self._unusable.add(tool)
            self.gcode.respond_info(
                f"ACE: {slot_label(tool)} could not be fed - skipped by endless spool until it is"
                f" refilled or the print ends")

    def clear_unusable(self, tool=None):
        if tool is None:
            self._unusable.clear()
        else:
            self._unusable.discard(tool)

    def is_usable(self, tool):
        return tool not in self._unusable

    def get_match_mode(self):
        """
        Get the current endless spool match mode from persistent storage.

        Returns:
            str: "exact" (material + color + brand), "material" (material only),
                 or "next" (first ready spool regardless of material/color)
        """
        mode = self.manager.state.get("ace_endless_spool_match_mode", "exact")

        # Normalize/guardrail unexpected values
        if mode not in {"exact", "material", "next"}:
            mode = "exact"

        return mode

    # ------------------------------------------------------------------
    # Chains: "when T0 runs out, take T4, then T5" (optional, per tool)
    # ------------------------------------------------------------------
    CHAIN_KEY = "ace_endless_chain"

    def get_chains(self):
        """Return {tool: [next tools]} from persistent storage (validated)."""
        raw = self.manager.state.get(self.CHAIN_KEY, {})
        chains = {}
        if not isinstance(raw, dict):
            return chains
        for key, value in raw.items():
            try:
                tool = int(key)
            except (TypeError, ValueError):
                continue
            if not isinstance(value, (list, tuple)):
                continue
            nxt = []
            for item in value:
                try:
                    cand = int(item)
                except (TypeError, ValueError):
                    continue
                if cand != tool and cand >= 0 and cand not in nxt:
                    nxt.append(cand)
            if nxt:
                chains[tool] = nxt
        return chains

    def set_chain(self, tool, next_tools):
        """Store the takeover order for one tool. An empty list removes it."""
        chains = self.get_chains()
        clean = []
        for cand in next_tools:
            if cand != tool and cand >= 0 and cand not in clean:
                clean.append(cand)
        if clean:
            chains[tool] = clean
        else:
            chains.pop(tool, None)
        self.manager.state.set_and_save(
            self.CHAIN_KEY, {str(k): v for k, v in sorted(chains.items())})
        return clean

    def clear_chains(self, tool=None):
        """Remove one chain, or all of them when tool is None."""
        if tool is None:
            self.manager.state.set_and_save(self.CHAIN_KEY, {})
            return
        self.set_chain(tool, [])

    def _chain_sequence(self, tool):
        """SV08 (K2 runout order): a chain is the order of its group, so a tool
        listed in a chain continues with the tools after it, then wraps:
        T0:[2,1] gives T0 -> T2 -> T1 and T2 -> T1 -> T0."""
        for owner, nxt in self.get_chains().items():
            seq = [owner] + nxt
            if tool in seq:
                i = seq.index(tool)
                return seq[i + 1:] + seq[:i]
        return []

    def find_chain_match(self, current_tool):
        """First ready slot of the tool's chain, or -1 (falls back to the match mode)."""
        for cand in self._chain_sequence(current_tool):
            inst_num = get_instance_from_tool(cand)
            local_slot = get_local_slot(cand, inst_num)
            if inst_num < 0 or local_slot < 0:
                continue
            cand_ace = ACE_INSTANCES.get(inst_num)
            if not cand_ace:
                continue
            status = cand_ace.inventory[local_slot].get("status")
            if status != "ready" or not self.is_usable(cand):
                logging.info(
                    f"ACE: Chain candidate {slot_label(cand)} skipped - status={status}"
                    f"{'' if self.is_usable(cand) else ', failed to feed'} (need 'ready')")
                continue
            logging.info(f"ACE: Chain match: T{current_tool} -> T{cand}")
            return cand
        return -1

    def find_exact_match(self, current_tool):
        """
        Find next spool with matching material and optionally color and brand.

        Match mode (configurable via ace_endless_spool_match_mode):
        - "exact": Match material, color AND brand (default); a slot without a
          brand matches only another one without
        - "material": Match material only, ignore color and brand

        Searches all slots in all instances, starting from the next tool
        and wrapping around.

        Args:
            current_tool: Tool index with runout (0-based)

        Returns:
            int: Tool index of match, or -1 if none found
        """
        inst_num = get_instance_from_tool(current_tool)
        local_slot = get_local_slot(current_tool, inst_num)

        if inst_num < 0 or local_slot < 0:
            return -1

        ace_inst = ACE_INSTANCES.get(inst_num)
        if not ace_inst:
            return -1

        chain_match = self.find_chain_match(current_tool)
        if chain_match >= 0:
            return chain_match

        # SV08 (K2): the identical group's order (manual, or emptiest spool first) wins over slot order
        if self.get_match_mode() == "exact":
            status = self.runout_status(current_tool)
            if status and status["strategy"] in ("manual_order", "remaining_order"):
                return status["chain"][0] if status["chain"] else -1

        current_inv = ace_inst.inventory[local_slot]
        current_material = current_inv.get("material", "").lower().strip()
        current_color = current_inv.get("color", [0, 0, 0])

        match_mode = self.get_match_mode()

        if match_mode == "material":
            logging.info(
                f"ACE: Looking for endless spool match (MATERIAL ONLY): {current_material}"
            )
        elif match_mode == "next":
            logging.info("ACE: Looking for endless spool match (NEXT READY SPOOL)")
        else:
            logging.info(
                f"ACE: Looking for endless spool match (EXACT): "
                f"{current_material} RGB({current_color[0]},{current_color[1]},{current_color[2]})"
            )

        first_tool = get_tool_offset(0)
        total_tools = len(ACE_INSTANCES) * SLOTS_PER_ACE

        for offset in range(1, total_tools):
            candidate_tool = first_tool + (
                current_tool - first_tool + offset) % total_tools

            candidate_inst_num = get_instance_from_tool(candidate_tool)
            candidate_local_slot = get_local_slot(candidate_tool, candidate_inst_num)

            if candidate_inst_num < 0 or candidate_local_slot < 0:
                continue

            cand_ace = ACE_INSTANCES.get(candidate_inst_num)
            if not cand_ace:
                continue

            cand_inv = cand_ace.inventory[candidate_local_slot]

            cand_status = cand_inv.get("status")
            if cand_status != "ready":
                logging.info(
                    f"ACE: {slot_label(candidate_tool)} skipped - status={cand_status} (need 'ready')"
                )
                continue
            if not self.is_usable(candidate_tool):
                logging.info(f"ACE: T{candidate_tool} skipped - failed to feed in this print")
                continue

            # In "next" mode we ignore material/color and take the first ready slot
            if match_mode == "next":
                logging.info(f"ACE: Match found (next ready): T{candidate_tool}")
                return candidate_tool

            cand_material = cand_inv.get("material", "").lower().strip()

            # SAFETY: Never match "unknown" materials - we don't know if they're compatible!
            if current_material == "unknown" or cand_material == "unknown":
                logging.info(
                    f"ACE: {slot_label(candidate_tool)} skipped - cannot match unknown materials "
                    f"(current='{current_material}', candidate='{cand_material}')"
                )
                continue

            if cand_material != current_material:
                logging.info(
                    f"ACE: {slot_label(candidate_tool)} skipped - material mismatch "
                    f"(want '{current_material}', got '{cand_material}')"
                )
                continue

            if match_mode == "exact":
                cand_color = cand_inv.get("color", [0, 0, 0])
                if cand_color != current_color:
                    logging.info(
                        f"ACE: {slot_label(candidate_tool)} skipped - color mismatch "
                        f"(want RGB({current_color[0]},{current_color[1]},{current_color[2]}), "
                        f"got RGB({cand_color[0]},{cand_color[1]},{cand_color[2]}))"
                    )
                    continue
                if self._brand_key(cand_inv) != self._brand_key(current_inv):
                    logging.info(
                        f"ACE: {slot_label(candidate_tool)} skipped - brand mismatch "
                        f"(want '{current_inv.get('brand') or ''}', got '{cand_inv.get('brand') or ''}')")
                    continue

            logging.info(
                f"ACE: Match found: {slot_label(current_tool)} → {slot_label(candidate_tool)}"
            )
            return candidate_tool

        if match_mode == "material":
            logging.info(
                f"ACE: No match for {slot_label(current_tool)} (material: {current_material})"
            )
        elif match_mode == "next":
            logging.info(
                f"ACE: No ready spool available for {slot_label(current_tool)}"
            )
        else:
            logging.info(
                f"ACE: No match for {slot_label(current_tool)} "
                f"({current_material}, RGB({current_color[0]},{current_color[1]},{current_color[2]}))"
            )
        return -1

    # ------------------------------------------------------------------
    # SV08: K2-OpenHost behaviour (identical spools, notifications)
    # ------------------------------------------------------------------
    @staticmethod
    def _inventory(tool):
        inst_num = get_instance_from_tool(tool)
        local_slot = get_local_slot(tool, inst_num)
        ace = ACE_INSTANCES.get(inst_num) if inst_num >= 0 else None
        if ace is None or not 0 <= local_slot < len(ace.inventory):
            return None
        return ace.inventory[local_slot]

    @classmethod
    def _identical(cls, a, b):
        """Same known material, same colour and same brand (K2 _identical_key)."""
        key = cls._identical_key(a)
        return key is not None and key == cls._identical_key(b)

    def _print_active(self):
        print_stats = self.printer.lookup_object("print_stats", None)
        if print_stats is None:
            return False
        state = print_stats.get_status(self.reactor.monotonic()).get("state")
        return state in ("printing", "paused")

    def _print_filename(self):
        print_stats = self.printer.lookup_object("print_stats", None)
        if print_stats is None:
            return ""
        return print_stats.get_status(self.reactor.monotonic()).get("filename") or ""

    def prefer_loaded(self, tool, gcmd=None):
        """K2 runout_start_slot: during a print, a tool whose spool is identical
        to the loaded one prints on with the loaded spool - no swap to a twin,
        and a partly used spool is used up first."""
        if (tool is None or tool < 0
                or not self.manager.state.get("ace_endless_spool_enabled", False)):
            return tool
        loaded = self.manager.state.get("ace_current_index", -1)
        if loaded is None or loaded < 0 or loaded == tool or not self._print_active():
            return tool
        logic = getattr(self.manager, "logic", None)
        if callable(logic) and logic("prefer_loaded") is False:
            return tool
        # SV08: only a spool really at the nozzle; after a failed unload the index stays
        # but the filament is parked in the ACE, and the user's tool must be loaded.
        if (self.manager.state.get("ace_filament_pos") != "nozzle"
                or self.manager.get_switch_state(SENSOR_TOOLHEAD) is not True):
            return tool
        # SV08: the user's choices win - a slot picked in the spool mapping of this
        # print, or a manual runout sequence for this group
        tool_map = getattr(self.manager, "tool_map", None)
        if tool_map is not None and tool_map.has_selection_for(self._print_filename()):
            return tool
        status = self.runout_status(tool)
        if status and status["strategy"] == "manual_order":
            return tool
        wanted, current = self._inventory(tool), self._inventory(loaded)
        if (wanted is None or current is None or current.get("status") != "ready"
                or not self._identical(wanted, current)):
            return tool
        message = (f"ACE: {slot_label(tool)} has the same spool type as the loaded {slot_label(loaded)}"
                   f" - printing on with {slot_label(loaded)}")
        logging.info(message)
        if gcmd is not None:
            gcmd.respond_info(message)
        tool_map = getattr(self.manager, "tool_map", None)
        if tool_map is not None:
            tool_map.redirect(tool, loaded)
        return loaded

    def notify(self, event, title, message):
        """Hand an event to _ACE_NOTIFY (Mobileraker / Telegram), like K2's
        _BOX_NOTIFY. Runs after the current command; never raises."""
        if self.printer.lookup_object("gcode_macro _ACE_NOTIFY", None) is None:
            return

        def clean(text):
            return " ".join(str(text).replace('"', "'").split())

        script = (f'_ACE_NOTIFY EVENT={event} TITLE="{clean(title)}"'
                  f' MESSAGE="{clean(message)}"')

        def run(_eventtime):
            try:
                self.gcode.run_script(script)
            except Exception as e:
                logging.warning(f"ACE: notification {event} failed: {e}")

        self.reactor.register_callback(run)

    # ------------------------------------------------------------------
    # SV08: K2 runout groups and order (automatic = slot order, or manual)
    # ------------------------------------------------------------------
    ORDER_KEY = "ace_runout_order"

    def get_runout_order(self):
        raw = self.manager.state.get(self.ORDER_KEY, []) or []
        order = []
        for value in raw if isinstance(raw, (list, tuple)) else []:
            try:
                tool = int(value)
            except (TypeError, ValueError):
                continue
            if tool >= 0 and tool not in order:
                order.append(tool)
        return order

    def set_runout_order(self, tools):
        """Store the global order ([] = automatic). Chains would override it,
        and K2 has one order per group, so they are dropped."""
        clean = []
        for tool in tools:
            if tool >= 0 and tool not in clean:
                clean.append(tool)
        self.manager.state.set_and_save(self.ORDER_KEY, clean)
        self.clear_chains()
        return clean

    @staticmethod
    def _brand_key(inv):
        """Brand as compared: "Bambu Lab" and "Bambulab" are one; "" when the slot has none."""
        return "".join(c for c in str((inv or {}).get("brand") or "").casefold() if c.isalnum())

    @classmethod
    def _identical_key(cls, inv):
        material = ((inv or {}).get("material") or "").strip().lower()
        if material in ("", "unknown"):
            return None
        return material, tuple((inv or {}).get("color") or ()), cls._brand_key(inv)

    def _ready_slots(self):
        """(tool, inventory) of every slot holding a ready spool."""
        out = []
        for inst_num, ace in sorted(ACE_INSTANCES.items()):
            for local, inv in enumerate(ace.inventory):
                tool = get_tool_offset(inst_num) + local
                if (inv or {}).get("status") == "ready" and self.is_usable(tool):
                    out.append((tool, inv))
        return out

    def _remaining_pct(self, tool):
        """Estimated % left on the spool in `tool`, from the metres charged to it
        (also before a tagged spool is measured); 100 when nothing is known."""
        data = getattr(getattr(self.manager, "spool_remaining", None), "data", None)
        entry = data.get(str(tool)) if isinstance(data, dict) else None
        try:
            total = float(entry["total_m"])
            return max(0.0, 100.0 * (total - float(entry.get("used_m") or 0.0)) / total)
        except (TypeError, KeyError, ValueError, ZeroDivisionError):
            return 100.0

    def _ordered(self, tools, first=None):
        """K2 _manual_order_applies: the manual order counts only when every
        spool of the group is in it; otherwise the emptiest spool first, so it
        runs out before a full one is started (slot order from `first` on a tie)."""
        order = self.get_runout_order()
        if tools and all(t in order for t in tools):
            return sorted(tools, key=order.index), "manual_order"
        base = first if first is not None else 0
        return (sorted(tools, key=lambda t: (round(self._remaining_pct(t), 1), (t - base) % 1000, t)),
                "remaining_order")

    def runout_groups(self):
        groups = {}
        for tool, inv in self._ready_slots():
            key = self._identical_key(inv)
            if key is not None:
                groups.setdefault(key, []).append(tool)
        out = []
        for (material, color, _brand), tools in sorted(groups.items()):
            if len(tools) < 2:
                continue
            ordered, strategy = self._ordered(tools)
            out.append({
                "material": material.upper(),
                "color": "#%02X%02X%02X" % tuple((list(color) + [0, 0, 0])[:3]),
                "slots": ordered,
                "strategy": strategy,
            })
        return out

    def runout_status(self, source=None):
        """Which spools follow `source` (default: the loaded tool) on a runout."""
        if source is None:
            source = self.manager.state.get("ace_current_index", -1)
        if source is None or source < 0:
            return None
        key = self._identical_key(self._inventory(source))
        chain = self._chain_sequence(source)
        if chain:
            ready = {tool for tool, _ in self._ready_slots()}
            candidates, strategy = [t for t in chain if t in ready], "chain"
        elif key is None:
            return None
        else:
            others = [t for t, inv in self._ready_slots()
                      if t != source and self._identical_key(inv) == key]
            _, strategy = self._ordered([source] + others)
            if strategy == "manual_order":
                # the sequence goes on from the loaded spool, then wraps around
                order = self.get_runout_order()
                pos = order.index(source)
                candidates = sorted(others, key=lambda t: (order.index(t) - pos) % len(order))
            else:
                candidates = self._ordered(others, first=source)[0]
        return {"loaded_slot": source, "chain": candidates,
                "sequence": [source] + candidates, "strategy": strategy}

    def execute_swap(self, from_tool, to_tool, inline=False):
        """
        Execute endless spool swap with intelligent fallback.

        inline=True (SV08, K2 runout swap): the print file is only stopped,
        PAUSE never ran - the swap happens in place and the file goes on
        without RESUME; a failure goes back over the print and PAUSEs.

        On feed failure:
        1. Smart unload the failed tool (to_tool)
        2. Search for next matching spool
        3. Retry with new candidate
        """
        self.gcode.respond_info(f"ACE: Endless spool swap: {slot_label(from_tool)} → {slot_label(to_tool)}")

        tried_tools = {from_tool}
        current_target_tool = to_tool
        max_swap_attempts = 3
        if inline:
            self.gcode.run_script_from_command("SAVE_GCODE_STATE NAME=ace_runout_swap")

        try:
            for swap_attempt in range(max_swap_attempts):
                try:
                    self.gcode.respond_info(
                        f"ACE: Tool change attempt {swap_attempt + 1}/{max_swap_attempts}: "
                        f"{slot_label(from_tool)} → {slot_label(current_target_tool)}"
                    )

                    from_inst_num = get_instance_from_tool(from_tool)
                    from_slot = get_local_slot(from_tool, from_inst_num)
                    if from_inst_num >= 0 and from_slot >= 0:
                        ace_inst = self.manager.instances[from_inst_num]
                        if ace_inst:
                            ace_inst.inventory[from_slot]["status"] = "empty"
                            self.manager._sync_inventory_to_persistent(from_inst_num, flush=False)
                            self.gcode.respond_info(f"ACE: Marked {slot_label(from_tool)} as empty")

                    status = self.manager.perform_tool_change(from_tool, current_target_tool, is_endless_spool=True)
                    self.gcode.respond_info(f"ACE: {status}")

                    tool_map = getattr(self.manager, "tool_map", None)
                    if tool_map is not None:
                        tool_map.redirect(from_tool, current_target_tool)

                    if inline:
                        # PAUSE never ran: the change macros brought the head back,
                        # only the print file has to go on.
                        self.printer.lookup_object("pause_resume").send_resume_command()
                        self.gcode.respond_info(
                            f"ACE: Printing continues from {slot_label(current_target_tool)}")
                    else:
                        self.gcode.respond_info("ACE: Resuming print")
                        self.manager.gcode.run_script_from_command("RESUME PURGE=0")
                    self.notify(
                        "runout_swap", "ACE runout swap",
                        f"{slot_label(from_tool)} ran out, printing continues from {slot_label(current_target_tool)}")

                    return True

                except Exception as load_error:
                    self.gcode.respond_info(
                        f"ACE: Tool change attempt {swap_attempt + 1} failed: {load_error}"
                    )
                    # SV08: the ACE keeps reporting an empty spool's end as 'ready'
                    self.mark_unusable(current_target_tool)

                    # If this was the last attempt, don't try recovery
                    if swap_attempt >= max_swap_attempts - 1:
                        raise

                    tried_tools.add(current_target_tool)

                    self.gcode.respond_info(
                        f"ACE: Attempting recovery - smart unload {slot_label(current_target_tool)}..."
                    )

                    try:
                        to_inst_num = get_instance_from_tool(current_target_tool)
                        to_slot = get_local_slot(current_target_tool, to_inst_num)

                        if to_inst_num >= 0 and to_slot >= 0:
                            ace_inst = self.manager.instances[to_inst_num]
                            ace_inst._smart_unload_slot(
                                to_slot,
                                length=ace_inst.parkposition_to_toolhead_length,
                            )

                            ace_inst.inventory[to_slot]["status"] = "empty"
                            self.manager._sync_inventory_to_persistent(to_inst_num, flush=False)
                            self.gcode.respond_info(f"ACE: Marked {slot_label(current_target_tool)} as empty (failed swap)")

                    except Exception as unload_error:
                        self.gcode.respond_info(
                            f"ACE: Warning - recovery unload failed: {unload_error}"
                        )

                    self.gcode.respond_info("ACE: Searching for next matching spool...")

                    # Temporarily mark tried tools as unavailable during search
                    saved_statuses = {}
                    for tried_tool in tried_tools:
                        tried_inst_num = get_instance_from_tool(tried_tool)
                        tried_slot = get_local_slot(tried_tool, tried_inst_num)
                        if tried_inst_num >= 0 and tried_slot >= 0:
                            tried_ace = self.manager.instances[tried_inst_num]
                            if tried_ace:
                                saved_statuses[tried_tool] = tried_ace.inventory[tried_slot]["status"]
                                tried_ace.inventory[tried_slot]["status"] = "searching"  # Temp status

                    try:
                        next_tool = self.find_exact_match(from_tool)
                    finally:
                        # Restore original statuses
                        for tried_tool, saved_status in saved_statuses.items():
                            tried_inst_num = get_instance_from_tool(tried_tool)
                            tried_slot = get_local_slot(tried_tool, tried_inst_num)
                            if tried_inst_num >= 0 and tried_slot >= 0:
                                tried_ace = self.manager.instances[tried_inst_num]
                                if tried_ace:
                                    tried_ace.inventory[tried_slot]["status"] = saved_status

                    if next_tool == -1 or next_tool in tried_tools:
                        raise Exception(
                            f"No more matching spools available (already tried: {sorted(tried_tools)})"
                        )

                    self.gcode.respond_info(f"ACE: Found next candidate: {slot_label(next_tool)}")
                    current_target_tool = next_tool

        except Exception as e:
            self.gcode.respond_info("ACE: *** ENDLESS SPOOL SWAP FAILED ***")
            self.gcode.respond_info(f"ACE: {e}")
            if inline:
                # Back over the print first, so PAUSE saves the print position
                # and RESUME returns there, not to the purge spot.
                for script in ("RESTORE_GCODE_STATE NAME=ace_runout_swap MOVE=1 MOVE_SPEED=50",
                               "PAUSE"):
                    try:
                        self.gcode.run_script_from_command(script)
                    except Exception as pause_error:
                        self.gcode.respond_info(f"ACE: {script.split()[0]} failed: {pause_error}")
            self.gcode.respond_info("ACE: Print is PAUSED - fix the issue and RESUME manually")
            self.notify("runout", "ACE runout",
                        f"Print paused: swap from {slot_label(from_tool)} failed - {str(e).splitlines()[0][:80]}")

            # Show user prompt for failed swap
            from_inst_num = get_instance_from_tool(from_tool)
            from_slot = get_local_slot(from_tool, from_inst_num)

            material = "unknown"
            color = [0, 0, 0]

            if from_inst_num >= 0 and from_slot >= 0:
                ace_inst = self.manager.instances[from_inst_num]
                if ace_inst:
                    # Restore status for retry
                    ace_inst.inventory[from_slot]["status"] = "ready"
                    self.manager._sync_inventory_to_persistent(from_inst_num, flush=False)

                    # Get material info for prompt
                    inv = ace_inst.inventory[from_slot]
                    material = inv.get("material", "unknown")
                    color = inv.get("color", [0, 0, 0])

            # Show failure prompt
            self._show_swap_failed_prompt(from_tool, from_inst_num, from_slot, material, color, str(e))
            return False

    def _show_swap_failed_prompt(self, tool_index, instance_num, local_slot, material, color, error_msg):
        """
        Show user prompt when endless spool swap fails.

        Args:
            tool_index: Original tool that ran out
            instance_num: ACE instance number
            local_slot: Local slot number
            material: Material type
            color: RGB color array
            error_msg: Error message explaining failure
        """
        self.gcode.run_script_from_command(
            'RESPOND TYPE=command MSG="action:prompt_begin Endless Spool Swap Failed"'
        )

        color_str = f"RGB({color[0]},{color[1]},{color[2]})"
        # Truncate error message to avoid overly long prompts
        short_error = error_msg.split('\n')[0][:100]

        prompt_text = (
            f"Endless spool swap failed for {slot_label(tool_index)} - "
            f"Material: {material}, Color: {color_str}. Error: {short_error}. "
            f"Please refill spool or load matching material, then RESUME."
        )

        self.gcode.run_script_from_command(
            f'RESPOND TYPE=command MSG="action:prompt_text {prompt_text}"'
        )

        self.gcode.run_script_from_command(
            'RESPOND TYPE=command MSG="action:prompt_footer_button Resume|RESUME|primary"'
        )
        self.gcode.run_script_from_command(
            'RESPOND TYPE=command MSG="action:prompt_footer_button Cancel Print|CANCEL_PRINT|error"'
        )

        self.gcode.run_script_from_command(
            'RESPOND TYPE=command MSG="action:prompt_show"'
        )

    def get_status(self):
        """Return status dict for Klipper."""
        return {}
