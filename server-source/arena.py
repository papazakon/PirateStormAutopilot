"""Server-side response to the first incoming attack and its action series."""

import asyncio
import logging
import struct
import time
from math import hypot, isfinite

if __package__:
    from .arena_series import arena_exclusions, arena_guild_tag, ArenaSeries, STUN_EFFECTS, STUN_ITEMS, check_arena_profile, new_arena_profile
    from .finisher import ROCKET_IDS
    from .group_controller import ITEM_IDS, ORDER_NAMES, ORDER_NEEDS_TARGET
    from .repair_distance import _position, _route
else:
    from arena_series import arena_exclusions, arena_guild_tag, ArenaSeries, STUN_EFFECTS, STUN_ITEMS, check_arena_profile, new_arena_profile
    from finisher import ROCKET_IDS
    from group_controller import ITEM_IDS, ORDER_NAMES, ORDER_NEEDS_TARGET
    from repair_distance import _position, _route


CATALOG = ({('order', ident) for ident in ORDER_NAMES} |
           {('item', ident) for ident in ITEM_IDS})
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


def _ship_guild(body, offset, tail):
    """A valid empty UTF field means no guild. Malformed data is unknown."""
    if len(body) < offset + 2 + tail:
        return None
    size = int.from_bytes(body[offset:offset+2], 'big')
    if size > 80 or len(body) != offset + 2 + size + tail:
        return None
    if not size:
        return ''
    try:
        return arena_guild_tag(body[offset+2:offset+2+size].decode('utf8'))
    except ValueError:
        return None


