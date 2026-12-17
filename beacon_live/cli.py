"""Command-line interface for WLAN Pi beacon analysis workflows."""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

from beacon_live.aggregator import aggregate_records
from beacon_live.channel import parse_channel_width
from beacon_live.models import BeaconRecord
from beacon_live.models import SecondStats
from beacon_live.parser import parse_tshark_row
from beacon_live.live import LiveCommandError
from beacon_live.live import SUPPORTED_BANDS
from beacon_live.live import frequency_to_band
from beacon_live.live import resolve_survey_target_frequency_mhz
from beacon_live.live import run_live
from beacon_live.log_writer import CaptureLogWriter
from beacon_live.log_writer import DEFAULT_DISK_CHECK_INTERVAL_SECONDS
from beacon_live.log_writer import DEFAULT_MIN_FREE_BYTES
from beacon_live.log_writer import DEFAULT_ROTATION_INTERVAL_SECONDS
from beacon_live.log_writer import LogMetadata
from beacon_live.log_writer import build_live_log_paths
from beacon_live.retry_debug import RetryDebugCommandError
from beacon_live.retry_debug import analyze_retry_frames
from beacon_live.retry_debug import read_retry_debug_capture
from beacon_live.retry_debug import write_retry_audit_csv
from beacon_live.retry_debug import write_retry_frame_audit_csv
from beacon_live.survey import (
    compute_local_cu_percent_from_samples,
    parse_survey_dump,
)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "replay":
        if args.input is not None and args.beacons_tsv is not None:
            parser.error("replay accepts --input or --beacons-tsv, not both")
        beacons_tsv = args.beacons_tsv or args.input
        if beacons_tsv is None:
            parser.error("replay requires --beacons-tsv or --input")
        return _run_replay(
            beacons_tsv,
            args.survey_before,
            args.survey_after,
            stats_csv=args.stats_csv,
            beacons_jsonl=args.beacons_jsonl,
            interface=args.interface,
            channel=args.channel,
            ssid_encoding=args.ssid_encoding,
        )

    if args.command == "live":
        return _run_live_command(args, parser)

    if args.command == "retry-debug":
        return _run_retry_debug_command(args)

    parser.print_help()
    return 0


def live_main(argv: Optional[Sequence[str]] = None) -> int:
    """Run only the live CLI, for the dedicated on-device entrypoint."""
    parser = argparse.ArgumentParser(
        prog="wlanpi-utilization",
        description="Run Utilization with standalone capture or a shared managed session.",
        epilog="Other commands: web, serve, session status|stop|logging|export, replay, retry-debug. "
               "Stop the current managed session: wlanpi-utilization session stop --summary.",
    )
    _add_live_arguments(parser)
    return _run_live_command(parser.parse_args(argv), parser)


