import ast
import json
import importlib.util
import signal
import sys
import threading
from datetime import datetime
from pathlib import Path
from types import FunctionType
from types import ModuleType
from typing import Optional

import pytest

from integration.wlanpi_fpms import channel_utilization


@pytest.fixture(autouse=True)
def isolated_backend_settings(monkeypatch, tmp_path):
    monkeypatch.delenv('WLANPI_UTILIZATION_CAPTURE_BACKEND', raising=False)
    monkeypatch.delenv('WLANPI_UTILIZATION_RUNTIME_MODE', raising=False)
    monkeypatch.setattr(channel_utilization, 'BACKEND_CONFIG', tmp_path / 'fpms.json')
    # Legacy foreground lifecycle tests opt into standalone explicitly.
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"standalone"}')
    monkeypatch.setattr(channel_utilization, '_managed_session_status', lambda: None)


def test_managed_fpms_menu_uses_utilization_and_has_explicit_stop():
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    command = channel_utilization.build_launch_command(band="2.4", channel=1, logging=False)
    assert command[0].endswith("/wlanpi-utilization")
    assert "--managed" in command
    menu = channel_utilization.build_channel_utilization_menu({})
    assert menu["name"] == "Utilization"
    assert [item["name"] for item in menu["action"]] == ["2.4 GHz", "5 GHz", "6 GHz PSC", "6 GHz All"]
    assert "Stop Session" not in [item["name"] for item in menu["action"][0]["action"][0]["action"]]
    assert [item["name"] for item in menu["action"][0]["action"][0]["action"]] == ["Start Session", "Start + Log", "Start Logging", "Start Export"]


def test_new_fpms_install_defaults_to_managed_but_preserves_explicit_standalone():
    channel_utilization.BACKEND_CONFIG.unlink()
    assert channel_utilization.configured_runtime_mode() == "managed"
    assert "--managed" in channel_utilization.build_launch_command(band="5", channel=36, logging=False)
    channel_utilization.BACKEND_CONFIG.write_text('{"capture_backend":"direct"}')
    assert channel_utilization.configured_runtime_mode() == "managed"
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"standalone"}')
    assert channel_utilization.configured_runtime_mode() == "standalone"


def _live_menu():
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    state = {"display_state": "menu", "current_menu_location": [0, 0, 0]}
    menu = _open_managed_menu(state)
    root = [{"name": "Apps", "action": [menu, {"name": "Other", "action": []}]}]
    controller = state["channel_utilization_menu_poll"].__self__
    now = [0.0]
    controller.app.clock = lambda: now[0]
    controller.last_poll = 0.0
    return state, menu, root, controller, now


def _poll_menu(root, controller, now):
    now[0] += channel_utilization.MENU_POLL_SECONDS
    controller.poll(root)
    controller.worker.join(timeout=1)
    assert not controller.worker.is_alive()
    return controller.poll(root)


def test_visible_menu_tracks_external_session_and_logging_changes_and_keeps_selection(monkeypatch):
    state, menu, root, controller, now = _live_menu()
    current = None
    monkeypatch.setattr(channel_utilization, "_managed_session_status", lambda: current)
    idle_names = [item["name"] for item in menu["action"]]
    # An external start can arrive while the user is in a channel submenu.
    state["current_menu_location"] = [0, 0, 1, 0, 1]
    current = {"session_id": "a" * 32, "phase": "running", "config": {"band": "5", "channel": "36"},
               "logging": {"active": False}}
    assert _poll_menu(root, controller, now)
    assert [item["name"] for item in menu["action"]] == ["Connect Session", "Stop Session", "Start Logging", "Start Export"]
    assert state["current_menu_location"] == [0, 0, 0]
    state["current_menu_location"][-1] = 2
    current = dict(current, logging={"active": True})
    assert _poll_menu(root, controller, now)
    assert [item["name"] for item in menu["action"]] == ["Connect Session", "Stop Session", "Stop Logging", "Start Export"]
    assert state["current_menu_location"][-1] == 2
    assert not _poll_menu(root, controller, now)  # No unnecessary redraws.
    current = None
    assert _poll_menu(root, controller, now)
    assert [item["name"] for item in menu["action"]] == idle_names
    assert state["current_menu_location"] == [0, 0, 0]


def test_status_poll_is_bounded_off_thread_and_does_not_change_menu_until_ui_consumes_it(monkeypatch):
    state, menu, root, controller, now = _live_menu()
    entered, release = threading.Event(), threading.Event()
    reads = []
    def status():
        reads.append(threading.current_thread().name)
        entered.set()
        assert release.wait(timeout=2)
        return {"phase": "running", "config": {"band": "6", "channel": "5"}, "logging": {"active": True}}
    monkeypatch.setattr(channel_utilization, "_managed_session_status", status)
    now[0] = 2
    try:
        assert not controller.poll(root)
        assert entered.wait(timeout=1)
        for _ in range(5):
            assert not controller.poll(root)
        assert reads == ["utilization-menu-status"]
        assert menu["action"][0]["name"] == "2.4 GHz"
    finally:
        release.set()
        controller.worker.join(timeout=1)
    assert menu["action"][0]["name"] == "2.4 GHz"
    assert controller.poll(root)
    assert menu["action"][0]["name"] == "Connect Session"


@pytest.mark.parametrize("location,display", [([0, 1, 0], "menu"), ([0, 0], "menu"), ([0, 0, 0], "page")])
def test_menu_does_not_poll_other_apps_parent_menu_or_active_display(monkeypatch, location, display):
    state, menu, root, controller, now = _live_menu()
    monkeypatch.setattr(channel_utilization, "_managed_session_status", lambda: pytest.fail("unneeded poll"))
    state.update(current_menu_location=location, display_state=display)
    now[0] = 10
    assert not controller.poll(root)
    assert controller.worker is None


def test_stale_background_read_cannot_replace_status_from_a_new_menu_action(monkeypatch):
    state, menu, root, controller, now = _live_menu()
    entered, release = threading.Event(), threading.Event()
    current = {"phase": "running", "config": {"band": "6", "channel": "5"}}
    def status():
        if threading.current_thread() is threading.main_thread():
            return current
        entered.set()
        assert release.wait(timeout=2)
        return None  # Read before an external start.
    monkeypatch.setattr(channel_utilization, "_managed_session_status", status)
    now[0] = 2
    try:
        controller.poll(root)
        assert entered.wait(timeout=1)
        state["option_selected"] = menu["action"]
        controller.enter()
    finally:
        release.set()
        controller.worker.join(timeout=1)
    assert not controller.poll(root)
    assert menu["action"][0]["name"] == "Connect Session"


def test_menu_poll_recovers_after_status_failure(monkeypatch):
    state, menu, root, controller, now = _live_menu()
    def unavailable():
        raise OSError("service unavailable")
    monkeypatch.setattr(channel_utilization, "_managed_session_status", unavailable)
    assert _poll_menu(root, controller, now)
    assert [item["name"] for item in menu["action"]] == ["Session unavailable"]
    monkeypatch.setattr(channel_utilization, "_managed_session_status", lambda: None)
    assert _poll_menu(root, controller, now)
    assert menu["action"][0]["name"] == "2.4 GHz"


