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
