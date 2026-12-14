"""Minimal live WLAN frame capture loop."""

from __future__ import annotations

import json
import multiprocessing
import os
import re
import selectors
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import replace
from pathlib import Path
from typing import Callable, Optional, Protocol

from beacon_live.analyzer import Analyzer
from beacon_live.beacon_export import BeaconExport, ExportLimits
from beacon_live.capture_target import CaptureTarget, as_capture_target, discover_capture_target
from beacon_live.radio_session import RadioSession
from beacon_live.channel import ChannelDefinition
from beacon_live.channel import ChannelWidth
from beacon_live.channel import CoverageDecision
from beacon_live.channel import RadioCapabilities
from beacon_live.channel import channel_to_frequency
from beacon_live.channel import frequency_to_channel
from beacon_live.channel import parse_iw_interface_channel
from beacon_live.channel import parse_iw_phy_capabilities
from beacon_live.dashboard import TerminalDashboard
from beacon_live.lcd_dashboard import LcdDashboard
from beacon_live.log_writer import DEFAULT_DISK_CHECK_INTERVAL_SECONDS
from beacon_live.log_writer import DEFAULT_MIN_FREE_BYTES
from beacon_live.log_writer import DEFAULT_ROTATION_INTERVAL_SECONDS
from beacon_live.log_writer import LiveLogPaths
from beacon_live.log_writer import LogMetadata
from beacon_live.log_writer import LoggingEvent
from beacon_live.log_writer import LoggingService
from beacon_live.models import BeaconRecord
from beacon_live.models import CaptureHealth
from beacon_live.models import MetricsSnapshot
from beacon_live.models import SecondStats
from beacon_live.models import SurveySample
from beacon_live.parser import parse_tshark_live_record
from beacon_live.parser import TSHARK_FRAME_FIELD_NAMES
from beacon_live.parser import TSHARK_REQUIRED_FRAME_FIELD_NAMES
from beacon_live.parser import TSHARK_METADATA_FRAME_FIELD_NAMES
from beacon_live.parser import TSHARK_HOST_FIELD_NAMES
from beacon_live.parser import TSHARK_LIVE_OPTIONAL_FRAME_FIELD_NAMES
from beacon_live.parser import TSHARK_MULTI_VALUE_SEPARATOR
from beacon_live.parser import TSHARK_OPTIONAL_FRAME_FIELD_NAMES
from beacon_live.survey import SurveyCuResult
from beacon_live.survey import compute_local_cu_result_from_samples
from beacon_live.survey import parse_survey_dump
from beacon_live.tui import CursesDashboard
from beacon_live.tui import should_use_curses

TSHARK_CAPTURE_PROTOCOLS = (
    "radiotap,wlan_radio,wlan,wlan_ext,wlan_aggregate"
)
TSHARK_CAPTURE_BUFFER_MIB = 16
LIVE_SNAPSHOT_LENGTH = 1024
LIVE_DISPLAY_FILTER = "wlan"

SUPPORTED_BANDS = {"2.4", "5", "6"}
LOGGING_CONTROL_POLL_SECONDS = 0.5
CHANNEL_DEFINITION_MAX_AGE_SECONDS = 10.0
SURVEY_COMMAND_TIMEOUT_SECONDS = 2.0
TSHARK_READ_BUDGET_BYTES = 256 * 1024
TSHARK_PROCESS_BATCH_ROWS = 256
TSHARK_STDERR_TAIL_BYTES = 64 * 1024
DEFAULT_5_GHZ_80MHZ_CENTER_CHANNELS = (42, 58, 106, 122, 138, 155, 171)
DEFAULT_6_GHZ_80MHZ_CENTER_CHANNELS = tuple(range(7, 216, 16))


class LiveDashboard(Protocol):
    def refresh(self, snapshot: Optional[MetricsSnapshot] = None) -> None:
        ...

    def poll_input(self) -> bool:
        ...


class NullDashboard:
    """Disable rendering while retaining the normal live analyzer path."""

    def refresh(self, snapshot: Optional[MetricsSnapshot] = None) -> None:
        return None

    def poll_input(self) -> bool:
        return False

    def set_collecting(self, collecting: bool) -> None:
        return None


@dataclass(frozen=True)
class LiveCommandError(Exception):
    command: list[str]
    returncode: Optional[int] = None
    stderr: str = ""

    @property
    def command_text(self) -> str:
        return " ".join(self.command)

    def __str__(self) -> str:
        if self.stderr:
            return self.stderr
        if self.returncode is not None:
            return f"{self.command_text} exited with status {self.returncode}"
        return self.command_text


@dataclass
class LiveStartupFilter:
    """Exclude only the partial capture second in which live capture starts."""

    partial_second: Optional[int] = None

    @property
    def collecting(self) -> bool:
        return self.partial_second is not None

    def observe(self, timestamp: float) -> bool:
        if self.partial_second is None:
            self.partial_second = int(timestamp)
            return True
        return False

    def include_history(self, second: int) -> bool:
        return self.partial_second is None or second > self.partial_second

    def filter(self, stats_rows: list[SecondStats]) -> list[SecondStats]:
        if self.partial_second is None:
            return stats_rows
        return [row for row in stats_rows if row.second > self.partial_second]


@dataclass(frozen=True)
class LiveAggregationMessage:
    """Compact cross-process publication from capture analysis to the UI."""

    stats: tuple[SecondStats, ...]
    snapshot: MetricsSnapshot
    beacons: tuple[BeaconRecord, ...] = ()
    truncated_beacons: tuple[tuple[str, int], ...] = ()
    capture_record_count: int = 0
    normalized_frame_count: int = 0
    malformed_capture_record_count: int = 0
    bad_fcs_frame_count: int = 0
    latest_capture_timestamp: Optional[float] = None
    eof: bool = False


# Backwards-compatible import for callers that used the former cycle-based name.
LiveWarmupFilter = LiveStartupFilter


class TsharkLineReader:
    """Drain a ready TShark descriptor without hiding rows in a text buffer."""

    def __init__(self, fileobj: object) -> None:
        self._fileobj = fileobj
        self._buffer = bytearray()
        self._lines: deque[str] = deque()
        self._fd: Optional[int] = None
        self._eof = False
        try:
            fd = int(fileobj.fileno())  # type: ignore[attr-defined]
            os.set_blocking(fd, False)
            self._fd = fd
        except (AttributeError, OSError, TypeError, ValueError):
            # StringIO-like test doubles retain the one-read-per-ready-event
            # behavior without introducing a second production code path.
            self._fd = None

    @property
    def has_line(self) -> bool:
        return bool(self._lines)

    @property
    def queued_line_count(self) -> int:
        return len(self._lines)

    @property
    def exhausted(self) -> bool:
        return self._eof and not self._lines

    def pop_line(self) -> Optional[str]:
        if not self._lines:
            return None
        return self._lines.popleft()

    def read_ready(self, *, byte_budget: int = TSHARK_READ_BUDGET_BYTES) -> None:
        """Read one bounded batch and expose its complete decoded rows.

        A busy producer can keep a nonblocking pipe readable indefinitely.
        Bounding each turn ensures dashboard, logging, and survey deadlines
        are serviced instead of draining stdout into an unbounded user-space
        queue.
        """
        if byte_budget <= 0:
            raise ValueError("byte_budget must be greater than zero")
        if self._eof:
            return
        if self._fd is None:
            value = self._fileobj.readline()  # type: ignore[attr-defined]
            if value in ("", b""):
                self._eof = True
                return
            if isinstance(value, bytes):
                value = value.decode("utf-8", errors="replace")
            self._lines.append(value.rstrip("\r\n"))
            return

        bytes_read = 0
        while bytes_read < byte_budget:
            try:
                chunk = os.read(
                    self._fd,
                    min(64 * 1024, byte_budget - bytes_read),
                )
            except BlockingIOError:
                break
            except InterruptedError:
                continue
            if not chunk:
                self._eof = True
                break
            self._buffer.extend(chunk)
            bytes_read += len(chunk)

        last_newline = self._buffer.rfind(b"\n")
        if last_newline >= 0:
            complete = bytes(self._buffer[: last_newline + 1])
            del self._buffer[: last_newline + 1]
            self._lines.extend(
                line.rstrip(b"\r").decode("utf-8", errors="replace")
                for line in complete.split(b"\n")[:-1]
            )
        if self._eof and self._buffer:
            self._lines.append(bytes(self._buffer).decode("utf-8", errors="replace"))
            self._buffer.clear()


class BoundedStderrCollector:
    """Continuously drain a child stderr pipe while retaining a bounded tail."""

    def __init__(
        self,
        fileobj: object,
        *,
        max_bytes: int = TSHARK_STDERR_TAIL_BYTES,
    ) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be greater than zero")
        self._fileobj = fileobj
        self._max_bytes = max_bytes
        self._tail = bytearray()
        self._lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._run,
            name="beacon-live-tshark-stderr",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def finish(self, *, timeout_seconds: float = 1.0) -> str:
        self._thread.join(timeout=timeout_seconds)
        with self._lock:
            return bytes(self._tail).decode("utf-8", errors="replace").strip()

    def _run(self) -> None:
        while True:
            try:
                value = self._fileobj.read(8 * 1024)  # type: ignore[attr-defined]
            except (OSError, ValueError):
                return
            if value in (b"", ""):
                return
            chunk = (
                value.encode("utf-8", errors="replace")
                if isinstance(value, str)
                else value
            )
            with self._lock:
                self._tail.extend(chunk)
                overflow = len(self._tail) - self._max_bytes
                if overflow > 0:
                    del self._tail[:overflow]


def channel_to_frequency_mhz(channel: str, band: str) -> int:
    try:
        channel_number = int(channel)
    except ValueError as exc:
        raise ValueError(f"channel must be an integer, got {channel!r}") from exc

    if channel_number <= 0:
        raise ValueError(f"channel must be greater than zero, got {channel!r}")

    if band == "2.4":
        if channel_number == 14:
            return 2484
        if 1 <= channel_number <= 13:
            return 2407 + (channel_number * 5)
        raise ValueError("2.4 GHz channel must be in the range 1-14")

    if band == "5":
        frequency_mhz = 5000 + (channel_number * 5)
        if 5000 < frequency_mhz < 5925:
            return frequency_mhz
        raise ValueError(
            f"5 GHz channel {channel_number} maps outside the 5 GHz band"
        )

    if band == "6":
        frequency_mhz = 5950 + (channel_number * 5)
        if 5925 <= frequency_mhz <= 7125:
            return frequency_mhz
        raise ValueError(
            f"6 GHz channel {channel_number} maps outside the 6 GHz band"
        )

    raise ValueError(
        f"band must be one of {', '.join(sorted(SUPPORTED_BANDS))}, got {band!r}"
    )