def test_managed_stop_logging_targets_external_owner_and_reports_request(monkeypatch):
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    current = {"session_id": "a" * 32, "phase": "running", "config": {"band": "6", "channel": "5"},
               "logging": {"active": True}}
    monkeypatch.setattr(channel_utilization, "_managed_session_status", lambda: current)
    calls, messages = [], []
    monkeypatch.setattr(channel_utilization, "_set_managed_logging", lambda state, enabled: calls.append((state["session_id"], enabled)))
    monkeypatch.setattr(channel_utilization, "_display_status", lambda state, message: messages.append(message))
    menu = _open_managed_menu({})
    assert [item["name"] for item in menu["action"]] == ["Connect Session", "Stop Session", "Stop Logging", "Start Export"]
    menu["action"][2]["action"]()
    assert calls == [(current["session_id"], False)]
    assert messages == [f"Logging stop requested: Ch 5 5975 MHz Log folder: {channel_utilization.LOG_DIR}"]


def _open_managed_menu(state):
    menu = channel_utilization.build_channel_utilization_menu(state)
    state["option_selected"] = menu["action"]
    state["channel_utilization_menu_enter"]()
    return menu


def test_all_managed_menu_leaves_are_functions_accepted_by_native_fpms():
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    menu = channel_utilization.build_channel_utilization_menu({})
    def check(items):
        for item in items:
            action = item["action"]
            if isinstance(action, list):
                check(action)
            else:
                assert isinstance(action, FunctionType), item["name"]
    check(menu["action"])


@pytest.mark.parametrize("failure", [False, True])
def test_native_fpms_stop_menu_action_sends_current_session_id_and_reports_failure(monkeypatch, failure):
    import subprocess
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    calls, messages, errors = [], [], []
    identifier = "a" * 32
    monkeypatch.setattr(channel_utilization, "_managed_session_status", lambda: {
        "phase": "running", "session_id": identifier, "config": {"band": "5", "channel": "36"},
    })
    def run(command, **kwargs):
        calls.append(command)
        if command[1:3] == ["session", "status"]:
            return subprocess.CompletedProcess(command, 0, json.dumps({"phase": "running", "session_id": identifier}), "")
        return subprocess.CompletedProcess(command, 1 if failure else 0, "", "fixture stop failed" if failure else "")
    monkeypatch.setattr(channel_utilization.subprocess, "run", run)
    monkeypatch.setattr(channel_utilization, "_display_status", lambda state, text: messages.append(text))
    monkeypatch.setattr(channel_utilization, "_display_error", lambda state, text: errors.append(text))
    menu = _open_managed_menu({})
    action = next(item["action"] for item in menu["action"] if item["name"] == "Stop Session")
    # Match FPMS's native dispatcher, not a direct method call that bypasses it.
    if isinstance(action, FunctionType):
        action()
    assert calls[-1][1:] == ["session", "stop", "--session-id", identifier, "--summary"]
    assert bool(errors) is failure
    assert messages == ([] if failure else ["Session stopping"])


def test_native_fpms_resume_menu_action_opens_existing_session(monkeypatch):
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    calls = []
    monkeypatch.setattr(channel_utilization, "_managed_session_status", lambda: {
        "phase": "running", "config": {"band": "5", "channel": "36"},
    })
    monkeypatch.setattr(channel_utilization.ChannelUtilizationApp, "resume", lambda self: calls.append("resume"))
    action = _open_managed_menu({})["action"][0]["action"]
    if isinstance(action, FunctionType):
        action()
    assert calls == ["resume"]


def test_managed_fpms_exit_detaches_without_disabling_shared_logging(monkeypatch, tmp_path):
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", tmp_path / "frame.ppm")
    processes = []

    def popen(command, **kwargs):
        process = _FakeProcess(command)
        processes.append(process)
        return process

    state = {}
    app = channel_utilization.ChannelUtilizationApp(state, popen=popen)
    app.launch(band="2.4", channel=1, logging=True)
    before = channel_utilization._logging_control_path().read_bytes()
    state["page_exit_handler"]()
    assert processes[0].signal_received == signal.SIGINT
    assert channel_utilization._logging_control_path().read_bytes() == before


def test_managed_fpms_display_can_join_logging_only_session(monkeypatch, tmp_path):
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", tmp_path / "frame.ppm")
    processes = []

    def popen(command, **kwargs):
        process = _FakeProcess(command)
        processes.append(process)
        return process

    state = {}
    app = channel_utilization.ChannelUtilizationApp(state, popen=popen)
    app.start_logging_only(band="2.4", channel=1)
    app.launch(band="2.4", channel=1, logging=False)
    assert len(processes) == 2
    assert all("--managed" in process.command for process in processes)
    state["page_exit_handler"]()
    # These are renderer proxies; ending the display does not signal the
    # logging proxy or disable logging in the capture owner.
    assert processes[0].signal_received is None


@pytest.mark.parametrize("resume", [False, True])
def test_fpms_opens_existing_tuning_preserves_logging_and_reports_attachment(monkeypatch, tmp_path, resume):
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", tmp_path / "frame.ppm")
    running = {"session_id": "a" * 32, "phase": "running", "config": {"band": "6", "channel": "5"},
               "logging": {"active": True}}
    monkeypatch.setattr(channel_utilization, "_managed_session_status", lambda: running)
    messages, processes = [], []
    monkeypatch.setattr(channel_utilization._DisplaySession, "show_status", lambda self, message: messages.append(message))
    monkeypatch.setattr(channel_utilization._DisplaySession, "start_display", lambda self: None)
    def popen(command):
        process = _FakeProcess(command)
        processes.append(process)
        return process
    state = {}
    app = channel_utilization.ChannelUtilizationApp(state, popen=popen)
    if resume:
        app.resume()
    else:
        app.launch(band="2.4", channel=11, logging=False)
    command = processes[0].command
    assert command[command.index("--band") + 1] == "6"
    assert command[command.index("--channel") + 1] == "5"
    assert command[command.index("--logging-initial-state") + 1] == "disabled"
    assert ("--attach" in command) is resume
    assert state["channel_utilization_session"].logging_enabled
    assert messages == ["6 GHz · Ch 5"]
    before = channel_utilization._logging_control_path().read_bytes()
    state["page_exit_handler"]()
    assert channel_utilization._logging_control_path().read_bytes() == before


def test_fpms_resume_with_no_session_does_not_start_capture(monkeypatch):
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    messages = []
    monkeypatch.setattr(channel_utilization, "_display_status", lambda state, message: messages.append(message))
    app = channel_utilization.ChannelUtilizationApp({}, popen=lambda *args: pytest.fail("started a session"))
    app.resume()
    assert "No running session" in messages[0]


