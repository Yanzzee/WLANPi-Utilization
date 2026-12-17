import csv
import io
import json
import os
import socket
import subprocess
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest

from beacon_live.analyzer import Analyzer
from beacon_live.capture_target import CaptureTarget
from beacon_live import live
from beacon_live.live import LiveCommandError
from beacon_live.live import LiveStartupFilter
from beacon_live.live import BoundedStderrCollector
from beacon_live.live import TsharkLineReader
from beacon_live.live import _read_survey_samples_safely
from beacon_live.live import _format_survey_debug_line
from beacon_live.live import _format_survey_unavailable_warning
from beacon_live.live import build_monitor_setup_commands
from beacon_live.live import build_survey_command
from beacon_live.live import build_tshark_command
from beacon_live.live import _write_raw_capture_metadata
from beacon_live.live import _start_live_aggregation_process
from beacon_live.live import _wall_clock_snapshot
from beacon_live.live import channel_to_frequency_mhz
from beacon_live.live import configure_monitor_interface
from beacon_live.live import default_channel_definition
from beacon_live.live import frequency_to_band
from beacon_live.live import prune_fixed_capture_coverage
from beacon_live.live import resolve_survey_target_frequency_mhz
from beacon_live.live import run_live
from beacon_live.live import select_tshark_frame_fields
from beacon_live.live import update_fixed_capture_coverage
from beacon_live.channel import ChannelDefinition
from beacon_live.channel import ChannelWidth
from beacon_live.channel import RadioCapabilities
from beacon_live.parser import TSHARK_FRAME_FIELD_NAMES
from beacon_live.models import MetricsSnapshot
from beacon_live.models import FrameRecord
from beacon_live.models import SecondStats
from beacon_live.models import SurveySample
from beacon_live.survey import SurveyCuResult
from beacon_live.channel import CoverageDecision


@pytest.fixture(autouse=True)
def hardware_free_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    # This module simulates the direct radio and TShark process.
    monkeypatch.setenv("WLANPI_UTILIZATION_CAPTURE_BACKEND", "direct")
    monkeypatch.setattr(live, "available_tshark_fields", lambda: frozenset(TSHARK_FRAME_FIELD_NAMES))
    monkeypatch.setattr(
        "beacon_live.live.discover_capture_target",
        lambda frequency, *, namespace=None: CaptureTarget("wlan0", namespace),
    )
    class IdleRadio:
        original_mode = "managed"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def prepare(self):
            pass

    monkeypatch.setattr(live, "RadioSession", lambda *args, **kwargs: IdleRadio())


def test_namespace_routes_every_monitor_setup_command() -> None:
    target = CaptureTarget("renamed", "lab")
    definition = ChannelDefinition(5180, ChannelWidth.MHZ80, 5210)
    commands = build_monitor_setup_commands(target, "36", channel_definition=definition)
    assert commands == [
        ["ip", "netns", "exec", "lab", "ip", "link", "set", "renamed", "down"],
        ["ip", "netns", "exec", "lab", "iw", "dev", "renamed", "set", "type", "monitor"],
        ["ip", "netns", "exec", "lab", "ip", "link", "set", "renamed", "up"],
        ["ip", "netns", "exec", "lab", "iw", "dev", "renamed", "set", "freq", "5180", "80", "5210"],
    ]


def test_namespace_routes_tshark_and_preserves_capture_options(tmp_path: Path) -> None:
    target = CaptureTarget("capture0", "lab")
    raw = tmp_path / "all.pcapng"
    root_command = build_tshark_command("capture0", raw_capture_path=raw)
    assert build_tshark_command(target, raw_capture_path=raw) == [
        "ip", "netns", "exec", "lab", *root_command,
    ]
    assert build_survey_command(target) == [
        "ip", "netns", "exec", "lab", "iw", "dev", "capture0", "survey", "dump",
    ]


def test_namespace_routes_capabilities_actual_channel_and_survey(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = CaptureTarget("capture0", "lab")
    outputs = iter([
        "Interface capture0\n wiphy 7\n",
        "Supported interface modes:\n * monitor\n * 2412.0 MHz [1] (20 dBm)\n",
        "Interface capture0\n wiphy 7\n type monitor\n channel 1 (2412 MHz), width: 20 MHz, center1: 2412 MHz\n",
        "",
    ])
    commands = []
    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=next(outputs), stderr="")
    monkeypatch.setattr(live.subprocess, "run", run)
    caps = live.read_radio_capabilities(target)
    assert caps.supported_frequencies_mhz == frozenset({2412})
    assert live.read_actual_channel_definition(target).primary_frequency_mhz == 2412
    assert live.read_survey_samples(target) == []
    assert commands == [
        target.command(["iw", "dev", "capture0", "info"]),
        target.command(["iw", "phy", "phy7", "info"]),
        target.command(["iw", "dev", "capture0", "info"]),
        target.command(["iw", "dev", "capture0", "survey", "dump"]),
    ]


def test_namespaced_live_uses_one_target_and_one_capture_and_records_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _prepare_one_interval_live_run(monkeypatch)
    target = CaptureTarget("sniffer", "lab")
    monkeypatch.setattr(live, "discover_capture_target", lambda frequency, **kwargs: target)
    operations = []
    monkeypatch.setattr(live, "_read_radio_capabilities_safely", lambda iface: (
        operations.append(("capabilities", iface)) or RadioCapabilities.ht20_only()
    ))
    monkeypatch.setattr(live, "configure_monitor_interface", lambda iface, *args, **kwargs: operations.append(("configure", iface)))
    monkeypatch.setattr(live, "_read_actual_channel_safely", lambda iface, requested: (
        operations.append(("verify", iface)) or (requested, True)
    ))
    monkeypatch.setattr(live, "_read_survey_samples_safely", lambda iface: (
        operations.append(("survey", iface)) or []
    ))
    monkeypatch.setattr(live, "available_tshark_fields", lambda: frozenset(TSHARK_FRAME_FIELD_NAMES))
    def start(iface, **kwargs):
        operations.append(("capture", iface))
        return _FakeTsharkProcess()
    monkeypatch.setattr(live, "start_tshark_process", start)
    stats = tmp_path / "stats.csv"
    beacons = tmp_path / "beacons.jsonl"
    raw = tmp_path / "raw.pcapng"
    assert run_live(
        local_cu=True, interval_seconds=0.1, stats_csv=stats, beacons_jsonl=beacons,
        raw_capture_path=raw, min_free_bytes=0,
    ) == 0
    assert all(iface == target for _, iface in operations)
    assert [stage for stage, _ in operations].count("capture") == 1
    assert {stage for stage, _ in operations} == {"capabilities", "configure", "verify", "survey", "capture"}
    rows = list(csv.DictReader(stats.open()))
    assert rows and all(row["interface"] == "sniffer" and row["network_namespace"] == "lab" for row in rows)
    beacon_rows = [json.loads(line) for line in beacons.read_text().splitlines()]
    assert beacon_rows and all(row["network_namespace"] == "lab" for row in beacon_rows)
    metadata = json.loads(raw.with_suffix(".pcapng.json").read_text())
    assert metadata["interface"] == "sniffer"
    assert metadata["network_namespace"] == "lab"


