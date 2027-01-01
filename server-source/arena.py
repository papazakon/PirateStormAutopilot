"""Server-side response to the first incoming attack and its action series."""

import asyncio
import logging
import struct
import time
from math import hypot, isfinite

if __package__:
    from .arena_series import ArenaSeries, STUN_EFFECTS, check_arena_profile, new_arena_profile
    from .finisher import ROCKET_IDS
    from .group_controller import ITEM_IDS, ORDER_NAMES, ORDER_NEEDS_TARGET
    from .repair_distance import _position, _route
else:
    from arena_series import ArenaSeries, STUN_EFFECTS, check_arena_profile, new_arena_profile
    from finisher import ROCKET_IDS
    from group_controller import ITEM_IDS, ORDER_NAMES, ORDER_NEEDS_TARGET
    from repair_distance import _position, _route


CATALOG = ({('order', ident) for ident in ORDER_NAMES} |
           {('item', ident) for ident in ITEM_IDS})
HIT_EFFECTS = {82: {7}, 119: {53}}
# STUNNED is message-specific, not a generic refusal number.
ITEM_STUNNED = 15
ATTACK_STUNNED = 16
ARENA_TARGET_ITEMS = frozenset(ROCKET_IDS) | {119}
LOG = logging.getLogger('ps-game-relay.arena')


def _arena_position(route, now):
    """Keep the last server position until a new route or map event replaces it."""
    if route is None:
        return None
    start, duration, path = route
    if now < start or not path:
        return None
    if now >= start + duration:
        return path[-1][:2]
    return _position(route, now)