@pytest.mark.parametrize("origin", ["fpms", "external", "fpms_logging"])
def test_managed_page_refresh_is_not_another_connection(monkeypatch, tmp_path, origin):
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", tmp_path / "frame.ppm")
    monkeypatch.setattr(channel_utilization._DisplaySession, "start_display", lambda self: None)
    running = {"session_id": "a" * 32, "phase": "running",
               "config": {"band": "6", "channel": "5"}, "logging": {"active": True}}
    current = running if origin == "external" else None
    reads, messages, processes = [], [], []
    def status():
        reads.append(True)
        return current
    def popen(command, **kwargs):
        process = _FakeProcess(command)
        processes.append(process)
        return process
    monkeypatch.setattr(channel_utilization, "_managed_session_status", status)
    monkeypatch.setattr(channel_utilization._DisplaySession, "show_status", lambda self, message: messages.append(message))
    state = {}
    app = channel_utilization.ChannelUtilizationApp(state, popen=popen)
    if origin == "fpms_logging":
        app.start_logging_only(band="6", channel=5)
        current = running
    app.launch(band="6", channel=5, logging=False)
    current = running
    session = state["channel_utilization_session"]
    handlers = {key: value for key, value in state.items() if key.startswith("page_")}
    controls_before = channel_utilization._logging_control_path().read_bytes()
    read_count = len(reads)
    for _ in range(10):
        # Native FPMS reruns both channel actions and Connect actions.
        app.launch(band="2.4", channel=11, logging=True)
        app.resume()
    assert len(reads) == read_count
    assert len(messages) == (1 if origin == "external" else 0)
    assert len(processes) == (2 if origin == "fpms_logging" else 1)
    assert state["channel_utilization_session"] is session
    assert {key: value for key, value in state.items() if key.startswith("page_")} == handlers
    assert channel_utilization._logging_control_path().read_bytes() == controls_before
    session.stop()
    if origin == "fpms_logging":
        state["channel_utilization_logging_session"].stop()


def test_managed_menu_status_failure_does_not_offer_new_capture(monkeypatch):
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    def unavailable():
        raise OSError("broker unavailable")
    monkeypatch.setattr(channel_utilization, "_managed_session_status", unavailable)
    menu = _open_managed_menu({})
    assert [item["name"] for item in menu["action"]] == ["Session unavailable"]


@pytest.mark.parametrize("action", ["logging_only", "start_log"])
def test_already_running_logging_is_reported_without_reenabling_or_another_proxy(monkeypatch, tmp_path, action):
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", tmp_path / "frame.ppm")
    monkeypatch.setattr(channel_utilization._DisplaySession, "start_display", lambda self: None)
    running = {"phase": "running", "config": {"band": "6", "channel": "5"},
               "logging": {"active": True, "paths": ["existing.csv"]}}
    monkeypatch.setattr(channel_utilization, "_managed_session_status", lambda: running)
    monkeypatch.setattr(channel_utilization.subprocess, "run", lambda *args, **kwargs: pytest.fail("logging control issued"))
    messages, commands = [], []
    monkeypatch.setattr(channel_utilization, "_display_status", lambda state, message: messages.append(message))
    monkeypatch.setattr(channel_utilization._DisplaySession, "show_status", lambda self, message: messages.append(message))
    def popen(command):
        commands.append(command)
        return _FakeProcess(command)
    app = channel_utilization.ChannelUtilizationApp({}, popen=popen)
    if action == "logging_only":
        app.start_logging_only(band="2.4", channel=1)
        assert commands == []
    else:
        app.launch(band="2.4", channel=1, logging=True)
        assert len(commands) == 1
        assert commands[0][commands[0].index("--logging-initial-state") + 1] == "disabled"
        app.g_vars["page_exit_handler"]()
    assert len(messages) == 1 and "Logging already being saved" in messages[0]
    assert "Ch 5 5975 MHz" in messages[0]


def test_start_logging_uses_owner_status_after_logging_was_stopped_elsewhere(monkeypatch):
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    running = {"phase": "running", "session_id": "current-owner", "config": {"band": "5", "channel": "36"},
               "logging": {"active": False}}
    monkeypatch.setattr(channel_utilization, "_managed_session_status", lambda: running)
    calls, messages = [], []
    def run(command, **kwargs):
        calls.append(command)
        return channel_utilization.subprocess.CompletedProcess(command, 0, "", "")
    monkeypatch.setattr(channel_utilization.subprocess, "run", run)
    monkeypatch.setattr(channel_utilization, "_display_status", lambda state, message: messages.append(message))
    app = channel_utilization.ChannelUtilizationApp({}, popen=lambda *a, **k: pytest.fail("unneeded proxy"))
    app.start_logging_only(band="2.4", channel=1)
    assert calls[0][1:] == ["session", "logging", "--session-id", "current-owner", "--enabled", "yes", "--summary"]
    assert messages[0].startswith("Logging requested: Ch 36")


@pytest.mark.parametrize("mode", [None, [], "invalid"])
def test_invalid_fpms_runtime_mode_fails_before_capture(mode):
    channel_utilization.BACKEND_CONFIG.write_text(json.dumps({"runtime_mode": mode}))
    command = channel_utilization.build_launch_command(band="2.4", channel=1, logging=False)
    assert "--invalid-runtime-mode" in command


@pytest.mark.parametrize('logging,logging_only', [(False, False), (True, False), (True, True)])
def test_fpms_core_setting_applies_to_every_launch_mode(logging, logging_only):
    channel_utilization.BACKEND_CONFIG.write_text('{"capture_backend":"core"}')
    command = channel_utilization.build_launch_command(band='2.4', channel=1,
        logging=logging, logging_only=logging_only)
    assert command[0] == '/opt/wlanpi-beacon-live/bin/wlanpi-utilization'
    assert command[command.index('--capture-backend') + 1] == 'core'


def test_core_fpms_menu_excludes_unrepresentable_band_defaults():
    channel_utilization.BACKEND_CONFIG.write_text('{"capture_backend":"core"}')
    menu = channel_utilization.build_channel_utilization_menu({})
    five = next(item for item in menu['action'] if item['name'] == '5 GHz')
    names = [item['name'] for item in five['action']]
    for channel in (153, 157, 161, 169, 173, 177):
        assert not any(name.startswith(f'Ch {channel} ') for name in names)
    assert any(name.startswith('Ch 149 ') for name in names)
    assert any(name.startswith('Ch 165 ') for name in names)


def test_fpms_initial_default_is_core_and_preserves_direct(monkeypatch):
    assert channel_utilization.configured_capture_backend() == 'core'
    channel_utilization.BACKEND_CONFIG.write_text('{"capture_backend":"direct"}')
    assert channel_utilization.configured_capture_backend() == 'direct'
    monkeypatch.setenv('WLANPI_UTILIZATION_CAPTURE_BACKEND', 'core')
    assert channel_utilization.configured_capture_backend() == 'core'


@pytest.mark.parametrize('value', ['broken-json', '[]', '{"capture_backend":null}',
    '{"capture_backend":{}}', '{"capture_backend":"automatic"}'])
def test_invalid_fpms_configuration_never_falls_back_to_direct(value):
    channel_utilization.BACKEND_CONFIG.write_text(value)
    command = channel_utilization.build_launch_command(band='2.4', channel=1, logging=False)
    assert command[command.index('--capture-backend') + 1] == 'invalid'


@pytest.mark.parametrize('logging_only', [False, True])
def test_core_menu_exit_allows_stop_acknowledgement_and_radio_cleanup(tmp_path, monkeypatch, logging_only):
    channel_utilization.BACKEND_CONFIG.write_text('{"capture_backend":"core","runtime_mode":"standalone"}')
    monkeypatch.setattr(channel_utilization, 'FRAME_PATH', tmp_path / 'frame.ppm')
    processes = []
    def popen(command, **kw):
        result = _FakeProcess(command)
        processes.append(result)
        return result
    state = {}
    app = channel_utilization.ChannelUtilizationApp(state, popen=popen)
    if logging_only:
        app.start_logging_only(band='2.4', channel=1)
        app.stop_logging()
    else:
        app.launch(band='2.4', channel=1, logging=False)
        state['page_exit_handler']()
    assert processes[0].signal_received == signal.SIGINT
    assert processes[0].wait_timeout == channel_utilization.CORE_CAPTURE_STOP_TIMEOUT_SECONDS