def test_non_monitor_radio_is_rejected_before_interface_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "_read_radio_capabilities_safely", lambda iface: RadioCapabilities(
        frozenset({ChannelWidth.MHZ20}), frozenset({2412}), supports_monitor=False,
        source_complete=True,
    ))
    monkeypatch.setattr(live, "configure_monitor_interface", lambda *args, **kwargs: pytest.fail("must not change radio"))
    with pytest.raises(ValueError, match="root:wlan0 does not support monitor mode"):
        run_live(iface="wlan0", band="2.4", channel="1")


@pytest.mark.parametrize("failure_stage", [None, "configure", "capture", "selector"])
def test_radio_session_restores_after_live_exit_and_startup_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure_stage,
) -> None:
    from test_radio_session import RadioHardware

    _prepare_one_interval_live_run(monkeypatch)
    hardware = RadioHardware(mode="managed", up=False)
    target = CaptureTarget("capture0")
    monkeypatch.setattr(live, "discover_capture_target", lambda *args, **kwargs: target)
    monkeypatch.setattr(live, "RadioSession", lambda *args, **kwargs: hardware.session(tmp_path))
    monkeypatch.setattr(live.subprocess, "run", hardware.run)
    monkeypatch.setattr(live, "_read_radio_capabilities_safely", lambda *args: RadioCapabilities.ht20_only())
    monkeypatch.setattr(live, "_read_actual_channel_safely", lambda iface, requested: (requested, True))
    monkeypatch.setattr(live, "available_tshark_fields", lambda: frozenset(TSHARK_FRAME_FIELD_NAMES))
    def configure(iface, channel, **kwargs):
        configure_monitor_interface(iface, channel, **kwargs)
        if failure_stage == "configure":
            raise RuntimeError("configure failed")
    monkeypatch.setattr(live, "configure_monitor_interface", configure)
    stopped = []
    monkeypatch.setattr(live, "terminate_tshark_process", lambda process: stopped.append(process))
    if failure_stage == "capture":
        def fail_capture(*args, **kwargs):
            raise RuntimeError("capture failed")
        monkeypatch.setattr(live, "start_tshark_process", fail_capture)
    if failure_stage == "selector":
        def fail_selector():
            raise RuntimeError("selector failed")
        monkeypatch.setattr(live.selectors, "DefaultSelector", fail_selector)
    if failure_stage:
        with pytest.raises(RuntimeError, match=failure_stage):
            run_live(band="2.4", channel="6")
    else:
        assert run_live(band="2.4", channel="6") == 0
    assert hardware.interfaces["capture0"]["mode"] == "managed"
    assert not hardware.interfaces["capture0"]["up"]
    assert hardware.interfaces["wifi1"]["up"]
    assert len(stopped) == (1 if failure_stage in {None, "selector"} else 0)


def test_build_monitor_setup_commands_uses_ht20_channel() -> None:
    assert build_monitor_setup_commands("wlan0", "36") == [
        ["ip", "link", "set", "wlan0", "down"],
        ["iw", "dev", "wlan0", "set", "type", "monitor"],
        ["ip", "link", "set", "wlan0", "up"],
        ["iw", "dev", "wlan0", "set", "channel", "36", "HT20"],
    ]


def test_build_monitor_setup_commands_can_use_explicit_frequency() -> None:
    assert build_monitor_setup_commands("wlan0", "36", frequency_mhz=5975) == [
        ["ip", "link", "set", "wlan0", "down"],
        ["iw", "dev", "wlan0", "set", "type", "monitor"],
        ["ip", "link", "set", "wlan0", "up"],
        ["iw", "dev", "wlan0", "set", "freq", "5975", "HT20"],
    ]


def test_build_monitor_setup_commands_maps_6ghz_channel_to_frequency() -> None:
    assert build_monitor_setup_commands("wlan0", "5", band="6") == [
        ["ip", "link", "set", "wlan0", "down"],
        ["iw", "dev", "wlan0", "set", "type", "monitor"],
        ["ip", "link", "set", "wlan0", "up"],
        ["iw", "dev", "wlan0", "set", "freq", "5975", "HT20"],
    ]


def test_channel_to_frequency_mhz_disambiguates_5_and_6_ghz_channels() -> None:
    assert channel_to_frequency_mhz("149", "5") == 5745
    assert channel_to_frequency_mhz("149", "6") == 6695


def test_channel_to_frequency_mhz_supports_24_ghz_channels() -> None:
    assert channel_to_frequency_mhz("1", "2.4") == 2412
    assert channel_to_frequency_mhz("14", "2.4") == 2484


def test_resolve_survey_target_frequency_mhz_matches_live_tuning() -> None:
    assert resolve_survey_target_frequency_mhz("36") == 5180
    assert resolve_survey_target_frequency_mhz("6") == 2437
    assert resolve_survey_target_frequency_mhz("5", band="6") == 5975
    assert resolve_survey_target_frequency_mhz("36", frequency_mhz=5975) == 5975


def test_frequency_to_band_resolves_log_metadata() -> None:
    assert frequency_to_band(2437) == "2.4"
    assert frequency_to_band(5180) == "5"
    assert frequency_to_band(5975) == "6"


def test_band_defaults_use_20mhz_on_24_and_80mhz_on_5_and_6ghz() -> None:
    definition_24 = default_channel_definition(
        primary_frequency_mhz=2437,
        band="2.4",
    )
    definition_5 = default_channel_definition(
        primary_frequency_mhz=5180,
        band="5",
    )
    definition_6 = default_channel_definition(
        primary_frequency_mhz=5975,
        band="6",
    )

    assert definition_24.width is ChannelWidth.MHZ20
    assert definition_24.center_frequency1_mhz == 2437
    assert definition_5.width is ChannelWidth.MHZ80
    assert definition_5.center_frequency1_mhz == 5210
    assert definition_6.width is ChannelWidth.MHZ80
    assert definition_6.center_frequency1_mhz == 5985


@pytest.mark.parametrize("primary_channel", range(5, 214, 16))
def test_80mhz_capable_6ghz_psc_defaults_to_its_standard_block(
    primary_channel: int,
) -> None:
    primary_frequency = channel_to_frequency_mhz(str(primary_channel), "6")
    definition = default_channel_definition(
        primary_frequency_mhz=primary_frequency,
        band="6",
    )

    assert definition.width is ChannelWidth.MHZ80
    assert definition.center_frequency1_mhz == primary_frequency + 10
    assert primary_frequency in definition.active_20mhz_centers


def test_edge_6ghz_psc_229_has_no_standard_80mhz_block() -> None:
    definition = default_channel_definition(
        primary_frequency_mhz=7095,
        band="6",
    )

    assert definition.width is ChannelWidth.MHZ20
    assert definition.reason == (
        "selected primary is not inside a standard 80 MHz block"
    )


def test_primary_frequency_only_beacon_does_not_claim_partial_coverage() -> None:
    actual = ChannelDefinition(
        5975,
        ChannelWidth.MHZ80,
        5985,
        primary_channel=5,
        phy="actual",
    )
    coverage = CoverageDecision(actual, (), (), "complete")
    primary_only = ChannelDefinition(
        5975,
        ChannelWidth.MHZ20,
        5975,
        phy="radio-frequency",
        complete=False,
        ambiguous=True,
        reason=(
            "operation fields unavailable; primary inferred from capture frequency"
        ),
    )

    assert update_fixed_capture_coverage(
        coverage,
        bssid="aa:aa:aa:aa:aa:aa",
        advertised=primary_only,
        actual=actual,
    ) == coverage