def build_tune_command(
    iface: str,
    channel: str,
    *,
    frequency_mhz: Optional[int] = None,
    band: Optional[str] = None,
) -> list[str]:
    if frequency_mhz is not None:
        if frequency_mhz <= 0:
            raise ValueError(
                f"frequency_mhz must be greater than zero, got {frequency_mhz}"
            )
        return ["iw", "dev", iface, "set", "freq", str(frequency_mhz), "HT20"]

    if band is not None:
        return [
            "iw",
            "dev",
            iface,
            "set",
            "freq",
            str(channel_to_frequency_mhz(channel, band)),
            "HT20",
        ]

    return ["iw", "dev", iface, "set", "channel", channel, "HT20"]


def build_definition_tune_command(
    iface: str,
    definition: ChannelDefinition,
) -> list[str]:
    """Build one explicit nl80211 channel-definition request."""
    command = [
        "iw",
        "dev",
        iface,
        "set",
        "freq",
        str(definition.primary_frequency_mhz),
    ]
    if definition.width is ChannelWidth.MHZ20:
        return command + ["HT20"]
    if definition.width is ChannelWidth.MHZ40:
        offset = (
            "+"
            if (definition.center_frequency1_mhz or 0)
            > definition.primary_frequency_mhz
            else "-"
        )
        command.append(f"HT40{offset}")
        return command
    width_argument = {
        ChannelWidth.MHZ80: "80",
        ChannelWidth.MHZ160: "160",
        ChannelWidth.MHZ80P80: "80+80",
        ChannelWidth.MHZ320: "320",
    }[definition.width]
    command.extend([width_argument, str(definition.center_frequency1_mhz)])
    if definition.width is ChannelWidth.MHZ80P80:
        if definition.center_frequency2_mhz is None:
            raise ValueError("80+80 MHz requires center_frequency2_mhz")
        command.append(str(definition.center_frequency2_mhz))
    if definition.puncturing_bitmap is not None:
        command.extend(["punct", str(definition.puncturing_bitmap)])
    return command


def resolve_survey_target_frequency_mhz(
    channel: str,
    *,
    frequency_mhz: Optional[int] = None,
    band: Optional[str] = None,
) -> Optional[int]:
    if frequency_mhz is not None:
        return frequency_mhz
    if band is not None:
        return channel_to_frequency_mhz(channel, band)

    try:
        channel_number = int(channel)
    except ValueError:
        return None

    if 1 <= channel_number <= 14:
        return channel_to_frequency_mhz(channel, "2.4")

    frequency = 5000 + (channel_number * 5)
    if 5000 < frequency < 5925:
        return frequency

    return None


def frequency_to_band(frequency_mhz: Optional[int]) -> Optional[str]:
    if frequency_mhz is None:
        return None
    if 2400 <= frequency_mhz <= 2500:
        return "2.4"
    if 5000 < frequency_mhz < 5925:
        return "5"
    if 5925 <= frequency_mhz <= 7125:
        return "6"
    return None


def build_monitor_setup_commands(
    iface: str | CaptureTarget,
    channel: str,
    *,
    frequency_mhz: Optional[int] = None,
    band: Optional[str] = None,
    channel_definition: Optional[ChannelDefinition] = None,
    already_monitor: bool = False,
) -> list[list[str]]:
    target = as_capture_target(iface)
    commands = [
        ["ip", "link", "set", target.interface, "down"],
        ["iw", "dev", target.interface, "set", "type", "monitor"],
        ["ip", "link", "set", target.interface, "up"],
        (
            build_definition_tune_command(target.interface, channel_definition)
            if channel_definition is not None
            else build_tune_command(
                target.interface,
                channel,
                frequency_mhz=frequency_mhz,
                band=band,
            )
        ),
    ]
    if already_monitor:
        commands = commands[2:]
    return [target.command(command) for command in commands]


def build_tshark_command(
    iface: str | CaptureTarget,
    *,
    field_names: tuple[str, ...] = TSHARK_FRAME_FIELD_NAMES,
    raw_capture_path: Optional[Path] = None,
) -> list[str]:
    target = as_capture_target(iface)
    command = [
        "tshark",
        "-l",
        "-i",
        target.interface,
        "-B",
        str(TSHARK_CAPTURE_BUFFER_MIB),
        "-s",
        "0" if raw_capture_path is not None else str(LIVE_SNAPSHOT_LENGTH),
        "--disable-protocol",
        "ALL",
        "--enable-protocol",
        TSHARK_CAPTURE_PROTOCOLS,
        "-o",
        "wlan.defragment:FALSE",
        "-o",
        "wlan.enable_decryption:FALSE",
        "-o",
        "wlan.check_checksum:TRUE",
        "-N",
        "m",
        "-T",
        "fields",
        "-E",
        "separator=\t",
        "-E",
        "occurrence=a",
        "-E",
        f"aggregator={TSHARK_MULTI_VALUE_SEPARATOR}",
    ]
    if raw_capture_path is None:
        command[command.index("-T"):command.index("-T")] = [
            "-Y",
            LIVE_DISPLAY_FILTER,
        ]
    else:
        # -P keeps the field stream on stdout while -w saves the exact packets
        # from this same capture process. Live display filters cannot be used
        # while writing raw packets, so non-WLAN rows are rejected by parser.
        command.extend(["-P", "-F", "pcapng", "-w", str(raw_capture_path)])
    for field in field_names:
        command.extend(["-e", field])
    return target.command(command)