def test_fpms_menu_is_band_channel_then_display_mode() -> None:
    menu = channel_utilization.build_channel_utilization_menu({})

    assert menu["name"] == "Utilization"
    bands = menu["action"]
    assert isinstance(bands, list)
    assert [band["name"] for band in bands] == [
        "2.4 GHz",
        "5 GHz",
        "6 GHz PSC",
        "6 GHz All",
    ]

    six_all = bands[-1]["action"]
    assert six_all[0]["name"] == "Ch 1 5955 MHz"
    assert six_all[1]["name"] == "PSC 5 5975 MHz"
    assert [item["name"] for item in six_all[1]["action"]] == [
        "Start Session",
        "Start + Log",
        "Start Logging",
        "Stop Logging",
    ]
    five_ghz = bands[1]["action"]
    assert five_ghz[-1]["name"] == "Ch 181 5905 MHz"


def test_fpms_launch_command_enables_both_logs_together() -> None:
    display_only = channel_utilization.build_launch_command(
        band="5", channel=36, logging=False
    )
    display_and_log = channel_utilization.build_launch_command(
        band="6", channel=5, logging=True
    )

    assert display_only[:9] == [
        "/opt/wlanpi-beacon-live/bin/wlanpi-utilization",
        "--iface",
        "auto",
        "--band",
        "5",
        "--channel",
        "36",
        "--lcd-frame",
        "/run/wlanpi-beacon-live/display.ppm",
    ]
    assert "--stats-csv" in display_only
    assert "--beacons-jsonl" in display_only
    assert "--logging-control" in display_only
    assert "--logging-status" in display_only
    assert "--stats-csv" in display_and_log
    assert "--beacons-jsonl" in display_and_log
    assert display_and_log[display_and_log.index("--log-dir") :][:2] == [
        "--log-dir",
        "/var/log/wlanpi-beacon-live",
    ]


def test_fpms_logging_only_command_uses_same_runtime_without_lcd() -> None:
    command = channel_utilization.build_launch_command(
        band="5",
        channel=36,
        logging=True,
        logging_only=True,
    )

    assert "--logging-only" in command
    assert "--lcd-frame" not in command
    assert "--stats-csv" in command
    assert "--beacons-jsonl" in command
    assert "--logging-control" in command


def test_start_and_stop_logging_only_owns_one_background_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = tmp_path / "display.ppm"
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", frame)
    processes: list[_FakeProcess] = []
    launch_options: list[dict[str, object]] = []

    def fake_popen(command: list[str], **kwargs: object) -> _FakeProcess:
        process = _FakeProcess(command)
        processes.append(process)
        launch_options.append(kwargs)
        return process

    app = channel_utilization.ChannelUtilizationApp({}, popen=fake_popen)
    app.start_logging_only(band="5", channel=36)
    app.start_logging_only(band="5", channel=36)

    assert len(processes) == 1
    assert "--logging-only" in processes[0].command
    assert launch_options == [
        {
            "stdin": channel_utilization.subprocess.DEVNULL,
            "start_new_session": True,
        }
    ]
    control = json.loads(
        frame.with_name("logging.control.json").read_text(encoding="utf-8")
    )
    assert control == {"logging_enabled": True}

    app.stop_logging()

    assert processes[0].signal_received == signal.SIGINT
    assert "channel_utilization_logging_session" not in app.g_vars
    control = json.loads(
        frame.with_name("logging.control.json").read_text(encoding="utf-8")
    )
    assert control == {"logging_enabled": False}


def test_logging_only_actions_return_to_menu_and_stop_from_another_channel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = tmp_path / "display.ppm"
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", frame)
    processes: list[_FakeProcess] = []
    messages: list[str] = []
    original_display_status = channel_utilization._display_status

    def fake_popen(command: list[str], **kwargs: object) -> _FakeProcess:
        process = _FakeProcess(command)
        processes.append(process)
        return process

    def capture_status(g_vars: dict[str, object], message: str) -> None:
        messages.append(message)
        original_display_status(g_vars, message)

    monkeypatch.setattr(channel_utilization, "_display_status", capture_status)
    g_vars: dict[str, object] = {"display_state": "page"}
    app = channel_utilization.ChannelUtilizationApp(g_vars, popen=fake_popen)
    menu = channel_utilization._band_menu(app, "5 GHz", "5", (36, 40))
    channels = menu["action"]
    assert isinstance(channels, list)

    channel_36_actions = channels[0]["action"]
    channel_40_actions = channels[1]["action"]
    assert isinstance(channel_36_actions, list)
    assert isinstance(channel_40_actions, list)
    assert isinstance(channel_36_actions[2]["action"], FunctionType)
    assert isinstance(channel_40_actions[3]["action"], FunctionType)
    channel_36_actions[2]["action"]()

    assert g_vars["display_state"] == "menu"
    assert len(processes) == 1

    # FPMS changes the state to page immediately before invoking a menu action.
    g_vars["display_state"] = "page"
    channel_40_actions[3]["action"]()

    assert g_vars["display_state"] == "menu"
    assert processes[0].signal_received == signal.SIGINT
    assert "channel_utilization_logging_session" not in g_vars
    assert messages == [
        (
            "Logging started: Ch 36 5180 MHz "
            "Log folder: /var/log/wlanpi-beacon-live"
        ),
        (
            "Logging stopped: Ch 36 5180 MHz "
            "Log folder: /var/log/wlanpi-beacon-live"
        ),
    ]


def test_stop_logging_with_display_keeps_capture_process_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = tmp_path / "display.ppm"
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", frame)
    processes: list[_FakeProcess] = []

    def fake_popen(command: list[str]) -> _FakeProcess:
        process = _FakeProcess(command)
        processes.append(process)
        return process

    app = channel_utilization.ChannelUtilizationApp({}, popen=fake_popen)
    app.launch(band="5", channel=36, logging=True)
    app.stop_logging()

    assert len(processes) == 1
    assert processes[0].poll() is None
    assert "channel_utilization_session" in app.g_vars
    assert json.loads(
        frame.with_name("logging.control.json").read_text(encoding="utf-8")
    ) == {"logging_enabled": False}

    session = app.g_vars["channel_utilization_session"]
    session.stop()


def test_display_and_log_start_message_is_shown_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = tmp_path / "display.ppm"
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", frame)
    messages: list[str] = []
    monkeypatch.setattr(
        channel_utilization,
        "_display_page_status",
        lambda g_vars, message: messages.append(message),
    )

    app = channel_utilization.ChannelUtilizationApp(
        {},
        popen=lambda command: _FakeProcess(command),
    )
    app.launch(band="5", channel=36, logging=True)
    app.launch(band="5", channel=36, logging=True)

    assert messages == [
        (
            "Logging started: Ch 36 5180 MHz "
            "Log folder: /var/log/wlanpi-beacon-live"
        )
    ]

    session = app.g_vars["channel_utilization_session"]
    session.stop()


