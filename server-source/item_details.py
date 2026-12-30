"""Read-only, per-ship item information. No action or target selection."""
import asyncio
import struct
import time

if __package__:
    from .game_messages import split_messages
    from .group_controller import ITEM_IDS
else:
    from game_messages import split_messages
    from group_controller import ITEM_IDS


# The localization catalog is incomplete. Only these explicitly requested extra
# IDs are accepted for reading. They are never added to usable items.
DETAIL_IDS = frozenset(ITEM_IDS).union((12,13,14,15,94,124))


def stat_rows(data):
    records = split_messages(data)
    if records is None:
        return None
    rows = []
    for kind, body in records:
        if kind in (1109, 1086):
            stat, unit, value = struct.unpack('>BBi' if kind == 1109 else '>BBh', body)
            rows.append(['item.stat' if kind == 1109 else 'buff.type', stat, unit, value])
    return rows


class ItemDetails:
    MISC = 6
    LEVEL = 1

    def __init__(self):
        self.cache = {}
        self.pending = {}
        self.until = {}
        self.last = -100.

    def close(self):
        for future in self.pending.values():
            if not future.done():
                future.set_result(None)
        self.pending.clear()
        self.cache.clear()

    def _received(self, ident, level, rows):
        if ident not in DETAIL_IDS or level != self.LEVEL or rows is None:
            return
        if rows or ident not in self.cache:
            self.cache[ident] = rows
        future = self.pending.get(ident)
        if future and not future.done():
            future.set_result(self.cache[ident])

    def observe(self, records):
        for kind, body in records:
            if kind == 1604 and len(body) >= 5 and body[0] == self.MISC:
                self._received(body[1], body[2], stat_rows(body[3:]))
            elif kind == 1606:
                for tag, record in split_messages(body) or ():
                    if tag == 1604 and len(record) >= 5 and record[0] == self.MISC:
                        self._received(record[1], record[2], stat_rows(record[3:]))
            elif kind == 1119 and body[:1] == bytes([self.MISC]):
                for tag, record in split_messages(body[1:]) or ():
                    if tag == 1121 and len(record) >= 9:
                        self._received(record[0], record[1], stat_rows(record[6:-1]))

    async def lookup(self, session, data):
        ident = data.get('id')
        if type(ident) is not int or ident not in DETAIL_IDS or set(data) != {'id','uid','session'}:
            raise ValueError('invalid item')
        def valid():
            return (session.details is self and not session.closed and session.automation_configured
                    and session.uid == data['uid'] and session.id == data['session'])
        def result(status, rows=None):
            if not valid():
                return 409, {'error':'game session changed'}
            return 200, dict(data, status=status, stats=rows or [])

        async with session.upstream_lock:
            if not valid():
                return result('offline')
            if ident in self.cache:
                return result('ok' if self.cache[ident] else 'empty', self.cache[ident])
            now = time.monotonic()
            future = self.pending.get(ident)
            if future is None:
                if now < self.until.get(ident, 0):
                    return result('timeout')
                if now - self.last < 1.0 or len(self.pending) >= 2:
                    return result('busy')
                self.last = now
                future = self.pending[ident] = asyncio.get_running_loop().create_future()
                try:
                    # The normal ItemStatsRequestMessage takes category, default ID, level.
                    sent = await session._inject_locked([(1603, bytes((self.MISC, ident, self.LEVEL)))],
                                                        'item_details')
                    if not sent.get('ok'):
                        self.pending.pop(ident, None)
                        return result('offline')
                except BaseException:
                    self.pending.pop(ident, None)
                    raise
        # Never hold the game writer lock while waiting for the incoming response.
        try:
            rows = await asyncio.wait_for(asyncio.shield(future), 1.6)
            return result('ok' if rows else 'empty', rows)
        except asyncio.TimeoutError:
            self.until[ident] = time.monotonic() + 15
            return result('timeout')
        finally:
            if self.pending.get(ident) is future:
                self.pending.pop(ident, None)
