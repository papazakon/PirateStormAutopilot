"""Validated observations for the in-game item and captain-order palette."""

import struct

from buff_protocol import event_bytes


ORDER_TO_BUFF = {3: 143, 4: 141, 5: 139, 6: 138,
                 7: 137, 8: 140, 9: 142, 10: 136}


def _values(raw, at):
    if at + 2 > len(raw):
        return None
    count = struct.unpack_from('>H', raw, at)[0]
    if count > 16 or at + 2 + count * 6 > len(raw):
        return None
    at += 2
    for _ in range(count):
        if raw[at:at + 2] != b'\x04\x3e':
            return None
        at += 6
    return at


def _is_reload_boost(raw, start, end):
    # Buff value 1086, cannon reload stat 3, relative percentage 8.
    # Hawkins has the same stat but a different magnitude.
    return any(struct.unpack_from('>HBBh',raw,off) == (1086,3,8,-15)
               for off in range(start+2,end,6))


def _item_stats(raw, at):
    if at + 2 > len(raw):
        return None
    count = struct.unpack_from('>H', raw, at)[0]
    if count > 30:
        return None
    at += 2
    for _ in range(count):
        marker = raw[at:at + 2]
        size = 8 if marker == b'\x04\x55' else 6 if marker == b'\x04\x3e' else 0
        if not size or at + size > len(raw):
            return None
        at += size
    return at


def _orders(raw, at):
    if at + 2 > len(raw):
        return None
    count = struct.unpack_from('>H', raw, at)[0]
    if not 1 <= count <= 10:
        return None
    at += 2
    orders = []
    for _ in range(count):
        if at + 16 > len(raw) or raw[at:at + 2] != b'\x06\x28':
            return None
        order_id, level, unlocked, currency, price = struct.unpack_from(
            '>iiBBi', raw, at + 2)
        if not (1 <= order_id <= 10 and 0 <= level <= 10 and
                unlocked <= 1 and currency <= 10 and price >= 0):
            return None
        at = _item_stats(raw, at + 16)
        if at is None or at + 12 > len(raw):
            return None
        current_cd, cooldown, next_level = struct.unpack_from('>iii', raw, at)
        if not (0 <= current_cd <= 100_000_000 and
                0 <= cooldown <= 100_000_000 and 0 <= next_level <= 100):
            return None
        at = _item_stats(raw, at + 12)
        if at is None or at >= len(raw):
            return None
        at += 1  # discount percent
        orders.append({'id': order_id, 'level': level,
                       'unlocked': bool(unlocked), 'current_cd': current_cd,
                       'cooldown': cooldown})
    return orders, at


def ammunition_items(body, item_ids):
    """1061 carries three counted lists: cannonballs, harpoons, consumables."""
    at = 0
    result = {}
    try:
        for expected, size in ((1059, 8), (1060, 8), (1132, 14)):
            count, = struct.unpack_from('>H', body, at)
            at += 2
            if at + count * size > len(body):
                return None
            for _ in range(count):
                if struct.unpack_from('>H', body, at)[0] != expected:
                    return None
                if expected == 1132:
                    item, level, qty, cooldown, kind = struct.unpack_from('>hBiib', body, at+2)
                    if qty < 0 or cooldown < 0:
                        return None
                    if item in item_ids:
                        result[item] = {'id': item, 'qty': qty, 'cooldown': cooldown}
                at += size
    except struct.error:
        return None
    return result if at == len(body) else None


