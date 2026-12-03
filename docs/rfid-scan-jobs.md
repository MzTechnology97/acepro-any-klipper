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