def test_build_tshark_command_uses_line_buffered_all_frame_fields() -> None:
    command = build_tshark_command("wlan9")

    assert command[:4] == ["tshark", "-l", "-i", "wlan9"]
    assert command[4:6] == ["-B", "16"]
    assert command[6:8] == ["-s", "1024"]
    assert command[8:12] == [
        "--disable-protocol",
        "ALL",
        "--enable-protocol",
        "radiotap,wlan_radio,wlan,wlan_ext,wlan_aggregate",
    ]
    assert [
        command[index + 1]
        for index, value in enumerate(command)
        if value == "-o"
    ] == ["wlan.defragment:FALSE", "wlan.enable_decryption:FALSE", "wlan.check_checksum:TRUE"]
    assert command[command.index("-N") + 1] == "m"
    assert command[command.index("-Y") + 1] == "wlan"
    assert _field_args(command) == [
        "frame.time_epoch",
        "wlan.fc.type",
        "wlan.fc.subtype",
        "wlan.fc.retry",
        "wlan.bssid",
        "wlan.ta",
        "wlan.ra",
        "wlan.sa",
        "wlan.da",
        "wlan.ssid",
        "wlan.qbss.cu",
        "wlan.qbss.scount",
        "wlan.qbss.adc",
        "radiotap.dbm_antsignal",
        "wlan.fixed.beacon",
        "wlan.cisco.ccx1.name",
        "wlan.vs.aruba.ap_name",
        "wlan.vs.extreme.ap_name",
        "wlan.vs.aerohive.hostname",
        "wlan.bssid_resolved",
    ]


def test_live_field_selection_keeps_retry_and_frequency_fallbacks() -> None:
    fields = select_tshark_frame_fields(
        frozenset(TSHARK_FRAME_FIELD_NAMES) | frozenset(
            {
                "wlan.fc",
                "wlan_radio.frequency",
                "radiotap.channel.freq",
                "wlan_radio.phy",
            }
        ),
        include_diagnostics=False,
    )

    assert "wlan.fc" in fields
    assert "wlan_radio.frequency" in fields
    assert "radiotap.channel.freq" in fields
    assert "wlan_radio.phy" not in fields


def test_raw_capture_command_uses_same_process_full_packet_stream(
    tmp_path: Path,
) -> None:
    raw = tmp_path / "capture.pcapng"
    command = build_tshark_command("wlan9", raw_capture_path=raw)

    assert "-P" in command
    assert command[command.index("-s") + 1] == "0"
    assert command[command.index("-w") + 1] == str(raw)
    assert command[command.index("-F") + 1] == "pcapng"
    assert "-Y" not in command
    assert "occurrence=a" in command
    assert "aggregator=|" in command


def test_raw_capture_sidecar_records_width_and_drop_diagnostics(
    tmp_path: Path,
) -> None:
    raw = tmp_path / "capture.pcapng"
    requested = ChannelDefinition(5180, ChannelWidth.MHZ80, 5210)
    actual = ChannelDefinition(5180, ChannelWidth.MHZ20, 5180)
    coverage = CoverageDecision(
        requested,
        ("aa",),
        ("bb",),
        "partial",
        "driver fallback",
    )

    _write_raw_capture_metadata(
        raw,
        interface="wlan0",
        selected_channel="36",
        requested=requested,
        actual=actual,
        actual_verified=True,
        coverage=coverage,
        tshark_fields=TSHARK_FRAME_FIELD_NAMES,
        capture_record_count=10,
        normalized_frame_count=11,
        malformed_capture_record_count=1,
        tshark_stderr="10 packets captured, 2 packets dropped",
    )

    payload = json.loads(
        raw.with_suffix(".pcapng.json").read_text(encoding="utf-8")
    )
    assert payload["snapshot_length"] == 0
    assert payload["requested_channel_definition"]["width"] == "80"
    assert payload["actual_channel_definition"]["width"] == "20"
    assert payload["coverage_status"] == "partial"
    assert payload["reported_drop_count"] == 2


def test_build_survey_command() -> None:
    assert build_survey_command("wlan0") == ["iw", "dev", "wlan0", "survey", "dump"]


def test_unavailable_survey_diagnostics_keep_target_frequency() -> None:
    result = SurveyCuResult(
        local_cu_percent=None,
        frequency_mhz=5180,
        active_delta_ms=None,
        busy_delta_ms=None,
        reason="target frequency 5180 MHz counters unavailable",
    )

    assert "freq=5180MHz" in _format_survey_debug_line(result)
    warning = _format_survey_unavailable_warning(result)
    assert "local survey CU unavailable" in warning
    assert "target frequency 5180 MHz counters unavailable" in warning


def test_configure_monitor_interface_stops_on_failed_command() -> None:
    commands_seen: list[list[str]] = []
    failing_command = ["iw", "dev", "wlan0", "set", "type", "monitor"]

    def runner(command: list[str]) -> None:
        commands_seen.append(command)
        if command == failing_command:
            raise LiveCommandError(command, returncode=1, stderr="set type failed")

    with pytest.raises(LiveCommandError) as exc_info:
        configure_monitor_interface("wlan0", "36", command_runner=runner)

    assert exc_info.value.command == failing_command
    assert exc_info.value.stderr == "set type failed"
    assert str(exc_info.value) == "set type failed"
    assert commands_seen == [
        ["ip", "link", "set", "wlan0", "down"],
        failing_command,
    ]


def test_live_command_error_without_stderr_still_has_a_message() -> None:
    error = LiveCommandError(
        ["iw", "dev", "wlan0", "set", "freq", "5180", "80", "5210"],
        returncode=1,
    )

    assert str(error) == (
        "iw dev wlan0 set freq 5180 80 5210 exited with status 1"
    )


def test_explicit_unsupported_width_fails_before_interface_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "beacon_live.live._read_radio_capabilities_safely",
        lambda iface: RadioCapabilities.ht20_only(),
    )
    monkeypatch.setattr(
        "beacon_live.live.configure_monitor_interface",
        lambda *args, **kwargs: pytest.fail("interface should not be changed"),
    )

    with pytest.raises(ValueError, match="explicit capture definition.*80 MHz"):
        run_live(
            channel_width=ChannelWidth.MHZ80,
            center_frequency1_mhz=5210,
        )