def observations(event, item_ids):
    if event.get('dir') not in ('in', 'out'):
        return []
    raw = event_bytes(event)
    if not raw:
        return []
    direction = event['dir']
    if direction == 'in' and event.get('id') == 1061:
        items = ammunition_items(raw[2:], item_ids)
        if items is not None:
            return [('inventory_snapshot', items)] + [('item_info', row) for row in items.values()]
    found = []
    at = 0
    while at + 2 <= len(raw):
        kind = struct.unpack_from('>H', raw, at)[0]
        rest = len(raw) - at
        result = None
        size = 1
        if kind == 1575 and direction == 'in':
            parsed = _orders(raw, at + 2)
            if parsed:
                result = ('orders', parsed[0])
                size = parsed[1] - at
        elif kind == 1132 and rest >= 14 and direction == 'in':
            item, level, qty, cooldown, item_type = struct.unpack_from('>hBiib', raw, at + 2)
            if item in item_ids and 0 <= level <= 20 and 0 <= qty <= 100_000_000 and 0 <= cooldown <= 100_000_000 and 0 <= item_type <= 10:
                result = ('item_info', {'id': item, 'qty': qty, 'cooldown': cooldown})
                size = 14
        elif kind in (1133, 1134) and rest >= 8 and direction == 'in':
            item, value = struct.unpack_from('>hi', raw, at + 2)
            if item in item_ids and 0 <= value <= 100_000_000:
                result = (('item_amount' if kind == 1133 else 'item_cooldown'),
                          {'id': item, 'value': value})
                size = 8
        elif kind == 1080 and rest >= 14 and direction == 'in':
            buff, graphics, level, positive, duration = struct.unpack_from('>hhBBi', raw, at + 2)
            if (0 < buff <= 300 and 0 <= graphics <= 300 and
                    level <= 20 and positive <= 1 and -1 <= duration <= 100_000_000):
                end = _values(raw, at + 12)
                if end:
                    result = ('buff_add', {'id': buff, 'graphics': graphics,
                                           'reload_boost': _is_reload_boost(raw,at+12,end),
                                           'duration': duration})
                    size = end - at
        elif kind == 1084 and rest >= 10 and direction == 'in':
            buff, duration = struct.unpack_from('>hi', raw, at + 2)
            if 0 < buff <= 300 and -1 <= duration <= 100_000_000:
                end = _values(raw, at + 8)
                if end:
                    result = ('buff_change', {'id': buff, 'duration': duration,
                                              'reload_boost': _is_reload_boost(raw,at+8,end)})
                    size = end - at
        elif kind == 1085 and rest >= 4 and direction == 'in':
            buff = struct.unpack_from('>h', raw, at + 2)[0]
            if 0 < buff <= 300:
                result = ('buff_remove', {'id': buff})
                size = 4
        elif kind == 1580 and rest >= 7 and direction == 'in':
            order, status = struct.unpack_from('>iB', raw, at + 2)
            if 1 <= order <= 10 and status <= 17:
                result = ('order_result', {'id': order, 'status': status})
                size = 7
        elif kind == 1581 and rest >= 10 and direction == 'in':
            order, ms = struct.unpack_from('>ii', raw, at + 2)
            if 1 <= order <= 10 and 0 <= ms <= 100_000_000:
                result = ('order_cooldown', {'id': order, 'ms': ms})
                size = 10
        elif kind in (1586, 1587) and rest >= 4 and direction == 'in':
            ms = struct.unpack_from('>h', raw, at + 2)[0]
            if 0 <= ms <= 60000:
                result = ('global_cooldown' if kind == 1586 else 'item_global_cooldown', {'ms': ms})
                size = 4
        elif kind == 1131 and rest >= 5 and direction == 'in':
            item, reason = struct.unpack_from('>hB', raw, at + 2)
            if item in item_ids and reason <= 16:
                result = ('item_result', {'id': item, 'status': reason})
                size = 5
        elif kind == 1019 and rest >= 6 and direction == 'out':
            # Selection is a standalone client message, not a random match
            # inside a larger outgoing packet.
            if event.get('id') == 1019:
                target = struct.unpack_from('>i', raw, at + 2)[0]
                result = ('select', {'id': target})
                size = 6
        elif kind == 1014 and rest >= 6 and direction == 'in':
            # Removing the selected entity invalidates a rocket target.
            target = struct.unpack_from('>i', raw, at + 2)[0]
            if target > 0:
                result = ('remove_object', {'id': target})
                size = 6
        elif kind == 1579 and rest >= 6 and direction == 'out' and event.get('id') == 1579:
            order = struct.unpack_from('>i', raw, at + 2)[0]
            if 1 <= order <= 10:
                result = ('order_request', {'id': order})
                size = 6
        elif kind == 1130 and rest >= 4 and direction == 'out' and event.get('id') == 1130:
            item = struct.unpack_from('>h', raw, at + 2)[0]
            if item in item_ids:
                result = ('item_request', {'id': item})
                size = 4
        if result is not None:
            found.append(result)
        at += size
    return found
