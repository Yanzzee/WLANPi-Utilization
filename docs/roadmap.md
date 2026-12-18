# Utilization roadmap

Updated December 17, 2026. **2.2.0** makes Core the default for new
Utilization-owned captures on supported WLAN Pi installations. The default
worked on the tested existing installation, and the release is in publication
preparation. See the [2.2.0 release notes](release-2.2.0.md). External-stream
subscription and full API-managed radio operation remain follow-up work.

## Completed baseline

The 2.1.0 scope is complete: one managed capture/analyzer shared by web, CLI and
FPMS, authenticated web access, Hosts, independent logging and beacon pcapng
export, and accepted device smoke checks including normal radio restoration.
External WiFi-Beacon-analysis validation remains deferred.

Use the [2.1.0 release notes](release-2.1.0.md) for delivered behavior, the
[managed runtime history](managed-runtime-roadmap.md) for implementation and
acceptance evidence, and the [Trixie history](trixie-roadmap.md) for the completed
platform migration. Their historical next steps and backend decisions are
superseded by this roadmap.

## Version plan

**2.2.0** covers expanded Core support and the default transition while
preserving explicit direct capture, existing commands/configuration and metric
contracts. This is a minor feature release under
[Semantic Versioning](https://semver.org/). `pyproject.toml`, `setup.py` and
`beacon_live.__version__` agree at `2.2.0`.

## Core capture and radio management

Core-default capture means that a new supported WLAN Pi installation uses Core
to tune and capture packets unless an explicit backend setting selects direct.
Core streams one unfiltered PCAPNG source into Utilization's local TShark
decoder and existing analyzer. The managed broker still owns Utilization's
session, history, renderers, logging and export.

API-managed radio operation additionally delegates the complete radio lifecycle
to Core. A physical radio (phy) may have several interfaces; reserving a capture
interface alone does not protect its siblings from another tool or controller.

| Responsibility | Core-default capture with the current integration | Complete API-managed radio operation |
| --- | --- | --- |
| Packet capture and tuning | Core owns capture and applies the request; Utilization verifies actual tuning. | Core also provides authoritative actual-state readback. |
| Radio reservation | Utilization retains its local phy lock and conflict checks; external tools do not share that lock. | Core provides a radio reservation contract covering siblings and cooperating controllers. |
| Temporary preparation | Utilization saves state and prepares idle sibling interfaces locally. | Core saves state and prepares the radio within the reservation transaction. |
| Stop and restoration | Utilization stops Core, confirms release, then restores its saved local state. | Core restores saved state and reports completion or a specific failure. |
| Discovery and survey | Local discovery/capability/survey reads remain where API coverage is insufficient. | Core provides validated identity, namespace, capability and survey data. |
| Abrupt failure | Disconnect can stop Core capture; saved local radio state may remain unrestored after owner death. | Core defines recovery after client death and service restart; power loss/device failure still need explicit limits. |

For example, Core can stop Dumpcap after a client disconnects while leaving the
radio on the capture channel. That proves capture cleanup, not restoration of
the previous channel and sibling interface states. Retain the local guard until
the relevant Core lifecycle services exist and are accepted. Details and pinned
upstream references are in the [Core evaluation](core-capture-evaluation.md).

## Ordered Core milestones

Milestones 1 and 2 established the supported contract, repeatable CI, verified
Core auto-discovery and tuning. Milestone 3 verified start/stop, busy-radio
rejection, Core restart recovery, logging/export and full-packet parity on
2.4 GHz/20 MHz. Milestone 4 enabled the Core default and verified it on an
existing installation. The [device matrix](core-device-matrix.md) records
the tested cases and remaining coverage.

Every milestone preserves the [architecture rules](../AGENTS.md): one capture
and analyzer, shared immutable snapshots and 120-second history, automatic BSSID
selection, latest-beacon authority, separate QBSS/survey and advertised/observed
client metrics, and capture-timestamp bucket closure with the 102.4 ms allowance.
Consumers continue rendering published metrics without independent aggregation.

### 1 Establish the supported Core contract

- [x] Verify the installed Core/API version and shipped capture protocol; record
  a minimum supported version and tested revisions. The
  [support contract](core-support.md) records the 2.4.8-1 device-tested floor and
  `63c5e7e` source review. Installed Core 2.4.13 has verified capture.
- [x] Define supported interfaces, namespaces, bands, primary channels, widths,
  centers, credentials/certificate handling, and local radio responsibilities.
  Use available capability data and explicit tested limits rather than assuming
  a version number guarantees support.
- [x] Establish repeatable CI for hardware-free parser/analyzer, owner transport,
  broker and web tests. Identify required tools so optional integration skips
  are visible rather than counted as acceptance.
- [x] Record a device matrix: Pi model, OS/Core/FPMS/WebUI/TShark versions,
  adapter/driver, namespace, band/primary/width/centers, controls exercised,
  restoration result and retained evidence.

The [support contract](core-support.md) distinguishes upstream API availability
from app support and physical acceptance. The [device matrix](core-device-matrix.md)
preserves prior limited evidence and supplies the current-image inventory steps
and run record. CI is defined in `.github/workflows/ci.yml` and uses
`scripts/run_ci.py`. Hosted validation passed on the
[milestone 2 commit](https://github.com/Yanzzee/WLANPi-Utilization/actions/runs/49361764352).

**Exit:** an explicit support matrix and repeatable baseline distinguish app
work from upstream Core requirements. No new metric or display is prerequisite.

### 2 Make configuration respect backend capabilities

- [x] Offer compatible sources and channel definitions in web/FPMS setup and
  validate CLI/managed requests before radio mutation.
- [x] Resolve or explicitly exclude upper-5-GHz mapping gaps. Expand beyond the
  current app's 20/80 MHz Core support only after center/direction verification.
  80+80, 320 MHz and puncturing require upstream support before being offered
  through Core.
- [x] Use one backend/default policy across entrypoints, with documented saved
  configuration and environment precedence. Preserve explicit direct choices.
- [x] Reuse validated Core discovery and actual-channel readback where complete;
  keep local checks where required. Unsupported requests give actionable errors.

**Local acceptance October 31:** 1,012 tests passed without skips, plus all four
decoder fixtures and both frontend logic modes. At that milestone Core was
opt-in with 20/80 MHz support. Shared saved backend choices applied to CLI/web. Details and
migration behavior are in the [support contract](core-support.md#milestone-2-implementation-and-validation).
The [device matrix](core-device-matrix.md) records verified 2.4 GHz tuning in
the attached logs and tracks the remaining on-Pi setup/discovery/readback cases.
Default migration is covered in milestone 4.

**Exit:** setup cannot advertise a configuration that its selected backend is
known to reject, and accepted captures have verified actual source/tuning.

### 3 Accept Core lifecycle and metric parity

- [x] Verify managed start/stop, normal restoration, WebUI visibility of a
  CLI-started session, FPMS operation, and logging/export rotation on hardware.
- [x] Verify busy-radio rejection and Core restart recovery. The device matrix
  records visible failure, verified restoration and a successful fresh start.
- [x] Compare complete interior retry/QBSS intervals and beacon export fields
  against capture evidence. The 2.4 GHz/20 MHz Core run matched all 88 complete
  seconds for retry and QBSS. Drop counts were unavailable for that run.
- [x] Exercise sustained capture and rotation on Pi 4. A speed test caused
  transient CPU saturation and slight display lag, followed by recovery.

The [device matrix](core-device-matrix.md) tracks further failure-mode tests,
simultaneous consumer checks and comparative Pi 4/5 load measurements.

### 4 Enable Core by default and release

- [x] Use Core for new Utilization-owned captures
  on supported WLAN Pi installations when no explicit, environment or saved
  backend is set. Apply this across web, CLI, FPMS and the managed owner.
- [x] Preserve saved explicit backend choices. The new implicit Core default
  was verified on an updated existing installation. Automated tests cover
  backend precedence and preservation.
- [x] Retain explicit Direct capture and hardware-free replay. Core errors
  produce a clear failure and recovery guidance, with no silent direct fallback.
- [x] Align versions and operating/release docs at 2.2.0.
- [ ] Run hosted CI on the exact release commit, tag and publish the release.

The [publication checklist](release-2.2.0.md#publication-checklist) covers
the final distribution checks. Use the
[default migration procedure](core-capture-evaluation.md#verify-the-core-default-on-a-fresh-install-and-upgrade)
for fresh-image and saved-backend reinstall/reboot coverage tracked in the
[device matrix](core-device-matrix.md).

**Exit:** Core is the documented and tested default within its declared support
contract. Unsupported hardware/channel features remain explicit.

## Core follow-up work

### Add compatible read-only subscription

- [ ] Discover and explicitly join a matching Core stream with exactly one
  source, one fixed channel, verified namespace/tuning and an empty filter.
  Reject hopping, filtered, incompatible or ambiguous sessions.
- [ ] Publish Core role, Core session ID and available controls. Distinguish
  Utilization's managed session from the underlying Core capture session.
- [ ] Subscriber Stop Session ends Utilization's analysis/logging/export and
  detaches its subscription; it never stops, retunes, prepares or restores the
  external owner's radio. Closing a renderer still only detaches that renderer.
- [ ] Handle owner exit, reconfiguration, disconnect and slow-consumer removal
  explicitly. Reconnection must not silently join a changed source or duplicate
  packets; invalidate incompatible coverage and require a new session as needed.

**Exit:** sharing is useful without transferring or interfering with ownership.
Another tool's compatible session is reused only through the supported policy.

### Extend Core radio lifecycle APIs

- [ ] Agree upstream contracts for whole-radio reservation, saved-state
  preparation/restoration, identity and administrative-state readback, survey
  counters, and recovery after client/service failure.
- [ ] Adopt each implemented service behind the existing hardware boundary;
  remove the corresponding local operation only after equivalent acceptance.
- [ ] Test conflicts involving sibling interfaces and cooperating tools, lease
  release, restoration failures and recovery without disturbing a new owner.

This upstream track can proceed alongside the 2.2.0 milestones and continue
after release. Core-default capture uses Utilization's local radio safeguards
until the upstream lifecycle services are available and tested.

## Later work

External WiFi-Beacon-analysis validation, broader survey/noise/SNR hardware
support, richer vendor/radio identifiers, OBSS counts, broader live-platform
support, Grafana and touchscreen hardware remain outside this phase. The
[idea backlog](to_do.md) retains smaller UI/documentation ideas and historical
notes. Adapter reception limits, including missing 6 GHz data, are not solved by
changing the capture provider.
