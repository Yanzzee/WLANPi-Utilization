"""Backend policy agrees across clients and rejects Core limits before mutation."""
import json

import pytest

from beacon_live import capture_policy as policy, live
from beacon_live.channel import ChannelDefinition, ChannelWidth
from beacon_live.runtime import LiveSessionConfig
from beacon_live.service import validate_config


@pytest.fixture
def settings(tmp_path, monkeypatch):
    path = tmp_path / 'fpms.json'
    monkeypatch.setattr(policy, 'BACKEND_CONFIG', path)
    monkeypatch.delenv(policy.BACKEND_ENV, raising=False)
    return path


def test_settings_precedence_and_invalid_settings_never_fall_back(settings, monkeypatch):
    assert policy.resolve_capture_backend() == 'core'
    assert LiveSessionConfig().capture_backend == 'core'
    settings.write_text('{"runtime_mode":"managed"}')
    assert policy.resolve_capture_backend() == 'core'
    settings.write_text('{"capture_backend":"direct"}')
    assert LiveSessionConfig().capture_backend == 'direct'
    monkeypatch.setenv(policy.BACKEND_ENV, 'core')
    assert LiveSessionConfig().capture_backend == 'core'
    assert policy.resolve_capture_backend('direct') == 'direct'
    monkeypatch.setenv(policy.BACKEND_ENV, 'invalid')
    with pytest.raises(ValueError):
        LiveSessionConfig()
    assert LiveSessionConfig(capture_backend='direct').capture_backend == 'direct'
    monkeypatch.delenv(policy.BACKEND_ENV)
    settings.write_text('invalid JSON')
    with pytest.raises(ValueError, match='configuration'):
        policy.resolve_capture_backend()
    assert policy.resolve_capture_backend('direct') == 'direct'


@pytest.mark.parametrize('value', ['[]', '{"capture_backend":null}', '{"capture_backend":"auto"}'])
def test_bad_saved_settings_fail_closed(settings, value):
    settings.write_text(value)
    with pytest.raises(ValueError):
        policy.resolve_capture_backend()


def test_cli_and_managed_requests_use_same_default_and_saved_setting(settings, monkeypatch):
    from beacon_live.cli import main
    calls = []
    monkeypatch.setattr('beacon_live.cli.run_live', lambda **kw: calls.append(kw) or 0)
    monkeypatch.setattr('beacon_live.service_client.managed_live', lambda options, **kw: calls.append(options) or 0)
    for expected in ('core', 'direct'):
        if expected == 'direct':
            settings.write_text('{"capture_backend":"direct"}')
        for mode in ('--standalone', '--managed'):
            assert main(['live', mode, '--band', '2.4', '--channel', '1']) == 0
            assert calls[-1]['capture_backend'] == expected
            assert main(['live', mode, '--capture-backend', 'direct']) == 0
            assert calls[-1]['capture_backend'] == 'direct'


@pytest.mark.parametrize('frequency', [5765, 5785, 5805, 5845, 5865, 5885])
def test_core_mapping_gaps_reject_auto_80_but_allow_explicit_20(frequency):
    channel = str((frequency - 5000) // 5)
    with pytest.raises(ValueError, match='80 MHz mapping'):
        validate_config(LiveSessionConfig(capture_backend='core', band='5', channel=channel))
    validate_config(LiveSessionConfig(capture_backend='core', band='5', channel=channel,
                                    channel_width=ChannelWidth.MHZ20))


@pytest.mark.parametrize('options', [
    {'band':'5', 'channel':'153'},
    {'band':'5', 'channel':'36', 'channel_width':ChannelWidth.MHZ160},
    {'band':'5', 'channel':'36', 'iface':'mon0'},
])
def test_standalone_rejects_core_request_before_any_radio_inspection(monkeypatch, options):
    monkeypatch.setattr('beacon_live.core_capture.check_core_dependency', lambda: None)
    monkeypatch.setattr(live, 'RadioSession', lambda *a, **kw: pytest.fail('No radio may be acquired'))
    monkeypatch.setattr(live, 'available_tshark_fields', lambda: pytest.fail('Validate request before decoder inspection'))
    with pytest.raises(ValueError):
        live.run_live(capture_backend='core', **options)


@pytest.mark.parametrize('band', ['2.4', '5', '6'])
def test_every_offered_core_channel_definition_is_representable(band):
    from beacon_live.capture_options import web_channel_plan, frequency, center_choices
    from beacon_live.core_capture import CoreRequest, validate_core_request
    from beacon_live.capture_target import CaptureTarget
    plan = web_channel_plan('core')[band]
    assert plan['widths'] == (('20',) if band == '2.4' else ('20', '80'))
    for width, choices in plan['channels'].items():
        effective = width or plan['default_width']
        for choice in choices:
            freq = frequency(band, choice['primary'])
            for center in center_choices(band, choice['primary'], effective):
                definition = ChannelDefinition(freq, ChannelWidth(effective), center)
                validate_core_request(CoreRequest(CaptureTarget('wlanpi0'), definition))