def _run_live_command(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
) -> int:
    command_prefix = "live " if hasattr(args, "command") else ""
    if args.start_only and not args.managed:
        parser.error("--start-only requires --managed")
    if args.interval_seconds <= 0:
        parser.error(
            f"{command_prefix}--interval-seconds must be greater than zero"
        )
    if args.frequency_mhz is not None and args.band is not None:
        parser.error(
            f"{command_prefix}accepts --frequency-mhz or --band/--channel, "
            "not both"
        )
    if args.channel_width == "auto" and (
        args.center_frequency1_mhz is not None
        or args.center_frequency2_mhz is not None
    ):
        parser.error(
            f"{command_prefix}center-frequency overrides require an explicit "
            "--channel-width"
        )
    if args.logging_only and args.lcd_frame is not None:
        parser.error(
            f"{command_prefix}--logging-only cannot be combined with --lcd-frame"
        )
    if args.logging_only and args.log:
        parser.error(
            f"{command_prefix}--logging-only cannot be combined with "
            "--log"
        )
    if args.beacon_pcapng and args.raw_pcapng is not None:
        parser.error("--beacon-pcapng cannot be combined with --raw-pcapng")
    write_stats_csv = args.stats_csv or args.logging_only or args.log
    write_beacons_jsonl = (
        args.beacons_jsonl or args.logging_only or args.log
    )
    log_paths = build_live_log_paths(
        args.log_dir,
        write_stats_csv=write_stats_csv or args.managed,
        write_beacons_jsonl=write_beacons_jsonl or args.managed,
    )
    try:
        live_options = dict(
            iface=args.iface,
            channel=args.channel,
            frequency_mhz=args.frequency_mhz,
            band=args.band,
            interval_seconds=args.interval_seconds,
            local_cu=args.local_cu or args.survey_debug,
            survey_debug=args.survey_debug,
            stats_csv=log_paths.stats_csv,
            beacons_jsonl=log_paths.beacons_jsonl,
        )
        if args.lcd_frame is not None:
            live_options["lcd_frame"] = args.lcd_frame
        if args.netns is not None:
            live_options["netns"] = args.netns
        from beacon_live.capture_policy import resolve_capture_backend
        live_options["capture_backend"] = resolve_capture_backend(args.capture_backend)
        if args.core_diagnostics is not None:
            live_options["core_diagnostics_path"] = args.core_diagnostics
        if args.channel_width != "auto":
            live_options["channel_width"] = parse_channel_width(args.channel_width)
        if args.center_frequency1_mhz is not None:
            live_options["center_frequency1_mhz"] = args.center_frequency1_mhz
        if args.center_frequency2_mhz is not None:
            live_options["center_frequency2_mhz"] = args.center_frequency2_mhz
        if args.raw_pcapng is not None:
            live_options["raw_capture_path"] = args.raw_pcapng
        if args.beacon_pcapng:
            live_options["export_directory"] = (args.log_dir / "beacons").absolute()
            live_options["initial_export_enabled"] = True
        from beacon_live.beacon_export import ExportLimits
        export_limits = ExportLimits(segment_bytes=args.beacon_segment_mb * 1024 * 1024,
            rotation_seconds=args.beacon_rotation_seconds,
            retained_bytes=args.beacon_retained_mb * 1024 * 1024,
            retained_files=args.beacon_retained_files, min_free_bytes=args.min_free_mb * 1024 * 1024)
        export_limits.validate()
        if export_limits != ExportLimits():
            live_options["export_limits"] = export_limits
        if args.logging_only:
            live_options["logging_only"] = True
        if args.logging_control is not None:
            live_options["logging_control_path"] = args.logging_control
        if args.logging_status is not None:
            live_options["logging_status_path"] = args.logging_status
        if args.logging_initial_state is not None:
            live_options["initial_logging_enabled"] = (
                args.logging_initial_state == "enabled"
            )
        min_free_bytes = args.min_free_mb * 1024 * 1024
        if min_free_bytes != DEFAULT_MIN_FREE_BYTES:
            live_options["min_free_bytes"] = min_free_bytes
        if args.disk_check_seconds != DEFAULT_DISK_CHECK_INTERVAL_SECONDS:
            live_options["disk_check_interval_seconds"] = args.disk_check_seconds
        if args.rotation_seconds != DEFAULT_ROTATION_INTERVAL_SECONDS:
            live_options["rotation_interval_seconds"] = args.rotation_seconds
        if args.managed or args.attach:
            from beacon_live.service_client import ServiceError, managed_live

            if args.managed:
                if args.raw_pcapng is None:
                    live_options.setdefault("export_directory", (args.log_dir / "beacons").absolute())
                for key in ("stats_csv", "beacons_jsonl", "raw_capture_path", "core_diagnostics_path"):
                    if live_options.get(key) is not None:
                        live_options[key] = live_options[key].absolute()
                live_options.setdefault("initial_logging_enabled", write_stats_csv or write_beacons_jsonl)
            try:
                return managed_live(live_options, socket_path=args.service_socket,
                                    attach_only=args.attach, start_only=args.start_only)
            except ServiceError as error:
                print(str(error), file=sys.stderr)
                return 1
        if not args.standalone:
            from beacon_live.runtime import ACTIVE_PHASES
            from beacon_live.service_client import ServiceClient, ServiceError, managed_live
            try:
                existing = ServiceClient(args.service_socket).read()
            except ServiceError:
                existing = None
            if existing is not None and existing.phase in ACTIVE_PHASES:
                # A plain CLI open adopts the managed owner rather than trying
                # to acquire its radio. Requested tuning never changes it.
                try:
                    return managed_live(live_options, socket_path=args.service_socket, attach_only=True)
                except ServiceError as error:
                    print(str(error), file=sys.stderr)
                    return 1
            print("Starting a foreground capture. Use --managed to share it with WebUI and FPMS.",
                  file=sys.stderr, flush=True)
        return run_live(**live_options)
    except ValueError as exc:
        parser.error(f"{command_prefix}{exc}")
    except LiveCommandError as exc:
        print(f"Command failed: {exc.command_text}", file=sys.stderr)
        if exc.returncode is not None:
            print(f"Exit status: {exc.returncode}", file=sys.stderr)
        if exc.stderr:
            print(exc.stderr, file=sys.stderr)
        return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="utilization",
        description="Analyze WLAN beacon QBSS samples from replay or live capture.",
    )
    subparsers = parser.add_subparsers(dest="command")

    replay = subparsers.add_parser("replay", help="Replay saved TShark TSV samples.")
    replay.add_argument(
        "--input",
        required=False,
        type=Path,
        help="Path to a TShark beacon TSV file. Kept for compatibility.",
    )
    replay.add_argument(
        "--beacons-tsv",
        required=False,
        type=Path,
        help="Path to a TShark beacon TSV file from pi_smoke.sh.",
    )
    replay.add_argument(
        "--ssid-encoding", choices=("hex", "text"), default="hex",
        help="SSID format in the TSV: hex bytes from TShark (default), or already decoded text.",
    )
    replay.add_argument(
        "--survey-before",
        required=False,
        type=Path,
        help="Path to iw survey dump captured before replay input.",
    )
    replay.add_argument(
        "--survey-after",
        required=False,
        type=Path,
        help="Path to iw survey dump captured after replay input.",
    )
    replay.add_argument(
        "--stats-csv",
        required=False,
        type=Path,
        help="Write per-second stats CSV to this path, for example logs/stats.csv.",
    )
    replay.add_argument(
        "--beacons-jsonl",
        required=False,
        type=Path,
        help="Write valid raw beacon records as JSONL, for example logs/beacons.jsonl.",
    )
    replay.add_argument(
        "--interface",
        default="wlan0",
        help="Interface metadata for logs. Default: wlan0.",
    )
    replay.add_argument(
        "--channel",
        default="36",
        help="Channel or frequency metadata for logs. Default: 36.",
    )

    live = subparsers.add_parser(
        "live",
        help="Run live beacon analysis with optional local survey CU.",
    )
    _add_live_arguments(live)

    retry_debug = subparsers.add_parser(
        "retry-debug",
        help="Audit retry calculations from a saved PCAP/PCAPNG capture.",
    )
    retry_debug.add_argument(
        "--input",
        required=True,
        type=Path,
        help="Monitor-mode PCAP or PCAPNG file to analyze with TShark.",
    )
    retry_debug.add_argument(
        "--target-frequency-mhz",
        type=int,
        help=(
            "Limit retry numerator/denominator to BSSIDs with a fresh beacon "
            "advertising this primary frequency."
        ),
    )
    retry_debug.add_argument(
        "--channel-definition-max-age-seconds",
        type=float,
        default=10.0,
        help="Maximum age of a BSSID channel definition. Default: 10.",
    )
    retry_debug.add_argument(
        "--frames-csv",
        type=Path,
        help="Write packet-level PHY/MAC/retry fields for manual comparison.",
    )
    retry_debug.add_argument(
        "--output-csv",
        required=False,
        type=Path,
        help="Write the audit CSV to this path instead of standard output.",
    )

    return parser


