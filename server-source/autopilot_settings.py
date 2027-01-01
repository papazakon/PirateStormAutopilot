"""Validated, JSON-safe configuration for the autopilot feature.

This module contains no UI, socket or game-packet code.  The desktop and the
VPS use the same normalized snapshot so a live edit cannot acquire a different
meaning on either side of the control connection.
"""

from copy import deepcopy


DEFAULT_AUTOPILOT_SETTINGS = {
    'schema': 1,
    # Keep the existing wire key for old clients. One adaptive policy.
    'bonus_strategy': 'fast_center',
    # Existing Snowy Ballad timings from the verified client.
    'map_ready_ms': [1000, 1500],
    'target_acquire_ms': [400, 700],
    'target_switch_ms': [400, 700],
    'attack_retry_ms': [100, 200],
    # New bounded movement policy.  An idle pause is considered only when
    # neither a live target nor a collectible chest needs attention.
    'idle_ms': [350, 1200],
    'idle_chance_percent': 5,
    # Typical patrol spread around the map centre.  It biases idle movement;
    # it is not a hard boundary for targets or chests.
    'patrol_radius': [420, 1050],
    # Continue a chest route beyond the pickup point.  This avoids stopping
    # on the edge of the server pickup radius and makes consecutive routes
    # flow into one another instead of producing a rigid stop-start pattern.
    'chest_pass_distance': [240, 360],
    # Retained in schema 1 only so existing settings files and older VPS
    # profiles keep loading.  The universal Snowy Ballad policy does not use
    # either value as a movement or loot boundary.
    'center_radius': 650,
    'global_loot_wave': 7,
}


_RANGES = {
    'map_ready_ms': (0, 60000),
    'target_acquire_ms': (0, 60000),
    'target_switch_ms': (0, 60000),
    'attack_retry_ms': (0, 10000),
    'idle_ms': (0, 60000),
    'patrol_radius': (20, 2400),
    'chest_pass_distance': (0, 1200),
}
AUTOPILOT_RANGE_FIELDS = frozenset(_RANGES)
AUTOPILOT_BONUS_STRATEGIES = frozenset(('fast_center', 'loot_map'))


def _integer(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise ValueError('invalid autopilot setting: ' + name)
    return value


def _range(value, low, high, name):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError('invalid autopilot range: ' + name)
    minimum = _integer(value[0], low, high, name + '.min')
    maximum = _integer(value[1], low, high, name + '.max')
    if minimum > maximum:
        raise ValueError('reversed autopilot range: ' + name)
    return [minimum, maximum]


def normalize_autopilot_settings(value=None):
    """Return a complete validated snapshot without mutating *value*.

    Missing fields are migrated from the documented defaults.  Unknown fields
    are deliberately not copied into the runtime snapshot; persistence keeps
    them at its own compatibility boundary.
    """
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError('invalid autopilot settings')
    schema = value.get('schema', 1)
    if type(schema) is not int or schema != 1:
        raise ValueError('unsupported autopilot settings')
    result = {'schema': 1}
    strategy = value.get(
        'bonus_strategy', DEFAULT_AUTOPILOT_SETTINGS['bonus_strategy'])
    if strategy not in AUTOPILOT_BONUS_STRATEGIES:
        raise ValueError('invalid autopilot setting: bonus_strategy')
    result['bonus_strategy'] = 'fast_center'
    for name, (low, high) in _RANGES.items():
        raw = value.get(name, DEFAULT_AUTOPILOT_SETTINGS[name])
        # Migrate only the exact defaults used by the previous published
        # build.  Any other pair is an explicit user choice and is preserved.
        if (name in ('target_acquire_ms', 'target_switch_ms') and
                raw == [600, 1000]):
            raw = [400, 700]
        result[name] = _range(raw, low, high, name)
    idle_chance = value.get(
        'idle_chance_percent',
        DEFAULT_AUTOPILOT_SETTINGS['idle_chance_percent'])
    if idle_chance == 10:
        idle_chance = 5
    result['idle_chance_percent'] = _integer(
        idle_chance, 0, 100, 'idle_chance_percent')
    result['center_radius'] = _integer(
        value.get('center_radius', DEFAULT_AUTOPILOT_SETTINGS['center_radius']),
        100, 2400, 'center_radius')
    result['global_loot_wave'] = _integer(
        value.get('global_loot_wave',
                  DEFAULT_AUTOPILOT_SETTINGS['global_loot_wave']),
        1, 100, 'global_loot_wave')
    return result


def ballad_progress(wave, alive, peak, final_wave=9):
    """Smooth map maturity and clearance of the current wave, both in [0,1]."""
    t = min(1., max(0., ((wave or 1) - 1) / max(1, final_wave - 1)))
    cleared = 1 - min(1., alive / peak) if peak else 0.
    return t*t*(3 - 2*t), cleared*cleared*(3 - 2*cleared)


def default_autopilot_settings():
    return deepcopy(DEFAULT_AUTOPILOT_SETTINGS)


def random_value(settings, name, rng):
    """Select one inclusive value from a normalized integer range."""
    minimum, maximum = settings[name]
    return minimum if minimum == maximum else rng.randint(minimum, maximum)