def test_display_low_disk_message_is_shown_once_and_logging_stays_stopped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = tmp_path / "display.ppm"
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", frame)
    monkeypatch.setattr(channel_utilization, "LOG_DIR", log_dir)
    messages: list[str] = []
    monkeypatch.setattr(
        channel_utilization,
        "_display_page_status",
        lambda g_vars, message: messages.append(message),
    )

    app = channel_utilization.ChannelUtilizationApp(
        {},
        popen=lambda command: _FakeProcess(command),
    )
    app.launch(band="5", channel=36, logging=True)
    session = app.g_vars["channel_utilization_session"]
    frame.with_name("logging.status.json").write_text(
        json.dumps({"reason": "disk_space_nearly_full"}),
        encoding="utf-8",
    )

    session._check_logging_status()
    session._check_logging_status()
    # FPMS can invoke the active page action again during refresh. It must not
    # re-enable logging or repeat either notification after a low-disk stop.
    app.launch(band="5", channel=36, logging=True)

    assert session.logging_enabled is False
    assert messages == [
        f"Logging started: Ch 36 5180 MHz Log folder: {log_dir}",
        (
            "Logging stopped - disk nearly full: Ch 36 5180 MHz "
            f"Log folder: {log_dir}"
        ),
    ]

    session.stop()


def test_left_exit_handler_interrupts_child_and_clears_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('WLANPI_UTILIZATION_CAPTURE_BACKEND', 'direct')
    frame = tmp_path / "display.ppm"
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", frame)
    processes: list[_FakeProcess] = []

    def fake_popen(command: list[str]) -> _FakeProcess:
        process = _FakeProcess(command)
        processes.append(process)
        return process

    g_vars: dict[str, object] = {
        "display_state": "menu",
        "start_up": True,
    }
    app = channel_utilization.ChannelUtilizationApp(g_vars, popen=fake_popen)

    app.launch(band="5", channel=36, logging=False)
    exit_handler = g_vars["page_exit_handler"]
    assert callable(exit_handler)
    exit_handler()

    assert len(processes) == 1
    assert processes[0].signal_received == signal.SIGINT
    assert processes[0].wait_timeout == channel_utilization.CAPTURE_STOP_TIMEOUT_SECONDS
    assert "channel_utilization_session" not in g_vars
    assert "page_exit_handler" not in g_vars
    assert "page_up_handler" not in g_vars
    assert "page_down_handler" not in g_vars
    assert "page_key1_handler" not in g_vars
    assert "page_key2_handler" not in g_vars
    assert "page_key3_handler" not in g_vars


def test_display_auxiliary_buttons_are_overridden_and_key3_saves_screenshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = tmp_path / "display.ppm"
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", frame)
    monkeypatch.setattr(channel_utilization, "LOG_DIR", log_dir)
    processes: list[_FakeProcess] = []
    messages: list[str] = []
    rotations: list[str] = []
    original_page_status = channel_utilization._display_page_status

    def fake_popen(command: list[str]) -> _FakeProcess:
        process = _FakeProcess(command)
        processes.append(process)
        return process

    def capture_page_status(g_vars: dict[str, object], message: str) -> None:
        messages.append(message)
        original_page_status(g_vars, message)

    monkeypatch.setattr(
        channel_utilization,
        "_display_page_status",
        capture_page_status,
    )
    monkeypatch.setattr(
        channel_utilization, "_redraw_current_frame",
        lambda state: rotations.append("redraw"),
    )

    g_vars: dict[str, object] = {
        "display_state": "menu",
        "image": _FakeScreenshotImage(b"current-screen"),
        "channel_utilization_toggle_orientation": lambda: rotations.append("rotate"),
    }
    app = channel_utilization.ChannelUtilizationApp(
        g_vars,
        popen=fake_popen,
        wall_clock=lambda: datetime(2026, 7, 20, 14, 30, 5, 123456),
    )
    app.launch(band="5", channel=36, logging=True)
    session = g_vars["channel_utilization_session"]
    session.current_screen_name = "Retry Percentage"
    session.navigate_down()

    key1 = g_vars["page_key1_handler"]
    key2 = g_vars["page_key2_handler"]
    key3 = g_vars["page_key3_handler"]
    assert callable(key1)
    assert callable(key2)
    assert callable(key3)
    assert key1() is None
    assert key2() is None
    assert rotations == ["rotate", "redraw"]
    assert key3() == log_dir / (
        "20260720-143005-123456_retry-percentage_5180MHz.png"
    )

    screenshots = list(log_dir.glob("*.png"))
    assert [path.name for path in screenshots] == [
        "20260720-143005-123456_retry-percentage_5180MHz.png"
    ]
    assert screenshots[0].read_bytes() == b"current-screen"
    assert g_vars["display_state"] == "page"
    assert processes[0].poll() is None
    assert session.screen_offset == 1
    assert json.loads(
        frame.with_suffix(".control.json").read_text(encoding="utf-8")
    ) == {"active_screen_offset": 1}
    assert json.loads(
        frame.with_name("logging.control.json").read_text(encoding="utf-8")
    ) == {"logging_enabled": True}
    assert messages == [
        (
            "Logging started: Ch 36 5180 MHz "
            f"Log folder: {log_dir}"
        ),
        f"Screenshot saved: {log_dir}",
    ]

    session.stop()
    assert messages[-1] == (
        "Logging stopped: Ch 36 5180 MHz "
        f"Log folder: {log_dir}"
    )
    assert g_vars["display_state"] == "page"


@pytest.mark.parametrize("with_image", [False, True])
def test_key2_uses_native_rotation_and_keeps_capture_and_navigation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_image: bool,
) -> None:
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", tmp_path / "display.ppm")
    monkeypatch.setattr(channel_utilization._DisplaySession, "start_display", lambda session: None)
    image = _FakeScreenshotImage(b"same graph and history") if with_image else None
    persisted = []
    painted = []
    oled = ModuleType("fpms.modules.wlanpi_oled")
    oled.orientation = "normal"
    oled.drawImage = lambda frame: painted.append((oled.orientation, frame))
    fpms = ModuleType("fpms")
    modules = ModuleType("fpms.modules")
    fpms.modules = modules
    modules.wlanpi_oled = oled
    for name, module in (("fpms", fpms), ("fpms.modules", modules), ("fpms.modules.wlanpi_oled", oled)):
        monkeypatch.setitem(sys.modules, name, module)

    state = {"display_orientation": "normal", "image": image}
    fixture = Path(__file__).parent / "fixtures" / "fpms_1_4_24" / "fpms.py"
    tree = ast.parse(fixture.read_text())
    toggle = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "toggle_display_orientation"
    )
    namespace = {
        "g_vars": state,
        "DISPLAY_ORIENTATION_NORMAL": "normal",
        "DISPLAY_ORIENTATION_FLIPPED": "flipped",
        "oled": oled,
        "save_value": lambda *args: persisted.append(args),
    }
    exec(compile(ast.Module(body=[toggle], type_ignores=[]), str(fixture), "exec"), namespace)
    state["channel_utilization_toggle_orientation"] = namespace["toggle_display_orientation"]
    processes = []
    def popen(command):
        process = _FakeProcess(command)
        processes.append(process)
        return process

    app = channel_utilization.ChannelUtilizationApp(state, popen=popen)
    app.launch(band="2.4", channel=1, logging=False)
    session = state["channel_utilization_session"]
    session.navigate_down()
    session.current_screen_name = "Admission"
    controls_before = channel_utilization._screen_control_path(channel_utilization.FRAME_PATH).read_bytes()
    logging_before = channel_utilization._logging_control_path().read_bytes()
    key2 = state["page_key2_handler"]
    try:
        key2()
        assert oled.orientation == "flipped"
        key2()
        assert oled.orientation == "normal"
        assert persisted == [
            ("display", "orientation", "flipped"),
            ("display", "orientation", "normal"),
        ]
        assert painted == ([("flipped", image), ("normal", image)] if with_image else [])
        assert state["image"] is image
        assert state["display_state"] == "page"
        assert state["drawing_in_progress"] is False
        assert state["channel_utilization_session"] is session
        assert session.current_screen_name == "Admission"
        assert session.screen_offset == 1
        assert len(processes) == 1 and processes[0].poll() is None
        assert processes[0].signal_received is None
        assert channel_utilization._screen_control_path(channel_utilization.FRAME_PATH).read_bytes() == controls_before
        assert channel_utilization._logging_control_path().read_bytes() == logging_before
    finally:
        session.stop()