def _add_live_arguments(parser: argparse.ArgumentParser) -> None:
    from beacon_live.ipc import DEFAULT_SOCKET

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--managed", action="store_true",
                      help="Display an existing shared session or start one if idle; exit detaches.")
    mode.add_argument("--attach", action="store_true",
                      help="Display the current service session without starting or configuring capture.")
    mode.add_argument("--standalone", action="store_true",
                      help="Run foreground capture instead of automatically attaching to an active service session.")
    parser.add_argument("--start-only", action="store_true",
                        help="With --managed, start/join the session and return without a display.")
    parser.add_argument("--service-socket", type=Path, default=DEFAULT_SOCKET,
                        help="Local Utilization service socket.")
    parser.add_argument(
        "--capture-backend", choices=("direct", "core"), default=None,
        help="Capture provider. Use --managed to share the session with WebUI and FPMS. "
             "An explicit provider overrides the environment and saved setting. "
             "Unconfigured installations use Core.",
    )
    parser.add_argument(
        "--core-diagnostics", type=Path, metavar="JSON_FILE",
        help="Write Core transport counters and before/after radio verification to this JSON file. "
             "Requires the Core backend.",
    )
    parser.add_argument(
        "--iface",
        default="auto",
        help="Wireless interface or auto discovery. Default: auto.",
    )
    parser.add_argument(
        "--netns",
        help="Named network namespace; with --iface auto, restrict discovery to it.",
    )
    parser.add_argument(
        "--channel",
        default="36",
        help="Primary channel number to monitor. Default: 36.",
    )
    parser.add_argument(
        "--frequency-mhz",
        required=False,
        type=int,
        help=(
            "Explicit primary/control frequency in MHz, for example 5975 "
            "for 6 GHz PSC channel 5."
        ),
    )
    parser.add_argument(
        "--band",
        required=False,
        choices=sorted(SUPPORTED_BANDS),
        help=(
            "Band used to map --channel to frequency. Use 6 with --channel 5 "
            "for 5975 MHz."
        ),
    )
    parser.add_argument(
        "--channel-width",
        default="auto",
        choices=("auto", "20", "40", "80", "160", "80+80", "320"),
        help=(
            "Capture width. Default: auto, meaning fixed 20 MHz on 2.4 GHz "
            "and fixed 80 MHz on 5/6 GHz."
        ),
    )
    parser.add_argument(
        "--center-frequency1-mhz",
        type=int,
        help="Explicit center frequency 1; required for explicit widths above 20 MHz.",
    )
    parser.add_argument(
        "--center-frequency2-mhz",
        type=int,
        help="Explicit center frequency 2 for 80+80 MHz.",
    )
    parser.add_argument(
        "--raw-pcapng",
        type=Path,
        metavar="PCAPNG_FILE",
        help=(
            "Write full packets from the live analysis stream to this PCAPNG file, "
            "plus a .json sidecar. Cannot be combined with --beacon-pcapng."
        ),
    )
    parser.add_argument(
        "--interval-seconds",
        default=1.0,
        type=float,
        help=(
            "Optional survey polling interval. Display metrics remain aligned "
            "to capture-second boundaries. Default: 1."
        ),
    )
    parser.add_argument(
        "--survey-debug",
        action="store_true",
        help=(
            "Enable local survey CU and print counter selection and deltas "
            "to stderr."
        ),
    )
    parser.add_argument(
        "--local-cu",
        action="store_true",
        help=(
            "Poll optional, driver-dependent iw survey counters and include "
            "local survey CU in live output."
        ),
    )
    parser.add_argument(
        "--stats-csv",
        action="store_true",
        help="Write per-second stats to an app-named CSV in --log-dir.",
    )
    parser.add_argument(
        "--beacons-jsonl",
        action="store_true",
        help="Write beacons to an app-named JSONL file in --log-dir.",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=Path("logs"),
        help="Directory for generated live log filenames. Default: logs.",
    )
    parser.add_argument("--beacon-pcapng", action="store_true",
                        help="Start beacon-only pcapng export in --log-dir/beacons from the shared full-packet source.")
    parser.add_argument("--beacon-segment-mb", type=int, default=256,
                        help="Maximum beacon pcapng segment size in MiB. Default: 256.")
    parser.add_argument("--beacon-rotation-seconds", type=float, default=3600,
                        help="Rotate beacon pcapng after this many seconds. Default: 3600.")
    parser.add_argument("--beacon-retained-mb", type=int, default=0,
                        help="Optional retained beacon pcapng limit in MiB; 0 disables deletion by size (default).")
    parser.add_argument("--beacon-retained-files", type=int, default=0,
                        help="Optional retained beacon pcapng file limit; 0 disables deletion by count (default).")
    parser.add_argument(
        "--logging-only",
        action="store_true",
        help=(
            "Capture and write both log formats without rendering a terminal "
            "or LCD display."
        ),
    )
    parser.add_argument(
        "--log",
        action="store_true",
        help=(
            "Render the live display while writing both CSV and JSONL log "
            "formats."
        ),
    )
    parser.add_argument(
        "--min-free-mb",
        type=int,
        default=DEFAULT_MIN_FREE_BYTES // (1024 * 1024),
        help="Stop logging below this many free MiB. Default: 256.",
    )
    parser.add_argument(
        "--disk-check-seconds",
        type=float,
        default=DEFAULT_DISK_CHECK_INTERVAL_SECONDS,
        help="Seconds between logging disk-space checks. Default: 30.",
    )
    parser.add_argument(
        "--rotation-seconds",
        type=float,
        default=DEFAULT_ROTATION_INTERVAL_SECONDS,
        help="Start new log files after this many seconds. Default: 3600.",
    )
    parser.add_argument(
        "--logging-control",
        type=Path,
        required=False,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--logging-status",
        type=Path,
        required=False,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--logging-initial-state",
        choices=("enabled", "disabled"),
        required=False,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--lcd-frame",
        type=Path,
        required=False,
        help=argparse.SUPPRESS,
    )


