# OpenACE RFID scan jobs (SV08)

Requires Jobs1e or later advertising fa_rfid_scan_jobs=1.
Use ACE_SCAN_RFID SLOT=0..3 or ACE_SCAN_RFID ALL=1, optionally INSTANCE=n.
ACE_RFID_STATUS reads batch status without requesting motion. Manual batches
are monitored every second (180 s maximum); an idle observer also reads
automatic recovery status every five seconds. Neither sends motion retries.
Successful terminal slots refresh RFID metadata when RFID sync is enabled;
partial/no-tag/failed slots preserve existing profiles. Mainsail exposes
rfid_job and firmware_features in each ace_instance_n status.

Unload the shared path before scanning. The driver refuses printing, paused,
toolchange, active assist, firmware update, and unknown occupied paths.
Known loaded ownership is passed to the firmware as loaded_mask; the firmware
blocks shared-path movement. No deferred manual movement after unloading.
Firmware retries at most once using its bounded 2 mm reverse/forward sequence.
A status timeout does not cancel firmware work; check status before retrying.

Hardware validation: supervised idle SV08, cold nozzle, dryer off, path clear.
Check available=true, single slot, global empty-slot skips, loaded-path refusal,
partial/no-tag retry and metadata refresh. Keep Preload1b rollback available.

## Jobs2c (fa_rfid_segment_jobs=2)
- Host idle lease: the driver sends `scan_rfid {"host_idle":1}` every 0.3 s
  while not printing/paused, no toolchange, no host assist, no firmware
  update; it sends `host_idle:0` once otherwise (firmware TTL 1 s, fail-closed).
  Manual ACE_SCAN_RFID adds host_idle=1.
- Terminal batch: one `result_index` read per done slot (once per batch).
  Metadata is refreshed only when `tag_valid`; `position_uncertain` is
  reported in the console. Results are in `rfid_job_results` (4 entries).
- Events 57 rfid_scan_begin / 58 rfid_scan_end (count = scan_id, aux = slot).
- Search motion stays at the firmware default rfid_search_max_mm=0
  (stationary reads only) until bench-validated; the driver does not set it.

## Jobs2g (fa_rfid_segment_jobs >= 3)
Firmware doc: OpenACE-Firmware docs/rfid-jobs2g.md (forward-referenced search).
- Before each scan the driver sets `rfid_search_forward_max_mm`. Nothing loaded:
  600 (the RDM watch below stops it at the sensor). A tool loaded on another slot:
  only a slot the driver parked itself (sensor-verified unload, tip
  `rdm_overshoot_length` behind the sensor) advances, at most
  `rfid_scan_forward_loaded_mm` ([ace], default 0); a slot whose tip position is
  unknown gets a stationary read. The buffer trip at the splitter is not a
  reliable stop: on 2026-12-06 two scans of slot 2 pushed into the loaded strand,
  ended "foreign motion" (reason 3) and left the tip 225 and 332 mm forward.
  An uncertain result sets the slot's park_state to unknown. Once the firmware
  announces `fa_rfid_trip_stop` (a buffer trip ends the leg as a stop with the
  exact return), the forward max is 650 again with a tool loaded, unknown tip
  included: the trip at the splitter is the reference, as designed.
  `ACE_SCAN_RFID ... FORWARD_MAX=0..650` overrides it.
- Nothing loaded: while the batch runs the driver samples the sensor after the
  splitter (RDM) every 20 ms and sends `{"forward_stop":1,"host_idle":1}` once per
  rising edge. Each slot session pushes until that sensor, then returns to its park.
- At the end of the batch the driver warns if the RDM sensor still sees filament.
- The SV08 preload-park retract is not scheduled while an RFID batch is monitored.
- Batch monitor timeout: 760 s (firmware budget 180 s per slot session).

## Jobs2h (fa_rfid_segment_jobs >= 4)

- Firmware stops the reverse at the first input absence behind the park and returns the filament to the park (`presence_stop`, reason 9 if the input stays uncovered: `position_uncertain`).
- Reverse behind the park is capped by `rfid_search_behind_park_max_mm` (default 150).
- Driver: while a scan job runs, a slot that reads `empty` (other than the loaded tool) is held, not applied; the next status after the scan decides. A presence stop is logged per slot.

## Jobs2i (fa_rfid_segment_jobs >= 5)

- Reverse reads sit half a step between the forward reads; `ACE_SCAN_RFID ... STEP=25..100` sets `rfid_search_step_mm` (volatile, until the ACE resets).
- An input absence ahead of the origin longer than 300 ms stops the reads and returns exactly to the origin; uncertain only if the input stays absent. Event 60 records every read outcome.
