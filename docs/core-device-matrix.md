# Core device acceptance matrix

Record installed-image evidence for the [Core support contract](core-support.md).
Each run must identify its actual versions and hardware; source review and
automated mocks are separate evidence. Unknown fields stay unknown. This matrix
tracks completed release tests and additional device coverage.

## Existing device evidence

| Report | Core | Requested tuning | Result | Remaining detail |
| --- | --- | --- | --- | --- |
| October 13 owner run, wlanpi-bd2 | 2.4.8-1 | 2.4 GHz channel 1, 2412/20 | 899 normalized frames, no malformed rows, confirmed stop/restoration | Exact OS/kernel/adapter/driver and component versions not recorded in the report |
| Subsequent owner run before October 14 | 2.4.8-1 baseline | 5 GHz channel 40, 5200/20 | 518 normalized frames, confirmed stop, restored to prior 2412 MHz channel | Exact device inventory and namespace not recorded in the report |
| October 14 installed-path feedback | Version not separately restated | 6 GHz CLI; FPMS starts on each band | Basic display/start feedback accepted | Exact widths, backend-by-band combinations, versions and failure results unavailable |
| December 16 user report, Pi 5 on Trixie | Version not recorded | Tuning not recorded | Managed Core start and stop passed on hardware; the CLI-started session appeared in WebUI | FPMS attachment, history continuity and before/after radio state not reported |
| December 16 busy-radio test, Pi 5 on Trixie | Version not recorded | Tuning not recorded | A second Utilization capture was refused with `Radio phy0 is already used by another Utilization session`. Rejection with `tcpdump` already running also passed. | Other conflict cases still open |
| December 16 Core restart test, Pi 5 on Trixie | Version not recorded | Tuning not recorded | Restarting Core during capture caused the active session to fail as expected. A fresh Core start succeeded. | Restoration was verified in the diagnostic repeat below |
| December 17 user report, Pi 4 | Version not recorded | Tuning not recorded | FPMS worked after the installer fix. A visual check of logging and beacon-export output looked correct. | Packet-by-packet and per-second comparisons, rotation and sustained load remain open |
| December 17 review of attached logs and beacon export | Version/backend absent from these files | `wlanpi0`, 2.4 GHz channel 11, 2462 MHz at 20 MHz, verified | 240 consecutive stats rows with consistent retry arithmetic. All 238 interior QBSS values matched the latest logged beacon for the selected BSSID. The export contained 9,657 beacons. All 9,448 checked in the overlap matched timestamps and QBSS fields in the beacon log. | Full-frame PCAPNG is still needed for independent retry counts. Rotation and load measurements were outside this review. |
| Pi 4 sustained-load report and attached logs | Version/backend absent from these files | 5 GHz channel 144, 5720 MHz at 80 MHz, verified in stats | User reported acceptable resources and display responsiveness with successful file rotation. CPU reached 100% during a speed test, with slight display lag that recovered afterward. The files contain 3,599 consecutive stats rows and a one-hour export with 68,076 beacon frames. | Quantitative performance and retry parity were outside this check. Peak-load tuning can be revisited separately. |
| December 17 managed Core parity and cleanup, `wlanpi-bd2` | Package version not recorded; sidecar confirms Core owner | `wlanpi0` in root namespace, 2.4 GHz channel 11, 2462 MHz at 20 MHz, verified | All 88 complete interior seconds matched the offline frame and retry counts (40,190 decoded frames, 2,299 retry-eligible frames, 175 retries) and independent TShark QBSS readback. Core confirmed stop. Before/after snapshots matched, including the original channel 1 monitor tuning and the down `wlan0` sibling. | Offline decoded 40,977 frames across 90 seconds with zero malformed rows; live diagnostics reported 40,865 frames. All complete interior seconds matched. Drop count unavailable. |
| Core restart with diagnostic evidence | Version not recorded; status confirms Core | `wlanpi0` in root namespace, 2.4 GHz channel 11 at 20 MHz, verified | Core disconnect left the session visibly failed. The before and after snapshots were identical: `wlanpi0` returned to channel 1 at 20 MHz and `wlan0` remained down. `restoration_verified` is true. | The interrupted Core connection did not acknowledge a stop; the earlier run verified a fresh start. |
| December 17 supported-band checks, `wlanpi-bd2` | Core 2.4.13, FPMS 1.4.28, WebUI 1.21.18-1, TShark 4.4.19-0+deb13u1 | Submitted run: `iface=auto` resolved to root `wlanpi0`, 5 GHz channel 144 at 5720/80, center 5690 MHz | Running Core session, verified tuning, 35,064 decoded frames and zero rejected records at the status read. User reported all requested band/width and FPMS checks passed. | Individual readbacks for the other cases and the adapter/driver inventory were not provided. |
| Core default upgrade check | `2.2.0rc1` Utilization; Core package version not restated | Existing installation; tuning not recorded | User confirmed that the Core default worked after updating the installation. | Fresh-image and saved-choice reinstall/reboot cases are tracked below. |

