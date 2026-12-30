"""First incoming hit in a combat episode, scoped to one connected ship."""
import struct
import time

if __package__:
    from .finisher import ROCKET_IDS
    from .group_controller import ORDER_NEEDS_TARGET, ORDER_NAMES, ITEM_IDS
else:
    from finisher import ROCKET_IDS
    from group_controller import ORDER_NEEDS_TARGET, ORDER_NAMES, ITEM_IDS


class Arena:
    QUIET = 5.0

    def __init__(self):
        self.players = set()
        self.enabled = False
        self.revision = 0
        self.last_hit = None
        self.result = 'off'
        self.action = None
        self.awaiting = None

    def configure(self, data):
        revision = int(data['revision'])
        if revision <= self.revision:
            return self.status()
        kind, ident = data['kind'], int(data['id'])
        if not ((kind == 'order' and ident in ORDER_NAMES) or
                (kind == 'item' and ident in ITEM_IDS)):
            raise ValueError('invalid arena action')
        self.action = kind, ident
        self.enabled = data['enabled'] is True
        self.single = data.get('single') is not False
        self.players_only = data.get('players_only') is not False
        self.revision = revision
        self.result = 'ready' if self.enabled else 'off'
        self.last_hit = self.awaiting = None
        return self.status()

    def status(self):
        return dict(enabled=self.enabled, revision=self.revision, result=self.result)

    def observe(self, records, session, now):
        candidate = None
        for kind, body in records:
            if kind in (1107, 1271):
                self.players.clear()
                self.last_hit = candidate = None
            elif kind in (1014, 1031) and len(body) >= 4:
                removed, = struct.unpack_from('>I', body)
                self.players.discard(removed)
                if candidate == removed:
                    candidate = None
            elif kind == 1012 and len(body) >= 22:
                uid, entity = struct.unpack_from('>IH', body)
                flags = 21 + int.from_bytes(body[17:19], 'big')
                self.players.discard(uid)
                if entity == 0 and flags < len(body) and body[flags] & 1:
                    self.players.add(uid)
            elif self.awaiting and kind in (1580, 1131, 1133) and now - self.awaiting <= 3:
                action, ident = self.action
                if kind == 1580 and action == 'order' and len(body) == 5 and int.from_bytes(body[:4],'big') == ident:
                    self.result = 'accepted' if body[4] == 0 else 'refused'
                    self.awaiting = None
                elif kind == 1131 and action == 'item' and len(body) == 3 and int.from_bytes(body[:2],'big') == ident:
                    self.result = 'refused'
                    self.awaiting = None
            elif kind == 1025 and self.enabled and len(body) == 17:
                source, target = struct.unpack_from('>II', body)
                if (target != session.uid or source == session.uid or
                        not 0 < source < 2**31 or session.in_harbor is not False or
                        (self.players_only and source not in self.players)):
                    continue
                if self.last_hit is None or now - self.last_hit >= self.QUIET:
                    candidate = source
                self.last_hit = now
        return candidate

    async def react_locked(self, session, records, now):
        source = self.observe(records, session, now)
        if not source or session.in_harbor is not False or session.player_hp == 0:
            return
        kind, ident = self.action
        targeted = ident in (ROCKET_IDS if kind == 'item' else ORDER_NEEDS_TARGET)
        if targeted and session.last_hp.get(source) == 0:
            return
        action = ((1579, struct.pack('>i', ident)) if kind == 'order'
                  else (1130, struct.pack('>h', ident)))
        messages = [action]
        if targeted and source != session.selected:
            # The game uses a separate selection message and -1 for no selection.
            messages = [(1019, struct.pack('>i', source)), action,
                        (1019, struct.pack('>i', session.selected or -1))]
        if self.single:
            self.enabled = False
        self.result = 'sent'
        self.awaiting = time.monotonic()
        result = await session._inject_locked(messages, 'arena')
        if not result.get('ok'):
            self.result = 'failed'
            self.awaiting = None