class Arena:
    QUIET = 5.0

    def __init__(self):
        self.players = set()
        self.effects = {}
        self.routes = {}
        self.enabled = False
        self.revision = 0
        self.last_hit = None
        self.result = 'off'
        self.action = None
        self.runner = None
        self._next_runner = None
        self.timer = None
        self._wake_key = None
        self._resume_tasks = set()
        self.attempt = self.episode = 0
        self.reason = self.source = None
        self.delay_ms = self.retries = 0
        self.single = self.players_only = True
        self.legacy = True
        self.quantity = None
        self._stun_hint_until = 0
        self._stun_released_at = None
        self.last_timeout = None

    def close(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self._resume_tasks:
            # A resume can itself finish the series. Never cancel its caller.
            current = asyncio.current_task()
            for task in tuple(self._resume_tasks):
                if task is not current and not task.done():
                    task.cancel()
        if self.runner:
            self.runner.stop()
        if self._next_runner is not None:
            self.runner, self._next_runner = self._next_runner, None
        self._stun_hint_until = 0
        self.source = None

    async def wait_closed(self):
        current = asyncio.current_task()
        pending = tuple(task for task in self._resume_tasks if task is not current)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
            self._resume_tasks.difference_update(pending)

    @property
    def awaiting(self):
        runner = self.runner
        return runner.sent if runner and runner.pending is not None else None

    def _log(self, session, event, **fields):
        log = getattr(getattr(session, 'relay', None), 'event', None)
        if log:
            log('arena_' + event, session=session.id, revision=self.revision,
                episode=self.episode, action=self.action, attempt=self.attempt, **fields)

    def configure(self, data, *, session=None):
        revision = int(data['revision'])
        if revision <= self.revision:
            return self.status()
        supplied = data.get('series_profile')
        # Older profiles store the opening action separately in "first".
        # A current empty editor can only switch off an existing sequence.
        if (isinstance(supplied, dict) and supplied.get('steps') == [] and
                ('first' not in supplied or supplied.get('schema') == 2)):
            if data.get('enabled') is not False:
                raise ValueError('empty arena sequence')
            self.close()
            self.enabled = False
            self.revision = revision
            self.result = 'off'
            self.action = self.runner = self.reason = None
            self.last_hit = self.last_timeout = self.quantity = None
            self.attempt = self.episode = self.delay_ms = self.retries = 0
            return self.status()
        kind, ident = data['kind'], int(data['id'])
        if not ((kind == 'order' and ident in ORDER_NAMES) or
                (kind == 'item' and ident in ITEM_IDS)):
            raise ValueError('invalid arena action')
        delay, retries = data.get('delay_ms', 0), data.get('retries', 0)
        if (type(delay) is not int or not 0 <= delay <= 60000 or
                type(retries) is not int or not 0 <= retries <= 10):
            raise ValueError('invalid arena timing')
        if supplied is None:
            profile = new_arena_profile()
            profile['steps'] = [dict(profile['steps'][0], kind=kind, id=ident,
                                     delay_ms=delay)]
            profile.update(counter=False, step_retries=retries)
        else:
            profile = dict(supplied)
        profile = check_arena_profile(profile, CATALOG)
        targeted = ({('item', value) for value in ARENA_TARGET_ITEMS} |
                    {('order', value) for value in ORDER_NEEDS_TARGET})
        for row in profile['steps']:
            if (row['kind'], row['id']) not in targeted:
                row['guard'] = False
                row['radius'] = None

        replacement = ArenaSeries(profile, CATALOG, targeted)
        if (session is not None and self.enabled and data['enabled'] is True
                and supplied is not None and not self.legacy
                and self.runner and self.runner.target is not None):
            # Never reinterpret a response for an item as the result of a
            # different item. A changed action list starts on the next hit.
            if [r[:2] for r in replacement.rows] == [r[:2] for r in self.runner.rows]:
                self.runner.update_settings(replacement)
                self._next_runner = None
            else:
                self._next_runner = replacement
            self.single = data.get('single') is not False
            self.players_only = data.get('players_only') is not False
            self.delay_ms, self.retries = delay, retries
            self.revision = revision
            self._schedule(session)
            return self.status()
        self.close()
        self.legacy = supplied is None
        self.delay_ms, self.retries = delay, retries
        self.attempt = self.episode = 0
        self.reason = None
        self.action = tuple(profile['steps'][0][key] for key in ('kind', 'id'))
        self.runner = replacement
        self.enabled = data['enabled'] is True
        self.single = data.get('single') is not False
        self.players_only = data.get('players_only') is not False
        self.revision = revision
        self.result = 'ready' if self.enabled else 'off'
        self.last_hit = self.source = None
        self.last_timeout = None
        return self.status()

    def status(self):
        runner = self.runner
        return dict(
            enabled=self.enabled,
            revision=self.revision,
            result=self.result,
            attempt=self.attempt,
            episode=self.episode,
            reason=self.reason,
            series_index=(runner.index if runner and runner.target is not None else None),
            series_target=(runner.target if runner else None),
            next_sequence_pending=self._next_runner is not None,
            waiting_protection=bool(runner and runner.waiting),
            waiting_stun=bool(runner and runner.stunned),
            last_timeout=self.last_timeout,
        )

    def _finish(self, session, result, **fields):
        self.close()
        self.result = result
        if self.single:
            self.enabled = False
        self._log(session, result, **fields)

    def reserved(self, now=None):
        moment = time.monotonic() if now is None else now
        return bool(self.enabled and self.runner and
                    self.runner.reserved(moment * 1000))

    def other_send(self, session, kind, payload):
        # Manual actions outside the optional reserve remain valid. Their
        # accepted packet updates the shared group clock, and the next arena
        # step is deferred to that authoritative clock instead of cancelling.
        return

    def _movement(self, session, kind, body, now):
        if kind in (1010, 1107, 1271):
            self.routes.clear()
            return
        if kind in (1014, 1031) and len(body) >= 4:
            self.routes.pop(int.from_bytes(body[:4], 'big'), None)
            return
        if kind == 1015:
            route = _route(body, now)
            if route:
                self.routes[int.from_bytes(body[:4], 'big')] = route
            return
        if kind == 1012 and len(body) >= 39:
            ident = int.from_bytes(body[:4], 'big')
            x, y = struct.unpack_from('>hh', body, len(body) - 4)
            if 0 <= x < 30000 and 0 <= y < 30000:
                self.routes[ident] = (now, 0, [(x, y, 0)])

    def _distance(self, session, target, now):
        own = _arena_position(self.routes.get(session.uid), now)
        other = _arena_position(self.routes.get(target), now)
        if own is None or other is None:
            return None
        return hypot(own[0] - other[0], own[1] - other[1])

    def _effect_snapshot(self, target):
        return dict(self.effects.get(target, {}))

    def _timing(self, session, now, index=None):
        groups = getattr(getattr(session, 'automation', None), 'groups', None)
        runner = self.runner
        if not groups or not runner or runner.target is None:
            return now * 1000, now * 1000, False
        slot = runner.index if index is None else index
        if not 0 <= slot < len(runner.rows):
            return now * 1000, now * 1000, False
        kind, ident = runner.rows[slot][:2]
        state = (getattr(groups, 'inventory', {}).get(ident, {}) if kind == 'item'
                 else getattr(groups, 'orders', {}).get(ident, {}))
        wall_now = time.time()
        global_walls = (getattr(groups, 'item_global_until', 0.0),
                        getattr(groups, 'server_global_until', 0.0))
        global_at = now + max(0.0, max(global_walls) - wall_now)
        for accepted in (getattr(groups, 'item_accepted_mono', None),
                         getattr(groups, 'accepted_global_send_mono', None)):
            if type(accepted) in (int, float) and isfinite(accepted):
                global_at = max(global_at, accepted + runner.profile['gap_ms'] / 1000)
        personal_wall = state.get('cooldown_until', 0.0)
        personal_at = now + max(0.0, personal_wall - wall_now)
        missing = ((kind == 'item' and state.get('qty') == 0) or
                   (kind == 'order' and state.get('unlocked') is False))
        return global_at * 1000, personal_at * 1000, missing

    def _ready_at(self, session, now, index=None):
        global_at, personal_at, _missing = self._timing(session, now, index)
        return max(global_at, personal_at)

    def _schedule(self, session):
        runner = self.runner
        due = runner.wake_at if runner and runner.target is not None else None
        key = (self.revision, self.episode, due)
        if self.timer and self._wake_key == key and not self.timer.cancelled():
            return
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if due is None:
            return
        revision, episode, due = self._wake_key = key

        async def resume():
            async with session.upstream_lock:
                if (session.closed or session.arena is not self or
                        self.revision != revision or self.episode != episode or
                        self.timer is not handle):
                    return
                self.timer = None
                try:
                    await self._drive(session, time.monotonic())
                except Exception:
                    self._finish(session, 'failed')
                    LOG.exception('Arena series callback failed')

        def launch():
            if self.timer is handle:
                task = asyncio.create_task(resume())
                self._resume_tasks.add(task)
                task.add_done_callback(self._resume_tasks.discard)

        delay = max(0.0, due / 1000 - time.monotonic())
        handle = asyncio.get_running_loop().call_later(delay, launch)
        self.timer = handle

    def _resolve(self, session, now, result, reason=None):
        runner = self.runner
        if not runner or runner.pending is None:
            return False
        serial, target, slot = runner.pending, runner.target, runner.index
        action, attempt, sent = runner.current[:2], runner.tries, runner.sent
        outcome = runner.resolve(now * 1000, serial, target, result)
        if not outcome:
            return False
        self.reason = reason
        self.result = ('retry' if outcome == 'retry' else
                       'refused' if result == 'refused' else 'accepted')
        self._log(session, result, slot=slot, reason=reason, target=target,
                  step_action=action, step_attempt=attempt,
                  sent_mono_ms=round(sent, 3) if sent is not None else None,
                  elapsed_ms=round(now * 1000 - sent, 3) if sent is not None else None,
                  outcome=outcome)
        if runner.target is None:
            self._finish(session, 'completed', reason=reason)
        return True

    def _response(self, session, kind, body, now):
        runner = self.runner
        if not runner or runner.pending is None:
            return False
        action, ident = runner.rows[runner.index][:2]
        if action == 'order' and kind == 1580 and len(body) == 5:
            if int.from_bytes(body[:4], 'big') != ident:
                return False
            status = body[4]
            return self._resolve(session, now, 'hit' if status == 0 else 'refused', status or None)
        if action == 'item' and kind == 1131 and len(body) == 3:
            if int.from_bytes(body[:2], 'big') != ident:
                return False
            if body[2] == ITEM_STUNNED:
                self._stun_refusal(session, now, runner.sent)
            return self._resolve(session, now, 'refused', body[2])
        if action == 'item' and kind == 1133 and len(body) == 6:
            if int.from_bytes(body[:2], 'big') != ident:
                return False
            quantity = int.from_bytes(body[2:], 'big')
            previous = self.quantity
            self.quantity = quantity
            if previous is not None and quantity >= previous:
                return False
            return self._resolve(session, now, 'active')
        return False

    def _stun_refusal(self, session, now, sent_ms):
        # A late refusal cannot reinstate a stun already removed after this send.
        if self._stun_released_at is not None and self._stun_released_at >= sent_ms:
            return
        if STUN_EFFECTS.isdisjoint(self.effects.get(session.uid, ())):
            timeout = self.runner.profile['result_timeout_ms']
            self._stun_hint_until = now * 1000 + timeout
            self._log(session, 'stun_refusal', wait_ms=timeout)

    def _observe_effect(self, session, kind, body, now):
        if kind == 1081 and len(body) == 10:
            target, effect = struct.unpack_from('>II', body)
            if 0 < target < 2**31:
                self.effects.setdefault(target, {})[effect] = None
                if target == session.uid and effect in STUN_EFFECTS:
                    self._stun_hint_until = 0
                runner = self.runner
                if (runner and runner.pending is not None and target == runner.target and
                        effect in HIT_EFFECTS.get(runner.rows[runner.index][1], set())):
                    self._resolve(session, now, 'hit')
        elif kind == 1082 and len(body) == 5:
            target, effect = struct.unpack_from('>IB', body)
            active = self.effects.get(target)
            if active:
                active.pop(effect, None)
                if not active:
                    self.effects.pop(target, None)
            if target == session.uid and effect in STUN_EFFECTS:
                self._stun_hint_until = 0
                if not active or STUN_EFFECTS.isdisjoint(active):
                    self._stun_released_at = now * 1000

    def observe(self, records, session, now):
        candidate = None
        for kind, body in records:
            self._movement(session, kind, body, now)
            self._observe_effect(session, kind, body, now)
            if kind in (1107, 1271):
                if self.source:
                    self._finish(session, 'cancelled', cause='harbor')
                self.players.clear()
                self.effects.clear()
                self._stun_hint_until = 0
                self._stun_released_at = None
                self.last_hit = candidate = None
            elif kind in (1014, 1031) and len(body) >= 4:
                removed, = struct.unpack_from('>I', body)
                self.players.discard(removed)
                self.effects.pop(removed, None)
                if removed == session.uid:
                    self._stun_hint_until = 0
                    self._stun_released_at = None
                    if self.source:
                        self._finish(session, 'cancelled', cause='ship_removed')
                    candidate = None
                if candidate == removed:
                    candidate = None
                if self.source == removed:
                    self._finish(session, 'cancelled', cause='target_removed')
            elif kind == 1012 and len(body) >= 22:
                uid, entity = struct.unpack_from('>IH', body)
                flags = 21 + int.from_bytes(body[17:19], 'big')
                self.players.discard(uid)
                if entity == 0 and flags < len(body) and body[flags] & 1:
                    self.players.add(uid)

            if kind in (1580, 1131, 1133):
                self._response(session, kind, body, now)
            elif kind == 1024 and len(body) == 1 and self.runner and self.runner.shot:
                shot = self.runner.shot
                if body[0] == ATTACK_STUNNED:
                    self._stun_refusal(session, now, shot['at'])
                self.runner.resolve_counter(
                    now * 1000, shot['serial'], shot['target'], 'refused', defer_retry=True)
            elif kind == 1025 and len(body) == 17:
                source, target, _attack, ammo, _impact, _hp, flags = struct.unpack(
                    '>IIBhBiB', body)
                runner = self.runner
                if runner and runner.shot and source == session.uid and target == runner.target:
                    runner.resolve_counter(now * 1000, runner.shot['serial'], target,
                                           'miss' if flags & 2 else 'hit')
                if (runner and runner.pending is not None and source == session.uid and
                        target == runner.target and runner.rows[runner.index][0] == 'item' and
                        ammo == runner.rows[runner.index][1]):
                    self._resolve(session, now, 'miss' if flags & 2 else 'hit')
                if target != session.uid or source == session.uid or not 0 < source < 2**31:
                    continue
                if session.in_harbor is not False or (self.players_only and source not in self.players):
                    if now - getattr(self, 'last_skip', -10) >= 1:
                        self._log(session, 'skipped', cause='harbor_or_unknown'
                                  if session.in_harbor is not False else 'players_only')
                        self.last_skip = now
                    continue
                if self.source is None and (self.last_hit is None or now - self.last_hit >= self.QUIET):
                    candidate = source
                self.last_hit = now
        return candidate

    async def react_locked(self, session, records, now):
        source = self.observe(records, session, now)
        if self.source and (session.in_harbor is not False or session.player_hp == 0):
            self._finish(session, 'cancelled', cause='ship_unavailable')
            return
        if source and self.enabled and self.runner and self.runner.target is None:
            self.source = source
            self.episode += 1
            self.attempt = 0
            self.reason = None
            self.hit_at = now
            self.runner.begin(now * 1000, source)
            self.result = 'waiting' if self.delay_ms else 'ready'
            self._log(session, 'started', target=source)
        if self.runner and self.runner.target is not None:
            await self._drive(session, now)

    async def _send_cast(self, session, event, now):
        kind, ident = event['action']
        target = event['target']
        targeted = ident in (ARENA_TARGET_ITEMS if kind == 'item' else ORDER_NEEDS_TARGET)
        if (session.closed or session.in_harbor is not False or session.player_hp == 0 or
                (targeted and session.last_hp.get(target) == 0)):
            self._finish(session, 'cancelled', cause='unavailable')
            return False
        action = ((1579, struct.pack('>i', ident)) if kind == 'order'
                  else (1130, struct.pack('>h', ident)))
        messages = [action]
        if targeted and target != session.selected:
            messages = [(1019, struct.pack('>i', target)), action,
                        (1019, struct.pack('>i', session.selected or -1))]
        groups = getattr(getattr(session, 'automation', None), 'groups', None)
        self.quantity = (getattr(groups, 'inventory', {}).get(ident, {}).get('qty')
                         if kind == 'item' else None)
        self.attempt = event['attempt']
        if self.legacy and self.single and self.attempt > self.retries:
            self.enabled = False
        self.action = kind, ident
        self.result = 'series_sent'
        result = await session._inject_locked(messages, 'arena')
        if not result.get('ok'):
            self._finish(session, 'failed')
            return False
        write_mono = result.get('write_mono')
        if type(write_mono) in (int, float) and isfinite(write_mono):
            self.runner.mark_dispatched(
                event['serial'], target, write_mono * 1000)
            now = write_mono
        self._log(session, 'sent', slot=event['slot'], target=target,
                  after_hit_ms=round((now - self.hit_at) * 1000, 3))
        return True

    async def _send_counter(self, session, event):
        target = event['target']
        messages = [(1023, b'')]
        if target != session.selected:
            messages = [(1019, struct.pack('>i', target)), (1023, b''),
                        (1019, struct.pack('>i', session.selected or -1))]
        result = await session._inject_locked(messages, 'arena')
        if result.get('ok'):
            write_mono = result.get('write_mono')
            if type(write_mono) in (int, float) and isfinite(write_mono):
                self.runner.mark_counter_dispatched(
                    event['serial'], target, write_mono * 1000)
            self._log(session, 'counter_sent', target=target,
                      counter_attempt=event['attempt'])
        return result.get('ok', False)

    async def _drive(self, session, now):
        runner = self.runner
        if not runner or runner.target is None:
            return
        available = (not session.closed and session.in_harbor is False and
                     session.player_hp != 0 and session.last_hp.get(runner.target, 1) != 0)
        was_stunned = runner.stunned
        own_effects = self.effects.get(session.uid, ())
        cycles = 0
        while runner.target is not None and cycles <= len(runner.rows) + 2:
            cycles += 1
            global_at, personal_at, missing = self._timing(session, now)
            previous_pending = runner.pending
            actions = runner.advance(
                now * 1000,
                distance=self._distance(session, runner.target, now),
                effects=self._effect_snapshot(runner.target),
                own_effects=own_effects,
                stun_hint_until=self._stun_hint_until,
                ammo=True,
                available=available,
                ready_at=global_at,
                personal_ready_at=personal_at,
                missing=missing,
                player=runner.target in self.players,
            )
            if not actions:
                # A timeout logged during stun is settled once on release.
                # Re-read cooldowns for the resulting step in this same turn.
                if previous_pending is not None and runner.pending is None:
                    continue
                break
            for event in actions:
                name = event['event']
                if name == 'cast':
                    if not await self._send_cast(session, event, now):
                        return
                elif name == 'counter':
                    if not await self._send_counter(session, event):
                        self._finish(session, 'failed')
                        return
                else:
                    fields = {key: value for key, value in event.items()
                              if key not in ('event', 'at')}
                    if 'action' in fields:
                        fields['step_action'] = fields.pop('action')
                    if 'attempt' in fields:
                        fields['step_attempt'] = fields.pop('attempt')
                    if name == 'timeout':
                        self.last_timeout = dict(fields, episode=self.episode)
                    self._log(session, 'series_' + name, **fields)
            # A counter retry can coincide with a step timeout on release.
            # Let that step run in this turn, even if the counter was sent.
            if runner.pending is not None or (previous_pending is None and any(
                    event['event'] in ('cast', 'counter') for event in actions)):
                break
        if runner.target is None:
            self._finish(session, 'completed')
            return
        if was_stunned != runner.stunned:
            self._log(session, 'stun_wait' if runner.stunned else 'stun_end',
                      slot=runner.index, effects=sorted(STUN_EFFECTS.intersection(own_effects)))
        if runner.stunned or runner.waiting:
            self.result = 'series_wait'
        elif self.result == 'series_wait':
            self.result = 'series_sent' if runner.pending or runner.shot else 'waiting'
        self._schedule(session)
