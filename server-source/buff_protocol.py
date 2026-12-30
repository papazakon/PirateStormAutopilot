"""Decode the small subset of PirateStorm messages needed by buff_keeper.

MessageList contains messages without per-message sizes.  We scan for known
message signatures, then validate each candidate's fields and nested values.
Only the three explicitly configured item/buff IDs can affect the controller.
"""

import struct


ITEM_TO_BUFF = {2: 19, 49: 68, 58: 69}
BUFF_TO_ITEM = {buff: item for item, buff in ITEM_TO_BUFF.items()}
ITEM_NAMES = {2: 'Гидрокристалл', 49: 'Порох (арена)', 58: 'Ледяные пластины'}
ITEM_GRAPHICS = {2: 19, 49: 117, 58: 127}


def event_bytes(event):
    detail = event.get('detail', '')
    if event.get('id') == 0:
        if ' | ' not in detail:
            return b''
        detail = detail.rsplit(' | ', 1)[1]
        # A MessageList begins with its two-byte child count.
        if len(detail) < 4:
            return b''
        try:
            raw = bytes.fromhex(detail)
        except ValueError:
            return b''
        return raw[2:]
    try:
        return event['id'].to_bytes(2, 'big') + bytes.fromhex(detail)
    except (ValueError, KeyError, TypeError, OverflowError):
        return b''


def _buff_values(raw, pos):
    if pos + 2 > len(raw):
        return None
    count = int.from_bytes(raw[pos:pos + 2], 'big')
    if count > 12 or pos + 2 + count * 6 > len(raw):
        return None
    values = []
    pos += 2
    for _ in range(count):
        if raw[pos:pos + 2] != b'\x04\x3e':  # BuffValueMessage, ID 1086
            return None
        value_id, unit, value = struct.unpack_from('>BBh', raw, pos + 2)
        if unit > 20:
            return None
        values.append((value_id, unit, value))
        pos += 6
    return values, pos


def decode_event(event):
    """Return validated (kind, data) observations in wire order."""
    if event.get('dir') not in ('in', 'out'):
        return []
    raw = event_bytes(event)
    found = []
    pos = 0
    while pos + 2 <= len(raw):
        kind = int.from_bytes(raw[pos:pos + 2], 'big')
        rest = len(raw) - pos
        data = None
        size = 2
        if kind == 1080 and rest >= 14 and event['dir'] == 'in':
            buff_id, graphics, level, positive, duration = struct.unpack_from(
                '>hhBBi', raw, pos + 2)
            if (buff_id in BUFF_TO_ITEM and 0 <= graphics <= 1000 and
                    level <= 20 and positive <= 1 and -1 <= duration <= 604800):
                parsed = _buff_values(raw, pos + 12)
                if parsed is not None:
                    values, end = parsed
                    data = ('buff_add', {'buff': buff_id, 'graphics': graphics,
                                         'duration': duration, 'values': values})
                    size = end - pos
        elif kind == 1084 and rest >= 10 and event['dir'] == 'in':
            buff_id, duration = struct.unpack_from('>hi', raw, pos + 2)
            if buff_id in BUFF_TO_ITEM and -1 <= duration <= 604800:
                parsed = _buff_values(raw, pos + 8)
                if parsed is not None:
                    values, end = parsed
                    data = ('buff_change', {'buff': buff_id,
                                            'duration': duration, 'values': values})
                    size = end - pos
        elif kind == 1085 and rest >= 4 and event['dir'] == 'in':
            buff_id = struct.unpack_from('>h', raw, pos + 2)[0]
            if buff_id in BUFF_TO_ITEM:
                data = ('buff_remove', {'buff': buff_id})
                size = 4
        elif kind == 1132 and rest >= 14 and event['dir'] == 'in':
            item_id, level, amount, cooldown, item_type = struct.unpack_from(
                '>hBiib', raw, pos + 2)
            if (item_id in ITEM_TO_BUFF and level <= 20 and
                    0 <= amount <= 100_000_000 and
                    0 <= cooldown <= 100_000_000 and 0 <= item_type <= 10):
                data = ('item_info', {'item': item_id, 'amount': amount,
                                      'cooldown': cooldown})
                size = 14
        elif kind == 1133 and rest >= 8 and event['dir'] == 'in':
            item_id, amount = struct.unpack_from('>hi', raw, pos + 2)
            if item_id in ITEM_TO_BUFF and 0 <= amount <= 100_000_000:
                data = ('item_amount', {'item': item_id, 'amount': amount})
                size = 8
        elif kind == 1134 and rest >= 8 and event['dir'] == 'in':
            item_id, remaining = struct.unpack_from('>hi', raw, pos + 2)
            if item_id in ITEM_TO_BUFF and 0 <= remaining <= 100_000_000:
                data = ('item_cooldown', {'item': item_id, 'remaining': remaining})
                size = 8
        elif kind == 1587 and rest >= 4 and event['dir'] == 'in':
            ms = struct.unpack_from('>h', raw, pos + 2)[0]
            if 0 <= ms <= 60000:
                data = ('global_cooldown', {'remaining': ms})
                size = 4
        elif kind == 1131 and rest >= 5 and event['dir'] == 'in':
            item_id, reason = struct.unpack_from('>hB', raw, pos + 2)
            if item_id in ITEM_TO_BUFF and reason <= 16:
                data = ('rejected', {'item': item_id, 'reason': reason})
                size = 5
        elif kind == 1130 and rest >= 4 and event['dir'] == 'out':
            item_id = struct.unpack_from('>h', raw, pos + 2)[0]
            if item_id in ITEM_TO_BUFF:
                data = ('requested', {'item': item_id})
                size = 4
        if data is not None:
            found.append(data)
            pos += size
        else:
            pos += 1
    return found
