"""Persistence of version 1 profiles. No I/O with the network or UI."""

import hashlib
import math
import time
from copy import deepcopy

if __package__:
    from .settings_store import SettingsStore
    from .server_autopilot import validate_autopilot_config
else:
    from settings_store import SettingsStore
    from server_autopilot import validate_autopilot_config


def new_profile():
    return {'groups': [], 'group_hash': '', 'armed': set(),
            'groups_revision': 0, 'state_revision': 0, 'repair_enabled': False,
            'repair_delay_ms': 1000, 'repair_revision': 0,
            'repair_one_shot': False, 'repair_distance': False,
            'autopilot_revision': 0,
            'autopilot': validate_autopilot_config()}


_TIMING_FIELDS = frozenset(('shot_delay_ms', 'retry_interval_ms', 'retry_after_reject_ms',
                            'far_ms', 'near_ms', 'radius'))


def _check_indices(indices):
    for index in indices:
        if type(index) is int or (isinstance(index, str) and index.isdecimal()):
            continue
        raise ValueError('invalid group index')


def _decode_profile(saved, canonical_groups, validate_timings):
    if not isinstance(saved, dict):
        raise ValueError('invalid profile')
    groups = saved.get('groups', [])
    armed = saved.get('armed', [])
    if not isinstance(groups, list) or not isinstance(armed, list):
        raise ValueError('invalid profile lists')
    if len(groups) > 30 or any(not isinstance(g, dict) for g in groups):
        raise ValueError('invalid group list')
    _check_indices(armed)
    groups_revision = saved.get('groups_revision', 0)
    if type(groups_revision) is not int or groups_revision < 0:
        raise ValueError('invalid groups revision')
    autopilot_revision = saved.get('autopilot_revision', 0)
    if type(autopilot_revision) is not int or autopilot_revision < 0:
        raise ValueError('invalid autopilot revision')
    autopilot = validate_autopilot_config(saved.get('autopilot', {}))
    # Legacy profiles can contain an active switch from another computer.
    autopilot['enabled'] = False
    for key in ('repair_enabled', 'repair_distance', 'repair_one_shot'):
        flag = saved.get(key, False)
        if type(flag) is not bool and not (type(flag) is int and flag in (0, 1)):
            raise ValueError('invalid profile flag')
    groups, canonical = canonical_groups(groups)
    settings = saved.get('repair_timings', {})
    if not isinstance(settings, dict):
        raise ValueError('invalid timings')
    validate_timings(settings)
    profile = new_profile()
    profile.update(
        groups=groups,
        group_hash=hashlib.sha256(canonical.encode()).hexdigest(),
        armed={int(i) for i in armed if 0 <= int(i) < len(groups)},
        groups_revision=groups_revision,
        state_revision=max(0, int(saved.get('state_revision', 0))),
        repair_enabled=bool(saved.get('repair_enabled', False)),
        repair_distance=bool(saved.get('repair_distance', False)),
        repair_timings=settings,
        repair_delay_ms=max(0, min(10000, int(saved.get('repair_delay_ms', 1000)))),
        repair_revision=max(0, int(saved.get('repair_revision', 0))),
        repair_one_shot=bool(saved.get('repair_one_shot', False)),
        autopilot_revision=autopilot_revision,
        autopilot=autopilot)
    return profile


def _encode_profile(profile, saved, previous_groups):
    groups = profile['groups']
    if any(type(index) is not int for index in profile['armed']):
        raise ValueError('invalid runtime group index')
    armed = [i for i in sorted(profile['armed']) if 0 <= i < len(groups)
             and (groups[i].get('activation') == 'toggle' or groups[i].get('auto_start'))]
    # Keep extensions only when the group still matches its original position.
    # Copying by name would assign data to the wrong group on duplicate names.
    original = saved.get('groups', [])
    groups = [original[i] if i < len(previous_groups) and i < len(original)
              and group == previous_groups[i] else group
              for i, group in enumerate(groups)]
    extra = {key: value for key, value in saved.get('repair_timings', {}).items()
             if key not in _TIMING_FIELDS}
    return dict(groups=groups, armed=armed, state_revision=profile['state_revision'],
                groups_revision=profile.get('groups_revision', 0),
                repair_enabled=profile['repair_enabled'], repair_distance=profile['repair_distance'],
                repair_timings={**extra, **profile.get('repair_timings', {})},
                repair_delay_ms=profile['repair_delay_ms'], repair_revision=profile['repair_revision'],
                repair_one_shot=profile['repair_one_shot'],
                autopilot_revision=profile.get('autopilot_revision', 0),
                autopilot=dict(validate_autopilot_config(profile.get('autopilot', {})),
                               enabled=False))


class ProfileStore:
    def __init__(self, path):
        self.file = SettingsStore(path)
        self._source = None
        self.invalid = {}

    def load(self, canonical_groups, validate_timings):
        self._source = None
        self.invalid = {}
        raw = self.file.read()
        if self.file.missing:
            raw = {'version': 1}
        if type(raw.get('version')) is not int or raw['version'] != 1:
            raise ValueError('unsupported state version')
        backoff = raw.get('upstream_backoff', {})
        records = raw.get('profiles', {})
        if not isinstance(backoff, dict) or not isinstance(records, dict):
            raise ValueError('invalid state structure')
        streak = max(0, min(20, int(backoff.get('failure_streak', 0))))
        until, last = (float(backoff.get(k, 0)) for k in ('block_until', 'last_failure'))
        if not (math.isfinite(until) and math.isfinite(last)):
            raise ValueError('invalid backoff timestamps')
        profiles, invalid = {}, {}
        for key, saved in records.items():
            try:
                uid = int(key)
                if key != str(uid) or uid <= 0:
                    raise ValueError('invalid profile identifier')
                profiles[uid] = _decode_profile(deepcopy(saved), canonical_groups, validate_timings)
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                invalid[key] = saved
        self._source = raw
        self._snapshots = deepcopy(profiles)
        self._backoff = (streak, max(0.0, until), max(0.0, last))
        self._canonical_groups = canonical_groups
        self._validate_timings = validate_timings
        self.invalid = invalid
        return profiles, self._backoff

    def save(self, profiles, streak, until, last):
        if self._source is None:
            raise ValueError('unreadable state')
        records = dict(self._source.get('profiles', {}))
        snapshots = self._snapshots.copy()
        changed = False
        for uid, profile in profiles.items():
            if type(uid) is not int or uid <= 0:
                raise ValueError('invalid profile identifier')
            key = str(uid)
            if key in self.invalid:
                # Creating a default profile for display must not replace the original.
                continue
            previous = snapshots.get(uid)
            if previous == profile and profile is not None:
                continue
            saved = records.get(key, {})
            encoded = _encode_profile(profile, saved, previous['groups'] if previous else [])
            # Never commit a snapshot that this same reader would quarantine.
            _decode_profile(encoded, self._canonical_groups, self._validate_timings)
            records[key] = {**saved, **deepcopy(encoded)}
            snapshots[uid] = deepcopy(profile)
            changed = True
        if not changed and not self.file.missing and self._backoff == (streak, until, last):
            self.file.ensure_current()
            return
        backoff = dict(self._source.get('upstream_backoff', {}),
                       failure_streak=streak, block_until=until, last_failure=last)
        payload = dict(self._source, profiles=records, upstream_backoff=backoff,
                       updated_at=time.time())
        self.file.write(payload)
        self._source = payload
        self._snapshots = snapshots
        self._backoff = (streak, until, last)
