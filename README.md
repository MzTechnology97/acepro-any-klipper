<div align="center">

# ACE Pro on the Sovol SV08

**Klipper driver for one Anycubic ACE Pro on a Sovol SV08, with a Crossbow cutter and the OpenACE firmware.**
Fork of [ducati1198/acepro-any-klipper](https://github.com/ducati1198/acepro-any-klipper), rebuilt and tested on a single machine.

<img src="docs/img/sv08-ace-page.jpg" alt="ACE Pro page in Mainsail on the SV08" width="85%">

</div>

This README is the complete guide for that machine: what each part is, where it lives, how to
install it all again from an empty SD card, and how it behaves day to day. It replaces the
upstream documentation, which describes a Creality K1 Max with Fluidd.

## Contents

1. [What runs where](#1-what-runs-where)
2. [The hardware](#2-the-hardware)
3. [Install from scratch](#3-install-from-scratch)
4. [CM5 USB reliability: kernel 6.12.25](#4-cm5-usb-reliability-kernel-61225)
5. [How a tool change works](#5-how-a-tool-change-works)
6. [The Mainsail ACE panel](#6-the-mainsail-ace-panel)
7. [Everyday use](#7-everyday-use)
8. [Runout, endless spool and spool handoff](#8-runout-endless-spool-and-spool-handoff)
9. [OpenACE runtime settings](#9-openace-runtime-settings)
10. [Backups](#10-backups)
11. [Updating](#11-updating)
12. [Troubleshooting](#12-troubleshooting)
13. [Changes from upstream](#13-changes-from-upstream)
14. [Repository layout](#14-repository-layout)
15. [Credits and license](#15-credits-and-license)

---

## 1. What runs where

| Part | Repository | On the printer |
|---|---|---|
| ACE driver (this repo, branch `main`) | [MzTechnology97/acepro-any-klipper](https://github.com/MzTechnology97/acepro-any-klipper) | `~/acepro-any-klipper`, linked into `~/klipper/klippy/extras/` |
| Printer configuration | [MzTechnology97/sv08-klipper-config](https://github.com/MzTechnology97/sv08-klipper-config) (private): `main` kept by hand, `klipper-backup` written every night | `~/printer_data/config` |
| Mainsail with the ACE page | [MzTechnology97/mainsail-acepro](https://github.com/MzTechnology97/mainsail-acepro): branch `develop`, every push builds a beta release | `~/mainsail`, updated by Moonraker |
| ACE firmware (OpenACE + Katapult) | [MzTechnology97/OpenACE-Firmware](https://github.com/MzTechnology97/OpenACE-Firmware) (private): source on `main`, ready image in release [`b2935e2-jobs2r`](https://github.com/MzTechnology97/OpenACE-Firmware/releases/tag/b2935e2-jobs2r), procedure in `docs/FLASHING.md` | inside the ACE |
| Linux kernel 6.12.25 for the CM5 | Raspberry Pi archive, see [section 4](#4-cm5-usb-reliability-kernel-61225) | `/boot/firmware/k61225/` |
| OrcaSlicer profiles | `orca/` in sv08-klipper-config | on the PC |

## 2. The hardware

| Part | Details |
|---|---|
| Printer | Sovol SV08, CM5 on the Manta M8P, EBB36 toolboard over CAN (USB-CAN adapter), Cartographer probe, flying gantry |
| Toolhead | Rapid Burner, Rapido UHF hotend, Orbiter 2.5 extruder (0.8 A, `rotation_distance` 4.703) |
| Toolhead sensor | Orbiter Smart Sensor: filament switch on `EBB36:PB5` (`toolhead_filament_sensor`), tangle switch (Mainsail switch `tangle_detect`) |
| Sensor after the splitter | BTT SFS switch on `PD12` (`external_filament_sensor`); the driver uses it as its RDM sensor |
| ACE | One ACE Pro gen 1 (T0 to T3) on USB to the CM5. Its USB cable is soldered inside the ACE, shielded, with a ferrite |
| Cutter | Crossbow on the toolhead. A depressor at the back left presses its lever: X0, lever touches at Y351, full cut at Y364 (Y max) |
| Purge and wipe | Purge in the air behind the bed at X60 Y364, wipe on the gantry brush (X10 to X46, Y362 to Y364), park on the silicone seal at X8 Y364. Z never moves for a purge |

PTFE lengths, measured: ACE to splitter 730 mm, splitter to the SFS sensor 140 mm, SFS sensor to the Orbiter sensor 630 mm.

**No-go zone.** With X below 7 and Y above 349 the head hits the cutter lever. Every macro that
goes to the back left (cut, purge, wipe, seal) passes through X20 Y340 first, and returns the same
way.

## 3. Install from scratch

Do the steps in this order. Steps 3.1 and 3.3 are about the printer itself; the sv08-klipper-config
README has more detail on them.

### 3.1 Operating system and Klipper stack

1. Flash Raspberry Pi OS (Debian trixie, 64 bit) for the CM5, user `lavalayer`, SSH on.
2. Install the kernel from [section 4](#4-cm5-usb-reliability-kernel-61225) **before** you plug in the ACE.
3. With [KIAUH](https://github.com/dw-0/kiauh) install Klipper, Moonraker, Mainsail, Crowsnest,
   KlipperScreen, Mobileraker, moonraker-telegram-bot, moonraker-timelapse, Sonar,
   Klippain-ShakeTune, KAMP, klipper_tmc_autotune, klipper-led_effect and Cartographer.
4. Install [klipper-virtual-pins](https://github.com/pedrolamas/klipper-virtual-pins): the ACE
   switches (`ACE_Pro`, `endless_spool`, `tangle_detect`) are virtual pins.
   ```sh
   cd ~ && git clone https://github.com/pedrolamas/klipper-virtual-pins.git
   ln -sf ~/klipper-virtual-pins/virtual_pins.py ~/klipper/klippy/extras/virtual_pins.py
   ```

### 3.2 Driver

```sh
cd ~ && git clone https://github.com/MzTechnology97/acepro-any-klipper.git
cd acepro-any-klipper
git remote add upstream https://github.com/ducati1198/acepro-any-klipper.git
ln -sf ~/acepro-any-klipper/extras/ace ~/klipper/klippy/extras/ace
ln -sf ~/acepro-any-klipper/extras/temperature_ace.py ~/klipper/klippy/extras/temperature_ace.py
```

The SV08 does not use `installer.sh` or the `config/acepro*.cfg` files of this repo: those are
the upstream K1 Max setup. The SV08 configuration is one file, `ace/sv08_ace.cfg`, in the
printer config (next step). The driver only needs `pyserial`, which Klipper already has.

### 3.3 Printer configuration

sv08-klipper-config is private: clone it on the PC and copy `config/` to the printer.

```sh
git clone https://github.com/MzTechnology97/sv08-klipper-config.git
scp -r sv08-klipper-config/config/* lavalayer@<printer>:~/printer_data/config/
```

Then put the real values back in `telegram.conf` (`bot_token`, `chat_id`; the repo has `<SET_ME>`).
The files that matter for the ACE:

| File | What it holds |
|---|---|
| `ace/sv08_ace.cfg` | `[ace]` driver settings, ACE temperature sensors, the `ACE_Pro` and `endless_spool` switches, all tool-change macros (cut, purge, wipe, seal), `MY_START_PRINT`, `ACE_DRY` |
| `macros/orbiter_smart_sensor.cfg` | Orbiter Smart Sensor: filament switch, tangle switch, `[force_move]` |
| `macros/btt_sfs.cfg` | the SFS switch after the splitter |
| `macros/gcode_macro.cfg` | `PRINT_START`, `END_PRINT`, `PAUSE`, `RESUME`, `CANCEL_PRINT` (park on the seal, wipe on resume) |
| `printer.cfg` | `[include ace/sv08_ace.cfg]` below `[save_variables]` |
| `variables.cfg` | saved state: slots, tool map, counters, runout order, saved runtime settings |

Restart Klipper (`sudo systemctl restart klipper`) and run `ACE_GET_STATUS` in the console:
the ACE must show as connected with its four slots.

### 3.4 Mainsail ACE panel

`moonraker.conf` already points Mainsail at the fork:

```ini
[update_manager mainsail]
type: web
channel: beta
repo: MzTechnology97/mainsail-acepro
path: ~/mainsail
```

Restart Moonraker, then press **Update** on `mainsail` in Machine > Update Manager. If Mainsail
is not installed yet, unpack `mainsail.zip` of the latest
[release](https://github.com/MzTechnology97/mainsail-acepro/releases) into `~/mainsail`.
Hard-refresh the browser afterwards (`Ctrl+Shift+R`).

The filament library is stored in Moonraker's database, not in a file. sv08-klipper-config has
an export (`library/ace_filaments.json`) and the commands to load it back.

### 3.5 ACE firmware

Follow `docs/FLASHING.md` in OpenACE-Firmware: install Katapult once, then flash the image
from the release `b2935e2-jobs2r` (SHA-256 `37abcbaf…c1d9`). Flash only with the ACE idle and
nobody printing. Never flash the build `3592468`: it hung the ACE.

### 3.6 First checks

1. `ACE_GET_STATUS`: connected, firmware shown, four slots.
2. Insert a spool: the ACE preloads it about halfway to the splitter (`runtime_preload_mm: 600`).
3. Push filament by hand through the Orbiter sensor and the SFS sensor: both must change in
   Mainsail (Machine > Miscellaneous).
4. With the bed clear: `G28`, then `ACE_CHANGE_TOOL TOOL=0`. The head cuts, purges, wipes and
   parks on the seal.

## 4. CM5 USB reliability: kernel 6.12.25

**The problem.** With the stock Raspberry Pi kernel 6.18.x the CM5 USB controller (dwc2 in host
mode) gets `clear tt ... error -71` on the hub. The ACE drops off USB and does not come back.
The ACE and the M8P board sit on the same hub (Terminus `1a40:0101`, one transaction
translator), so Klipper loses the main MCU too and the print stops with
`Lost communication with MCU 'mcu'`. On 2026-12-19 it also rebooted the CM5. It happened on
2026-12-15, 12-16 and three times on 12-19, with three firmware versions, so the ACE firmware
was not the cause. The same fault and fix are in
[bigtreetech/Manta-M8P#131](https://github.com/bigtreetech/Manta-M8P/issues/131): newer 6.12.x
and 6.18.x kernels have it, 6.12.25 does not, and a USB-CAN adapter (ours is `gs_usb`) makes it
worse.

**The fix.** Boot kernel 6.12.25 from its own folder on the boot partition. The stock kernel
stays installed and apt updates do not touch the folder.

```sh
sudo apt-get install linux-image-6.12.25+rpt-rpi-2712      # from archive.raspberrypi.com, trixie
K=6.12.25+rpt-rpi-2712; D=/boot/firmware/k61225
sudo mkdir -p $D
sudo cp /boot/vmlinuz-$K $D/kernel_2712.img
sudo cp /boot/initrd.img-$K $D/initramfs_2712
sudo cp /usr/lib/linux-image-$K/broadcom/bcm2712*.dtb $D/
sudo cp -r /usr/lib/linux-image-$K/overlays $D/
sudo cp /boot/firmware/config.txt /boot/firmware/config.txt.bak-kernel
printf '[all]\n# kernel 6.12.25 (dwc2 -71 fix, Manta-M8P#131); remove to return to the stock kernel\nos_prefix=k61225/\n' | sudo tee -a /boot/firmware/config.txt
sudo reboot
```

Keep `dtoverlay=dwc2,dr_mode=host` in `config.txt`. To test a new `config.txt` once before
making it permanent, use the Raspberry Pi `tryboot` mechanism.

**Check it.**

```sh
uname -r                                          # 6.12.25+rpt-rpi-2712
journalctl -k | grep -cE "error -71|clear tt"     # 0
```

The journal is persistent (`/etc/systemd/journald.conf.d/90-persistent.conf`, `Storage=persistent`,
`SystemMaxUse=200M`), so a dropout is still in the log after a reboot. From 2026-12-19 to
2026-12-25, including prints of more than a day, there has been no `-71` error and no USB
disconnect.

**Undo.** Delete the `os_prefix=k61225/` line (or restore `config.txt.bak-kernel`) and reboot.

**Same day, unrelated to USB.** `systemd-networkd-wait-online.service` was disabled: it held the
boot for 2 minutes waiting for a network it does not manage. Klipper now starts about 12 s after
power-on. Leave `systemd-networkd` itself on: it brings up `can0`.

**If it happens anyway.** Unplugging the ACE does not bring the MCU back. Switch off both the
printer and the ACE, then switch them on.

## 5. How a tool change works

`T0` to `T3` (or `ACE_CHANGE_TOOL TOOL=n`) run these steps. The panel shows the current step.

**Unload the old filament**

1. Heat to the old filament's temperature, retract, wipe off the print.
2. `CUT_TIP`: travel to X20 Y340, then X0 Y340, press the lever from Y349 to Y364 at 20 mm/s,
   hold 200 ms, back to Y340, out to X20.
3. The extruder pulls 100 mm at 20 mm/s (`toolhead_retraction_length`, `toolhead_retraction_speed`),
   so the cut end leaves the Orbiter gears and its sensor. With the `orbiter_follow` switch on,
   the ACE rewinds at the same pace.
4. When the SFS sensor clears, the ACE retracts the rest (70 mm/s) and parks the tip 200 mm
   behind the sensor, past the splitter.

**Load the new filament**

1. The ACE feeds at 70 mm/s (`feed_speed`). 60 mm before the Orbiter sensor
   (`load_approach_length`, timed from the SFS sensor) it slows to 15 mm/s
   (`extruder_feeding_speed`).
2. At the Orbiter sensor the ACE pushes 20 mm more on its own (`load_buffer_preload_length`) to
   give the buffer some slack, so the tangle switch stays quiet.
3. The extruder grips and pulls up to 80 mm (`extruder_feeding_length`) together with the ACE,
   then the ACE switches to feed assist.
4. Sensor to nozzle: 90 mm at 10 mm/s (`toolhead_full_purge_length`, `toolhead_slow_loading_speed`),
   which also pushes out the stub the Crossbow leaves.
5. Purge at X60 Y364 in chunks of at most 100 mm, then shake, then 6 wipe passes on the brush.
6. Back to the print through X20 Y340. With no print running, it parks on the seal.

A failed load retries 4 more times, pulling 30 mm back between attempts
(`toolhead_load_retries`, `load_retry_retract_length`).

Typical times (2026-12-24): a load from the parked tip to the nozzle takes about 34 s, and a
whole change takes 111 to 123 s. In 14 changes in a row, 14 worked.

## 6. The Mainsail ACE panel

The ACE has its own page (**ACE PRO** in the side menu, `/ace`).

**Slots and status** (top picture). Each slot shows material, colour and temperature. The chips
on top show the connection, the loaded slot, where the filament is (nozzle, toolhead, splitter),
the runout swap mode and the tool map from the file. The right column has the unit (port,
firmware) and the counters: loads, unloads, tool changes, runout changes, cuts, purged length
and the recoveries (feed assist restores, ACE input losses, USB disconnects, tangle pauses).
At the bottom is the dryer: preset, temperature, hours.

**Slot dialog.** Click a slot to give it a profile from the library, a colour, and the grams left
on the spool. *Movimento filamento e feed assist* opens manual feed, retract and feed assist.
*Segna vuoto* marks the slot empty, *Rileggi RFID* reads the tag again.

<img src="docs/img/sv08-slot-dialog.jpg" alt="Slot dialog" width="85%">

**Filament library** (database icon). These are the profiles you can give a slot: brand,
material, temperatures, pressure advance, maximum flow, and the matching OrcaSlicer preset.
System profiles are read-only. Your own profiles are stored in Moonraker's database.

<img src="docs/img/sv08-filament-library.jpg" alt="Filament library" width="85%">

**Settings** (gear icon). Switches for the driver behaviour (they are kept across restarts,
`ACE_SET_LOGIC NAME=... ENABLE=0|1`):

| Switch | Name | Effect |
|---|---|---|
| Passaggio a fine bobina | `spool_handoff` | an identical spool follows the old tail without stopping ([section 8](#8-runout-endless-spool-and-spool-handoff)) |
| Pausa se il filamento si ferma | `stall_pause` | pause when the ACE has not pushed for 150 mm of extrusion (clog or jam) |
| Tieni una bobina identica già caricata | `prefer_loaded` | a tool keeps an identical spool that is already loaded, unless you picked a slot |
| Scarica a fine stampa | `auto_unload` | unload after a finished print (not after a cancel or an error) |
| ACE fermo durante lo scarico | `orbiter_first` | the extruder pulls the cut filament out alone, then the ACE retracts |
| ACE che segue l'estrusore nello scarico | `orbiter_follow` | with the above, the ACE rewinds only what the extruder has already pulled |
| Pressure advance della bobina | `slot_pa` | on load, use the PA of the library profile; a PA in the G-code wins |

The same menu has smart load, smart unload, unload all, refresh slots, read all RFID tags and
reconnect.

<img src="docs/img/sv08-ace-settings.jpg" alt="ACE settings menu" width="85%">

## 7. Everyday use

**The `ACE_Pro` switch** (Machine > Miscellaneous). ON: the driver loads, unloads, watches
runout and owns the Orbiter and SFS sensors. OFF: the sensors work alone as before and the
driver stops talking to the ACE. Switch it OFF before you unplug the ACE.

**Starting a print.** OrcaSlicer machine start G-code:

```
M140 S0
M104 S0
MY_START_PRINT TOOL=[initial_tool] EXTRUDER_TEMP=[nozzle_temperature_initial_layer] BED_TEMP=[bed_temperature_initial_layer_single]
SET_PRINT_STATS_INFO TOTAL_LAYER=[total_layer_count]
```

`MY_START_PRINT` maps each tool of the file to a slot by material and colour
(`ACE_AUTO_TOOL_MAP`; a slicer choice with the right material wins), homes if needed, loads the
first tool, then runs `PRINT_START`.

**Pause and resume.** `PAUSE` parks on the seal. `RESUME` after a filament change purges and
wipes (`FLUSH_POOP`), otherwise it wipes the pause ooze off the nozzle on the brush (3 passes),
then leaves the seal and goes back to the print.

**Commands you will use**

| Command | What it does |
|---|---|
| `ACE_GET_STATUS` | units, slots, loaded tool |
| `T0` … `T3`, `ACE_CHANGE_TOOL TOOL=n` | tool change; `TOOL=-1` unloads |
| `CUT_TIP` | cut with the Crossbow (needs homed X and Y) |
| `ACE_FULL_UNLOAD TOOL=n` | retract a slot until it is empty at the ACE |
| `ACE_SET_RUNOUT_ORDER ORDER=1,0,3,2` | order in which identical spools take over (`ORDER=AUTO` = slot order) |
| `ACE_SET_LOGIC NAME=<switch> ENABLE=0\|1` | the switches of section 6 |
| `ACE_DRY MATERIAL=PETG`, `ACE_DRY_STOP` | dryer with presets (PLA, PETG, ABS, ASA, TPU, PA) or `TEMP=` `DURATION=` (min) |
| `ACE_RECONNECT` | reopen the USB link |
| `ACE_DIAG` | OpenACE feed assist diagnostics |
| `ACE_RUNTIME_CONFIG` | read or set the OpenACE runtime settings (section 9) |
| `ACE_RESET_STATS WHAT=cuts\|tool_changes\|purge_mm` | reset a counter |

## 8. Runout, endless spool and spool handoff

Spools with the same material and colour (and brand, when known) form a group. The order inside
a group is `ACE_SET_RUNOUT_ORDER`.

**Spool handoff** (`spool_handoff`, on). When the SFS sensor sees the end of a spool, its tail
is already past the splitter. The identical spool advances to the SFS sensor and the feed assist
moves to the new slot: the new filament pushes the old tail along as the extruder uses it. The
Orbiter sensor sees the joint go by, and 40 mm later the tool changes. No pause, no purge.
If the new spool does not reach the SFS sensor, the ACE pulls it back and tries again (same
retries as a load). If the Orbiter sensor reads empty during the handoff, or the new tip is not
at the head within 25 mm after the tail, the print pauses and the new spool goes back.
`spool_handoff_suspend_pin: tangle_detect` turns the tangle switch off while this happens.

**Runout swap** (fallback, and when handoff is off). At the end of a spool the driver waits for
the next infill in the file (at most 5 mm of extrusion), stops the file without `PAUSE`, purges
the old tail out of the gears (30 mm), loads the identical spool, primes 20 mm, waits for the
temperature (±2 °C) and goes back. Without an identical spool the print pauses and a notification
("runout") goes to Mobileraker and Telegram.

## 9. OpenACE runtime settings

The OpenACE firmware keeps some settings in RAM: the ACE forgets them at every power-on or reset.
The driver writes them again after every connect.

| Setting | Value | Why |
|---|---|---|
| `runtime_preload_mm` | 600 | a new spool stops about halfway to the splitter |
| `runtime_auto_preload_mode` | 3 | preload once on insertion, never again later |
| `runtime_host_stop_rewind_mm` | 0 | no rewind after a feed assist stop (it pulled filament the Orbiter held) |
| `runtime_input_loss_rewind_mm` | 0 | no rewind when the spool end leaves the ACE input |
| `runtime_rfid_spi_speed` | 1 | RFID reader SPI x2, reads about 1 s faster |
| `runtime_cdc_tx` | 1 | USB replies cannot be cut by a host packet arriving mid-reply |
| key 30 (fixed in the driver) | 10000 ms | how long a slot input may read empty before the ACE stops the feed assist |
| key 31 (fixed in the driver) | 50 mm | the input-loss stop counts only filament pushed while the input reads empty |

`ACE_RUNTIME_CONFIG` with no values reads them. With values (for example
`ACE_RUNTIME_CONFIG PRELOAD_MM=600`) it writes them; add `SAVE=1` to keep them over the config,
`FORGET=1` to drop the saved ones. The ACE refuses writes while printing, paused or moving.

Key 27 (preload queue: spools inserted one after another all get preloaded) is not written by
the driver. Set it by hand with the ACE idle, after every ACE power-on:
`ACE_DEBUG METHOD=runtime_config PARAMS='{"key":27,"value":1}'`. It has not been seen working
on the hardware yet.

## 10. Backups

**Automatic, every night.** [klipper-backup](https://github.com/Staubgeborener/Klipper-Backup)
in `~/klipper-backup` copies `~/printer_data/config` to the branch `klipper-backup` of
sv08-klipper-config at 03:00 (user crontab, log in `~/printer_data/logs/klipper-backup.log`).
It pushes over SSH with a deploy key that can write only to that repository
(`~/.ssh/klipper_backup`, host alias `github-klipper-backup` in `~/.ssh/config`). It skips
`telegram.conf`, the `*.bak-*` copies and pictures. Run it by hand with
`~/klipper-backup/script.sh`.

**By hand.** The `main` branch of sv08-klipper-config is the tidy copy: config, OrcaSlicer
profiles, the filament library export, test scripts and notes. Update it after a config change.

**Firmware.** The source is on OpenACE-Firmware `main`. The image is in the private release.
`tools/katapult_dump.py` reads a full backup of the ACE flash through Katapult.

## 11. Updating

**Driver.** Not while printing.

```sh
cd ~/acepro-any-klipper && git pull
sudo systemctl restart klipper
```

**Changes from upstream.** Merge them on the PC, test, then push `main`:

```sh
git fetch upstream && git merge upstream/main
```

**Mainsail panel.** Work on `feat/...` branches of mainsail-acepro, merge into `develop`. The
workflow `acepro-release.yml` builds a beta release, and Moonraker offers it as an update.

**Firmware.** Build and flash as `docs/FLASHING.md` says, then update the "build running"
line in the OpenACE README.

## 12. Troubleshooting

| What you see | Cause and fix |
|---|---|
| `Lost communication with MCU 'mcu'` together with an ACE USB disconnect | USB fault of the CM5 hub, see [section 4](#4-cm5-usb-reliability-kernel-61225). Switch off printer and ACE, switch on |
| The toolhead sensor stays "filament present" after an unload | The Orbiter Smart Sensor lever sticks. Free it, then tell the driver the head is empty: `ACE_DEBUG_SET_CURRENT_INDEX TOOL=-1` and `ACE_DEBUG_SET_FILAMENT_STATE STATE=bowden` |
| `Cannot unload Tn - ACE slot n is EMPTY` right after inserting a spool | The ACE is still preloading the new spool ("insertion pending"). Wait until the slot shows the spool, then retry |
| All ACE LEDs blink after power-on | The selector does not find its home position. On 2026-12-17 the selector sensor was dirty |
| A load stops before the toolhead | It retries 4 times. If all fail, check the PTFE path and the SFS sensor in Mainsail |
| The ACE does not answer after a flash | `docs/FLASHING.md`, "Rollback and recovery" |

The driver log is in `klippy.log` (lines starting with `ACE[0]`). `ACE_DIAG` and the counters
on the panel help to tell ACE faults from toolhead faults.

## 13. Changes from upstream

Upstream base: `de404a2` (1.1.2). The main changes for the SV08:

- Crossbow cut with a safe path around the lever; tip forming kept as a fallback (`cutter_enable: False`).
- Load: slow approach timed from the SFS sensor, buffer preload at the toolhead, refeed when the ACE stops before the sensor, retries with a pull-back.
- Unload: feed assist off before the cut, `orbiter_first` and `orbiter_follow` (the ACE follows the extruder), retries.
- Spool handoff and K2-style runout swap with runout order, brand-aware matching, notifications.
- An empty slot keeps material, colour and temperature, so a refill of the same spool is matched.
- OpenACE support: runtime settings written at every connect, keys 30 and 31, live diagnostics for the panel, RFID with the faster reader.
- Logic switches kept across restarts (`ACE_SET_LOGIC`), usage counters, tool-change steps for the panel.
- Per-slot pressure advance from the filament library.

The full history is in `git log de404a2..main`.

## 14. Repository layout

| Path | Used on the SV08 |
|---|---|
| `extras/ace/` | yes, the driver |
| `extras/temperature_ace.py` | yes, ACE temperature sensors |
| `tests/` | driver tests (pytest) |
| `PROTOCOL.md` | reference: the ACE USB protocol |
| `docs/rfid-scan-jobs.md` | notes on RFID scanning |
| `config/`, `installer.sh`, `CHANGELOG.md`, `tools/` | no, upstream K1 Max setup and helpers (the installer reads `CHANGELOG.md`) |
| `fluidd/`, `KlipperScreen/`, `orca_plugin/`, `profiles/`, `variants/`, `examples/`, `slicer/` | no, upstream parts kept so upstream changes still merge |

## 15. Credits and license

Driver by the authors of [acepro-any-klipper](https://github.com/ducati1198/acepro-any-klipper)
and its contributors. Katapult for the ACE from
[Kobra-S1/ACEPRO-katapult-bootloader](https://github.com/Kobra-S1/ACEPRO-katapult-bootloader).
SV08 changes by MzTechnology97. GPL v3, see [LICENSE](LICENSE).