def available_tshark_fields(
    *,
    tshark: str = "tshark",
    command_runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> frozenset[str]:
    try:
        result = command_runner(
            [tshark, "-G", "fields"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Unable to inspect TShark capture fields: {exc}") from exc
    if result.returncode != 0:
        raise ValueError(
            f"TShark field inspection failed ({result.returncode}): "
            f"{result.stderr.strip() or 'no diagnostic output'}"
        )
    fields = frozenset(
        columns[2]
        for line in result.stdout.splitlines()
        for columns in (line.split("\t"),)
        if len(columns) >= 3 and columns[0] == "F"
    )
    if not fields:
        raise ValueError("TShark field inspection returned no field definitions")
    return fields


def select_tshark_frame_fields(
    available_fields: frozenset[str],
    *,
    include_diagnostics: bool = True,
) -> tuple[str, ...]:
    missing = set(TSHARK_REQUIRED_FRAME_FIELD_NAMES) - available_fields
    if missing:
        raise ValueError(
            "Installed TShark is missing required capture fields: "
            + ", ".join(sorted(missing))
        )
    optional_fields = (
        TSHARK_OPTIONAL_FRAME_FIELD_NAMES
        if include_diagnostics
        else TSHARK_LIVE_OPTIONAL_FRAME_FIELD_NAMES
    )
    return TSHARK_REQUIRED_FRAME_FIELD_NAMES + tuple(
        field
        for field in TSHARK_METADATA_FRAME_FIELD_NAMES + TSHARK_HOST_FIELD_NAMES + optional_fields
        if field in available_fields
    )


def build_survey_command(iface: str | CaptureTarget) -> list[str]:
    target = as_capture_target(iface)
    return target.command(["iw", "dev", target.interface, "survey", "dump"])


def run_checked_command(command: list[str]) -> None:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LiveCommandError(command=command, stderr=str(exc)) from exc
    if result.returncode != 0:
        raise LiveCommandError(
            command=command,
            returncode=result.returncode,
            stderr=(result.stderr or "").strip(),
        )


def configure_monitor_interface(
    iface: str | CaptureTarget,
    channel: str,
    *,
    frequency_mhz: Optional[int] = None,
    band: Optional[str] = None,
    channel_definition: Optional[ChannelDefinition] = None,
    already_monitor: bool = False,
    command_runner: Callable[[list[str]], None] = run_checked_command,
) -> None:
    for command in build_monitor_setup_commands(
        iface,
        channel,
        frequency_mhz=frequency_mhz,
        band=band,
        channel_definition=channel_definition,
        already_monitor=already_monitor,
    ):
        command_runner(command)


def start_tshark_process(
    iface: str | CaptureTarget,
    *,
    field_names: Optional[tuple[str, ...]] = None,
    raw_capture_path: Optional[Path] = None,
    popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
) -> subprocess.Popen[bytes]:
    if field_names is None:
        field_names = select_tshark_frame_fields(
            available_tshark_fields(),
            include_diagnostics=raw_capture_path is not None,
        )
    command = build_tshark_command(
        iface,
        field_names=field_names,
        raw_capture_path=raw_capture_path,
    )
    try:
        return popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
    except OSError as exc:
        raise LiveCommandError(command=command, stderr=str(exc)) from exc


def build_tshark_stream_command(*, field_names: tuple[str, ...]) -> list[str]:
    """Decode one incoming PCAPNG stream without opening a capture interface."""
    command = build_tshark_command("unused", field_names=field_names)
    index = command.index("-i")
    command[index:index + 6] = ["-r", "-"]
    return command


def start_core_capture_process(target, definition, *, field_names, raw_capture_path=None, exporter=None):
    from beacon_live.core_capture import CoreCaptureProcess, CoreRequest, validate_core_request
    request = CoreRequest(target, definition, raw_path=raw_capture_path)
    validate_core_request(request)
    command = build_tshark_stream_command(field_names=field_names)
    try:
        decoder = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, bufsize=0, start_new_session=True)
    except OSError as exc:
        raise LiveCommandError(command=command, stderr=str(exc)) from exc
    try:
        return CoreCaptureProcess(decoder, request, **({"exporter": exporter} if exporter is not None else {}))
    except BaseException:
        terminate_tshark_process(decoder)
        raise


def _live_aggregation_worker(
    stdout_fd: int,
    send_connection: object,
    *,
    field_names: tuple[str, ...],
    band: str,
    target_primary_frequency_mhz: int,
    actual_definition: ChannelDefinition,
    capabilities: RadioCapabilities,
) -> None:
    """Read, parse, and aggregate TShark output outside the GUI process."""
    # The parent uses SIGTERM for graceful radio restoration. Workers retain
    # the normal terminate behavior and never own radio state.
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if hasattr(stdout_fd, "detach"):
        stdout_fd = stdout_fd.detach()
    analyzer = Analyzer(
        target_primary_frequency_mhz=target_primary_frequency_mhz,
        channel_definition_max_age_seconds=CHANNEL_DEFINITION_MAX_AGE_SECONDS,
        streaming=True,
    )
    startup_filter = LiveStartupFilter()
    pending_beacons: list[BeaconRecord] = []
    pending_truncated: list[tuple[str, int]] = []
    capture_record_count = 0
    normalized_frame_count = 0
    malformed_capture_record_count = 0
    bad_fcs_frame_count = 0
    latest_capture_timestamp = None
    last_send = time.monotonic()

    def send(
        stats: list[SecondStats],
        *,
        eof: bool = False,
    ) -> None:
        nonlocal last_send
        message = LiveAggregationMessage(
            stats=tuple(startup_filter.filter(stats)),
            snapshot=analyzer.snapshot,
            beacons=tuple(pending_beacons),
            truncated_beacons=tuple(pending_truncated),
            capture_record_count=capture_record_count,
            normalized_frame_count=normalized_frame_count,
            malformed_capture_record_count=malformed_capture_record_count,
            bad_fcs_frame_count=bad_fcs_frame_count,
            latest_capture_timestamp=latest_capture_timestamp,
            eof=eof,
        )
        send_connection.send(message)  # type: ignore[attr-defined]
        pending_beacons.clear()
        pending_truncated.clear()
        last_send = time.monotonic()

    selector = selectors.DefaultSelector()
    with os.fdopen(os.dup(stdout_fd), "rb", buffering=0) as stdout:
        reader = TsharkLineReader(stdout)
        selector.register(stdout, selectors.EVENT_READ)
        try:
            while True:
                if reader.exhausted:
                    completed = analyzer.publish_capture_complete(
                        None,
                        capture_ended=True,
                    )
                    send(completed, eof=True)
                    return
                events = (
                    [
                        (None, None)
                        for _ in range(
                            min(reader.queued_line_count, TSHARK_PROCESS_BATCH_ROWS)
                        )
                    ]
                    if reader.has_line
                    else selector.select(0.1)
                )
                completed_batch: list[SecondStats] = []
                for key, _ in events:
                    if key is not None:
                        reader.read_ready()
                    line = reader.pop_line()
                    if line is None:
                        continue
                    capture_record_count += 1
                    frames = parse_tshark_live_record(
                        line,
                        field_names=field_names,
                        band=band,
                        ssid_encoding="hex",
                    )
                    if not frames:
                        malformed_capture_record_count += 1
                    normalized_frame_count += len(frames)
                    for frame in frames:
                        bad_fcs_frame_count += frame.has_bad_fcs
                        latest_capture_timestamp = max(latest_capture_timestamp or frame.timestamp, frame.timestamp)
                        first_live_frame = startup_filter.observe(frame.timestamp)
                        if first_live_frame:
                            analyzer.set_history_start_second(int(frame.timestamp) + 1)
                        if (
                            frame.is_beacon
                            and frame.original_length is not None
                            and frame.captured_length is not None
                            and frame.original_length > frame.captured_length
                        ):
                            pending_truncated.append(
                                (
                                    frame.bssid or "unknown-bssid",
                                    frame.original_length,
                                )
                            )
                        if (
                            frame.is_beacon
                            and frame.channel_definition is None
                            and actual_definition.width is ChannelWidth.MHZ20
                        ):
                            frame = replace(
                                frame,
                                channel_definition=ChannelDefinition(
                                    target_primary_frequency_mhz,
                                    ChannelWidth.MHZ20,
                                    target_primary_frequency_mhz,
                                    primary_channel=frequency_to_channel(
                                        target_primary_frequency_mhz
                                    ),
                                    phy="ht20-capture-inference",
                                    complete=False,
                                    ambiguous=True,
                                    reason=(
                                        "operation fields unavailable; primary "
                                        "inferred from verified HT20 capture"
                                    ),
                                ),
                            )
                        if frame.is_beacon and frame.channel_definition is not None:
                            supported, reason = capabilities.supports(
                                frame.channel_definition
                            )
                            if not supported:
                                frame = replace(
                                    frame,
                                    channel_definition=replace(
                                        frame.channel_definition,
                                        supported=False,
                                        reason=reason,
                                    ),
                                )
                        beacon = frame.beacon_record()
                        if beacon is not None:
                            pending_beacons.append(beacon)
                        analyzer.ingest(frame, publish_snapshot=False)
                        if analyzer.has_ready_stats:
                            completed_batch.extend(
                                analyzer.publish_capture_complete(None)
                            )
                if completed_batch:
                    send(completed_batch)
                elif capture_record_count and time.monotonic() - last_send >= 0.25:
                    # Publish decoder/parser progress even if every row was
                    # rejected or no beacon was heard. This does not finalize
                    # any retry bucket on a wall-clock deadline.
                    send([])
        finally:
            selector.close()
            send_connection.close()  # type: ignore[attr-defined]


def _start_live_aggregation_process(
    stdout: object,
    *,
    field_names: tuple[str, ...],
    band: str,
    target_primary_frequency_mhz: int,
    actual_definition: ChannelDefinition,
    capabilities: RadioCapabilities,
    use_spawn: bool = False,
) -> Optional[tuple[object, multiprocessing.Process]]:
    """Start the Pi live worker, falling back for non-file test streams."""
    try:
        stdout_fd = int(stdout.fileno())  # type: ignore[attr-defined]
        context = multiprocessing.get_context("spawn" if use_spawn else "fork")
    except (AttributeError, OSError, TypeError, ValueError):
        return None
    receive, send = context.Pipe(duplex=False)
    worker = context.Process(
        target=_live_aggregation_worker,
        kwargs={
            "stdout_fd": multiprocessing.reduction.DupFd(stdout_fd) if use_spawn else stdout_fd,
            "send_connection": send,
            "field_names": field_names,
            "band": band,
            "target_primary_frequency_mhz": target_primary_frequency_mhz,
            "actual_definition": actual_definition,
            "capabilities": capabilities,
        },
        name="beacon-live-aggregate",
        daemon=True,
    )
    worker.start()
    send.close()
    return receive, worker


def read_survey_samples(iface: str | CaptureTarget) -> list[SurveySample]:
    command = build_survey_command(iface)
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
        timeout=SURVEY_COMMAND_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise LiveCommandError(
            command=command,
            returncode=result.returncode,
            stderr=(result.stderr or "").strip(),
        )
    return parse_survey_dump(result.stdout)


def read_radio_capabilities(iface: str | CaptureTarget) -> RadioCapabilities:
    target = as_capture_target(iface)
    interface_command = target.command(["iw", "dev", target.interface, "info"])
    result = subprocess.run(
        interface_command,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise LiveCommandError(
            interface_command,
            returncode=result.returncode,
            stderr=(result.stderr or "").strip(),
        )
    match = re.search(r"^\s*wiphy\s+(\d+)\s*$", result.stdout, re.MULTILINE)
    if match is None:
        raise LiveCommandError(interface_command, stderr="iw did not report a wiphy")
    phy_command = target.command(["iw", "phy", f"phy{match.group(1)}", "info"])
    phy_result = subprocess.run(
        phy_command,
        capture_output=True,
        text=True,
        check=False,
    )
    if phy_result.returncode != 0:
        raise LiveCommandError(
            phy_command,
            returncode=phy_result.returncode,
            stderr=(phy_result.stderr or "").strip(),
        )
    return parse_iw_phy_capabilities(phy_result.stdout)


def read_actual_channel_definition(iface: str | CaptureTarget) -> ChannelDefinition:
    target = as_capture_target(iface)
    command = target.command(["iw", "dev", target.interface, "info"])
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise LiveCommandError(
            command,
            returncode=result.returncode,
            stderr=(result.stderr or "").strip(),
        )
    definition = parse_iw_interface_channel(result.stdout)
    if definition is None:
        raise LiveCommandError(command, stderr="iw did not report a channel definition")
    return definition


def explicit_channel_definition(
    *,
    primary_frequency_mhz: int,
    width: ChannelWidth,
    center_frequency1_mhz: Optional[int] = None,
    center_frequency2_mhz: Optional[int] = None,
) -> ChannelDefinition:
    if width is ChannelWidth.MHZ20:
        center_frequency1_mhz = primary_frequency_mhz
    elif center_frequency1_mhz is None:
        raise ValueError(
            f"{width.value} MHz requires --center-frequency1-mhz; "
            "the center cannot be derived from the primary alone"
        )
    if width is ChannelWidth.MHZ80P80 and center_frequency2_mhz is None:
        raise ValueError("80+80 MHz requires --center-frequency2-mhz")
    if width is not ChannelWidth.MHZ80P80 and center_frequency2_mhz is not None:
        raise ValueError("--center-frequency2-mhz is valid only with 80+80 MHz")
    definition = ChannelDefinition(
        primary_frequency_mhz,
        width,
        center_frequency1_mhz,
        center_frequency2_mhz,
        primary_channel=frequency_to_channel(primary_frequency_mhz),
        phy="override",
    )
    if primary_frequency_mhz not in definition.active_20mhz_centers:
        raise ValueError(
            "the explicit center frequency does not contain the selected "
            "primary/control channel"
        )
    return definition


def default_channel_definition(
    *,
    primary_frequency_mhz: int,
    band: str,
) -> ChannelDefinition:
    """Return the fixed WLAN Pi capture width for the selected band."""
    primary_channel = frequency_to_channel(primary_frequency_mhz)
    if band == "2.4":
        return ChannelDefinition(
            primary_frequency_mhz,
            ChannelWidth.MHZ20,
            primary_frequency_mhz,
            primary_channel=primary_channel,
            phy="band-default",
        )

    center_channels = (
        DEFAULT_5_GHZ_80MHZ_CENTER_CHANNELS
        if band == "5"
        else DEFAULT_6_GHZ_80MHZ_CENTER_CHANNELS
        if band == "6"
        else ()
    )
    for center_channel in center_channels:
        center_frequency = channel_to_frequency(center_channel, band)
        if center_frequency is None:
            continue
        definition = ChannelDefinition(
            primary_frequency_mhz,
            ChannelWidth.MHZ80,
            center_frequency,
            primary_channel=primary_channel,
            phy="band-default",
        )
        if primary_frequency_mhz in definition.active_20mhz_centers:
            return definition

    # Edge or nonstandard channels that cannot form a legal 80 MHz block use
    # the only definition that can be derived safely from the primary alone.
    return ChannelDefinition(
        primary_frequency_mhz,
        ChannelWidth.MHZ20,
        primary_frequency_mhz,
        primary_channel=primary_channel,
        phy="band-default-fallback",
        reason="selected primary is not inside a standard 80 MHz block",
    )


def update_fixed_capture_coverage(
    coverage: CoverageDecision,
    *,
    bssid: str,
    advertised: ChannelDefinition,
    actual: ChannelDefinition,
) -> CoverageDecision:
    """Record whether one target-primary BSSID fits the fixed capture width."""
    covered = set(coverage.covered_bssids)
    partial = set(coverage.partial_bssids)
    inferred_ht20 = (
        advertised.phy == "ht20-capture-inference"
        and actual.width is ChannelWidth.MHZ20
        and advertised.primary_frequency_mhz == actual.primary_frequency_mhz
    )
    if not inferred_ht20 and (
        not advertised.complete or advertised.ambiguous
    ):
        # Incomplete operation fields provide no evidence that this fixed
        # capture misses any advertised 20 MHz segment.
        return coverage
    if inferred_ht20 or (
        advertised.complete
        and not advertised.ambiguous
        and actual.contains(advertised)
    ):
        covered.add(bssid)
        partial.discard(bssid)
        status = (
            "complete"
            if coverage.status == "partial" and not partial
            else coverage.status
        )
        warning = None if status == "complete" else coverage.warning
        return CoverageDecision(
            coverage.requested,
            tuple(sorted(covered)),
            tuple(sorted(partial)),
            status,
            warning,
        )

    partial.add(bssid)
    covered.discard(bssid)
    reason = advertised.reason or (
        f"advertised {advertised.width.value} MHz is not fully covered by "
        f"actual {actual.width.value} MHz capture"
    )
    status = "fallback" if coverage.status == "fallback" else "partial"
    return CoverageDecision(
        coverage.requested,
        tuple(sorted(covered)),
        tuple(sorted(partial)),
        status,
        reason,
    )


def prune_fixed_capture_coverage(
    coverage: CoverageDecision,
    *,
    active_bssids: set[str],
    fallback_reason: Optional[str],
    actual_verified: bool,
) -> CoverageDecision:
    """Limit best-effort coverage identity state to currently active BSSIDs."""
    covered = tuple(
        bssid for bssid in coverage.covered_bssids if bssid in active_bssids
    )
    partial = tuple(
        bssid for bssid in coverage.partial_bssids if bssid in active_bssids
    )
    status = (
        "fallback"
        if fallback_reason is not None
        else "unverified"
        if not actual_verified
        else "partial"
        if partial
        else "complete"
    )
    warning = (
        fallback_reason
        if status == "fallback"
        else coverage.warning
        if partial
        else None
    )
    return CoverageDecision(
        coverage.requested,
        tuple(sorted(covered)),
        tuple(sorted(partial)),
        status,
        warning,
    )


def _read_radio_capabilities_safely(iface: str | CaptureTarget) -> RadioCapabilities:
    try:
        return read_radio_capabilities(iface)
    except (LiveCommandError, OSError, ValueError):
        return RadioCapabilities.ht20_only()


def _read_actual_channel_safely(
    iface: str | CaptureTarget,
    requested: ChannelDefinition,
) -> tuple[ChannelDefinition, bool]:
    try:
        return read_actual_channel_definition(iface), True
    except (LiveCommandError, OSError, ValueError):
        return requested, False


def terminate_tshark_process(
    process: subprocess.Popen[bytes],
    *,
    timeout_seconds: float = 3.0,
) -> None:
    if process.poll() is not None:
        return

    process.terminate()
    try:
        process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=timeout_seconds)


def _stop_live_aggregation(connection: object, process: multiprocessing.Process) -> None:
    process.join(timeout=2.0)
    if process.is_alive():
        process.terminate()
        process.join(timeout=1.0)
    connection.close()  # type: ignore[attr-defined]


def run_live(
    *,
    iface: str = "auto",
    netns: Optional[str] = None,
    capture_backend: str | None = None,
    core_diagnostics_path: Optional[Path] = None,
    channel: str = "36",
    frequency_mhz: Optional[int] = None,
    band: Optional[str] = None,
    channel_width: Optional[ChannelWidth] = None,
    center_frequency1_mhz: Optional[int] = None,
    center_frequency2_mhz: Optional[int] = None,
    raw_capture_path: Optional[Path] = None,
    interval_seconds: float = 1.0,
    local_cu: bool = False,
    survey_debug: bool = False,
    stats_csv: Optional[Path] = None,
    beacons_jsonl: Optional[Path] = None,
    lcd_frame: Optional[Path] = None,
    logging_only: bool = False,
    logging_control_path: Optional[Path] = None,
    logging_status_path: Optional[Path] = None,
    initial_logging_enabled: Optional[bool] = None,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
    disk_check_interval_seconds: float = DEFAULT_DISK_CHECK_INTERVAL_SECONDS,
    rotation_interval_seconds: float = DEFAULT_ROTATION_INTERVAL_SECONDS,
    export_directory: Optional[Path] = None,
    initial_export_enabled: bool = False,
    export_limits: ExportLimits = ExportLimits(),
    _dashboard: Optional[LiveDashboard] = None,
) -> int:
    from beacon_live.capture_policy import resolve_capture_backend, validate_core_geometry, core_interface_supported
    capture_backend = resolve_capture_backend(capture_backend)
    export_limits.validate()
    if initial_export_enabled and export_directory is None:
        raise ValueError("Beacon export requires an export directory")
    if export_directory is not None and raw_capture_path is not None:
        raise ValueError("Use raw diagnostic capture or managed beacon export in a session")
    if core_diagnostics_path is not None and capture_backend != "core":
        raise ValueError("Core diagnostics requires the Core backend")
    if capture_backend == "core":
        from beacon_live.core_capture import check_core_dependency
        check_core_dependency()
        if _dashboard is None:
            print("Capture backend: core", file=sys.stderr, flush=True)
    if interval_seconds <= 0:
        raise ValueError("interval_seconds must be greater than zero")
    if logging_only and stats_csv is None and beacons_jsonl is None:
        raise ValueError("logging-only mode requires at least one log format")
    local_cu = local_cu or survey_debug
    resolved_frequency_mhz = resolve_survey_target_frequency_mhz(
        channel,
        frequency_mhz=frequency_mhz,
        band=band,
    )
    resolved_band = band or frequency_to_band(resolved_frequency_mhz)
    if (
        _dashboard is None
        and not logging_only
        and lcd_frame is None
        and should_use_curses()
    ):
        curses_dashboard = CursesDashboard(
            include_local_cu=local_cu,
            band=resolved_band,
            channel=channel,
            frequency_mhz=resolved_frequency_mhz,
        )
        return curses_dashboard.run(
            lambda: run_live(
                iface=iface,
                netns=netns,
                capture_backend=capture_backend,
                core_diagnostics_path=core_diagnostics_path,
                channel=channel,
                frequency_mhz=frequency_mhz,
                band=band,
                channel_width=channel_width,
                center_frequency1_mhz=center_frequency1_mhz,
                center_frequency2_mhz=center_frequency2_mhz,
                raw_capture_path=raw_capture_path,
                interval_seconds=interval_seconds,
                local_cu=local_cu,
                survey_debug=survey_debug,
                stats_csv=stats_csv,
                beacons_jsonl=beacons_jsonl,
                lcd_frame=lcd_frame,
                logging_only=logging_only,
                logging_control_path=logging_control_path,
                logging_status_path=logging_status_path,
                initial_logging_enabled=initial_logging_enabled,
                min_free_bytes=min_free_bytes,
                disk_check_interval_seconds=disk_check_interval_seconds,
                rotation_interval_seconds=rotation_interval_seconds,
                export_directory=export_directory,
                initial_export_enabled=initial_export_enabled,
                export_limits=export_limits,
                _dashboard=curses_dashboard,
            )
        )
    target_frequency_mhz = resolved_frequency_mhz if local_cu else None
    if resolved_frequency_mhz is None:
        raise ValueError(
            "the selected primary channel is ambiguous; provide --band or "
            "--frequency-mhz"
        )
    if resolved_band is None:
        raise ValueError(
            f"frequency {resolved_frequency_mhz} MHz is outside the supported "
            "2.4, 5, and 6 GHz channel ranges"
        )
    auto_channel_width = channel_width is None
    requested_definition = (
        default_channel_definition(
            primary_frequency_mhz=resolved_frequency_mhz,
            band=resolved_band,
        )
        if auto_channel_width
        else explicit_channel_definition(
            primary_frequency_mhz=resolved_frequency_mhz,
            width=channel_width,
            center_frequency1_mhz=center_frequency1_mhz,
            center_frequency2_mhz=center_frequency2_mhz,
        )
    )
    if capture_backend == "core":
        if iface != "auto" and not core_interface_supported(iface):
            raise ValueError("Core capture requires an existing wlanpiN monitor interface")
        validate_core_geometry(requested_definition.primary_frequency_mhz, requested_definition.width.value,
            requested_definition.center_frequency1_mhz, requested_definition.center_frequency2_mhz,
            requested_definition.puncturing_bitmap)
    # Publish the initial UI before capability discovery and interface tuning,
    # which can involve several hardware subprocess calls on a Raspberry Pi.
    # This is a presentation-only startup frame; capture and analysis still
    # begin exactly once below.
    analyzer = Analyzer(
        target_primary_frequency_mhz=resolved_frequency_mhz,
        channel_definition_max_age_seconds=CHANNEL_DEFINITION_MAX_AGE_SECONDS,
        streaming=True,
    )
    dashboard: LiveDashboard
    if _dashboard is not None:
        dashboard = _dashboard
    elif logging_only:
        dashboard = NullDashboard()
    elif lcd_frame is not None:
        dashboard = LcdDashboard(
            lcd_frame,
            band=resolved_band,
            channel=channel,
            frequency_mhz=resolved_frequency_mhz,
        )
    else:
        dashboard = TerminalDashboard(
            include_local_cu=local_cu,
            band=resolved_band,
            channel=channel,
            frequency_mhz=resolved_frequency_mhz,
        )
    _set_dashboard_collecting(dashboard, True)
    dashboard.refresh(analyzer.snapshot)

    # Inspect the installed decoder before acquiring or modifying any radio.
    tshark_available_fields = available_tshark_fields()
    tshark_fields = select_tshark_frame_fields(
        tshark_available_fields,
        include_diagnostics=raw_capture_path is not None,
    )

    if iface == "auto":
        if capture_backend == "core":
            from beacon_live.core_capture import discover_core_target
            target = discover_core_target(resolved_frequency_mhz, namespace=netns)
        else:
            target = discover_capture_target(resolved_frequency_mhz, namespace=netns)
        iface, netns = target.interface, target.namespace
        print(f"Capture interface: {target.label}", file=sys.stderr, flush=True)
    else:
        target = CaptureTarget(iface, netns)
        if netns is not None:
            print(f"Capture interface: {target.label}", file=sys.stderr, flush=True)
    hardware_iface = target if netns is not None else iface
    target_setter = getattr(dashboard, "set_capture_target", None)
    if callable(target_setter):
        target_setter(target)
    from beacon_live.core_diagnostics import CoreDiagnostics
    with (
        CoreDiagnostics(core_diagnostics_path) as core_diagnostics,
        RadioSession(target, tune_builder=build_definition_tune_command,
                     require_idle_before_restore=capture_backend == "core") as radio,
        ExitStack() as aggregation_resources,
        ExitStack() as capture_resources,
    ):
        exporter = None
        if export_directory is not None:
            exporter = BeaconExport(export_directory, limits=export_limits, enabled=initial_export_enabled)
            capture_resources.callback(exporter.close)
        core_diagnostics.bind_radio(radio)
        capabilities = _read_radio_capabilities_safely(hardware_iface)
        if capabilities.source_complete and not capabilities.supports_monitor:
            raise ValueError(f"Capture interface {target.label} does not support monitor mode")
        supported, unsupported_reason = capabilities.supports(requested_definition)
        initial_definition = requested_definition
        fallback_reason: Optional[str] = None
        if (
            auto_channel_width
            and resolved_band in {"5", "6"}
            and requested_definition.width is ChannelWidth.MHZ20
        ):
            fallback_reason = requested_definition.reason
            print(
                "Warning: the selected primary is not inside a standard 80 MHz "
                "block; using 20 MHz capture.",
                file=sys.stderr,
                flush=True,
            )
        if not supported:
            if not auto_channel_width:
                raise ValueError(
                    "explicit capture definition is unsupported: "
                    f"{unsupported_reason}"
                )
            initial_definition = ChannelDefinition(
                resolved_frequency_mhz,
                ChannelWidth.MHZ20,
                resolved_frequency_mhz,
                primary_channel=frequency_to_channel(resolved_frequency_mhz),
                phy="fallback",
            )
            fallback_reason = unsupported_reason
            print(
                "Warning: requested capture definition is unsupported "
                f"({unsupported_reason}); falling back to HT20 partial coverage.",
                file=sys.stderr,
                flush=True,
            )
        if capture_backend == "core":
            from beacon_live.core_capture import CoreRequest, validate_core_request
            if not capabilities.source_complete or radio.original_mode != "monitor":
                raise ValueError("Core prototype requires a verified existing monitor interface")
            validate_core_request(CoreRequest(target, initial_definition))
            if raw_capture_path is not None:
                raw_capture_path.parent.mkdir(parents=True, exist_ok=True)
            process = start_core_capture_process(
                target, initial_definition, field_names=tshark_fields,
                raw_capture_path=raw_capture_path,
                **({"exporter": exporter} if exporter is not None else {}),
            )
            capture_resources.callback(process.close)
            core_diagnostics.update(process, force=True)
            # Authenticate and compare Core's source inventory before pausing
            # siblings. Core still does not expose an atomic whole-phy lease.
            process.wait_phase("ready")
            radio.prepare()
            run_checked_command(target.command(["ip", "link", "set", iface, "up"]))
            process.start_capture()
            core_diagnostics.update(process, force=True)
        else:
            radio.prepare()
            try:
                configure_monitor_interface(
                    hardware_iface,
                    channel,
                    frequency_mhz=frequency_mhz,
                    band=band,
                    channel_definition=initial_definition,
                    already_monitor=radio.original_mode == "monitor",
                )
            except LiveCommandError as exc:
                if not auto_channel_width or initial_definition.width is ChannelWidth.MHZ20:
                    raise
                fallback_reason = str(exc)
                initial_definition = ChannelDefinition(
                    resolved_frequency_mhz,
                    ChannelWidth.MHZ20,
                    resolved_frequency_mhz,
                    primary_channel=frequency_to_channel(resolved_frequency_mhz),
                    phy="tune-fallback",
                )
                print(
                    "Warning: default 80 MHz capture could not be configured "
                    f"({exc}); retrying once at 20 MHz.",
                    file=sys.stderr,
                    flush=True,
                )
                configure_monitor_interface(
                    hardware_iface,
                    channel,
                    frequency_mhz=frequency_mhz,
                    band=band,
                    channel_definition=initial_definition,
                    already_monitor=radio.original_mode == "monitor",
                )
        actual_definition = getattr(process, "actual_definition", None) if capture_backend == "core" else None
        if actual_definition is None:
            actual_definition, actual_verified = _read_actual_channel_safely(hardware_iface, initial_definition)
        else:
            actual_verified = True
        if capture_backend == "core" and (
            not actual_verified or not actual_definition.same_tuning(initial_definition)
        ):
            raise ValueError(
                "Core capture actual tuning could not be verified against the request; capture stopped"
            )
        if not actual_verified and capabilities.source_complete:
            print(
                "Warning: iw could not verify the actual capture width; "
                f"requested {initial_definition.label}.",
                file=sys.stderr,
                flush=True,
            )
        elif not actual_definition.same_tuning(initial_definition):
            fallback_reason = (
                f"iw reported {actual_definition.label} after requesting "
                f"{initial_definition.label}"
            )
            print(
                "Warning: actual capture definition differs from the request: "
                f"requested {initial_definition.label}; actual {actual_definition.label}.",
                file=sys.stderr,
                flush=True,
            )
        coverage_decision = CoverageDecision(
            requested_definition,
            (),
            (),
            (
                "fallback"
                if fallback_reason is not None
                else "unverified"
                if not actual_verified
                else "complete"
            ),
            fallback_reason,
        )
        _set_dashboard_capture_width(
            dashboard,
            actual_definition.width.value,
        )
        definition_setter = getattr(dashboard, "set_capture_definition", None)
        if callable(definition_setter):
            definition_setter(actual_definition, verified=actual_verified)
        logging_service: Optional[LoggingService] = None
        if stats_csv is not None or beacons_jsonl is not None:
            first_log_path = stats_csv if stats_csv is not None else beacons_jsonl
            assert first_log_path is not None
            log_dir = first_log_path.parent
            logging_service = LoggingService(
                metadata=LogMetadata(
                    interface=iface,
                    network_namespace=netns,
                    channel=channel,
                    frequency_mhz=resolved_frequency_mhz,
                    band=resolved_band,
                    capture_width_mode=(
                        "band-default" if auto_channel_width else "explicit"
                    ),
                ).with_channel_definition(
                    requested=requested_definition,
                    actual=actual_definition,
                    verified=actual_verified,
                    coverage_status=coverage_decision.status,
                ),
                log_dir=log_dir,
                write_stats_csv=stats_csv is not None,
                write_beacons_jsonl=beacons_jsonl is not None,
                initial_paths=(
                    None
                    if initial_logging_enabled is False
                    else LiveLogPaths(stats_csv, beacons_jsonl)
                ),
                min_free_bytes=min_free_bytes,
                disk_check_interval_seconds=disk_check_interval_seconds,
                rotation_interval_seconds=rotation_interval_seconds,
                monotonic=time.monotonic,
            )
        if (
            auto_channel_width
            and tshark_available_fields
            and not any(
                field in tshark_fields
                for field in _primary_scope_field_names(resolved_band)
            )
            and actual_definition.width is not ChannelWidth.MHZ20
        ):
            print(
                "Warning: installed TShark exposes no supported primary-channel "
                "or radio-frequency fields; retry metrics cannot safely associate "
                "BSSIDs with the selected primary inside this bonded capture.",
                file=sys.stderr,
                flush=True,
            )
        if raw_capture_path is not None:
            raw_capture_path.parent.mkdir(parents=True, exist_ok=True)
        if capture_backend == "direct":
            if exporter is not None:
                from beacon_live.packet_source import DirectCaptureProcess
                process = DirectCaptureProcess(hardware_iface, field_names=tshark_fields, exporter=exporter)
                capture_resources.callback(process.close)
            else:
                process = start_tshark_process(hardware_iface, field_names=tshark_fields, raw_capture_path=raw_capture_path)
                capture_resources.callback(terminate_tshark_process, process)
        aggregation_connection: Optional[object] = None
        aggregation_process: Optional[multiprocessing.Process] = None
        if process.stdout is not None:
            aggregation = _start_live_aggregation_process(
                process.stdout,
                field_names=tshark_fields,
                band=resolved_band,
                target_primary_frequency_mhz=resolved_frequency_mhz,
                actual_definition=actual_definition,
                capabilities=capabilities,
                **({"use_spawn": True} if exporter is not None or capture_backend == "core" else {}),
            )
            if aggregation is not None:
                aggregation_connection, aggregation_process = aggregation
                aggregation_resources.callback(
                    _stop_live_aggregation, aggregation_connection, aggregation_process,
                )
        stderr_collector: Optional[BoundedStderrCollector] = None
        if process.stderr is not None:
            stderr_collector = BoundedStderrCollector(process.stderr)
            stderr_collector.start()
        tshark_stderr_text = ""
        selector = selectors.DefaultSelector()
        startup_filter = LiveStartupFilter()
        warned_truncated_beacons: set[str] = set()
        warned_partial_bssids: set[str] = set()
        bssid_last_seen: dict[str, float] = {}
        last_bssid_prune_second: Optional[int] = None
        capture_record_count = 0
        normalized_frame_count = 0
        malformed_capture_record_count = 0
        bad_fcs_frame_count = 0
        latest_capture_timestamp = None
        worker_snapshot = analyzer.snapshot
        worker_exhausted = False
        worker_failed = False
        local_cu_by_second: dict[int, Optional[float]] = {}

        def publish_health():
            setter = getattr(dashboard, "set_capture_health", None)
            if callable(setter):
                setter(CaptureHealth(
                    capture_record_count, normalized_frame_count,
                    malformed_capture_record_count, bad_fcs_frame_count,
                    latest_capture_timestamp,
                    bool({"radiotap.flags.badfcs", "wlan.fcs.status"} & set(tshark_fields)),
                ))

        initial_logging_requested = (
            logging_service is not None
            if initial_logging_enabled is None
            else initial_logging_enabled and logging_service is not None
        )
        if logging_control_path is not None:
            requested = _read_logging_control(logging_control_path)
            if requested is not None:
                initial_logging_requested = requested

        survey_executor = (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="beacon-live-survey")
            if local_cu
            else None
        )
        survey_future: Optional[Future[Optional[list[SurveySample]]]] = (
            survey_executor.submit(_read_survey_samples_safely, hardware_iface)
            if survey_executor is not None
            else None
        )
        previous_survey_samples: Optional[list[SurveySample]] = None
        latest_local_cu_percent: Optional[float] = None
        next_survey_poll = time.monotonic() + interval_seconds
        next_logging_control_poll = time.monotonic()
        next_display_refresh = time.monotonic() + interval_seconds
        dashboard_poll_interval = getattr(dashboard, "poll_interval_seconds", None)
        if not (
            isinstance(dashboard_poll_interval, (int, float))
            and dashboard_poll_interval > 0
        ):
            dashboard_poll_interval = None
        next_dashboard_poll = next_logging_control_poll
        next_export_publication = next_logging_control_poll
        last_export_error = None
        survey_warning_printed = False
        low_disk_latched = False

        try:
            if logging_service is not None and initial_logging_requested:
                if logging_service.start():
                    status_rendered = _set_dashboard_logging_status(
                        dashboard,
                        active=True,
                        paths=logging_service.current_paths,
                    )
                    if not status_rendered:
                        _print_logging_started(logging_service)
            if process.stdout is None:
                raise LiveCommandError(build_tshark_command(hardware_iface), stderr="missing stdout")
            capture_started = getattr(dashboard, "set_capture_started", None)
            if callable(capture_started):
                capture_started()
            line_reader = (
                None
                if aggregation_connection is not None
                else TsharkLineReader(process.stdout)
            )
            selector.register(
                aggregation_connection
                if aggregation_connection is not None
                else process.stdout,
                selectors.EVENT_READ,
            )

            while True:
                capture_exhausted = (
                    worker_exhausted
                    if aggregation_connection is not None
                    else bool(line_reader is not None and line_reader.exhausted)
                )
                if capture_exhausted:
                    if aggregation_connection is not None:
                        visible_stats = []
                        final_snapshot = worker_snapshot
                    else:
                        completed_stats = analyzer.publish_capture_complete(
                            latest_local_cu_percent,
                            capture_ended=True,
                        )
                        visible_stats = startup_filter.filter(completed_stats)
                        final_snapshot = analyzer.snapshot
                    if visible_stats:
                        _set_dashboard_collecting(dashboard, False)
                    _publish_live_stats(
                        visible_stats,
                        dashboard=dashboard,
                        stats_writer=(
                            logging_service.write_stats
                            if logging_service is not None
                            else _discard_stats
                        ),
                    )
                    # EOF is a terminal publication, not a capture-driven live
                    # repaint.  It makes finite smoke/replay streams observable.
                    dashboard.refresh(
                        _wall_clock_snapshot(final_snapshot, time.time())
                    )
                    if stderr_collector is not None:
                        tshark_stderr_text = stderr_collector.finish(
                            timeout_seconds=0.2
                        )
                    if worker_failed:
                        print(
                            "capture aggregation worker exited unexpectedly",
                            file=sys.stderr,
                            flush=True,
                        )
                        return 1
                    return _handle_tshark_exit(
                        process,
                        tshark_stderr=tshark_stderr_text,
                    )
                loop_now = time.monotonic()
                if exporter is not None and loop_now >= next_export_publication:
                    last_export_error = _publish_beacon_export(dashboard, exporter, last_export_error)
                    next_export_publication = loop_now + 0.1
                if dashboard_poll_interval is None:
                    if _dashboard_requests_exit(dashboard):
                        raise KeyboardInterrupt
                elif loop_now >= next_dashboard_poll:
                    if _dashboard_requests_exit(dashboard):
                        raise KeyboardInterrupt
                    next_dashboard_poll = _advance_interval_deadline(
                        next_dashboard_poll,
                        dashboard_poll_interval,
                        loop_now,
                    )
                timeout_deadlines = []
                if local_cu:
                    timeout_deadlines.append(
                        next_survey_poll
                        if survey_future is None or loop_now < next_survey_poll
                        else loop_now + min(0.05, interval_seconds)
                    )
                if logging_control_path is not None:
                    timeout_deadlines.append(next_logging_control_poll)
                if logging_service is not None:
                    maintenance_wait = logging_service.seconds_until_maintenance(
                        now=loop_now
                    )
                    if maintenance_wait is not None:
                        timeout_deadlines.append(loop_now + maintenance_wait)
                if dashboard_poll_interval is not None:
                    timeout_deadlines.append(next_dashboard_poll)
                timeout_deadlines.append(next_display_refresh)
                timeout = (
                    max(0.0, min(timeout_deadlines) - loop_now)
                    if timeout_deadlines
                    else None
                )
                events = (
                    [
                        (None, None)
                        for _ in range(
                            min(
                                line_reader.queued_line_count,
                                TSHARK_PROCESS_BATCH_ROWS,
                            )
                        )
                    ]
                    if line_reader is not None and line_reader.has_line
                    else selector.select(timeout)
                )
                for key, _ in events:
                    if aggregation_connection is not None:
                        # Bound each drain turn so a worker catching up through
                        # old completed seconds cannot monopolize the GUI loop.
                        for _message_index in range(32):
                            if not aggregation_connection.poll():  # type: ignore[attr-defined]
                                break
                            try:
                                message = aggregation_connection.recv()  # type: ignore[attr-defined]
                            except EOFError:
                                worker_exhausted = True
                                worker_failed = True
                                break
                            assert isinstance(message, LiveAggregationMessage)
                            capture_record_count = message.capture_record_count
                            normalized_frame_count = message.normalized_frame_count
                            malformed_capture_record_count = (
                                message.malformed_capture_record_count
                            )
                            bad_fcs_frame_count = message.bad_fcs_frame_count
                            latest_capture_timestamp = message.latest_capture_timestamp
                            patched_stats: list[SecondStats] = []
                            for stats in message.stats:
                                patched = replace(
                                    stats,
                                    local_cu_percent=latest_local_cu_percent,
                                )
                                local_cu_by_second[patched.second] = (
                                    latest_local_cu_percent
                                )
                                patched_stats.append(patched)
                            if patched_stats:
                                _set_dashboard_collecting(dashboard, False)
                                _publish_live_stats(
                                    patched_stats,
                                    dashboard=dashboard,
                                    stats_writer=(
                                        logging_service.write_stats
                                        if logging_service is not None
                                        else _discard_stats
                                    ),
                                )
                            patched_history = tuple(
                                replace(
                                    row,
                                    local_cu_percent=local_cu_by_second.get(
                                        row.second,
                                        row.local_cu_percent,
                                    ),
                                )
                                for row in message.snapshot.history
                            )
                            patched_current = message.snapshot.current
                            if patched_history:
                                patched_current = patched_history[-1]
                            worker_snapshot = replace(
                                message.snapshot,
                                history=patched_history,
                                current=patched_current,
                            )
                            for warning_key, original_length in message.truncated_beacons:
                                if warning_key in warned_truncated_beacons:
                                    continue
                                warning = (
                                    f"Beacon {warning_key} is {original_length} bytes "
                                    f"and exceeds the {LIVE_SNAPSHOT_LENGTH}-byte live "
                                    "snapshot; late information elements may be "
                                    "unavailable. Use --raw-pcapng for full packets."
                                )
                                if not _set_dashboard_notice(dashboard, warning):
                                    print(f"Warning: {warning}", file=sys.stderr, flush=True)
                                warned_truncated_beacons.add(warning_key)
                            for beacon in message.beacons:
                                bssid_last_seen[beacon.bssid] = beacon.timestamp
                                beacon_second = int(beacon.timestamp)
                                if beacon_second != last_bssid_prune_second:
                                    cutoff = beacon.timestamp - analyzer.window_seconds
                                    bssid_last_seen = {
                                        bssid: timestamp
                                        for bssid, timestamp in bssid_last_seen.items()
                                        if timestamp >= cutoff
                                    }
                                    active_bssids = set(bssid_last_seen)
                                    warned_truncated_beacons.intersection_update(
                                        active_bssids
                                    )
                                    warned_partial_bssids.intersection_update(
                                        active_bssids
                                    )
                                    pruned_coverage = prune_fixed_capture_coverage(
                                        coverage_decision,
                                        active_bssids=active_bssids,
                                        fallback_reason=fallback_reason,
                                        actual_verified=actual_verified,
                                    )
                                    if pruned_coverage != coverage_decision:
                                        coverage_decision = pruned_coverage
                                        if logging_service is not None:
                                            logging_service.update_channel_definition(
                                                requested=coverage_decision.requested,
                                                actual=actual_definition,
                                                verified=actual_verified,
                                                coverage_status=coverage_decision.status,
                                            )
                                    last_bssid_prune_second = beacon_second
                                if logging_service is not None:
                                    logging_service.write_beacon(beacon)
                                if (
                                    beacon.channel_definition is not None
                                    and beacon.channel_definition.primary_frequency_mhz
                                    == resolved_frequency_mhz
                                ):
                                    updated_coverage = update_fixed_capture_coverage(
                                        coverage_decision,
                                        bssid=beacon.bssid,
                                        advertised=beacon.channel_definition,
                                        actual=actual_definition,
                                    )
                                    if (
                                        beacon.bssid in updated_coverage.partial_bssids
                                        and beacon.bssid not in warned_partial_bssids
                                    ):
                                        warning = (
                                            "Fixed capture has partial coverage for "
                                            f"{beacon.bssid}: {updated_coverage.warning}."
                                        )
                                        if not _set_dashboard_notice(dashboard, warning):
                                            print(
                                                f"Warning: {warning}",
                                                file=sys.stderr,
                                                flush=True,
                                            )
                                        warned_partial_bssids.add(beacon.bssid)
                                    if updated_coverage != coverage_decision:
                                        coverage_decision = updated_coverage
                                        if logging_service is not None:
                                            logging_service.update_channel_definition(
                                                requested=coverage_decision.requested,
                                                actual=actual_definition,
                                                verified=actual_verified,
                                                coverage_status=coverage_decision.status,
                                            )
                            if message.eof:
                                worker_exhausted = True
                                break
                        continue
                    assert line_reader is not None
                    if key is not None:
                        line_reader.read_ready()
                    line = line_reader.pop_line()
                    if line is None:
                        continue
                    capture_record_count += 1
                    frames = parse_tshark_live_record(
                        line,
                        field_names=tshark_fields,
                        band=resolved_band,
                        ssid_encoding="hex",
                    )
                    if not frames:
                        malformed_capture_record_count += 1
                    normalized_frame_count += len(frames)
                    for parsed_frame in frames:
                        frame = parsed_frame
                        bad_fcs_frame_count += frame.has_bad_fcs
                        latest_capture_timestamp = max(latest_capture_timestamp or frame.timestamp, frame.timestamp)
                        first_live_frame = startup_filter.observe(frame.timestamp)
                        if first_live_frame:
                            analyzer.set_history_start_second(int(frame.timestamp) + 1)
                        if (
                            frame.is_beacon
                            and frame.original_length is not None
                            and frame.captured_length is not None
                            and frame.original_length > frame.captured_length
                        ):
                            warning_key = frame.bssid or "unknown-bssid"
                            if warning_key not in warned_truncated_beacons:
                                message = (
                                    f"Beacon {warning_key} is "
                                    f"{frame.original_length} bytes and exceeds the "
                                    f"{LIVE_SNAPSHOT_LENGTH}-byte live snapshot; "
                                    "late information elements may be unavailable. "
                                    "Use --raw-pcapng for full packets."
                                )
                                if not _set_dashboard_notice(dashboard, message):
                                    print(
                                        f"Warning: {message}",
                                        file=sys.stderr,
                                        flush=True,
                                    )
                                warned_truncated_beacons.add(warning_key)
                        if (
                            frame.is_beacon
                            and frame.channel_definition is None
                            and actual_definition.width is ChannelWidth.MHZ20
                        ):
                            # A beacon decoded while physically restricted to the
                            # selected 20 MHz control channel is safe to associate
                            # with that primary, but its advertised width remains
                            # explicitly unknown/incomplete.
                            frame = replace(
                                frame,
                                channel_definition=ChannelDefinition(
                                    resolved_frequency_mhz,
                                    ChannelWidth.MHZ20,
                                    resolved_frequency_mhz,
                                    primary_channel=frequency_to_channel(
                                        resolved_frequency_mhz
                                    ),
                                    phy="ht20-capture-inference",
                                    complete=False,
                                    ambiguous=True,
                                    reason=(
                                        "operation fields unavailable; primary "
                                        "inferred from verified HT20 capture"
                                    ),
                                ),
                            )
                        if frame.is_beacon and frame.channel_definition is not None:
                            definition_supported, definition_reason = (
                                capabilities.supports(frame.channel_definition)
                            )
                            if not definition_supported:
                                frame = replace(
                                    frame,
                                    channel_definition=replace(
                                        frame.channel_definition,
                                        supported=False,
                                        reason=definition_reason,
                                    ),
                                )
                        beacon = frame.beacon_record()
                        if beacon is not None:
                            bssid_last_seen[beacon.bssid] = beacon.timestamp
                            beacon_second = int(beacon.timestamp)
                            if beacon_second != last_bssid_prune_second:
                                cutoff = beacon.timestamp - analyzer.window_seconds
                                bssid_last_seen = {
                                    bssid: timestamp
                                    for bssid, timestamp in bssid_last_seen.items()
                                    if timestamp >= cutoff
                                }
                                active_bssids = set(bssid_last_seen)
                                warned_truncated_beacons.intersection_update(
                                    active_bssids
                                )
                                warned_partial_bssids.intersection_update(
                                    active_bssids
                                )
                                pruned_coverage = prune_fixed_capture_coverage(
                                    coverage_decision,
                                    active_bssids=active_bssids,
                                    fallback_reason=fallback_reason,
                                    actual_verified=actual_verified,
                                )
                                if pruned_coverage != coverage_decision:
                                    coverage_decision = pruned_coverage
                                    if logging_service is not None:
                                        logging_service.update_channel_definition(
                                            requested=coverage_decision.requested,
                                            actual=actual_definition,
                                            verified=actual_verified,
                                            coverage_status=coverage_decision.status,
                                        )
                                last_bssid_prune_second = beacon_second
                        if (
                            beacon is not None
                            and beacon.channel_definition is not None
                            and beacon.channel_definition.primary_frequency_mhz
                            == resolved_frequency_mhz
                        ):
                            updated_coverage = update_fixed_capture_coverage(
                                coverage_decision,
                                bssid=beacon.bssid,
                                advertised=beacon.channel_definition,
                                actual=actual_definition,
                            )
                            if (
                                beacon.bssid in updated_coverage.partial_bssids
                                and beacon.bssid not in warned_partial_bssids
                            ):
                                message = (
                                    "Fixed capture has partial coverage "
                                    f"for {beacon.bssid}: "
                                    f"{updated_coverage.warning}."
                                )
                                if not _set_dashboard_notice(dashboard, message):
                                    print(
                                        f"Warning: {message}",
                                        file=sys.stderr,
                                        flush=True,
                                    )
                                warned_partial_bssids.add(beacon.bssid)
                            if updated_coverage != coverage_decision:
                                coverage_decision = updated_coverage
                                if logging_service is not None:
                                    logging_service.update_channel_definition(
                                        requested=coverage_decision.requested,
                                        actual=actual_definition,
                                        verified=actual_verified,
                                        coverage_status=coverage_decision.status,
                                    )
                        if beacon is not None and logging_service is not None:
                            logging_service.write_beacon(beacon)
                        # Defer frame-level snapshots. The capture-watermark call
                        # below publishes only after this frame passes a second
                        # boundary plus beacon-delay grace, avoiding a rebuild for
                        # every busy-channel row.
                        analyzer.ingest(frame, publish_snapshot=False)
                        if analyzer.has_ready_stats:
                            completed_stats = analyzer.publish_capture_complete(
                                latest_local_cu_percent,
                            )
                            visible_stats = startup_filter.filter(completed_stats)
                            if visible_stats:
                                _set_dashboard_collecting(dashboard, False)
                            _publish_live_stats(
                                visible_stats,
                                dashboard=dashboard,
                                stats_writer=(
                                    logging_service.write_stats
                                    if logging_service is not None
                                    else _discard_stats
                                ),
                            )

                if (
                    worker_exhausted
                    if aggregation_connection is not None
                    else bool(line_reader is not None and line_reader.exhausted)
                ):
                    continue

                current = time.monotonic()
                if capture_backend == "core":
                    process.poll()  # Drain transport status even when no decoder rows arrive.
                    core_diagnostics.update(process, records=capture_record_count,
                        frames=normalized_frame_count, malformed=malformed_capture_record_count)
                    if process.capture_error:
                        raise LiveCommandError(build_tshark_stream_command(field_names=tshark_fields),
                                               stderr=process.capture_error)
                if current >= next_display_refresh:
                    publish_health()
                    # Paint on one hard wall-clock cadence. Capture publications
                    # only update shared state and logs; they never trigger a
                    # second dashboard refresh between these deadlines.
                    if aggregation_connection is None:
                        analyzer.refresh_current(latest_local_cu_percent)
                        display_snapshot = analyzer.snapshot
                    else:
                        display_snapshot = worker_snapshot
                    dashboard.refresh(
                        _wall_clock_snapshot(display_snapshot, time.time())
                    )
                    next_display_refresh = _advance_interval_deadline(
                        next_display_refresh,
                        interval_seconds,
                        current,
                    )
                if (
                    logging_control_path is not None
                    and current >= next_logging_control_poll
                ):
                    requested = _read_logging_control(logging_control_path)
                    if exporter is not None:
                        export_requested = _read_export_control(logging_control_path)
                        if export_requested is not None:
                            exporter.set_enabled(export_requested)
                    if requested is False:
                        low_disk_latched = False
                    if logging_service is not None and requested is not None:
                        if requested and not logging_service.active and not low_disk_latched:
                            if logging_service.start():
                                status_rendered = _set_dashboard_logging_status(
                                    dashboard,
                                    active=True,
                                    paths=logging_service.current_paths,
                                )
                                if not status_rendered:
                                    _print_logging_started(logging_service)
                        elif not requested and logging_service.active:
                            logging_service.stop()
                            status_rendered = _set_dashboard_logging_status(
                                dashboard,
                                active=False,
                                paths=logging_service.current_paths,
                                message="Logging stopped",
                            )
                            if not status_rendered:
                                print("Logging stopped.", file=sys.stderr, flush=True)
                            if logging_only:
                                return 0
                    next_logging_control_poll = _advance_interval_deadline(
                        next_logging_control_poll,
                        LOGGING_CONTROL_POLL_SECONDS,
                        current,
                    )

                if logging_service is not None:
                    logging_event = logging_service.maintain(now=current)
                    if logging_event is LoggingEvent.LOW_DISK_STOP:
                        low_disk_latched = True
                        status_rendered = _set_dashboard_logging_status(
                            dashboard,
                            active=False,
                            paths=logging_service.current_paths,
                            message="Logging stopped: low disk space",
                        )
                        if logging_status_path is not None:
                            _write_logging_status(
                                logging_status_path,
                                reason="disk_space_nearly_full",
                            )
                        if not status_rendered:
                            print(
                                "Logging stopped: free disk space is below the safety "
                                "threshold.",
                                file=sys.stderr,
                                flush=True,
                            )
                        if logging_only:
                            return 0
                    elif logging_event is LoggingEvent.ROTATED:
                        status_rendered = _set_dashboard_logging_status(
                            dashboard,
                            active=True,
                            paths=logging_service.current_paths,
                        )
                        if not status_rendered:
                            _print_logging_started(
                                logging_service,
                                prefix="Log rollover",
                            )
                    elif logging_event is LoggingEvent.SAMPLED:
                        message = (
                            "Logging storage is behind; log records are "
                            "being sampled to keep capture and display responsive "
                            f"({logging_service.sampled_record_count} skipped)."
                        )
                        if not _set_dashboard_notice(dashboard, message):
                            print(f"Warning: {message}", file=sys.stderr, flush=True)

                if logging_service is not None:
                    _publish_closed_logs(dashboard, logging_service)

                if survey_future is not None and survey_future.done():
                    try:
                        current_survey_samples = survey_future.result()
                    except Exception:
                        current_survey_samples = None
                    survey_future = None
                    if local_cu:
                        if current_survey_samples is None:
                            if not survey_warning_printed:
                                print(
                                    "Warning: survey counters unavailable; "
                                    "local CU marked unavailable",
                                    file=sys.stderr,
                                    flush=True,
                                )
                                survey_warning_printed = True
                            latest_local_cu_percent = None
                        else:
                            if previous_survey_samples is not None:
                                survey_cu_result = compute_local_cu_result_from_samples(
                                    previous_survey_samples,
                                    current_survey_samples,
                                    target_frequency_mhz=target_frequency_mhz,
                                )
                                latest_local_cu_percent = (
                                    survey_cu_result.local_cu_percent
                                )
                                if survey_debug:
                                    print(
                                        _format_survey_debug_line(survey_cu_result),
                                        file=sys.stderr,
                                        flush=True,
                                    )
                                elif (
                                    latest_local_cu_percent is None
                                    and not survey_warning_printed
                                ):
                                    print(
                                        _format_survey_unavailable_warning(
                                            survey_cu_result
                                        ),
                                        file=sys.stderr,
                                        flush=True,
                                    )
                                    survey_warning_printed = True
                            previous_survey_samples = current_survey_samples

                if local_cu and current >= next_survey_poll and survey_future is None:
                    assert survey_executor is not None
                    survey_future = survey_executor.submit(
                        _read_survey_samples_safely,
                        hardware_iface,
                    )
                    next_survey_poll = _advance_interval_deadline(
                        next_survey_poll,
                        interval_seconds,
                        current,
                    )
        except KeyboardInterrupt:
            print("\nStopping live capture...", file=sys.stderr, flush=True)
            if aggregation_connection is None:
                pending_stats = analyzer.flush()
                visible_stats = startup_filter.filter(pending_stats)
            else:
                visible_stats = []
            if visible_stats:
                _set_dashboard_collecting(dashboard, False)
            _publish_live_stats(
                visible_stats,
                dashboard=dashboard,
                stats_writer=(
                    logging_service.write_stats
                    if logging_service is not None
                    else _discard_stats
                ),
            )
            final_publisher = getattr(dashboard, "publish_final_snapshot", None)
            if callable(final_publisher):
                final_publisher(_wall_clock_snapshot(
                    analyzer.snapshot if aggregation_connection is None else worker_snapshot,
                    time.time(),
                ))
            return 0
        finally:
            if survey_executor is not None:
                survey_executor.shutdown(wait=True, cancel_futures=True)
            publish_health()
            if logging_service is not None:
                logging_service.stop()
                _publish_closed_logs(dashboard, logging_service)
            selector.close()
            capture_resources.close()
            if exporter is not None:
                _publish_beacon_export(dashboard, exporter, last_export_error)
            if capture_backend == "core":
                core_diagnostics.update(process, records=capture_record_count,
                    frames=normalized_frame_count, malformed=malformed_capture_record_count, force=True)
            aggregation_resources.close()
            if stderr_collector is not None:
                tshark_stderr_text = stderr_collector.finish()
            if raw_capture_path is not None:
                _write_raw_capture_metadata(
                    raw_capture_path,
                    interface=iface,
                    network_namespace=netns,
                    selected_channel=channel,
                    requested=coverage_decision.requested,
                    actual=actual_definition,
                    actual_verified=actual_verified,
                    coverage=coverage_decision,
                    tshark_fields=tshark_fields,
                    capture_record_count=capture_record_count,
                    normalized_frame_count=normalized_frame_count,
                    malformed_capture_record_count=malformed_capture_record_count,
                    tshark_stderr=tshark_stderr_text,
                    capture_details=(
                        {"capture_backend": "core", "core_role": "owner",
                         "core_session_id": process.session_id,
                         "core_stop_confirmed": process.stop_confirmed,
                         "core_transport_error": process.capture_error}
                        if capture_backend == "core" else None
                    ),
                )


def _read_survey_samples_safely(iface: str | CaptureTarget) -> Optional[list[SurveySample]]:
    try:
        return read_survey_samples(iface)
    except (
        LiveCommandError,
        OSError,
        ValueError,
        OverflowError,
        subprocess.TimeoutExpired,
    ):
        return None


def _primary_scope_field_names(band: str) -> tuple[str, ...]:
    radio_fields = (
        "wlan_radio.frequency",
        "radiotap.channel.freq",
    )
    if band == "6":
        return (
            "wlan.ext_tag.he_operation.6ghz.primary_channel",
            *radio_fields,
        )
    return (
        "wlan.ds.current_channel",
        "wlan.ht.info.primarychannel",
        *radio_fields,
    )


def _write_raw_capture_metadata(
    raw_capture_path: Path,
    *,
    interface: str,
    network_namespace: Optional[str] = None,
    selected_channel: str,
    requested: ChannelDefinition,
    actual: ChannelDefinition,
    actual_verified: bool,
    coverage: CoverageDecision,
    tshark_fields: tuple[str, ...],
    capture_record_count: int,
    normalized_frame_count: int,
    malformed_capture_record_count: int,
    tshark_stderr: str,
    capture_details: Optional[dict] = None,
) -> None:
    """Write an auditable sidecar for the same full PCAPNG capture stream."""
    drop_match = re.search(r"(\d+)\s+packets?\s+dropped", tshark_stderr, re.I)
    payload = {
        "raw_capture": str(raw_capture_path),
        "interface": interface,
        "network_namespace": network_namespace,
        "selected_primary_channel": selected_channel,
        "requested_channel_definition": asdict(requested),
        "actual_channel_definition": asdict(actual),
        "actual_channel_definition_verified": actual_verified,
        "coverage_status": coverage.status,
        "covered_bssids": coverage.covered_bssids,
        "partial_bssids": coverage.partial_bssids,
        "coverage_warning": coverage.warning,
        "snapshot_length": 0,
        "snapshot_length_note": "full packet capture; no application truncation",
        "tshark_fields": tshark_fields,
        "capture_record_count": capture_record_count,
        "normalized_mpdu_count": normalized_frame_count,
        "malformed_or_non_wlan_record_count": malformed_capture_record_count,
        "reported_drop_count": (
            int(drop_match.group(1)) if drop_match is not None else None
        ),
        "drop_count_note": (
            "TShark did not report a drop count; inspect the PCAPNG interface "
            "statistics block and adapter/driver counters"
            if drop_match is None
            else "parsed from TShark capture status"
        ),
        "tshark_stderr": tshark_stderr,
    }
    if capture_details is not None:
        payload.update(capture_details)
    sidecar = raw_capture_path.with_suffix(raw_capture_path.suffix + ".json")
    temporary = sidecar.with_name(f".{sidecar.name}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(sidecar)
    except OSError as exc:
        print(
            f"Warning: could not write raw-capture metadata {sidecar}: {exc}",
            file=sys.stderr,
            flush=True,
        )
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _handle_tshark_exit(
    process: subprocess.Popen[bytes],
    *,
    tshark_stderr: str = "",
) -> int:
    returncode = process.poll()
    transport_error = getattr(process, "capture_error", "")
    if transport_error:
        print(transport_error, file=sys.stderr, flush=True)
        return 1
    if returncode in (None, 0):
        return 0

    print(
        f"tshark exited with status {returncode}",
        file=sys.stderr,
        flush=True,
    )
    if tshark_stderr:
        print(tshark_stderr, file=sys.stderr, flush=True)
    return returncode


def _publish_live_stats(
    stats_rows: list[SecondStats],
    *,
    stats_writer: Callable[[SecondStats], None],
    dashboard: Optional[LiveDashboard] = None,
) -> None:
    if not stats_rows:
        return
    for stats in stats_rows:
        stats_writer(stats)
    publisher = getattr(dashboard, "publish_stats", None)
    if callable(publisher):
        publisher(tuple(stats_rows))


def _empty_second_stats(second: int) -> SecondStats:
    return SecondStats(
        second=second,
        unique_bssid_count=0,
        qbss_station_count_sum=0,
        selected_qbss_cu_percent=None,
        selected_qbss_ssid=None,
        selected_qbss_bssid=None,
        selected_qbss_rssi_dbm=None,
        local_cu_percent=None,
        sample_available=False,
    )


def _wall_clock_snapshot(
    snapshot: MetricsSnapshot,
    wall_timestamp: float,
) -> MetricsSnapshot:
    """Place completed samples in a fixed wall-clock 120-second window.

    Missing or overloaded seconds are explicit empty slots rather than stale
    history that scrolls long after it was captured. Headline and identity
    state remains anchored to the newest actual slot. Small synthetic epochs
    remain capture-anchored for deterministic replay and unit tests.
    """
    if snapshot.generated_at is None:
        return snapshot
    if snapshot.generated_at >= 1_000_000_000:
        newest_second = int(wall_timestamp) - 1
    elif snapshot.history:
        newest_second = snapshot.history[-1].second
    else:
        newest_second = int(snapshot.generated_at)
    oldest_second = newest_second - snapshot.window_seconds + 1
    by_second = {
        row.second: row
        for row in snapshot.history
        if oldest_second <= row.second <= newest_second
    }
    history = tuple(
        by_second.get(second, _empty_second_stats(second))
        for second in range(oldest_second, newest_second + 1)
    )
    latest_actual = (
        by_second[max(by_second)]
        if by_second
        else _empty_second_stats(newest_second)
    )
    replacements: dict[str, object] = {
        "generated_at": wall_timestamp,
        # Headline values describe the newest completed sample that is
        # actually plotted. A missing right-edge slot remains a graph gap and
        # must not erase otherwise-current analyzer state.
        "current": latest_actual,
        "history": history,
    }
    if not by_second:
        empty = MetricsSnapshot.empty(window_seconds=snapshot.window_seconds)
        replacements.update(
            bssids=(),
            selected_bssid=None,
            top_station_bssid=None,
            top_station_count=None,
            top_station_source=None,
            top_retry_bssid=None,
            retry_bssids=(),
            composition=empty.composition,
            window_unique_client_mac_count=0,
            beacons=empty.beacons,
            hosts=(),
            host_details_limited=False,
        )
    return replace(snapshot, **replacements)


def _dashboard_requests_exit(dashboard: LiveDashboard) -> bool:
    poll_input = getattr(dashboard, "poll_input", None)
    return bool(poll_input()) if callable(poll_input) else False


def _set_dashboard_capture_width(
    dashboard: LiveDashboard,
    width: str,
) -> None:
    setter = getattr(dashboard, "set_capture_width", None)
    if callable(setter):
        setter(width)


def _set_dashboard_collecting(
    dashboard: LiveDashboard,
    collecting: bool,
) -> None:
    setter = getattr(dashboard, "set_collecting", None)
    if callable(setter):
        setter(collecting)


def _publish_closed_logs(dashboard: LiveDashboard, service: LoggingService) -> None:
    setter = getattr(dashboard, "set_closed_logs", None)
    if callable(setter):
        setter(service.closed_logs)


def _set_dashboard_logging_status(
    dashboard: LiveDashboard,
    *,
    active: bool,
    paths: Optional[LiveLogPaths],
    message: Optional[str] = None,
) -> bool:
    setter = getattr(dashboard, "set_logging_status", None)
    if not callable(setter):
        return False
    path_values = None
    if paths is not None:
        path_values = tuple(
            path
            for path in (paths.stats_csv, paths.beacons_jsonl)
            if path is not None
        )
    setter(active=active, paths=path_values, message=message)
    return True


def _set_dashboard_notice(
    dashboard: LiveDashboard,
    message: str,
) -> bool:
    """Show an in-band notice when the renderer supports one.

    Writing to stderr while curses owns the terminal leaves text below the
    managed screen. Optional renderer dispatch keeps logging-only and test
    dashboards backwards compatible while protecting interactive layouts.
    """
    setter = getattr(dashboard, "set_notice", None)
    if not callable(setter):
        return False
    setter(message)
    return True


def _advance_interval_deadline(
    previous_deadline: float,
    interval_seconds: float,
    current: float,
) -> float:
    next_deadline = previous_deadline
    while next_deadline <= current:
        next_deadline += interval_seconds
    return next_deadline


def _read_logging_control(path: Path) -> Optional[bool]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        value = payload["logging_enabled"]
    except (KeyError, OSError, TypeError, ValueError, UnicodeError):
        return None
    return value if isinstance(value, bool) else None


def _publish_beacon_export(dashboard, exporter, previous_error):
    status = exporter.read()
    setter = getattr(dashboard, "set_beacon_export", None)
    if callable(setter):
        setter(status, exporter.closed_logs)
    elif status.error and status.error != previous_error:
        message = f"Beacon export: {status.error}. Live analysis continues."
        if not _set_dashboard_notice(dashboard, message):
            print(message, file=sys.stderr, flush=True)
    return status.error


def _read_export_control(path: Path) -> Optional[bool]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))["export_enabled"]
    except (KeyError, OSError, TypeError, ValueError, UnicodeError):
        return None
    return value if isinstance(value, bool) else None