def test_rotation_failure_releases_drawing_flag_and_keeps_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", tmp_path / "display.ppm")
    monkeypatch.setattr(channel_utilization._DisplaySession, "start_display", lambda session: None)
    def failed_rotation():
        raise OSError("orientation could not be saved")
    state = {"channel_utilization_toggle_orientation": failed_rotation}
    app = channel_utilization.ChannelUtilizationApp(state, popen=lambda command: _FakeProcess(command))
    app.launch(band="2.4", channel=1, logging=False)
    session = state["channel_utilization_session"]
    try:
        state["page_key2_handler"]()
        assert state["drawing_in_progress"] is False
        assert state["display_state"] == "page"
        assert session.process.poll() is None
        assert "orientation could not be saved" in caplog.text
    finally:
        session.stop()


def test_up_down_navigation_keeps_one_capture_process_and_debounces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = tmp_path / "display.ppm"
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", frame)
    processes: list[_FakeProcess] = []
    now = 10.0

    def fake_popen(command: list[str]) -> _FakeProcess:
        process = _FakeProcess(command)
        processes.append(process)
        return process

    app = channel_utilization.ChannelUtilizationApp(
        {},
        popen=fake_popen,
        clock=lambda: now,
    )
    app.launch(band="5", channel=36, logging=False)
    session = app.g_vars["channel_utilization_session"]
    down = app.g_vars["page_down_handler"]
    up = app.g_vars["page_up_handler"]
    assert callable(down)
    assert callable(up)

    down()
    control_path = frame.with_suffix(".control.json")
    assert json.loads(control_path.read_text(encoding="utf-8")) == {
        "active_screen_offset": 1
    }

    now = 10.1
    down()
    assert session.screen_offset == 1

    now = 10.3
    down()
    assert session.screen_offset == 2
    now = 10.6
    up()
    assert session.screen_offset == 1

    assert len(processes) == 1
    assert processes[0].poll() is None
    session.stop()


def test_launch_failure_is_reported_without_leaving_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", tmp_path / "frame.ppm")
    errors: list[str] = []
    monkeypatch.setattr(
        channel_utilization,
        "_display_status",
        lambda g_vars, message: errors.append(message),
    )

    def failed_popen(command: list[str]) -> _FakeProcess:
        raise FileNotFoundError(command[0])

    g_vars: dict[str, object] = {}
    app = channel_utilization.ChannelUtilizationApp(g_vars, popen=failed_popen)

    app.launch(band="5", channel=36, logging=False)

    assert errors == ["Unable to open session. Check journal."]
    assert "channel_utilization_session" not in g_vars
    assert g_vars["display_state"] == "menu"


@pytest.mark.parametrize("namespace", [None, "capture-lab"])
def test_capture_interface_can_be_overridden(
    monkeypatch: pytest.MonkeyPatch, namespace: Optional[str],
) -> None:
    monkeypatch.setenv("WLANPI_UTILIZATION_IFACE", "capture1")
    if namespace is not None:
        monkeypatch.setenv("WLANPI_UTILIZATION_NETNS", namespace)
    else:
        monkeypatch.delenv("WLANPI_UTILIZATION_NETNS", raising=False)
    spec = importlib.util.spec_from_file_location(
        "utilization_interface_override", channel_utilization.__file__
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    command = module.build_launch_command(band="2.4", channel=1, logging=False)
    assert command[command.index("--iface") + 1] == "capture1"
    if namespace is not None:
        assert command[command.index("--netns") + 1] == namespace
        logging_command = module.build_launch_command(
            band="2.4", channel=1, logging=True, logging_only=True,
        )
        assert logging_command[logging_command.index("--netns") + 1] == namespace
    else:
        assert "--netns" not in command


@pytest.mark.parametrize("during_start", [False, True])
def test_capture_exit_restores_menu_and_allows_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    during_start: bool,
) -> None:
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", tmp_path / "frame.ppm")
    # Drive the worker synchronously to verify the fast-exit ordering too.
    monkeypatch.setattr(channel_utilization._DisplaySession, "start_display", lambda session: None)
    messages = []
    menu_returns = []
    processes = []
    g_vars = {"display_state": "page"}

    def return_to_menu():
        assert g_vars["display_state"] == "page"
        assert "page_exit_handler" not in g_vars
        g_vars["display_state"] = "menu"
        menu_returns.append(True)

    def status(state, message):
        messages.append(message)
        # A refresh while an alert is visible must not launch a new child.
        app.launch(band="2.4", channel=1, logging=False)

    def popen(command):
        process = _FakeProcess(command)
        process.returncode = 1
        if during_start and not processes:
            process.running = False
        processes.append(process)
        return process

    g_vars["channel_utilization_return_to_menu"] = return_to_menu
    monkeypatch.setattr(channel_utilization, "_display_status", status)
    app = channel_utilization.ChannelUtilizationApp(g_vars, popen=popen)
    app.launch(band="2.4", channel=1, logging=False)
    session = g_vars["channel_utilization_session"]
    processes[0].running = False
    if during_start:
        # FPMS's periodic refresh can observe the exit before the worker.
        app.launch(band="2.4", channel=1, logging=False)
    else:
        session._display_frames()
    session.report_exit()

    assert messages == ["Capture stopped (1). Check journal."]
    assert menu_returns == [True]
    assert len(processes) == 1
    assert g_vars["display_state"] == "menu"
    assert "channel_utilization_session" not in g_vars
    assert "channel_utilization_recovering" not in g_vars
    assert not any(key.startswith("page_") for key in g_vars)

    g_vars["display_state"] = "page"
    app.launch(band="2.4", channel=1, logging=False)
    assert len(processes) == 2
    assert g_vars["display_state"] == "page"
    g_vars["channel_utilization_session"].stop()