def _run_replay(
    beacons_tsv: Path,
    survey_before: Optional[Path] = None,
    survey_after: Optional[Path] = None,
    *,
    stats_csv: Optional[Path] = None,
    beacons_jsonl: Optional[Path] = None,
    interface: str = "wlan0",
    channel: str = "36",
    ssid_encoding: str = "hex",
) -> int:
    replay_frequency_mhz = _resolve_replay_frequency_mhz(channel)
    log_metadata = LogMetadata(
        interface=interface,
        channel=channel,
        frequency_mhz=replay_frequency_mhz,
        band=frequency_to_band(replay_frequency_mhz),
    )
    local_cu_percent = _load_local_survey_cu_percent(survey_before, survey_after)
    replay_data = _read_beacon_replay(beacons_tsv, ssid_encoding=ssid_encoding)
    local_cu_by_second = {
        int(record.timestamp): local_cu_percent
        for record in replay_data.records
        if local_cu_percent is not None
    }
    stats = aggregate_records(
        replay_data.records,
        local_cu_by_second=local_cu_by_second,
    )
    with CaptureLogWriter(
        metadata=log_metadata,
        stats_csv=stats_csv,
        beacons_jsonl=beacons_jsonl,
    ) as log_writer:
        for record in replay_data.records:
            log_writer.write_beacon(record)
        for second_stats in stats:
            log_writer.write_stats(second_stats)

    print(_format_header())
    for second_stats in stats:
        print(_format_stats(second_stats))

    print()
    print(_format_summary(replay_data, local_cu_percent))

    if replay_data.malformed_rows:
        print(
            f"Warning: skipped malformed beacon rows: {replay_data.malformed_rows}",
            file=sys.stderr,
        )

    if (survey_before is None) != (survey_after is None):
        print(
            "Warning: provide both --survey-before and --survey-after "
            "to compute local survey CU",
            file=sys.stderr,
        )

    return 0