def _write_logging_status(path: Path, *, reason: str) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps({"reason": reason}, separators=(",", ":")),
            encoding="utf-8",
        )
        temporary.replace(path)
    except OSError:
        # Notification IPC is best-effort and must never stop capture.
        pass
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _print_logging_started(
    logging_service: LoggingService,
    *,
    prefix: str = "Logging started",
) -> None:
    paths = logging_service.current_paths
    if paths is None:
        return
    if paths.stats_csv is not None:
        print(f"{prefix} - Stats CSV log: {paths.stats_csv}", file=sys.stderr, flush=True)
    if paths.beacons_jsonl is not None:
        print(
            f"{prefix} - Beacon JSONL log: {paths.beacons_jsonl}",
            file=sys.stderr,
            flush=True,
        )


def _discard_stats(stats: SecondStats) -> None:
    return None


def _format_optional_percent(value: Optional[float]) -> str:
    return "--" if value is None else f"{value:.2f}%"


def _format_optional_int(value: Optional[int]) -> str:
    return "--" if value is None else str(value)


def _format_survey_debug_line(result: SurveyCuResult) -> str:
    frequency = (
        "--" if result.frequency_mhz is None else f"{result.frequency_mhz}MHz"
    )
    return (
        "survey_debug "
        f"freq={frequency} "
        f"active_delta_ms={_format_optional_int(result.active_delta_ms)} "
        f"busy_delta_ms={_format_optional_int(result.busy_delta_ms)} "
        f"local_survey_cu={_format_optional_percent(result.local_cu_percent)} "
        f"reason={result.reason}"
    )


def _format_survey_unavailable_warning(result: SurveyCuResult) -> str:
    return (
        f"Warning: local survey CU unavailable: {result.reason}. "
        "The adapter/driver may not expose usable active/busy counters for "
        "the tuned channel; use --survey-debug for details."
    )
