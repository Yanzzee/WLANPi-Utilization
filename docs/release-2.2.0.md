# Utilization 2.2.0

WLAN Pi Core is now the default for new Utilization-owned captures on supported
WLAN Pi installations. Direct capture remains available. The release also
repairs the authenticated Apps launcher after supported WebUI updates and
improves the web dashboard.

## Capture and upgrade

- CLI, WebUI and FPMS share the same backend policy. An explicit request takes
  precedence over the process's `WLANPI_UTILIZATION_CAPTURE_BACKEND` setting,
  then the value saved in `/etc/wlanpi-beacon-live/fpms.json`, then Core.
  Installations that previously relied on the implicit Direct default move
  to Core. Saved Direct/Core and managed/standalone choices survive updates.
- For one new capture, pass `--capture-backend direct` or check **Use direct
  capture** in the web setup dialog. To save Direct across CLI, WebUI and FPMS,
  run the installer with `--fpms-backend direct`. Use `--fpms-backend core`
  to save Core explicitly.
- Core verifies the selected source and actual tuning. It supports an
  existing `wlanpiN` monitor at 20 or 80 MHz, subject to channel mapping,
  adapter and regulatory limits. For Core's upper 5 GHz 80 MHz gaps, select
  20 MHz explicitly or use Direct. Core errors are reported without an
  automatic switch to Direct. See the [Core support contract](core-support.md).
- Core handles tuning and packet capture. Utilization continues to handle
  radio conflict checks and restoration, and to run one decoder and analyzer
  for the shared session. To start a capture from the CLI and see it in WebUI
  or FPMS, use `--managed`. Joining a running session preserves that session's
  backend and history. Subscription to another tool's Core stream and full
  API-managed radio operation are [follow-up work](roadmap.md#core-follow-up-work).

Stop any active capture, update the checkout to the release, and rerun the
standard installer. An existing installation can be upgraded in place.

```bash
sudo ./scripts/install_wlanpi_fpms.sh
```

The installer restarts the managed services. The broker comes back idle.
Sign in normally to WLAN Pi and choose **Apps → Utilization** to open
`/utilization/`. See [installation and troubleshooting](../README.md#install-on-wlan-pi).

## Web and FPMS

- The installer supports the reviewed WebUI **1.21.18-1** authentication and
  Nginx configuration. Running it restores a missing Apps card even if the
  protected route survived the upgrade. It keeps WLAN Pi's sign-in and session
  checks, and adds a distinct bar-chart icon. See [web deployment](web-deployment.md).
- Updated FPMS package layouts in **1.4.26** and **1.4.28** are supported by
  the menu installer. Rerun it after FPMS package updates that replace the
  patched menu files. See [FPMS installer troubleshooting](troubleshooting.md#installer-cannot-find-fpms).
- The responsive overview puts channel composition and metrics side by side
  when space permits. It shows reporting BSSIDs in their relevant metric
  cards and puts capture quality and the Received and Displayed times in
  **Capture session**. **Stations** replaces **Hosts**. Logging and beacon
  export controls highlight when active, and **Log files** holds output
  status and downloads. See the [web guide](web-interface.md).
- The retry graph's maximum now uses the rolling window. Graph footers show
  minimum, average and maximum for the applicable series, and station
  statistics summarize observed active stations separately from advertised
  QBSS counts. BSSIDs detected starts with a 0–12 scale and expands as needed.
  Beacon loss now counts a fully missed second for a BSSID that qualified
  from the prior second. See the [screen reference](screens.md).

## Device evidence

Testing on Pi 4 and Pi 5 covered managed start/stop, busy-radio rejection
including a running `tcpdump`, failure reporting on Core restart,
radio restoration and a successful fresh start. The verified 2.4 GHz/20 MHz
run matched offline retry and QBSS values across 88 complete seconds. Core
2.4.13 was also verified at channel 144, 80 MHz, alongside FPMS 1.4.28,
WebUI 1.21.18-1 and TShark 4.4.19. The Core default worked in the tested
existing installation.

Pi 4 sustained-load testing confirmed file rotation and usable display
updates. CPU briefly reached 100% during a speed test, with slight lag that
cleared afterward. Fresh-image and saved-backend reboot results and broader
hardware coverage are tracked in the [device matrix](core-device-matrix.md).

## Publication checklist

The local 2.2.0 gate passed **1,026 pytest cases with no skips**, all four
TShark decoder fixtures, and both hosted and loopback frontend checks. Two
existing Python fork deprecation warnings remain. The
[hosted Trixie run for the release candidate](https://github.com/Yanzzee/WLANPi-Utilization/actions/runs/50231138461)
passed before the final version bump.

1. Confirm all three version declarations equal 2.2.0 and
   `scripts/run_ci.py` passes. Confirm the hosted Trixie workflow passes on
   the exact commit to be tagged.
2. Build the wheel and source archive from that commit, verify contents and
   versions, and smoke-test an isolated wheel installation and sample replay.
   Generate `SHA256SUMS` for both distributions.
3. Tag the accepted commit as `v2.2.0`. Publish the release notes, wheel,
   source archive and checksums in the GitHub Release.

The wheel provides the Python package, CLI entrypoints and local web assets.
For the WLAN Pi installer, use the release source archive or tagged checkout.
The archive also includes the FPMS, systemd and WebUI integration files, docs,
samples and test fixtures. From a clean release checkout with the build tools
installed, the local build and checksum commands are:

```bash
python -m pip install 'build>=1.2,<2' 'setuptools>=75.3' wheel
python -m build --no-isolation --outdir dist/2.2.0
cd dist/2.2.0
shasum -a 256 wlanpi_beacon_live-2.2.0-py3-none-any.whl \
  wlanpi_beacon_live-2.2.0.tar.gz > SHA256SUMS
shasum -a 256 -c SHA256SUMS
```