def test_immediate_exit_worker_starts_after_handlers_are_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(channel_utilization, "FRAME_PATH", tmp_path / "frame.ppm")
    messages = []
    monkeypatch.setattr(channel_utilization, "_display_status", lambda state, message: messages.append(message))
    returned = threading.Event()
    g_vars = {"display_state": "page"}

    def return_to_menu():
        g_vars["display_state"] = "menu"
        returned.set()

    def popen(command):
        process = _FakeProcess(command)
        process.running = False
        return process

    g_vars["channel_utilization_return_to_menu"] = return_to_menu
    app = channel_utilization.ChannelUtilizationApp(g_vars, popen=popen)
    app.launch(band="2.4", channel=1, logging=False)
    assert returned.wait(timeout=2)
    assert g_vars["display_state"] == "menu"
    assert "channel_utilization_session" not in g_vars
    assert not any(key.startswith("page_") for key in g_vars)
    assert messages == ["Capture stopped (0). Check journal."]


@pytest.mark.parametrize(
    ("metadata", "summary"),
    [
        ("2484MHz Utilization", "CU 99% AVG 99% MAX 99%"),
        ("2484MHz Admission", "ADC 99% AVG 99% MIN 99%"),
        ("2484MHz Stations", "SUM 999 MAC 999 TOP 999"),
        ("2484MHz Retries", "RET 99% AVG 99% MAX 99%"),
        ("2484MHz Retries", "RET <1% AVG <1% MAX <1%"),
    ],
)
def test_all_screen_header_lines_allow_ten_pixel_scanner_font(
    metadata: str,
    summary: str,
) -> None:
    state = _font_state(metadata=metadata, summary=summary)
    smart_font = _FakeFont(size=10, path="scanner.ttf", character_width=6)
    fonts = channel_utilization._scanner_font_candidates(
        smart_font,
        _FakeImageFontModule,
    )

    _, metadata_font = channel_utilization._select_metadata_font(
        _FakeDraw(),
        state,
        fonts,
    )
    summary_font = channel_utilization._select_metric_line_font(
        _FakeDraw(),
        summary,
        fonts,
        max_width=124,
        gap=3,
    )

    assert metadata_font.size == 10
    assert summary_font.size == 10


def test_only_three_digit_percentage_line_uses_nine_pixel_font() -> None:
    state = _font_state(
        metadata="2484MHz Admission",
        summary="ADC 100% AVG 100% MIN 100%",
    )
    fonts = channel_utilization._scanner_font_candidates(
        _FakeFont(size=10, path="scanner.ttf", character_width=6),
        _FakeImageFontModule,
    )

    _, metadata_font = channel_utilization._select_metadata_font(
        _FakeDraw(),
        state,
        fonts,
    )
    summary_font = channel_utilization._select_metric_line_font(
        _FakeDraw(),
        str(state["summary"]),
        fonts,
        max_width=124,
        gap=3,
    )

    assert metadata_font.size == 10
    assert summary_font.size == 9


def test_composition_lines_choose_font_size_independently() -> None:
    state = _font_state(
        metadata="2484MHz Composition",
        summary="BSSIDs 99 QBSS 99",
    )
    state["detail_lines"] = [
        "Est Radios 99",
        "Radio BSSIDs 99",
        "Room-101",
        "Vendor Example Wireless Corporation",
    ]
    fonts = channel_utilization._scanner_font_candidates(
        _FakeFont(size=10, path="scanner.ttf", character_width=6),
        _FakeImageFontModule,
    )

    draw = _FakeDraw()
    selected_sizes = [
        channel_utilization._select_text_line_font(
            draw,
            line,
            fonts,
            max_width=124,
        ).size
        for line in state["detail_lines"]
    ]

    assert selected_sizes[:3] == [10, 10, 10]
    assert selected_sizes[3] == 8


def test_text_line_positions_are_evenly_spaced() -> None:
    positions = channel_utilization._TEXT_LINE_TOPS

    assert positions == (1, 17, 33, 49, 65, 81, 97, 113)
    assert {
        current - previous
        for previous, current in zip(positions, positions[1:])
    } == {16}


def test_ssid_line_keeps_ten_pixel_font_and_truncates() -> None:
    draw = _FakeDraw()
    fonts = channel_utilization._scanner_font_candidates(
        _FakeFont(size=10, path="scanner.ttf", character_width=6),
        _FakeImageFontModule,
    )
    ssid_font = fonts[0]
    displayed = channel_utilization._truncate_text(
        draw,
        "VeryLongNetworkName",
        ssid_font,
        40,
    )

    assert ssid_font.size == 10
    assert displayed.endswith("…")
    assert len(displayed) * ssid_font.character_width <= 40


def test_metric_text_colors_summary_prefix_and_metadata_suffix() -> None:
    draw = _FakeDraw()
    metric_color = (0, 160, 255)

    channel_utilization._draw_metric_text(
        draw,
        2,
        17,
        "ADC 80% AVG 45% MIN 10%",
        _FakeFont(size=10, path="scanner.ttf", character_width=6),
        metric_color,
        metric_token_count=2,
        metric_tokens_at_end=False,
        gap=3,
    )
    channel_utilization._draw_metric_text(
        draw,
        1,
        3,
        "2484MHz Admission",
        _FakeFont(size=10, path="scanner.ttf", character_width=6),
        metric_color,
        metric_token_count=1,
        metric_tokens_at_end=True,
        gap=3,
    )

    assert [call[0] for call in draw.text_calls] == [
        "ADC",
        "80%",
        "AVG",
        "45%",
        "MIN",
        "10%",
        "2484MHz",
        "Admission",
    ]
    assert [call[1] for call in draw.text_calls] == [
        metric_color,
        metric_color,
        (255, 255, 255),
        (255, 255, 255),
        (255, 255, 255),
        (255, 255, 255),
        (255, 255, 255),
        metric_color,
    ]


def test_metric_text_uses_secondary_color_for_station_mac_field() -> None:
    draw = _FakeDraw()
    station_color = (255, 190, 0)
    mac_color = (0, 220, 220)

    channel_utilization._draw_metric_text(
        draw,
        2,
        17,
        "SUM 15 MAC 3 TOP 10",
        _FakeFont(size=10, path="scanner.ttf", character_width=6),
        station_color,
        metric_token_count=2,
        metric_tokens_at_end=False,
        gap=3,
        secondary_metric_color=mac_color,
        secondary_metric_token_start=2,
        secondary_metric_token_count=2,
    )

    assert [call[1] for call in draw.text_calls] == [
        station_color,
        station_color,
        mac_color,
        mac_color,
        (255, 255, 255),
        (255, 255, 255),
    ]


def test_metadata_uses_ordered_frequency_fallbacks_based_on_width() -> None:
    state = {
        "metadata": "2484MHz Admission Capacity",
        "metadata_candidates": [
            "2484MHz Admission Capacity",
            "2484 Admission",
        ],
        "summary": "CU 99% AVG 99% MAX 99%",
        "ssid": "Example",
        "rssi": "-45",
        "bssid": "aa:bb:cc:dd:ee:ff",
        "channel": "14",
    }
    font = _FakeFont(size=10, path="scanner.ttf", character_width=6.1)

    selected, selected_font = channel_utilization._select_metadata_font(
        _FakeDraw(),
        state,
        (font,),
    )

    assert selected == "2484 Admission"
    assert selected_font is font