def test_default_80mhz_tune_failure_retries_once_at_20mhz(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _prepare_one_interval_live_run(monkeypatch)
    capabilities = RadioCapabilities(
        frozenset({ChannelWidth.MHZ20, ChannelWidth.MHZ80}),
        frozenset({5180, 5200, 5220, 5240}),
        supports_monitor=True,
        source_complete=True,
    )
    definitions: list[ChannelDefinition] = []

    def configure(*args: object, **kwargs: object) -> None:
        definition = kwargs["channel_definition"]
        assert isinstance(definition, ChannelDefinition)
        definitions.append(definition)
        if definition.width is ChannelWidth.MHZ80:
            raise LiveCommandError(
                ["iw", "dev", "wlan0", "set", "freq", "5180"],
                returncode=1,
                stderr="driver rejected 80 MHz",
            )

    monkeypatch.setattr(
        "beacon_live.live._read_radio_capabilities_safely",
        lambda iface: capabilities,
    )
    monkeypatch.setattr(
        "beacon_live.live.configure_monitor_interface",
        configure,
    )
    monkeypatch.setattr(
        "beacon_live.live._read_actual_channel_safely",
        lambda iface, requested: (requested, True),
    )

    assert run_live(interval_seconds=0.1) == 0

    assert [definition.width for definition in definitions] == [
        ChannelWidth.MHZ80,
        ChannelWidth.MHZ20,
    ]
    captured = capsys.readouterr()
    assert (
        "driver rejected 80 MHz); retrying once at 20 MHz"
        in captured.err
    )
    assert "Channel 36 | Width 20 MHz" in captured.out


def test_all_frame_live_mode_skips_survey_and_keeps_beacon_logging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stats_csv = tmp_path / "stats.csv"
    beacons_jsonl = tmp_path / "beacons.jsonl"
    _prepare_one_interval_live_run(monkeypatch)

    def unexpected_survey_read(iface: str) -> list[SurveySample]:
        raise AssertionError(f"survey should be disabled for {iface}")

    monkeypatch.setattr(
        "beacon_live.live._read_survey_samples_safely",
        unexpected_survey_read,
    )

    assert run_live(
        local_cu=False,
        interval_seconds=0.1,
        stats_csv=stats_csv,
        beacons_jsonl=beacons_jsonl,
    ) == 0

    captured = capsys.readouterr()
    beacon_row = next(
        line
        for line in captured.out.splitlines()
        if "Alpha/aa:aa:aa:aa:aa:aa" in line
    )
    assert beacon_row.split()[1:4] == ["1", "3", "25.10%"]
    assert "50.20%" not in captured.out
    assert "Warm-up" not in captured.out
    assert "LOCAL SURVEY CU" not in captured.out
    assert f"Stats CSV log: {stats_csv}" in captured.err
    assert f"Beacon JSONL log: {beacons_jsonl}" in captured.err

    with stats_csv.open("r", encoding="utf-8", newline="") as stats_file:
        stats_rows = list(csv.DictReader(stats_file))
    assert len(stats_rows) == 1
    assert stats_rows[0]["local_time"]
    assert stats_rows[0]["frequency_mhz"] == "5180"
    assert stats_rows[0]["band"] == "5"
    assert next(iter(stats_rows[0])) == "local_time"
    assert "start_time" not in stats_rows[0]
    assert (
        datetime.fromisoformat(stats_rows[0]["local_time"]).utcoffset()
        is not None
    )
    assert stats_rows[0]["unique_bssid_count"] == "1"
    assert stats_rows[0]["selected_qbss_cu_percent"] == "25.10"
    assert stats_rows[0]["received_frame_count"] == "3"
    assert stats_rows[0]["retry_eligible_frame_count"] == "2"
    assert stats_rows[0]["retry_frame_count"] == "1"
    assert stats_rows[0]["retry_percent"] == "50.00"
    assert stats_rows[0]["local_cu_percent"] == ""

    beacons = [
        json.loads(line)
        for line in beacons_jsonl.read_text(encoding="utf-8").splitlines()
    ]
    assert len(beacons) == 2
    assert {beacon["bssid"] for beacon in beacons} == {"aa:aa:aa:aa:aa:aa"}
    assert [beacon["rssi_dbm"] for beacon in beacons] == [-45, -44]
    assert {beacon["frequency_mhz"] for beacon in beacons} == {5180}
    assert {beacon["band"] for beacon in beacons} == {"5"}
    assert all("record_type" not in beacon for beacon in beacons)
    assert all(
        datetime.fromisoformat(beacon["local_time"]).utcoffset() is not None
        for beacon in beacons
    )


def test_interactive_terminal_runs_capture_inside_curses_wrapper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _prepare_one_interval_live_run(monkeypatch)
    events: list[str] = []
    snapshots: list[object] = []
    logging_statuses: list[dict[str, object]] = []
    stats_csv = tmp_path / "display-stats.csv"
    beacons_jsonl = tmp_path / "display-beacons.jsonl"

    class FakeCursesDashboard:
        def __init__(
            self,
            *,
            include_local_cu: bool,
            band: str,
            channel: str,
            frequency_mhz: int,
        ) -> None:
            assert include_local_cu is False
            assert band == "5"
            assert channel == "36"
            assert frequency_mhz == 5180
            events.append("created")

        def run(self, callback: object) -> int:
            events.append("wrapper-enter")
            try:
                return callback()  # type: ignore[operator]
            finally:
                events.append("wrapper-exit")

        def refresh(self, snapshot: object = None) -> None:
            snapshots.append(snapshot)

        def poll_input(self) -> bool:
            return False

        def set_logging_status(self, **status: object) -> None:
            logging_statuses.append(status)

    monkeypatch.setattr("beacon_live.live.should_use_curses", lambda: True)
    monkeypatch.setattr("beacon_live.live.CursesDashboard", FakeCursesDashboard)

    assert run_live(
        interval_seconds=0.1,
        stats_csv=stats_csv,
        beacons_jsonl=beacons_jsonl,
    ) == 0

    assert events == ["created", "wrapper-enter", "wrapper-exit"]
    assert snapshots
    assert logging_statuses == [
        {
            "active": True,
            "paths": (stats_csv, beacons_jsonl),
            "message": None,
        }
    ]
    assert "Logging started" not in capsys.readouterr().err


def test_non_tty_live_mode_keeps_plain_renderer_fallback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _prepare_one_interval_live_run(monkeypatch)
    monkeypatch.setattr("beacon_live.live.should_use_curses", lambda: False)

    class UnexpectedCursesDashboard:
        def __init__(self, **kwargs: object) -> None:
            raise AssertionError(f"curses should not start: {kwargs}")

    monkeypatch.setattr(
        "beacon_live.live.CursesDashboard",
        UnexpectedCursesDashboard,
    )

    assert run_live(interval_seconds=0.1) == 0
    assert "Utilization" in capsys.readouterr().out


def test_live_collecting_state_and_input_polling_are_not_frame_rate_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepare_one_interval_live_run(monkeypatch)
    collecting_states: list[bool] = []
    input_polls = 0

    class Dashboard:
        poll_interval_seconds = 100.0

        def refresh(self, snapshot: object = None) -> None:
            pass

        def set_collecting(self, collecting: bool) -> None:
            collecting_states.append(collecting)

        def poll_input(self) -> bool:
            nonlocal input_polls
            input_polls += 1
            return False

    assert run_live(interval_seconds=0.1, _dashboard=Dashboard()) == 0

    assert collecting_states == [True, False]
    assert input_polls == 1


def test_live_paints_collecting_before_radio_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepare_one_interval_live_run(monkeypatch)
    events: list[str] = []
    capabilities = RadioCapabilities(
        frozenset({ChannelWidth.MHZ20, ChannelWidth.MHZ40, ChannelWidth.MHZ80}),
        frozenset({5180, 5200, 5220, 5240}),
        supports_monitor=True,
        source_complete=True,
    )
    monkeypatch.setattr(
        "beacon_live.live._read_radio_capabilities_safely",
        lambda iface: (events.append("capabilities") or capabilities),
    )
    monkeypatch.setattr(
        "beacon_live.live.configure_monitor_interface",
        lambda *args, **kwargs: events.append("tune"),
    )
    monkeypatch.setattr(
        "beacon_live.live._read_actual_channel_safely",
        lambda iface, requested: (
            events.append("verify") or (requested, True)
        ),
    )

    class Dashboard:
        poll_interval_seconds = 100.0

        def set_collecting(self, collecting: bool) -> None:
            events.append(f"collecting:{collecting}")

        def set_capture_width(self, width: str) -> None:
            events.append(f"width:{width}")

        def refresh(self, snapshot: object = None) -> None:
            events.append("frame")

        def poll_input(self) -> bool:
            return False

    assert run_live(interval_seconds=0.1, _dashboard=Dashboard()) == 0

    assert events[:3] == ["collecting:True", "frame", "capabilities"]
    assert events.index("frame") < events.index("tune")
    assert events.index("frame") < events.index("verify")


def test_inline_fallback_refreshes_only_on_the_display_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepare_one_interval_live_run(monkeypatch)
    refresh_calls = 0
    snapshots: list[object] = []

    from beacon_live.analyzer import Analyzer

    original_refresh = Analyzer.refresh_current

    def counted_refresh(self: Analyzer, value: Optional[float] = None) -> None:
        nonlocal refresh_calls
        refresh_calls += 1
        original_refresh(self, value)

    monkeypatch.setattr(Analyzer, "refresh_current", counted_refresh)

    class Dashboard:
        poll_interval_seconds = 100.0

        def refresh(self, snapshot: object = None) -> None:
            snapshots.append(snapshot)

        def poll_input(self) -> bool:
            return False

    assert run_live(interval_seconds=0.1, _dashboard=Dashboard()) == 0

    # StringIO test captures use the inline fallback. Its analyzer refreshes
    # only from the independent display deadline while capture continues.
    assert refresh_calls >= 2
    # Initial and terminal paints are the only non-interval publications.
    assert len(snapshots) <= refresh_calls + 2


def test_logging_only_never_starts_the_curses_dashboard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _prepare_one_interval_live_run(monkeypatch)
    monkeypatch.setattr("beacon_live.live.should_use_curses", lambda: True)

    class UnexpectedCursesDashboard:
        def __init__(self, **kwargs: object) -> None:
            raise AssertionError(f"logging-only started curses: {kwargs}")

    monkeypatch.setattr(
        "beacon_live.live.CursesDashboard",
        UnexpectedCursesDashboard,
    )

    assert run_live(
        interval_seconds=0.1,
        stats_csv=tmp_path / "stats.csv",
        beacons_jsonl=tmp_path / "beacons.jsonl",
        logging_only=True,
    ) == 0
    assert capsys.readouterr().out == ""


def test_survey_enabled_live_mode_uses_available_data(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _prepare_one_interval_live_run(monkeypatch)
    survey_reads = iter(
        [
            [SurveySample(1.0, 1000, 100, 0, 0, None, 5180, True)],
            [SurveySample(2.0, 2000, 300, 0, 0, None, 5180, True)],
            [SurveySample(3.0, 3000, 500, 0, 0, None, 5180, True)],
            [SurveySample(4.0, 4000, 700, 0, 0, None, 5180, True)],
            [SurveySample(5.0, 5000, 900, 0, 0, None, 5180, True)],
            [SurveySample(6.0, 6000, 1100, 0, 0, None, 5180, True)],
        ]
    )
    monkeypatch.setattr(
        "beacon_live.live._read_survey_samples_safely",
        lambda iface: next(survey_reads),
    )

    assert run_live(local_cu=True, interval_seconds=0.1) == 0

    captured = capsys.readouterr()
    assert "Alpha/aa:aa:aa:aa:aa:aa" in captured.out
    assert "LOCAL SURVEY CU" in captured.out
    assert "20.00%" in captured.out
    assert "falling back to HT20 partial coverage" in captured.err


def test_survey_enabled_live_mode_survives_unsupported_driver(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _prepare_one_interval_live_run(monkeypatch)
    monkeypatch.setattr(
        "beacon_live.live._read_survey_samples_safely",
        lambda iface: None,
    )

    assert run_live(local_cu=True, interval_seconds=0.1) == 0

    captured = capsys.readouterr()
    assert "Alpha/aa:aa:aa:aa:aa:aa" in captured.out
    assert "LOCAL SURVEY CU" in captured.out
    assert "unavailable" in captured.out
    assert "survey counters unavailable" in captured.err


def test_survey_parse_failure_is_treated_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _prepare_one_interval_live_run(monkeypatch)

    def unparseable_survey(text: str) -> list[SurveySample]:
        raise ValueError(f"unparseable survey output: {text}")

    monkeypatch.setattr("beacon_live.live.parse_survey_dump", unparseable_survey)
    monkeypatch.setattr(
        "beacon_live.live.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout="unsupported driver output",
            stderr="",
        ),
    )

    assert _read_survey_samples_safely("wlan0") is None
    assert run_live(local_cu=True, interval_seconds=0.1) == 0

    captured = capsys.readouterr()
    assert "Alpha/aa:aa:aa:aa:aa:aa" in captured.out
    assert "LOCAL SURVEY CU" in captured.out
    assert "unavailable" in captured.out
    assert "survey counters unavailable" in captured.err


def test_survey_timeout_is_treated_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def time_out(*args: object, **kwargs: object) -> object:
        raise subprocess.TimeoutExpired(["iw", "survey", "dump"], 2.0)

    monkeypatch.setattr("beacon_live.live.subprocess.run", time_out)

    assert _read_survey_samples_safely("wlan0") is None


def test_live_ctrl_c_exits_cleanly_and_terminates_tshark(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    process = _FakeTsharkProcess()
    terminated_processes: list[_FakeTsharkProcess] = []

    class InterruptingSelector:
        def register(self, fileobj: object, events: int) -> None:
            pass

        def select(self, timeout: float) -> list[object]:
            raise KeyboardInterrupt

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        "beacon_live.live.configure_monitor_interface",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "beacon_live.live.start_tshark_process",
        lambda iface, **kwargs: process,
    )
    monkeypatch.setattr(
        "beacon_live.live.terminate_tshark_process",
        terminated_processes.append,
    )
    monkeypatch.setattr(
        "beacon_live.live.selectors.DefaultSelector",
        InterruptingSelector,
    )

    assert run_live(local_cu=False) == 0
    assert terminated_processes == [process]
    assert "Stopping live capture" in capsys.readouterr().err


@pytest.mark.parametrize("use_worker", [False, True])
def test_managed_runtime_uses_one_live_capture_and_original_completed_rows(
    monkeypatch: pytest.MonkeyPatch,
    use_worker: bool,
) -> None:
    from beacon_live.runtime import LiveSessionConfig, ManagedRuntime, SessionPhase

    original_selector = live.selectors.DefaultSelector
    original_monotonic = live.time.monotonic
    _prepare_one_interval_live_run(monkeypatch)
    runtime = ManagedRuntime()
    consumers = [runtime.subscribe() for _ in range(3)]
    starts, terminated, completed = [], [], []
    real_publisher = live._publish_live_stats
    process = _FakeTsharkProcess()
    if use_worker:
        reader_socket, writer_socket = socket.socketpair()
        writer_socket.sendall(process.stdout.getvalue().encode())
        writer_socket.shutdown(socket.SHUT_WR)
        process.stdout = reader_socket.makefile("rb", buffering=0)
        monkeypatch.setattr(live.selectors, "DefaultSelector", original_selector)
        monkeypatch.setattr(live.time, "monotonic", original_monotonic)

    def start(iface, **kwargs):
        assert runtime.read().phase is SessionPhase.STARTING
        starts.append(iface)
        return process

    def publish(rows, **kwargs):
        completed.extend(rows)
        real_publisher(rows, **kwargs)

    monkeypatch.setattr(live, "start_tshark_process", start)
    monkeypatch.setattr(live, "terminate_tshark_process", terminated.append)
    monkeypatch.setattr(live, "_publish_live_stats", publish)
    try:
        assert runtime.run(LiveSessionConfig(interval_seconds=0.1)) == 0
    finally:
        if use_worker:
            process.stdout.close()
            reader_socket.close()
            writer_socket.close()
    publication = consumers[0].read()
    assert all(consumer.read() is publication for consumer in consumers)
    assert starts == ["wlan0"]
    assert len(terminated) == 1
    assert publication.phase is SessionPhase.STOPPED
    assert publication.collecting is False
    assert [row.second for row in publication.completed_stats] == [1001]
    assert publication.completed_stats[0] is completed[0]
    assert publication.completed_stats[0].retry_frame_count == 1
    assert publication.completed_stats[0].retry_eligible_frame_count == 2
    assert publication.completed_stats[0].retry_percent == 50.0
    assert publication.completed_stats[0].local_cu_percent is None
    assert publication.snapshot.current == publication.completed_stats[-1]
    assert len(publication.snapshot.history) == 120
    assert publication.snapshot.history[-1].second == 1001
    assert publication.snapshot.history[0].sample_available is False
    assert publication.capture_health.capture_records == 5
    assert publication.capture_health.decoded_frames == 5
    assert publication.capture_health.bad_fcs_frames == 0
    assert publication.capture_health.latest_timestamp == 1002.1
    for consumer in consumers:
        consumer.close()
    assert runtime.read() is publication


def test_managed_stop_uses_live_cleanup_and_publishes_final_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from beacon_live.runtime import LiveSessionConfig, ManagedRuntime, SessionPhase

    _prepare_one_interval_live_run(monkeypatch)
    runtime = ManagedRuntime()
    terminated = []

    class StopAfterBeacons(_FakeSelector):
        reads = 0

        def select(self, timeout):
            self.reads += 1
            if self.reads == 3:
                assert runtime.read().phase is SessionPhase.RUNNING
                assert runtime.stop(runtime.read().session_id)
                return []
            return super().select(timeout)

    monkeypatch.setattr(live.selectors, "DefaultSelector", StopAfterBeacons)
    monkeypatch.setattr(live, "terminate_tshark_process", terminated.append)
    assert runtime.run(LiveSessionConfig(interval_seconds=0.1)) == 0
    publication = runtime.read()
    assert publication.phase is SessionPhase.STOPPED
    assert len(terminated) == 1
    assert [row.second for row in publication.completed_stats] == [1001]
    assert publication.snapshot.current == publication.completed_stats[-1]
    assert publication.snapshot.current.retry_percent is None


def test_low_disk_stops_display_logging_but_capture_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stats_csv = tmp_path / "display-stats.csv"
    beacons_jsonl = tmp_path / "display-beacons.jsonl"
    logging_status = tmp_path / "logging.status.json"
    _prepare_one_interval_live_run(monkeypatch)

    assert run_live(
        stats_csv=stats_csv,
        beacons_jsonl=beacons_jsonl,
        logging_status_path=logging_status,
        min_free_bytes=10**30,
    ) == 0

    rows = [
        json.loads(line)
        for line in beacons_jsonl.read_text(encoding="utf-8").splitlines()
    ]
    assert rows[-1]["record_type"] == "end_of_log"
    assert rows[-1]["reason"] == "disk_space_nearly_full"
    assert sum(row.get("record_type") == "end_of_log" for row in rows) == 1
    assert json.loads(logging_status.read_text(encoding="utf-8")) == {
        "reason": "disk_space_nearly_full"
    }
    # The terminal dashboard still receives later analyzed seconds after the
    # logging service has closed.
    assert "Alpha/aa:aa:aa:aa:aa:aa" in capsys.readouterr().out


def test_low_disk_cleanly_exits_logging_only_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stats_csv = tmp_path / "only-stats.csv"
    beacons_jsonl = tmp_path / "only-beacons.jsonl"
    _prepare_one_interval_live_run(monkeypatch)

    assert run_live(
        stats_csv=stats_csv,
        beacons_jsonl=beacons_jsonl,
        logging_only=True,
        min_free_bytes=10**30,
    ) == 0

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "below the safety threshold" in captured.err
    rows = [
        json.loads(line)
        for line in beacons_jsonl.read_text(encoding="utf-8").splitlines()
    ]
    assert rows[-1]["record_type"] == "end_of_log"


def test_live_startup_filter_excludes_only_the_partial_capture_second() -> None:
    startup_filter = LiveStartupFilter()
    stats = SecondStats(
        second=1000,
        unique_bssid_count=1,
        qbss_station_count_sum=2,
        selected_qbss_cu_percent=25.0,
        selected_qbss_ssid="Alpha",
        selected_qbss_bssid="aa:aa:aa:aa:aa:aa",
        selected_qbss_rssi_dbm=-45,
        local_cu_percent=None,
    )

    assert startup_filter.filter([]) == []
    assert startup_filter.collecting is False
    assert startup_filter.observe(1000.75) is True
    assert startup_filter.observe(1000.9) is False
    assert startup_filter.collecting is True
    assert startup_filter.include_history(1000) is False
    assert startup_filter.include_history(1001) is True
    assert startup_filter.filter([stats, replace(stats, second=1001)]) == [
        replace(stats, second=1001)
    ]


def test_tshark_line_reader_drains_every_buffered_pipe_row() -> None:
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb", buffering=0) as read_stream:
        os.write(write_fd, b"one\ntwo\nthree\n")
        os.close(write_fd)
        reader = TsharkLineReader(read_stream)

        reader.read_ready()

        assert [reader.pop_line(), reader.pop_line(), reader.pop_line()] == [
            "one",
            "two",
            "three",
        ]
        assert reader.exhausted is True


def test_tshark_line_reader_limits_each_ready_batch() -> None:
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb", buffering=0) as read_stream:
        os.write(write_fd, b"one\ntwo\nthree\n")
        os.close(write_fd)
        reader = TsharkLineReader(read_stream)

        reader.read_ready(byte_budget=len(b"one\ntwo\n"))
        assert [reader.pop_line(), reader.pop_line()] == ["one", "two"]
        assert reader.pop_line() is None
        assert reader.exhausted is False

        reader.read_ready()
        assert reader.pop_line() == "three"
        assert reader.exhausted is True


def test_tshark_stderr_is_drained_into_a_bounded_tail() -> None:
    collector = BoundedStderrCollector(
        io.BytesIO(b"discard-this-prefix\nimportant-tail\n"),
        max_bytes=len(b"important-tail\n"),
    )
    collector.start()

    assert collector.finish() == "important-tail"


def test_wall_clock_snapshot_uses_fixed_slots_and_does_not_scroll_stale_data() -> None:
    empty = MetricsSnapshot.empty(window_seconds=3)
    captured = replace(empty.current, second=1_700_000_000, retry_percent=25.0)
    snapshot = replace(
        empty,
        generated_at=1_700_000_001.0,
        current=captured,
        history=(captured,),
    )

    aligned = _wall_clock_snapshot(snapshot, 1_700_000_003.2)

    assert [row.second for row in aligned.history] == [
        1_700_000_000,
        1_700_000_001,
        1_700_000_002,
    ]
    assert aligned.history[0].retry_percent == 25.0
    assert aligned.history[-1].retry_percent is None
    assert aligned.history[-1].sample_available is False
    assert aligned.current is aligned.history[0]


def test_wall_clock_snapshot_keeps_latest_actual_state_across_right_edge_gaps() -> None:
    bssid = "02:00:00:00:00:01"
    analyzer = Analyzer(window_seconds=3)
    analyzer.ingest(
        FrameRecord(
            timestamp=1_700_000_000.1,
            bssid=bssid,
            ssid="Alpha",
            rssi_dbm=-35,
            frame_type=0,
            frame_subtype=8,
            retry_flag=False,
            beacon_interval_tu=100,
            qbss_cu_raw=64,
            qbss_cu_percent=64 / 255 * 100,
            qbss_station_count=7,
            qbss_admission_capacity=10_000,
        )
    )
    analyzer.ingest(
        FrameRecord(
            timestamp=1_700_000_000.2,
            bssid=bssid,
            frame_type=2,
            frame_subtype=0,
            retry_flag=True,
            receiver_address=bssid,
        )
    )
    analyzer.flush()
    snapshot = analyzer.snapshot

    aligned = _wall_clock_snapshot(snapshot, 1_700_000_003.2)

    assert aligned.current.second == 1_700_000_000
    assert aligned.current.sample_available is True
    assert aligned.current.selected_qbss_bssid == bssid
    assert aligned.selected_bssid == snapshot.selected_bssid
    assert aligned.top_station_bssid == snapshot.top_station_bssid
    assert aligned.top_retry_bssid == snapshot.top_retry_bssid
    assert aligned.bssids == snapshot.bssids
    assert aligned.retry_bssids == snapshot.retry_bssids
    assert aligned.composition == snapshot.composition
    assert aligned.beacons == snapshot.beacons
    assert [row.sample_available for row in aligned.history] == [True, False, False]


def test_wall_clock_snapshot_clears_state_only_after_all_samples_age_out() -> None:
    empty = MetricsSnapshot.empty(window_seconds=3)
    captured = replace(empty.current, second=1_700_000_000)
    snapshot = replace(
        empty,
        generated_at=1_700_000_001.0,
        current=captured,
        history=(captured,),
        selected_bssid="stale",
        top_station_bssid="stale",
        top_station_count=9,
        top_retry_bssid="stale",
        window_unique_client_mac_count=4,
    )

    aligned = _wall_clock_snapshot(snapshot, 1_700_000_005.2)

    assert not any(row.sample_available for row in aligned.history)
    assert aligned.current.sample_available is False
    assert aligned.bssids == ()
    assert aligned.selected_bssid is None
    assert aligned.top_station_bssid is None
    assert aligned.top_retry_bssid is None
    assert aligned.window_unique_client_mac_count == 0


def test_real_pipe_uses_separate_streaming_aggregation_process() -> None:
    reader_socket, writer_socket = socket.socketpair()
    stream = reader_socket.makefile("rb", buffering=0)
    writer_socket.sendall(_FakeTsharkProcess().stdout.getvalue().encode())
    writer_socket.shutdown(socket.SHUT_WR)
    started = _start_live_aggregation_process(
        stream,
        field_names=TSHARK_FRAME_FIELD_NAMES,
        band="5",
        target_primary_frequency_mhz=5180,
        actual_definition=ChannelDefinition(5180, ChannelWidth.MHZ20, 5180),
        capabilities=RadioCapabilities.ht20_only(),
    )
    assert started is not None
    connection, worker = started
    messages = []
    try:
        while True:
            assert connection.poll(5.0)
            message = connection.recv()
            messages.append(message)
            if message.eof:
                break
        worker.join(timeout=5.0)
        assert worker.exitcode == 0
    finally:
        if worker.is_alive():
            worker.terminate()
            worker.join(timeout=1.0)
        connection.close()
        stream.close()
        reader_socket.close()
        writer_socket.close()

    published = [stats for message in messages for stats in message.stats]
    assert [stats.second for stats in published] == [1001]
    assert published[0].retry_eligible_frame_count == 2
    assert published[0].retry_frame_count == 1
    assert sum(len(message.beacons) for message in messages) == 2
    assert messages[-1].capture_record_count == 5
    assert messages[-1].latest_capture_timestamp == 1002.1


def test_coverage_pruning_forgets_bssids_outside_the_window() -> None:
    requested = ChannelDefinition(5180, ChannelWidth.MHZ80, 5210)
    coverage = CoverageDecision(
        requested,
        ("active", "expired"),
        ("partial-expired",),
        "partial",
        "partial coverage",
    )

    assert prune_fixed_capture_coverage(
        coverage,
        active_bssids={"active"},
        fallback_reason=None,
        actual_verified=True,
    ) == CoverageDecision(requested, ("active",), (), "complete", None)


def test_fixed_band_width_preserves_process_analyzer_logging_and_dashboard_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    optional_fields = (
        "wlan.ht.info.primarychannel",
        "wlan.ht.info.secchanoffset",
        "wlan.vht.op.channelwidth",
        "wlan.vht.op.channelcenter0",
        "wlan.vht.op.channelcenter1",
        "frame.cap_len",
        "frame.len",
    )
    field_names = TSHARK_FRAME_FIELD_NAMES + optional_fields
    rows = [
        _wide_beacon_row(field_names, timestamp=1000.1, partial=True),
        _wide_beacon_row(field_names, timestamp=1001.1),
        _wide_beacon_row(field_names, timestamp=1002.1),
        _wide_data_row(field_names, timestamp=1003.1, retry=True),
        _wide_data_row(field_names, timestamp=1004.1, retry=False),
    ]

    class Process:
        def __init__(self) -> None:
            self.stdout = io.StringIO("\n".join(rows) + "\n")
            self.stderr = io.StringIO("")

        def poll(self) -> None:
            return None

    process_starts: list[str] = []
    configured_definitions: list[ChannelDefinition] = []
    snapshots: list[object] = []
    displayed_widths: list[str] = []
    displayed_definitions: list[tuple] = []
    displayed_targets = []
    displayed_notices: list[str] = []

    class Dashboard:
        def set_capture_width(self, width: str) -> None:
            displayed_widths.append(width)

        def set_capture_target(self, target):
            displayed_targets.append(target)

        def set_capture_definition(self, definition, *, verified=False):
            displayed_definitions.append((definition, verified))

        def refresh(self, snapshot: object = None) -> None:
            snapshots.append(snapshot)

        def poll_input(self) -> bool:
            return False

        def set_notice(self, message: str) -> None:
            displayed_notices.append(message)

    monotonic = iter(float(value) for value in range(100))
    capabilities = RadioCapabilities(
        frozenset({ChannelWidth.MHZ20, ChannelWidth.MHZ40, ChannelWidth.MHZ80}),
        frozenset({5180, 5200, 5220, 5240}),
        supports_monitor=True,
        source_complete=True,
    )
    monkeypatch.setattr(
        "beacon_live.live._read_radio_capabilities_safely",
        lambda iface: capabilities,
    )
    monkeypatch.setattr(
        "beacon_live.live._read_actual_channel_safely",
        lambda iface, requested: (requested, True),
    )
    monkeypatch.setattr(
        "beacon_live.live.configure_monitor_interface",
        lambda *args, **kwargs: configured_definitions.append(
            kwargs["channel_definition"]
        ),
    )
    monkeypatch.setattr(
        "beacon_live.live.available_tshark_fields",
        lambda: frozenset(field_names),
    )
    monkeypatch.setattr(
        "beacon_live.live.start_tshark_process",
        lambda iface, **kwargs: (process_starts.append(iface) or Process()),
    )
    monkeypatch.setattr(
        "beacon_live.live.terminate_tshark_process",
        lambda process: None,
    )
    monkeypatch.setattr("beacon_live.live.selectors.DefaultSelector", _FakeSelector)
    monkeypatch.setattr(
        "beacon_live.live.time.monotonic",
        lambda: next(monotonic),
    )

    stats_csv = tmp_path / "stats.csv"
    beacons_jsonl = tmp_path / "beacons.jsonl"
    assert run_live(
        interval_seconds=1.0,
        stats_csv=stats_csv,
        beacons_jsonl=beacons_jsonl,
        min_free_bytes=0,
        _dashboard=Dashboard(),
    ) == 0

    assert process_starts == ["wlan0"]
    assert len(configured_definitions) == 1
    assert configured_definitions[0].width is ChannelWidth.MHZ80
    assert configured_definitions[0].center_frequency1_mhz == 5210
    assert displayed_definitions == [(configured_definitions[0], True)]
    assert displayed_widths == ["80"]
    assert displayed_targets == [CaptureTarget("wlan0")]
    assert snapshots
    assert snapshots[-1].history
    assert stats_csv.exists() and beacons_jsonl.exists()
    with stats_csv.open(encoding="utf-8") as input_file:
        logged = list(csv.DictReader(input_file))
    assert logged[-1]["actual_capture_width_mhz"] == "80"
    assert len(displayed_notices) == 2
    assert "exceeds the 1024-byte live snapshot" in displayed_notices[0]
    assert "Fixed capture has partial coverage" in displayed_notices[1]
    captured_error = capsys.readouterr().err
    assert "exceeds the 1024-byte live snapshot" not in captured_error
    assert "fixed capture has partial coverage" not in captured_error.lower()


def _wide_beacon_row(
    field_names: tuple[str, ...],
    *,
    timestamp: float,
    partial: bool = False,
) -> str:
    values = {name: "" for name in field_names}
    values.update(
        {
            "frame.time_epoch": str(timestamp),
            "wlan.fc.type": "0",
            "wlan.fc.subtype": "8",
            "wlan.fc.retry": "0",
            "wlan.bssid": "aa:aa:aa:aa:aa:aa",
            "wlan.ta": "aa:aa:aa:aa:aa:aa",
            "wlan.ra": "ff:ff:ff:ff:ff:ff",
            "wlan.sa": "aa:aa:aa:aa:aa:aa",
            "wlan.da": "ff:ff:ff:ff:ff:ff",
            "wlan.ssid": "Wide",
            "wlan.fixed.beacon": "100",
            "wlan.ht.info.primarychannel": "36",
            "wlan.ht.info.secchanoffset": "1",
            "wlan.vht.op.channelwidth": "1",
            "wlan.vht.op.channelcenter0": "42",
            "wlan.vht.op.channelcenter1": "50" if partial else "",
            "frame.cap_len": "1024",
            "frame.len": "1400",
        }
    )
    return "\t".join(values[name] for name in field_names)


def _wide_data_row(
    field_names: tuple[str, ...],
    *,
    timestamp: float,
    retry: bool,
) -> str:
    values = {name: "" for name in field_names}
    values.update(
        {
            "frame.time_epoch": str(timestamp),
            "wlan.fc.type": "2",
            "wlan.fc.subtype": "0",
            "wlan.fc.retry": str(int(retry)),
            "wlan.bssid": "aa:aa:aa:aa:aa:aa",
            "wlan.ta": "00:11:22:33:44:55",
            "wlan.ra": "aa:aa:aa:aa:aa:aa",
            "wlan.sa": "00:11:22:33:44:55",
            "wlan.da": "aa:aa:aa:aa:aa:aa",
        }
    )
    return "\t".join(values[name] for name in field_names)


class _FakeTsharkProcess:
    def __init__(self) -> None:
        self.stdout = io.StringIO(
            "1000.100\t0\t8\t0\taa:aa:aa:aa:aa:aa\taa:aa:aa:aa:aa:aa\tff:ff:ff:ff:ff:ff\taa:aa:aa:aa:aa:aa\tff:ff:ff:ff:ff:ff\tAlpha\t128\t2\t0\t-45\t256\t100\n"
            "1001.100\t0\t8\t0\taa:aa:aa:aa:aa:aa\taa:aa:aa:aa:aa:aa\tff:ff:ff:ff:ff:ff\taa:aa:aa:aa:aa:aa\tff:ff:ff:ff:ff:ff\tAlpha\t64\t3\t0\t-44\t256\t100\n"
            "1001.200\t2\t0\t1\taa:aa:aa:aa:aa:aa\t10:11:11:11:11:10\taa:aa:aa:aa:aa:aa\t10:11:11:11:11:10\taa:aa:aa:aa:aa:aa\t\t\t\t\t-50\t100\t\n"
            "1001.300\t2\t0\t0\taa:aa:aa:aa:aa:aa\t10:11:11:11:11:10\taa:aa:aa:aa:aa:aa\t10:11:11:11:11:10\taa:aa:aa:aa:aa:aa\t\t\t\t\t-50\t100\t\n"
            "1002.100\t2\t0\t0\taa:aa:aa:aa:aa:aa\t10:11:11:11:11:12\taa:aa:aa:aa:aa:aa\t10:11:11:11:11:12\taa:aa:aa:aa:aa:aa\t\t\t\t\t-50\t100\t\n"
        )
        self.stderr = io.StringIO("")

    def poll(self) -> None:
        return None


class _FakeSelector:
    def __init__(self) -> None:
        self.fileobj: object = None

    def register(self, fileobj: object, events: int) -> None:
        self.fileobj = fileobj

    def select(self, timeout: float) -> list[tuple[SimpleNamespace, None]]:
        return [(SimpleNamespace(fileobj=self.fileobj), None)]

    def close(self) -> None:
        pass


class _ImmediateFuture:
    def __init__(self, callback: object, *args: object) -> None:
        try:
            self._result = callback(*args)  # type: ignore[operator]
            self._error: Optional[Exception] = None
        except Exception as exc:
            self._result = None
            self._error = exc

    def done(self) -> bool:
        return True

    def result(self) -> object:
        if self._error is not None:
            raise self._error
        return self._result


class _ImmediateExecutor:
    def __init__(self, **kwargs: object) -> None:
        pass

    def submit(self, callback: object, *args: object) -> _ImmediateFuture:
        return _ImmediateFuture(callback, *args)

    def shutdown(self, **kwargs: object) -> None:
        pass


def _prepare_one_interval_live_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monotonic_value = -1.0

    def fake_monotonic() -> float:
        nonlocal monotonic_value
        monotonic_value += 1.0
        return monotonic_value

    monkeypatch.setattr(
        "beacon_live.live.configure_monitor_interface",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "beacon_live.live.start_tshark_process",
        lambda iface, **kwargs: _FakeTsharkProcess(),
    )
    monkeypatch.setattr(
        "beacon_live.live.terminate_tshark_process",
        lambda process: None,
    )
    monkeypatch.setattr("beacon_live.live.selectors.DefaultSelector", _FakeSelector)
    monkeypatch.setattr("beacon_live.live.ThreadPoolExecutor", _ImmediateExecutor)
    monkeypatch.setattr("beacon_live.live.time.monotonic", fake_monotonic)


def _field_args(command: list[str]) -> list[str]:
    fields: list[str] = []
    for index, value in enumerate(command):
        if value == "-e":
            fields.append(command[index + 1])
    return fields
