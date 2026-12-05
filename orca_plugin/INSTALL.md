# ACE Pro Slots – OrcaSlicer plugin

`ace_pro_slots.py` connects OrcaSlicer 2.5+ to an ACE Pro driven by acepro-any-klipper (Moonraker).

| Capability | Type | What it does |
|---|---|---|
| **ACE Pro Slots** | Printer agent | Publishes every ACE slot with its OrcaSlicer filament id (filament Sync picks the slot's own preset). With *Use printer agents* on, the print dialog's slot choice is sent as `ACE_SET_TOOL_MAP` before the print starts. |
| **ACE Pro slots panel** | Script | Panel beside the 3D view: ACE units, spools, dryer state, the external spool when the ACE is off. Click a filament, then a spool. **Propose** = same material, closest colour. Opens by itself for printers using the agent, hides for the others. **Runout**: switch the swap to an identical spool on or off (`ACE_ENABLE_ENDLESS_SPOOL` / `ACE_DISABLE_ENDLESS_SPOOL`) and set the order identical spools are used in (`ACE_SET_RUNOUT_ORDER`). |
| **ACE Pro slot map** | Slicing pipeline | Writes the choice after the first G-code line: `; ACE_TOOL_MAP = 0:2,1:0` (file tool : ACE tool), only when every used tool has a spool. |

## Install

1. **File → Plugins → Install local plugin**, pick `ace_pro_slots.py`. Allow network access when asked.
2. Printer preset → **Printer Agent: ACE Pro Slots**; print host = Moonraker (`10.0.0.5` or `10.0.0.5:7125`).
3. Advanced mode → Process → **Others → Slicing Pipeline Plugin**: add **ACE Pro slot map** and save every process preset you use.
4. Restart OrcaSlicer.

## At the printer

`ACE_AUTO_TOOL_MAP` (first line of the start macro) uses, in order: a choice sent with `ACE_SET_TOOL_MAP FILE=` (print dialog, Mainsail, Printbuddy), else the file's `ACE_TOOL_MAP` line, else the automatic match. A chosen slot that is empty or holds another material is replaced by the automatic one; with no slot of that material the print stops before heating. Colours never block.

Purge and pressure advance are not plugin settings: the driver reads Orca's `flush_volumes_matrix` and the filament's `pressure_advance` from the G-code.

Log: `ace_pro_slots.log` next to the plugin in OrcaSlicer's plugin folder.