class Arena:
    QUIET = 5.0
    MOON_WINDOW_MS = 10000
    MOON_GRACE_MS = 300

    def __init__(self):
        self.players = set()
        self.effects = {}
        self.effect_seen_ms = {}
        self._moon_ends = {}
        self.own_guild = None
        self.ship_guilds = {}
        self.excluded_guilds = frozenset()
        self._wait_profile = None
        self._wait_run = self._wait_key = None
        self._wait_gap_until = 0.0
        self.routes = {}
        self.enabled = False
        self.revision = 0
        self.last_hit = None
        self._opponent = None
        self.direction = None
        self._runners = {}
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
        self._rocket_miss = self._rocket_hit = self._overlap = None

    def close(self):
        self._wait_run = self._wait_key = None
        self._rocket_miss = self._rocket_hit = self._overlap = None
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

    def _guild_blocked(self, target):
        if not self.excluded_guilds:
            return False
        tag = self.ship_guilds.get(target)
        # With filtering on, never start on an unidentified ship. A known
        # empty tag is eligible, as is a known NPC in non-player-only mode.
        return tag is None or tag.casefold() in self.excluded_guilds

    def _drop_excluded(self):
        if self.source is not None and self._guild_blocked(self.source):
            self.close()
            self.result = 'ready'
            self.reason = 'guild_filter'
            self.last_hit = self._opponent = self.direction = None

    def configure(self, data, *, session=None):
        revision = int(data['revision'])
        if revision <= self.revision:
            return self.status()
        excluded = frozenset(tag.casefold() for tag in arena_exclusions(data.get('excluded_guilds', [])))
        supplied = data.get('series_profile')
        outgoing = data.get('outgoing_profile')
        wait_on = data.get('trigger_waiting', False)
        wait_profile = data.get('waiting_profile')
        if type(wait_on) is not bool or wait_on and not isinstance(wait_profile, dict):
            raise ValueError('invalid arena waiting profile')
        if wait_on and wait_profile.get('steps') != []:
            wait_profile = check_arena_profile(wait_profile, CATALOG)
            for step in wait_profile['steps']:
                for option in (step, *step.get('alternatives', ())):
                    if (option['kind'], option['id']) in STUN_ITEMS:
                        raise ValueError('control item in waiting profile')
                    option['radius'] = None
            wait_profile.update(counter=False, reserve=False)
        else:
            wait_profile = None
        incoming_on = data.get('trigger_incoming', True)
        outgoing_on = data.get('trigger_outgoing', False)
        if type(incoming_on) is not bool or type(outgoing_on) is not bool:
            raise ValueError('invalid arena trigger')
        if outgoing_on and not isinstance(outgoing, dict):
            raise ValueError('missing outgoing profile')
        # Older profiles store the opening action separately in "first".
        # A current empty editor can only switch off an existing sequence.
        if (isinstance(supplied, dict) and supplied.get('steps') == [] and
                ('first' not in supplied or supplied.get('schema') == 2)
                and not (outgoing_on and outgoing.get('steps'))):
            if data.get('enabled') is not False:
                raise ValueError('empty arena sequence')
            self.close()
            self.enabled = False
            self.revision = revision
            self.result = 'off'
            self.action = self.runner = self.reason = None
            self._runners = {}
            self.excluded_guilds = excluded
            self._wait_profile = None
            self._opponent = self.direction = None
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
        targeted = ({('item', value) for value in ARENA_TARGET_ITEMS} |
                    {('order', value) for value in ORDER_NEEDS_TARGET})
        runners = {}
        for side, enabled, config in (('incoming', incoming_on, profile),
                                      ('outgoing', outgoing_on, outgoing)):
            if not enabled or (config.get('schema') == 2 and config.get('steps') == []):
                continue
            checked = check_arena_profile(config, CATALOG)
            if side == 'outgoing':
                checked['counter'] = False
            for row in (choice for step in checked['steps']
                        for choice in (step, *step.get('alternatives', ()))):
                if (row['kind'], row['id']) not in targeted:
                    row['radius'] = None
                elif (row['kind'], row['id']) == ('item', 119) and row['radius'] is None:
                    row['radius'] = 110
            runners[side] = ArenaSeries(checked, CATALOG, targeted)

        # Install both validated profiles together. Only the active side may
        # update the current episode. Editing the other side cannot restart it.
        live = session is not None and self.enabled and data['enabled'] is True
        self.excluded_guilds = excluded
        self._drop_excluded()
        self._runners = runners
        if self._wait_run and wait_profile is not None:
            updated = ArenaSeries(wait_profile, CATALOG)
            if updated.layout == self._wait_run.layout:
                self._wait_run.update_settings(updated)
        if wait_profile is None:
            self._wait_run = None
        self._wait_profile = wait_profile
        replacement = runners.get(self.direction)
        if (live and replacement is not None
                and supplied is not None and not self.legacy
                and self.runner and self.runner.target is not None):
            # Never reinterpret a response for an item as the result of a
            # different item. A changed action list starts on the next hit.
            if replacement.layout == self.runner.layout:
                self.runner.update_settings(replacement)
                self._runners[self.direction] = self.runner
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
        self.runner = next(iter(runners.values()), None)
        self.action = self.runner.rows[0][:2] if self.runner else None
        self.enabled = data['enabled'] is True and bool(runners)
        self.single = data.get('single') is not False
        self.players_only = data.get('players_only') is not False
        self.revision = revision
        self.result = 'ready' if self.enabled else 'off'
        if not live:
            self.last_hit = self._opponent = self.direction = None
        self.source = None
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
            series_direction=self.direction, own_guild=self.own_guild,
            trigger_incoming='incoming' in self._runners,
            trigger_outgoing='outgoing' in self._runners,
            trigger_waiting=self._wait_profile is not None,
            waiting_index=(self._wait_run.index if self._wait_run and self._wait_run.target else None),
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
        if not self.enabled or not self.runner:
            return False
        end = self._moon_ends.get(self.runner.target)
        if self._wait_profile and self.runner.waiting and end is not None:
            if end - self._reserve_ms() <= moment * 1000 < end + self.MOON_GRACE_MS:
                return True
        return self.runner.reserved(moment * 1000)

    def _reserve_ms(self):
        return max(self.runner.profile['gap_ms'], self._wait_profile['gap_ms'])

    def _waiting_allowed(self, now):
        main = self.runner
        if not (main and main.target and main.stun_effect and main.waiting and self._wait_profile):
            return False
        end = self._moon_ends.get(main.target)
        return (main.target in self._moon_ends and
                (end is None or now * 1000 < end - self._reserve_ms()))

    def _pending_runner(self):
        if self._wait_run and self._wait_run.pending is not None:
            return self._wait_run
        return self.runner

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

    def _timing(self, session, now, index=None, runner=None):
        groups = getattr(getattr(session, 'automation', None), 'groups', None)
        runner = runner or self.runner
        if not groups or not runner or runner.target is None:
            return now * 1000, now * 1000, False
        slot = runner.index if index is None else index
        if not 0 <= slot < len(runner.rows):
            return now * 1000, now * 1000, False
        kind, ident = (runner.current if slot == runner.index else runner.rows[slot])[:2]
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
        if runner and runner.waiting and self._wait_profile:
            end = self._moon_ends.get(runner.target)
            if end is not None:
                # The reserve must expire even when there is no more traffic.
                release = end + self.MOON_GRACE_MS
                due = release if due is None else min(due, release)
        if self._wait_run and self._wait_run.target and self._wait_profile:
            wake = self._wait_run.wake_at
            end = self._moon_ends.get(self._wait_run.target)
            if (wake is not None and self._wait_run.target in self._moon_ends
                    and (end is None or wake < end - self._reserve_ms())):
                due = wake if due is None else min(wake, due)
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
        runner = self._pending_runner()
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
                  waiting_action=runner is self._wait_run,
                  step_action=action, step_attempt=attempt,
                  sent_mono_ms=round(sent, 3) if sent is not None else None,
                  elapsed_ms=round(now * 1000 - sent, 3) if sent is not None else None,
                  outcome=outcome)
        if runner.target is None and runner is self.runner:
            self._finish(session, 'completed', reason=reason)
        return True

    def _response(self, session, kind, body, now):
        runner = self._pending_runner()
        if not runner or runner.pending is None:
            return False
        action, ident = runner.current[:2]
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

    def _observe_effect(self, session, kind, body, now, snapshot=False):
        if kind == 1081 and len(body) == 10:
            target, effect = struct.unpack_from('>II', body)
            if 0 < target < 2**31:
                active = self.effects.setdefault(target, {})
                self.effect_seen_ms.setdefault(target, {}).setdefault(effect, now * 1000)
                # A sighting can contain an already running effect of unknown age.
                # Estimate spare time only for a newly observed activation.
                if effect == 1:
                    if not snapshot:
                        # Standalone re-application extends the same window.
                        self._moon_ends[target] = now * 1000 + self.MOON_WINDOW_MS
                    elif effect not in active:
                        # Unknown age. No artificial timer or reserved tail.
                        self._moon_ends[target] = None
                active[effect] = None
                if target == session.uid and effect in STUN_EFFECTS:
                    self._stun_hint_until = 0
                runner = self.runner
                if runner and target == runner.target and not snapshot:
                    # An already active blind may be reported again before the
                    # second rocket misses. Only its impact can confirm a hit.
                    if effect == 7 and self._overlap is not None:
                        return
                    if runner.pending is not None and effect == runner.stun_effect:
                        self._resolve(session, now, 'hit')
                    elif runner.late_stun(target, effect):
                        self._log(session, 'late_stun', target=target, effect=effect)
                        if runner.target is None:
                            self._finish(session, 'completed')
        elif kind == 1082 and len(body) == 5:
            target, effect = struct.unpack_from('>IB', body)
            if effect == 1:
                self._moon_ends.pop(target, None)
            seen = self.effect_seen_ms.get(target)
            if seen is not None:
                seen.pop(effect, None)
                if not seen:
                    self.effect_seen_ms.pop(target, None)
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
        sightings = set()
        for kind, body in records:
            if kind == 1012 and len(body) >= 4:
                sightings.add(int.from_bytes(body[:4], 'big'))
            self._movement(session, kind, body, now)
            self._observe_effect(session, kind, body, now, bool(
                sightings and kind == 1081 and int.from_bytes(body[:4], 'big') in sightings))
            if kind in (1010, 1107, 1271):
                if self.source:
                    self._finish(session, 'cancelled', cause='harbor')
                self.players.clear()
                self.ship_guilds.clear()
                self.effects.clear()
                self.effect_seen_ms.clear()
                self._moon_ends.clear()
                self._stun_hint_until = 0
                self._stun_released_at = None
                self.last_hit = self._opponent = candidate = None
            elif kind in (1014, 1031) and len(body) >= 4:
                removed, = struct.unpack_from('>I', body)
                self.players.discard(removed)
                self.ship_guilds.pop(removed,None)
                self.effects.pop(removed, None)
                self.effect_seen_ms.pop(removed, None)
                self._moon_ends.pop(removed, None)
                if removed == session.uid:
                    self._stun_hint_until = 0
                    self._stun_released_at = None
                    if self.source:
                        self._finish(session, 'cancelled', cause='ship_removed')
                    candidate = None
                if removed in (session.uid, self._opponent):
                    self._opponent = self.last_hit = None
                if candidate and removed == candidate[1]:
                    candidate = None
                if self.source == removed:
                    self._finish(session, 'cancelled', cause='target_removed')
            elif kind == 1004:
                self.own_guild = _ship_guild(body, 5, 4)
            elif kind == 1012 and len(body) >= 4:
                ship = int.from_bytes(body[:4], 'big')
                self.ship_guilds.pop(ship, None)
                self.players.discard(ship)
                if len(body) < 22:
                    continue
                uid, entity = struct.unpack_from('>IH', body)
                flags = 21 + int.from_bytes(body[17:19], 'big')
                if entity == 0 and flags < len(body) and body[flags] & 1:
                    self.players.add(uid)
                    tag = _ship_guild(body, flags + 10, 6)
                    if tag is not None:
                        self.ship_guilds[uid] = tag
                elif flags < len(body):
                    self.ship_guilds[uid] = ''

            if kind in (1580, 1131, 1133):
                self._response(session, kind, body, now)
            elif kind == 1024 and len(body) == 1 and self.runner and self.runner.shot:
                shot = self.runner.shot
                if body[0] == ATTACK_STUNNED:
                    self._stun_refusal(session, now, shot['at'])
                self.runner.resolve_counter(
                    now * 1000, shot['serial'], shot['target'], 'refused', defer_retry=True)
                if self.runner.target is None:
                    self._finish(session, 'completed')
            elif kind == 1025 and len(body) == 17:
                source, target, _attack, ammo, _impact, _hp, flags = struct.unpack(
                    '>IIBhBiB', body)
                runner = self.runner
                # A result which closes the previous run is never a new opener.
                busy_at_arrival = self.source is not None
                if (runner and runner.shot and source == session.uid and
                        target == runner.target and _attack == 0):
                    runner.resolve_counter(now * 1000, runner.shot['serial'], target,
                                           'miss' if flags & 2 else 'hit')
                    if runner.target is None:
                        self._finish(session, 'completed')
                if (runner and runner.pending is not None and source == session.uid and
                        target == runner.target and runner.current[0] == 'item'):
                    if _attack == 3 and ammo == 0 and runner.stun_effect == 7:
                        # Anonymous rocket results require a matching quantity
                        # confirmation, regardless of packet ordering.
                        if flags & 2:
                            self._rocket_miss = runner.pending
                        elif self._overlap == runner.pending:
                            self._rocket_hit = runner.pending
                    elif ammo == runner.current[1] and (_attack == 3 or runner.stun_effect != 7):
                        if flags & 2:
                            self._resolve(session, now, 'miss')
                        elif self._overlap == runner.pending:
                            self._resolve(session, now, 'hit')
                        elif runner.stun_effect is not None:
                            # Damage alone cannot prove application of control.
                            self._resolve(session, now, 'active')
                        else:
                            self._resolve(session, now, 'hit')
                if _attack != 0 or source == target or session.uid not in (source, target):
                    continue
                side = 'incoming' if target == session.uid else 'outgoing'
                opponent = source if side == 'incoming' else target
                if not 0 < opponent < 2**31:
                    continue
                if _hp == 0:
                    if opponent == self._opponent or target == session.uid:
                        self._opponent = self.last_hit = None
                        candidate = None
                    continue
                if (side == 'outgoing' and runner and runner.target == opponent
                        and not runner.counter_done):
                    runner.counter_done = True
                if not self.enabled or side not in self._runners:
                    continue
                if self._guild_blocked(opponent):
                    continue
                if session.in_harbor is not False or (self.players_only and opponent not in self.players):
                    if now - getattr(self, 'last_skip', -10) >= 1:
                        self._log(session, 'skipped', cause='harbor_or_unknown'
                                  if session.in_harbor is not False else 'players_only')
                        self.last_skip = now
                    continue
                # A fresh shot after completion replays the original list for
                # this opponent. Only legacy single actions need a quiet period.
                if (not busy_at_arrival and self.source is None and candidate is None
                        and (not self.legacy or self.last_hit is None
                             or now - self.last_hit >= self.QUIET)):
                    repeat = (self._opponent == opponent and self.direction in self._runners
                              and self.result == 'completed')
                    candidate = (self.direction if repeat else side, opponent)
                    self._counter_seen = side == 'outgoing'
                    self._opponent = opponent
                elif candidate and side == 'outgoing' and candidate[1] == opponent:
                    self._counter_seen = True
                self.last_hit = now
        runner = self.runner
        if runner and runner.pending is not None and runner.accepted:
            if self._rocket_miss == runner.pending:
                self._resolve(session, now, 'miss')
            elif self._rocket_hit == self._overlap == runner.pending:
                self._resolve(session, now, 'hit')
        # A later entity in this same batch can change the decision.
        if candidate and self._guild_blocked(candidate[1]):
            self.last_hit = self._opponent = None
            candidate = None
        self._drop_excluded()
        return candidate

    async def react_locked(self, session, records, now):
        self._counter_seen = False
        opening = self.observe(records, session, now)
        if self.source and (session.in_harbor is not False or session.player_hp == 0):
            self._finish(session, 'cancelled', cause='ship_unavailable')
            return
        if opening and self.enabled and self.runner and self.runner.target is None:
            self.direction, source = opening
            self.runner = self._runners[self.direction]
            self.action = self.runner.rows[0][:2]
            self._rocket_miss = self._rocket_hit = self._overlap = None
            self.last_timeout = None
            self.source = source
            self.episode += 1
            self.attempt = 0
            self.reason = None
            self.hit_at = now
            self.runner.begin(now * 1000, source)
            self.runner.counter_done = self._counter_seen or self.direction == 'outgoing'
            self.result = 'waiting' if self.runner.rows[0][2] else 'ready'
            self._log(session, 'started', target=source, direction=self.direction,
                      delay_ms=self.runner.rows[0][2])
        if self.runner and self.runner.target is not None:
            await self._drive(session, now)

    async def _send_cast(self, session, event, now, runner=None):
        runner = runner or self.runner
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
        if runner is self.runner:
            self._rocket_miss = self._rocket_hit = None
            self._overlap = (event['serial'] if runner.stun_effect == 7
                             and 7 in self.effects.get(target, ()) else None)
        result = await session._inject_locked(messages, 'arena')
        if not result.get('ok'):
            self._finish(session, 'failed')
            return False
        write_mono = result.get('write_mono')
        if type(write_mono) in (int, float) and isfinite(write_mono):
            runner.mark_dispatched(
                event['serial'], target, write_mono * 1000)
            now = write_mono
        if runner is self._wait_run:
            self._wait_gap_until = now * 1000 + self._reserve_ms()
        self._log(session, 'sent', slot=event['slot'], priority=event['priority'], target=target,
                  waiting_action=runner is self._wait_run,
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
        # The estimate limits optional work only. Actual effect removal always
        # releases the main series, even with no reply to a waiting action.
        self._drop_excluded()
        if self.runner and self.runner.target not in self._moon_ends:
            self._wait_run = self._wait_key = None
        elif self.runner:
            end = self._moon_ends[self.runner.target]
            if end is not None and now * 1000 >= end + self.MOON_GRACE_MS:
                # Only discard the estimate. Never clear the real effect or
                # restart pending optional steps without an effect-off event.
                self._moon_ends[self.runner.target] = None
        await self._drive_steps(session, now, self.runner)
        if not self.runner or self.runner.target is None:
            return
        if self._waiting_allowed(now):
            target = self.runner.target
            key = (target, self.effect_seen_ms[target][1])
            if key != self._wait_key:
                self._wait_key = key
                self._wait_run = ArenaSeries(self._wait_profile, CATALOG)
                self._wait_run.begin(now * 1000, target)
            if self._wait_run and self._wait_run.target:
                await self._drive_steps(session, now, self._wait_run)
        elif not self.runner.waiting:
            self._wait_run = None
        self._schedule(session)

    async def _drive_steps(self, session, now, runner):
        if not runner or runner.target is None:
            return
        available = (not session.closed and session.in_harbor is False and
                     session.player_hp != 0 and session.last_hp.get(runner.target, 1) != 0)
        was_stunned = runner.stunned
        own_effects = self.effects.get(session.uid, ())
        runner.refresh_priority(now * 1000)
        cycles = 0
        # Re-read inventory, range and guard for each candidate.
        limit = 2 * sum(map(len, runner.choices)) + 3
        while runner.target is not None and cycles < limit:
            cycles += 1
            global_at, personal_at, missing = self._timing(session, now, runner=runner)
            if runner is self._wait_run and self.runner.sent is not None:
                global_at = max(global_at, self.runner.sent + self._reserve_ms())
            previous_pending = runner.pending
            actions = runner.advance(
                now * 1000,
                distance=self._distance(session, runner.target, now),
                effects=self._effect_snapshot(runner.target),
                own_effects=own_effects,
                stun_hint_until=self._stun_hint_until,
                shared_until=(max(self._wait_gap_until, global_at) if runner is self._wait_run
                              else self._wait_gap_until),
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
                    if not await self._send_cast(session, event, now, runner):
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
            if runner.pending is not None or (previous_pending is None and all(
                    event['event'] in ('cast', 'counter') for event in actions)):
                break
        if runner is not self.runner:
            return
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