def _run_retry_debug_command(args: argparse.Namespace) -> int:
    try:
        capture = read_retry_debug_capture(args.input)
    except RetryDebugCommandError as exc:
        print(f"Command failed: {exc.command_text}", file=sys.stderr)
        if exc.returncode is not None:
            print(f"Exit status: {exc.returncode}", file=sys.stderr)
        if exc.stderr:
            print(exc.stderr, file=sys.stderr)
        return 1

    if args.channel_definition_max_age_seconds <= 0:
        print(
            "--channel-definition-max-age-seconds must be greater than zero",
            file=sys.stderr,
        )
        return 2
    rows = analyze_retry_frames(
        capture.frames,
        target_primary_frequency_mhz=args.target_frequency_mhz,
        channel_definition_max_age_seconds=(
            args.channel_definition_max_age_seconds
        ),
    )
    if args.output_csv is None:
        write_retry_audit_csv(rows, sys.stdout)
    else:
        args.output_csv.parent.mkdir(parents=True, exist_ok=True)
        with args.output_csv.open("w", encoding="utf-8", newline="") as output:
            write_retry_audit_csv(rows, output)
        print(f"Retry audit CSV: {args.output_csv}", file=sys.stderr)

    if args.frames_csv is not None:
        args.frames_csv.parent.mkdir(parents=True, exist_ok=True)
        with args.frames_csv.open("w", encoding="utf-8", newline="") as output:
            write_retry_frame_audit_csv(capture.frames, output)
        print(f"Retry frame CSV: {args.frames_csv}", file=sys.stderr)

    channel_seconds = sum(row.scope == "channel" for row in rows)
    print(
        "Retry audit: "
        f"decoded_frames={len(capture.frames)} "
        f"tshark_rows={capture.tshark_row_count} "
        f"malformed_rows={capture.malformed_row_count} "
        f"seconds={channel_seconds}",
        file=sys.stderr,
    )
    return 0


@dataclass(frozen=True)
class _BeaconReplayData:
    total_rows: int
    malformed_rows: int
    rows_with_qbss_cu: int
    records: list[BeaconRecord]

    @property
    def valid_rows(self) -> int:
        return len(self.records)

    @property
    def unique_bssid_count(self) -> int:
        return len({record.bssid for record in self.records})

    @property
    def first_timestamp(self) -> Optional[float]:
        if not self.records:
            return None
        return min(record.timestamp for record in self.records)

    @property
    def last_timestamp(self) -> Optional[float]:
        if not self.records:
            return None
        return max(record.timestamp for record in self.records)

    @property
    def duration_seconds(self) -> Optional[float]:
        first_timestamp = self.first_timestamp
        last_timestamp = self.last_timestamp
        if first_timestamp is None or last_timestamp is None:
            return None
        return last_timestamp - first_timestamp