def test_utilization_metadata_never_includes_band_information() -> None:
    state = {
        "metadata": "2484MHz Utilization",
        "metadata_candidates": [
            "2484MHz Utilization",
            "2484 Utilization",
        ],
        "summary": "CU 9% AVG 9% MAX 9%",
        "ssid": "Example",
        "rssi": "-45",
        "bssid": "aa:bb:cc:dd:ee:ff",
        "channel": "14",
    }
    font = _FakeFont(size=10, path="scanner.ttf", character_width=6)

    selected, selected_font = channel_utilization._select_metadata_font(
        _FakeDraw(),
        state,
        (font,),
    )

    assert selected == "2484MHz Utilization"
    assert selected_font is font
    assert "G" not in selected


def test_ssid_truncation_uses_ellipsis_but_keeps_right_field() -> None:
    value = channel_utilization._truncate_text(
        _FakeDraw(),
        "VeryLongNetworkName",
        _FakeFont(size=9, path="scanner.ttf", character_width=5),
        40,
    )

    assert value.endswith("…")
    assert len(value) * 5 <= 40


def _font_state(*, metadata: str, summary: str) -> dict[str, object]:
    return {
        "metadata": metadata,
        "metadata_candidates": [metadata],
        "summary": summary,
        "ssid": "Example",
        "rssi": "-45",
        "bssid": "aa:bb:cc:dd:ee:ff",
        "channel": "233",
    }


class _FakeProcess:
    def __init__(self, command: list[str]) -> None:
        self.command = command
        self.running = True
        self.returncode = 0
        self.signal_received: Optional[int] = None
        self.wait_timeout: Optional[float] = None

    def poll(self) -> Optional[int]:
        return None if self.running else self.returncode

    def send_signal(self, value: int) -> None:
        self.signal_received = value
        self.running = False

    def wait(self, timeout: float) -> int:
        self.wait_timeout = timeout
        return 0

    def terminate(self) -> None:
        self.running = False

    def kill(self) -> None:
        self.running = False


class _FakeScreenshotImage:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def copy(self) -> "_FakeScreenshotImage":
        return _FakeScreenshotImage(self.payload)

    def save(self, path: Path, *, format: str) -> None:
        assert format == "PNG"
        path.write_bytes(self.payload)


class _FakeFont:
    def __init__(self, *, size: int, path: str, character_width: float) -> None:
        self.size = size
        self.path = path
        self.character_width = character_width


class _FakeDraw:
    def __init__(self) -> None:
        self.text_calls: list[tuple[str, tuple[int, int, int]]] = []

    def textbbox(
        self,
        position: tuple[int, int],
        text: str,
        *,
        font: _FakeFont,
    ) -> tuple[int, int, int, int]:
        return (0, 0, len(text) * font.character_width, font.size)

    def text(
        self,
        position: tuple[float, float],
        text: str,
        *,
        font: _FakeFont,
        fill: tuple[int, int, int],
    ) -> None:
        self.text_calls.append((text, fill))


class _FakeImageFontModule:
    @staticmethod
    def truetype(path: str, size: int) -> _FakeFont:
        return _FakeFont(
            size=size,
            path=path,
            character_width={10: 6, 9: 5, 8: 4}[size],
        )


def test_scanner_font_candidates_reuses_loaded_fonts() -> None:
    class CountingImageFontModule:
        calls: list[tuple[str, int]] = []

        @classmethod
        def truetype(cls, path: str, size: int) -> _FakeFont:
            cls.calls.append((path, size))
            return _FakeFont(
                size=size,
                path=path,
                character_width=6,
            )

    smart_font = _FakeFont(
        size=10,
        path="unique-scanner-cache-test.ttf",
        character_width=6,
    )

    first = channel_utilization._scanner_font_candidates(
        smart_font,
        CountingImageFontModule,
    )
    second = channel_utilization._scanner_font_candidates(
        smart_font,
        CountingImageFontModule,
    )

    assert second is first
    assert CountingImageFontModule.calls == [
        ("unique-scanner-cache-test.ttf", 10),
        ("unique-scanner-cache-test.ttf", 9),
        ("unique-scanner-cache-test.ttf", 8),
    ]


def test_visible_menu_tracks_external_export_start_stop_independently_of_logging(monkeypatch):
    state, menu, root, controller, now = _live_menu()
    current = {"session_id": "a" * 32, "phase": "running", "config": {"band": "5", "channel": "36"},
               "logging": {"active": True}, "beacon_export": {"requested": False, "active": False}}
    monkeypatch.setattr(channel_utilization, "_managed_session_status", lambda: current)
    assert _poll_menu(root, controller, now)
    assert [item["name"] for item in menu["action"]][-2:] == ["Stop Logging", "Start Export"]
    state["current_menu_location"][-1] = 3
    current = dict(current, beacon_export={"requested": True, "active": True})
    assert _poll_menu(root, controller, now)
    assert [item["name"] for item in menu["action"]][-2:] == ["Stop Logging", "Stop Export"]
    assert state["current_menu_location"][-1] == 3
    current = dict(current, beacon_export={"requested": False, "active": True})
    assert not _poll_menu(root, controller, now)  # Still saving the current file.
    current = dict(current, beacon_export={"requested": False, "active": False})
    assert _poll_menu(root, controller, now)
    assert menu["action"][3]["name"] == "Start Export"
    current = None
    assert _poll_menu(root, controller, now)
    assert menu["action"][0]["name"] == "2.4 GHz"


@pytest.mark.parametrize("enabled,requested", [(True, False), (False, True), (True, True), (False, False)])
def test_fpms_export_controls_existing_owner_and_does_not_duplicate_requests(monkeypatch, enabled, requested):
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    current = {"session_id": "a" * 32, "phase": "running", "config": {"band": "6", "channel": "5"},
               "logging": {"active": True}, "beacon_export": {"requested": requested, "active": requested}}
    monkeypatch.setattr(channel_utilization, "_managed_session_status", lambda: current)
    calls, messages = [], []
    monkeypatch.setattr(channel_utilization, "_set_managed_export", lambda state, value: calls.append((state["session_id"], value)))
    monkeypatch.setattr(channel_utilization, "_display_status", lambda state, message: messages.append(message))
    app = channel_utilization.ChannelUtilizationApp({})
    app.set_beacon_export(enabled)
    assert calls == ([(current["session_id"], enabled)] if enabled != requested else [])
    assert current["logging"]["active"] is True
    assert messages and "export" in messages[0].lower()


def test_idle_fpms_export_starts_managed_session_without_renderer_or_csv_logging(monkeypatch):
    from types import SimpleNamespace
    channel_utilization.BACKEND_CONFIG.write_text('{"runtime_mode":"managed"}')
    calls = []
    monkeypatch.setattr(channel_utilization.subprocess, "run", lambda command, **kwargs: (
        calls.append(command) or SimpleNamespace(returncode=0, stdout="", stderr="")))
    monkeypatch.setattr(channel_utilization, "_display_status", lambda *args: None)
    menu = channel_utilization.build_channel_utilization_menu({})
    action = next(item["action"] for item in menu["action"][0]["action"][0]["action"] if item["name"] == "Start Export")
    action()
    assert len(calls) == 1
    assert "--managed" in calls[0] and "--start-only" in calls[0] and "--beacon-pcapng" in calls[0]
    assert calls[0][calls[0].index("--logging-initial-state") + 1] == "disabled"
    assert calls[0][calls[0].index("--channel") + 1] == "1"
