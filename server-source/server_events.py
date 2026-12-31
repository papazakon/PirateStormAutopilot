"""Passive state updates from the game connection. No I/O or timers."""
import struct

if __package__:
    from .game_messages import split_messages
else:
    from game_messages import split_messages

HP_TYPES = {1012, 1025, 1152, 1153, 1154}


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


def health_states(
        msg_id: int, frame: bytes
) -> list[tuple[int, int | None, int | None]]:
    """Read current and maximum HP from authoritative server messages."""
    body = frame[15:]
    if msg_id == 1152 and len(body) >= 13:
        target, _graphic, hp, maximum = struct.unpack_from('>IBII', body)
        if 0 < target < 2**31 and 0 <= hp <= maximum and 0 < maximum <= 100_000_000:
            return [(target, hp, maximum)]
        return []
    if msg_id == 1025 and len(body) >= 17:
        _source, target, _kind, _ammo, _impact, hp, _flags = (
            struct.unpack_from('>IIBhBiB', body))
        return [(target, hp, None)] if 0 < target < 2**31 and 0 <= hp <= 100_000_000 else []
    if msg_id == 1153 and len(body) >= 8:
        target, hp = struct.unpack_from('>II', body)
        return [(target, hp, None)] if 0 < target < 2**31 and hp <= 100_000_000 else []
    if msg_id == 1154 and len(body) >= 8:
        target, maximum = struct.unpack_from('>II', body)
        return [(target, None, maximum)] if 0 < target < 2**31 and 0 < maximum <= 100_000_000 else []
    if msg_id not in (0, 1012):
        return []
    if msg_id == 0:
        messages = split_messages(body)
        if messages is not None:
            return [row for kind, data in messages if kind in HP_TYPES
                    for row in health_states(kind, bytes(15) + data)]
    source = body if msg_id == 0 else b'\x03\xf4' + body
    found = []
    marker = b'\x03\xf4'
    start = 0
    while (at := source.find(marker, start)) >= 0:
        start = at + 2
        try:
            target, kind, _graphic, _avatar, hp, maximum = (
                struct.unpack_from('>IHHBii', source, at + 2))
            name_size = struct.unpack_from('>H', source, at + 19)[0]
            pos = at + 21 + name_size + 2 + 1 + 4 + 4 + 1
            guild_size = struct.unpack_from('>H', source, pos)[0]
            pos += 2 + guild_size + 2
            x, y = struct.unpack_from('>hh', source, pos)
        except struct.error:
            continue
        if (0 < target < 2**31 and kind <= 5 and
                0 <= hp <= maximum <= 100_000_000 and
                name_size <= 160 and guild_size <= 80 and
                0 <= x < 30_000 and 0 <= y < 30_000):
            found.append((target, hp, maximum))
    return found



def incoming_records(kind, body):
    if kind == 0:
        records = split_messages(body)
        if records is not None:
            return records
    return [(kind, body)]


def update_world(session, records, now):
    """Apply the whole batch before deciding whether the selected ship is eligible."""
    changed = set()
    own = False
    own_hp_in_batch = False
    own_max_in_batch = False
    repair = getattr(session.automation, 'repair', None)
    distance = getattr(repair, 'distance_policy', None)
    for kind, data in records:
        current_map = map_snapshot(kind, data)
        if current_map is not None:
            map_id, width, height = current_map
            if session.map_id != map_id or session.map_size != (width, height):
                session.map_id = map_id
                session.map_size = width, height
                session.bonus_wave = 0
                session.relay.event(
                    'map_state', session=session.id, uid=session.uid,
                    map_id=map_id, width=width, height=height)
        wave = bonus_wave_snapshot(kind, data)
        if wave is not None and session.map_id == 13:
            if session.bonus_wave != wave:
                session.bonus_wave = wave
                session.relay.event(
                    'bonus_wave_state', session=session.id, uid=session.uid,
                    map_id=13, wave=wave)
        if distance is not None and kind in (1010, 1012, 1014, 1015, 1107, 1271):
            distance.movement(session.uid, kind, data, now)
        if kind in (1107, 1271):
            session.in_harbor = True
            session.selected = None
            # Login/ship snapshots can contain the fresh HP records before the
            # harbor marker in the same outer packet.  Discard values from an
            # older packet, but keep authoritative values already read from
            # this batch or repair can remain armed forever without max HP.
            if not own_hp_in_batch:
                session.player_hp = None
                session.player_hp_seen_at = 0.0
            if not own_max_in_batch:
                session.player_max_hp = None
            session.last_hp.clear()
            session.hp_seen.clear()
            if session.automation is not None:
                session.automation.reset_repair_state('harbor_transition')
            session._cancel_attack_pulse_locked()
            if session.rule:
                session._retarget_finisher_locked(None)
        elif kind == 1015 and len(data) >= 10 and int.from_bytes(data[:4], 'big') == session.uid:
            session.in_harbor = False
        elif kind == 1014 and len(data) >= 4:
            removed = int.from_bytes(data[:4], 'big')
            session.last_hp.pop(removed, None)
            session.hp_seen.pop(removed, None)
            if session.selected == removed:
                session.selected = None
                session._cancel_attack_pulse_locked()
                if session.rule:
                    session._retarget_finisher_locked(None)
                session.relay.event('selected_target_removed', session=session.id,
                                    uid=session.uid, target=removed)
        elif kind in HP_TYPES or kind == 0:
            for target, hp, maximum in health_states(kind, bytes(15) + data):
                if hp is not None:
                    session.last_hp[target] = hp
                    session.hp_seen[target] = now
                    changed.add(target)
                if target == session.uid:
                    own = True
                    own_hp_in_batch |= hp is not None
                    own_max_in_batch |= maximum is not None
                    old_maximum = session.player_max_hp
                    maximum_changed = (maximum is not None and
                                       old_maximum is not None and
                                       maximum != old_maximum)
                    if maximum_changed and session.automation is not None:
                        session.automation.reset_repair_state(
                            'ship_max_hp_changed', previous_max_hp=old_maximum,
                            current_max_hp=maximum)
                    if maximum is not None:
                        session.player_max_hp = maximum
                    if hp is not None:
                        session.player_hp = hp
                        session.player_hp_seen_at = now
                        if session.automation is not None:
                            source = int.from_bytes(data[:4], 'big') if kind == 1025 else None
                            session.automation.health_changed(now, source)
            if kind == 1025 and len(data) >= 17:
                source, target = struct.unpack_from('>II', data)
                if source == session.uid:
                    session.confirm_attack(target, now)
    if own and session.automation is not None:
        session.automation.repair_changed.set()
    if session.player_hp == 0:
        session._cancel_attack_pulse_locked()
    return session.selected in changed