def _read_beacon_replay(beacons_tsv: Path, *, ssid_encoding: str = "text") -> _BeaconReplayData:
    records: list[BeaconRecord] = []
    total_rows = 0
    malformed_rows = 0
    rows_with_qbss_cu = 0

    with beacons_tsv.open("r", encoding="utf-8") as input_file:
        for row in input_file:
            total_rows += 1
            record = parse_tshark_row(row, ssid_encoding=ssid_encoding)
            if record is None:
                malformed_rows += 1
                continue
            records.append(record)
            if record.qbss_cu_percent is not None:
                rows_with_qbss_cu += 1

    return _BeaconReplayData(
        total_rows=total_rows,
        malformed_rows=malformed_rows,
        rows_with_qbss_cu=rows_with_qbss_cu,
        records=records,
    )


def _load_local_survey_cu_percent(
    survey_before: Optional[Path],
    survey_after: Optional[Path],
) -> Optional[float]:
    if survey_before is None or survey_after is None:
        return None

    previous_samples = parse_survey_dump(survey_before.read_text(encoding="utf-8"))
    current_samples = parse_survey_dump(survey_after.read_text(encoding="utf-8"))
    return compute_local_cu_percent_from_samples(previous_samples, current_samples)


def _resolve_replay_frequency_mhz(channel: str) -> Optional[int]:
    try:
        channel_or_frequency = int(channel)
    except ValueError:
        return None
    if 2400 <= channel_or_frequency <= 7125:
        return channel_or_frequency
    return resolve_survey_target_frequency_mhz(channel)


def _format_header() -> str:
    return "\t".join(
        [
            "second",
            "unique_bssids",
            "qbss_station_sum",
            "unique_client_macs",
            "top_station_count",
            "top_station_source",
            "top_station_ssid",
            "top_station_bssid",
            "selected_qbss_cu",
            "selected_qbss_ssid",
            "selected_qbss_bssid",
            "selected_qbss_rssi_dbm",
            "local_cu",
        ]
    )


def _format_stats(stats: SecondStats) -> str:
    return "\t".join(
        [
            str(stats.second),
            str(stats.unique_bssid_count),
            str(stats.qbss_station_count_sum),
            str(stats.unique_client_mac_count),
            _format_optional_int(stats.top_station_count),
            stats.top_station_source or "",
            stats.top_station_ssid or "",
            stats.top_station_bssid or "",
            _format_optional_float(stats.selected_qbss_cu_percent),
            stats.selected_qbss_ssid or "",
            stats.selected_qbss_bssid or "",
            _format_optional_int(stats.selected_qbss_rssi_dbm),
            _format_optional_float(stats.local_cu_percent),
        ]
    )


def _format_optional_float(value: Optional[float]) -> str:
    return "" if value is None else f"{value:.2f}"


def _format_optional_int(value: Optional[int]) -> str:
    return "" if value is None else str(value)


def _format_summary(
    replay_data: _BeaconReplayData,
    local_cu_percent: Optional[float],
) -> str:
    return "\n".join(
        [
            "Summary",
            f"total_beacon_rows_read: {replay_data.total_rows}",
            f"valid_beacon_rows: {replay_data.valid_rows}",
            f"malformed_skipped_rows: {replay_data.malformed_rows}",
            f"rows_with_qbss_cu: {replay_data.rows_with_qbss_cu}",
            f"unique_bssid_count: {replay_data.unique_bssid_count}",
            f"first_timestamp: {_format_optional_summary_float(replay_data.first_timestamp)}",
            f"last_timestamp: {_format_optional_summary_float(replay_data.last_timestamp)}",
            f"duration_seconds: {_format_optional_summary_float(replay_data.duration_seconds)}",
            f"local_survey_cu_percent: {_format_optional_float(local_cu_percent)}",
        ]
    )


def _format_optional_summary_float(value: Optional[float]) -> str:
    if value is None:
        return ""
    return f"{value:.6f}".rstrip("0").rstrip(".")


if __name__ == "__main__":
    raise SystemExit(main())
