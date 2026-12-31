"""Strict, single-writer JSON snapshots for the desktop and server.

An unreadable, unsupported, or externally replaced file stays intact. The
caller owns schema validation and decides how to present an unsaved edit.
"""

import json as _store_json
import os as _store_os
import math as _store_math
from pathlib import Path as _StorePath


class SettingsConflict(OSError):
    """The file changed after it was read. Reload before editing again."""


def _settings_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate settings key')
        result[key] = value
    return result


def _settings_number(value):
    number = float(value)
    if not _store_math.isfinite(number):
        raise ValueError('non-finite settings number')
    return number


def _check_json_keys(value):
    # json.dumps silently turns both 1 and '1' into the same key.
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise TypeError('settings keys must be strings')
            _check_json_keys(child)
    elif isinstance(value, (tuple, list)):
        for child in value:
            _check_json_keys(child)


class SettingsStore:
    """One instance per file. Use from its owner's thread only."""

    def __init__(self, path):
        self.path = _StorePath(path)
        self._original = None
        self._loaded = False

    def _bytes(self):
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    def read(self):
        self._loaded = False
        raw = self._bytes()
        value = {} if raw is None else _store_json.loads(
            raw.decode('utf-8-sig'), object_pairs_hook=_settings_object,
            parse_constant=_settings_number, parse_float=_settings_number)
        if not isinstance(value, dict):
            raise ValueError('settings root must be an object')
        self._original = raw
        self._loaded = True
        return value

    @property
    def missing(self):
        return self._loaded and self._original is None

    @property
    def has_bom(self):
        return self._loaded and bool(self._original and self._original.startswith(b'\xef\xbb\xbf'))

    def ensure_current(self):
        if not self._loaded:
            raise SettingsConflict('no valid settings snapshot')
        if self._bytes() != self._original:
            raise SettingsConflict('settings changed on disk')

    def write(self, value, *, pretty=False):
        self.ensure_current()
        if not isinstance(value, dict):
            raise ValueError('settings root must be an object')
        new = _store_json.dumps(
            value, ensure_ascii=False, allow_nan=False,
            indent=2 if pretty else None,
            separators=None if pretty else (',', ':')).encode('utf-8')
        _check_json_keys(value)
        if new == self._original:
            return False
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        # A unique sibling makes replacement atomic on the same filesystem.
        stage = path.with_name(path.name + '.' + _store_os.urandom(12).hex() + '.tmp')
        created = False
        try:
            with stage.open('xb') as stream:
                created = True
                if _store_os.name != 'nt':
                    _store_os.fchmod(stream.fileno(), 0o600)
                stream.write(new)
                stream.flush()
                _store_os.fsync(stream.fileno())
            if self._bytes() != self._original:
                raise SettingsConflict('settings changed during save')
            _store_os.replace(stage, path)
            created = False
            self._original = new
            if _store_os.name != 'nt':
                directory = _store_os.open(path.parent, _store_os.O_RDONLY)
                try:
                    _store_os.fsync(directory)
                finally:
                    _store_os.close(directory)
            return True
        finally:
            if created:
                stage.unlink(missing_ok=True)
