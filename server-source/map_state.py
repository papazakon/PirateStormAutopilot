"""Passive server-side map state.

No sockets, timers, automation commands or client UI live here.  The relay
feeds decoded incoming records into this module and receives map state only.
"""

import struct


def map_snapshot(kind, data):
    """Read the authoritative map header carried by message 1010."""
    if kind != 1010 or len(data) < 9:
        return None
    map_id, map_type, width, height, count = struct.unpack_from('>hBhhH', data)
    if not (0 <= map_id < 2000 and 0 <= map_type < 10 and
            1000 <= width <= 30_000 and 1000 <= height <= 30_000 and
            count <= 300):
        return None
    return map_id, width, height


def bonus_wave_snapshot(kind, data):
    """Read the Snowy Ballad wave marker carried by message 1197."""
    if kind != 1197 or len(data) < 3:
        return None
    wave, count = struct.unpack_from('>BH', data)
    if not (1 <= wave <= 100 and count <= 100 and
            len(data) >= 3 + count * 4):
        return None
    if not all(data[3 + i * 4:5 + i * 4] == b'\x04\x08'
               for i in range(count)):
        return None
    return wave


def apply_map_record(session, kind, data, now=None):
    """Apply one decoded record and report whether map state changed."""
    changed = False
    current_map = map_snapshot(kind, data)
    if current_map is not None:
        map_id, width, height = current_map
        pending = getattr(session, '_pending_first_wave', None)
        session._pending_first_wave = None
        if session.map_id != map_id or session.map_size != (width, height):
            session.map_id = map_id
            session.map_size = width, height
            session.bonus_wave = 0
            session.relay.event(
                'map_state', session=session.id, uid=session.uid,
                map_id=map_id, width=width, height=height)
            changed = True
            if (map_id == 13 and now is not None and pending is not None and
                    0 <= now - pending[0] <= 1.0):
                apply_map_record(session, 1197, pending[1], now)
    wave = bonus_wave_snapshot(kind, data)
    if wave == 1 and session.map_id != 13 and now is not None:
        # The first wave may precede the map header by one server tick.
        session._pending_first_wave = (now, data)
    if wave is not None and session.map_id == 13 and session.bonus_wave != wave:
        session.bonus_wave = wave
        session.relay.event(
            'bonus_wave_state', session=session.id, uid=session.uid,
            map_id=13, wave=wave)
        changed = True
    return changed
