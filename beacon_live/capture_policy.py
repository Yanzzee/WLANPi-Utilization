"""Shared backend settings and Core limits; standalone-safe for FPMS Python.

The installer copies this standard-library-only module beside the FPMS adapter.
It contains no hardware access, decoding or metric calculations.
"""
import json
import os
from pathlib import Path
import re

BACKEND_CONFIG = Path('/etc/wlanpi-beacon-live/fpms.json')
BACKEND_ENV = 'WLANPI_UTILIZATION_CAPTURE_BACKEND'
DEFAULT_BACKEND = 'direct'


def resolve_capture_backend(explicit=None, *, config_path=None, environ=None):
    """Explicit request > process environment > saved setting > direct."""
    environment = os.environ if environ is None else environ
    backend = explicit if explicit is not None else environment.get(BACKEND_ENV)
    if backend is None:
        path = BACKEND_CONFIG if config_path is None else config_path
        try:
            settings = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(settings, dict):
                raise ValueError('expected an object')
            backend = settings.get('capture_backend', DEFAULT_BACKEND)
        except FileNotFoundError:
            backend = DEFAULT_BACKEND
        except (OSError, ValueError) as exc:
            raise ValueError(f'Cannot read capture backend configuration {path}') from exc
    if not isinstance(backend, str) or backend not in {'direct', 'core'}:
        raise ValueError('Capture backend must be direct or core')
    return backend


def core_interface_supported(name, mode=None):
    return bool(re.fullmatch(r'wlanpi[0-9]{1,3}', name)) and mode in (None, 'monitor')


def core_center_frequency(frequency, width):
    """Representability of the reviewed Core API, not a replacement tuner."""
    width = str(width)
    if width == '20':
        return frequency
    if width != '80':
        raise ValueError('Core supports verified 20 and 80 MHz capture only')
    if 5180 <= frequency <= 5720 and (frequency - 5180) % 20 == 0:
        return 5210 + ((frequency - 5180) // 80) * 80
    if frequency in {5745, 5825}:
        return frequency + 30
    if 5955 <= frequency <= 7055 and (frequency - 5955) % 20 == 0:
        return 5985 + ((frequency - 5955) // 80) * 80
    raise ValueError(f'Core has no supported 80 MHz mapping for primary {frequency} MHz; select explicit 20 MHz')


def validate_core_geometry(frequency, width, center1, center2=None, puncturing=None):
    center = core_center_frequency(frequency, width)
    if center2 is not None or puncturing:
        raise ValueError('Core does not support split or punctured channel definitions')
    if center != center1:
        raise ValueError('Requested center cannot be represented by the Core capture API')


def core_default_primary_supported(frequency):
    # These primaries belong to standard 80 MHz blocks but cannot be mapped by
    # Core. Explicit 20 MHz remains available through CLI/web. Band edges that
    # cannot form a standard block retain their existing 20 MHz default.
    return frequency not in {5765, 5785, 5805, 5845, 5865, 5885}