The [original evidence](core-capture-evaluation.md#controlled-owner-prototype-on-the-pi)
contains byte/row counts and context for the October runs. These results cover
individual cases in the 2.2.0 device matrix.

## Release coverage and open device cases

| Case | Required coverage | Status |
| --- | --- | --- |
| Inventory and metadata | Current installed Core/API; source/namespace/frequency agreement, trusted TLS and authentication | Core 2.4.13 and successful auto discovery recorded; separate metadata probe output and adapter/driver details open |
| Basic owner | 2.4 GHz 20 MHz; 5 and 6 GHz 20/80 MHz on supported configurations | 2.4 GHz/20 MHz and 5 GHz/80 MHz captured with verified readback; remaining supported-band cases reported passed |
| Channel limits | Known 80 MHz mapping gap; unsupported width/center; no mutation on rejection | Pending device confirmation |
| Milestone 2 setup and policy | Backend-specific widths/interfaces; saved/environment/explicit precedence; FPMS companion update; API discovery/readback and incomplete-field fallback | Local tests passed October 31. Pi verified auto discovery and actual tuning, and reported FPMS menu recovery. Device evidence for all precedence and readback cases remains open. |
| Shared application session | Web/CLI/FPMS attach/detach, navigation and history continuity | Managed Core CLI start appeared in WebUI on Pi 5; remaining attachment, navigation and history checks pending |
| Metrics and beacon export | Compare completed retry/QBSS intervals and exported beacon fields against capture evidence | All 88 interior seconds passed full-packet retry/QBSS comparison on the verified 2.4 GHz Core run. The earlier attachment review verified overlapping beacon fields. |
| Storage and load | Independent logging/export; rotations; disk pressure; sustained traffic and consumer load on Pi 4/5 | Pi 4 sustained-load and rotation smoke checks passed with a transient speed-test lag. Pi 5 comparison and quantitative measurements pending. |
| Normal cleanup | Repeated start/stop, Ctrl+C/SIGTERM/service stop; restore a different original channel and sibling state | Managed Core stop confirmed with original channel and sibling state restored on `wlanpi-bd2`. Service shutdown paths remain open. |
| Busy radio | Reject a second Utilization capture and a start while an external tool owns the test radio | Both tested cases passed on Pi 5 (`phy0` lock and `tcpdump`) |
| Core restart/disconnect | Report the failure, verify radio restoration and start a fresh Core capture | Passed for the tested Core restart. Failure and restoration confirmed by the diagnostic repeat, fresh start confirmed by the earlier run. |
| Other failures | Tune/start failure, auth/TLS failure, decoder stall, adapter removal | Pending |
| Default migration | Fresh install, explicit saved Direct/Core, upgrade/reinstall/reboot | User confirmed the `2.2.0rc1` Core default works on their existing installation. Fresh-image and saved-choice reboot cases have no device results in this matrix. |

## Record for each run

Copy this record into a dated acceptance report or retained test bundle. Store
raw captures/debug bundles outside Git unless sanitized for a regression fixture.

```text
Run ID and date/time/timezone:
Utilization checkout commit and installed version:
Pi model / WLAN Pi OS image / Debian version / kernel:
Core dpkg version / source revision if known:
FPMS / WebUI / Nginx versions:
Python / TShark / Dumpcap / websockets versions:
Adapter make/model / USB or PCI ID / driver / firmware:
Interface / phy / namespace / regulatory domain:
Core role / Core session ID / Utilization session ID:
Requested band / primary / width / center1 / center2:
Verified actual tuning and evidence path:
Original radio/sibling state and after-stop comparison:
Controls and attached consumers exercised:
Traffic/load duration / CPU / RAM / capture-stream delay:
Received/forwarded bytes / decoded rows / normalized frames / rejects:
Available drop evidence (or unavailable):
Logging/export rotations / closure / skips / output hashes:
Failure/recovery case / Core stop acknowledgement / restoration result:
Saved-packet metric comparison and completed interval range:
Outcome (pass/fail/partial) / limitations / evidence paths:
```

## Collect the inventory without starting capture

From the checkout on the Pi, run:

```bash
dpkg-query -W wlanpi-core wlanpi-fpms wlanpi-webui tshark wireshark-common nginx
/opt/wlanpi-beacon-live/bin/python --version
/opt/wlanpi-beacon-live/bin/python -I -c 'import websockets; print(websockets.__version__)'
sudo /opt/wlanpi-beacon-live/bin/python scripts/check_core_capture.py
sudo ./scripts/pi_collect_debug.sh --since "5 minutes ago"
```

The debug collector records versions, root/named namespaces, adapter/USB evidence
where available, radio state, deployment fingerprints and service health. The
metadata probe authenticates, lists sessions and reads supported frequencies;
it does not configure/start/stop/subscribe to capture. Without `--token-file`
it issues an evaluation JWT, which updates Core's token store. Do not add raw
getjwt output to the evidence. Treat metadata matches as configuration candidates,
not proof of actual tuning or packet delivery.

After inventory, use the [installed Core procedure](core-capture-evaluation.md#test-the-installed-core-path)
and [additional owner checks](core-capture-evaluation.md#additional-owner-acceptance)
for captures. Use actual supported channels and retain the diagnostic sidecar,
before/after snapshots and same-source packet evidence for each case.
