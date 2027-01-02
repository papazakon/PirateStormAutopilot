"""Passive state updates from the game connection. No I/O or timers."""
import struct

if __package__:
    from .game_messages import split_messages
    from .map_state import apply_map_record, bonus_wave_snapshot, map_snapshot
else:
    from game_messages import split_messages
    from map_state import apply_map_record, bonus_wave_snapshot, map_snapshot

HP_TYPES = {1012, 1025, 1152, 1153, 1154}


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


def _game_health(session):
    """Last HP fields observed on this login, independent of map observations."""
    record = getattr(session, 'game_health', None)
    if record is None or record[:2] != (getattr(session, 'id', None), session.uid):
        return None, None, 0.0
    return record[2:]


def _remember_health(session, hp, maximum, now):
    current, limit, seen = _game_health(session)
    if maximum is not None:
        limit = maximum
    if hp is not None:
        current, seen = hp, now
    session.game_health = (getattr(session, 'id', None), session.uid, current, limit, seen)


def restore_game_health(session):
    """Only restore missing values from this login. Never synthesize a heal."""
    hp, maximum, seen = _game_health(session)
    before = session.player_hp, session.player_max_hp
    if hp is not None and session.player_hp is None:
        session.player_hp, session.player_hp_seen_at = hp, seen
    if maximum is not None and session.player_max_hp is None:
        session.player_max_hp = maximum
    return before != (session.player_hp, session.player_max_hp)


def update_world(session, records, now):
    """Apply the whole batch before deciding whether the selected ship is eligible."""
    changed = set()
    own = False
    repair = getattr(session.automation, 'repair', None)
    distance = getattr(repair, 'distance_policy', None)
    for kind, data in records:
        apply_map_record(session, kind, data, now=now)
        if distance is not None and kind in (1010, 1012, 1014, 1015, 1107, 1271):
            distance.movement(session.uid, kind, data, now)
        if kind in (1107, 1271):
            session.in_harbor = True
            session.selected = None
            # Harbor clears map entities and repair activity, not the ship.
            # HP and its maximum often arrived in separate, earlier frames.
            # Drop unverified projections, including a desktop-only maximum.
            session.player_hp, session.player_max_hp, session.player_hp_seen_at = (
                _game_health(session))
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
                    _remember_health(session, hp, maximum, now)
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
