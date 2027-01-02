"""Authenticated control API adapter.

Routing is a compatibility layer over Relay and its feature objects. Feature
timing and packet decisions remain in their owning modules.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from urllib.parse import urlsplit

try:
    from . import control_http
    from .server_events import restore_game_health
    from .relay_state import SettingsUnavailable
    from .server_runtime import canonical_groups, timings
    from .server_autopilot import validate_autopilot_config
except ImportError:
    import control_http
    from server_events import restore_game_health
    from relay_state import SettingsUnavailable
    from server_runtime import canonical_groups, timings
    from server_autopilot import validate_autopilot_config


LOG = logging.getLogger('ps-game-relay')

_WRITES = {
    '/v1/arm': 'finisher', '/v1/cancel': 'finisher',
    '/v1/groups/config': 'groups', '/v1/groups/state': 'state',
    '/v1/groups/stop': 'state', '/v1/autopilot/config': 'autopilot',
    '/v1/repair/config': 'repair', '/v1/arena/config': 'arena',
}


def _control_log(path, code, payload, body, elapsed):
    """Only log known operations, numeric revisions and bounded reason codes."""
    feature = _WRITES.get(path)
    if not feature and code < 400:
        return
    requested = applied = None
    if feature:
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict) and type(data.get('revision')) is int:
            requested = data['revision']
        key = feature + '_revision'
        applied = payload.get('switch_revision', payload.get(
            key, payload.get('revision', (payload.get('automation') or {}).get(key))))
        if type(applied) is not int:
            applied = None
    if code >= 400:
        reason = payload.get('error')
        outcome = {'game session changed': 'session_changed',
                   'waiting for game state': 'not_ready',
                   'group configuration changed': 'groups_changed',
                   'group unavailable': 'group_unavailable',
                   'settings storage unavailable': 'storage_unavailable',
                   'TimeoutError': 'timeout', 'IncompleteReadError': 'incomplete',
                   'ValueError': 'invalid', 'KeyError': 'missing_field',
                   'TypeError': 'wrong_type', 'internal': 'internal'}.get(reason, 'rejected')
    elif payload.get('stale') or (requested is not None and applied is not None and requested != applied):
        outcome = 'stale'
    else:
        outcome = 'confirmed'
    operation = path if feature or path in ('/v1/status', '/v1/repair/health',
                                           '/v1/groups/catalog', '/v1/items/details') else 'other'
    log = LOG.info if outcome == 'confirmed' else LOG.warning
    log('control_result operation=%s status=%d outcome=%s requested=%s applied=%s elapsed_ms=%.1f',
        operation, code, outcome, requested, applied, elapsed * 1000)


def _optional_revision(data):
    """Only absence selects the legacy protocol. A malformed revision must fail."""
    if 'revision' not in data:
        return None
    revision = data['revision']
    if type(revision) is not int or revision <= 0:
        raise ValueError('invalid revision')
    return revision


class RelayControl:
    def active_sessions(self):
        return tuple(s for s in self.sessions.values() if not s.closed)

    def find_uid(self, uid: int):
        matches = [s for s in self.active_sessions() if s.uid == uid]
        if len(matches) != 1:
            raise ValueError('expected one connected game session for uid')
        return matches[0]

    async def _accept_control(self, reader, writer):
        path, body, started = None, b'', time.monotonic()
        try:
            try:
                method, raw_path, headers = await control_http.read_headers(reader)
                if not hmac.compare_digest(headers.get('authorization', ''),
                                           'Bearer ' + self.token):
                    code, payload = 403, {'error': 'forbidden'}
                else:
                    path = urlsplit(raw_path).path
                    body = await control_http.read_body(reader, headers)
                    code, payload = await self._request(method, path, body)
            except SettingsUnavailable:
                code, payload = 503, {'error': 'settings storage unavailable'}
            except (ValueError, asyncio.IncompleteReadError, asyncio.TimeoutError,
                    KeyError, TypeError, OverflowError, RecursionError) as error:
                code, payload = 400, {'error': type(error).__name__}
            except Exception:
                LOG.exception('control error')
                code, payload = 500, {'error': 'internal'}
            if path is not None:
                _control_log(path, code, payload, body, time.monotonic() - started)
            await control_http.respond(writer, code, payload)
        except (OSError, asyncio.TimeoutError) as error:
            if path is not None:
                LOG.warning('control_transport_error feature=%s error=%s',
                            _WRITES.get(path, 'read_or_health'), type(error).__name__)
            transport = getattr(writer, 'transport', None)
            if transport is not None:
                transport.abort()
        finally:
            writer.close()

    @staticmethod
    async def _apply_finisher(session, path, data):
        if path == '/v1/cancel':
            await session.cancel()
            return {'state': 'cancelled', 'session': session.id}
        target = int(data['target']) if data.get('target') is not None else None
        threshold = int(data['threshold'])
        ttl = max(0, min(86400, int(data.get('ttl', 0))))
        order_id = (None if data.get('order_id') is None else
                    int(data['order_id']))
        rocket_id = (None if data.get('rocket_id') is None else
                     int(data['rocket_id']))
        one_shot = bool(data.get('one_shot', False))
        before_fire = session.finisher_fire_revision
        state = await session.arm(target, threshold, ttl, order_id,
                                  rocket_id, one_shot)
        completed = session.finisher_fire_revision > before_fire
        return {'state': 'completed' if completed else state,
                'session': session.id,
                'selected': session.selected,
                'fire_revision': session.finisher_fire_revision,
                'completed': completed}

    async def _request(self, method, path, body):
        if method == 'POST' and path == '/v1/items/details':
            data = json.loads(body)
            if not isinstance(data, dict) or type(data.get('uid')) is not int:
                raise ValueError('invalid item lookup')
            session = self.find_uid(data['uid'])
            return await session.details.lookup(session, data)
        if method == 'POST' and path == '/v1/arena/config':
            data = json.loads(body)
            session = self.find_uid(int(data['uid']))
            async with session.upstream_lock:
                if (session.closed or not session.automation_configured or
                        session.id != data['session'] or session.uid != int(data['uid'])):
                    return 409, {'error': 'game session changed'}
                state = session.arena.configure(data, session=session)
                session.arena._log(session,'configured',enabled=state['enabled'],
                                   delay_ms=session.arena.delay_ms,retries=session.arena.retries,
                                   players_only=session.arena.players_only,single=session.arena.single)
                return 200, state
        if method == 'POST' and path == '/v1/groups/catalog':
            session = self.find_uid(int(json.loads(body)['uid']))
            if not session.automation_configured or session.automation is None:
                return 409, {'error': 'waiting for game state'}
            return 200, session.automation.catalog()
        if method == 'GET' and path == '/v1/status':
            return 200, {'sessions': [
                {'id': s.id, 'uid': s.uid, 'selected': s.selected,
                 'arena': s.arena.status(),
                 'selected_hp': s.last_hp.get(s.selected),
                 'known_targets': len(s.last_hp),
                 'rule': ({'target': s.rule.target, 'threshold': s.rule.threshold,
                           'order_id': s.rule.order_id,
                           'rocket_id': s.rule.rocket_id,
                           'one_shot': s.rule.one_shot,
                           'fired_target': s.rule.fired_target,
                           'last_fired_at': s.rule.last_fired_at}
                          if s.rule else None),
                 'finisher_fire_revision': s.finisher_fire_revision,
                 'finisher_revision': getattr(s, 'finisher_revision', 0),
                 'last_finisher_fired_at': s.last_finisher_fired_at,
                 'automation': self._automation_status(
                     s, self.group_profiles.get(s.uid, {})) if s.uid is not None else None,
                 'bytes_up': s.bytes_up,
                 'bytes_down': s.bytes_down}
                for s in self.active_sessions()],
                'upstream_backoff': {
                    'active': self.upstream_backoff_remaining() > 0,
                    'remaining_ms': round(
                        self.upstream_backoff_remaining() * 1000),
                    'failure_streak': self.upstream_failure_streak,
                    'source_ip': self.source_ip,
                },
                'persistence': {
                    'dirty': self.state_dirty,
                    'read_only': self._state_read_only,
                    'error': ('load_failed' if self._state_read_only else
                              'save_failed' if self.state_error else ''),
                    'saved_at': self.state_saved_at,
                    'invalid_profiles': sorted(self.invalid_profiles),
                },
                'events': list(self.events)[-25:]}
        if method == 'POST' and path in ('/v1/arm', '/v1/cancel'):
            data = json.loads(body)
            uid = int(data['uid'])
            session = self.find_uid(uid)
            if data.get('session') not in (None, session.id):
                return 409, {'error': 'game session changed'}
            revision = _optional_revision(data)
            # arm() and cancel() already acquire upstream_lock. Serialize just
            # their control mutations here, independently of other features.
            async with session.finisher_lock:
                if session.closed or session.uid != uid or self.sessions.get(session.id) is not session:
                    return 409, {'error': 'game session changed'}
                current = session.finisher_revision
                if revision is not None and revision <= current:
                    if revision == current and session.finisher_reply is not None:
                        return 200, dict(session.finisher_reply)
                    return 200, {
                        'session': session.id, 'stale': revision < current,
                        'finisher_revision': current, 'selected': session.selected,
                        'fire_revision': session.finisher_fire_revision,
                        'state': 'cancelled' if session.rule is None else
                                 ('waiting_for_selection' if session.selected is None else 'armed')}
                reply = await self._apply_finisher(session, path, data)
                if session.closed or session.uid != uid or self.sessions.get(session.id) is not session:
                    return 409, {'error': 'game session changed'}
                if revision is None:
                    # A legacy edit replaces the state, not the revision floor.
                    session.finisher_reply = None
                else:
                    session.finisher_revision = revision
                    reply['finisher_revision'] = revision
                    session.finisher_reply = dict(reply)
                return 200, reply
        if method == 'POST' and path == '/v1/groups/config':
            data = json.loads(body)
            uid = int(data['uid'])
            revision = _optional_revision(data)
            async with self.profile_lock(uid):
                session = self.find_uid(uid)
                if data.get('session') not in (None, session.id):
                    return 409, {'error': 'game session changed'}
                profile = self.profile_for(uid)
                current = profile.get('groups_revision', 0)
                if revision is not None and revision <= current:
                    reply = {'ok': True, 'session': session.id,
                             'automation': self._automation_status(session, profile)}
                    if revision == current:
                        self._require_state_saved(uid)
                    else:
                        reply['stale'] = True
                    return 200, reply
                groups, canonical = canonical_groups(data.get('groups', []))
                digest = hashlib.sha256(canonical.encode()).hexdigest()
                changed = digest != profile.get('group_hash')
                if changed:
                    candidate = self.profile_snapshot(uid)
                    requested = data.get('armed')
                    if requested is None:
                        # Older clients cannot identify edited/reordered groups.
                        armed = set()
                    elif not isinstance(requested, list):
                        raise ValueError('invalid armed groups')
                    else:
                        armed = {int(i) for i in requested
                                 if type(i) is int and 0 <= i < len(groups)}
                    armed.update(i for i, group in enumerate(groups)
                                 if group.get('auto_start'))
                    candidate.update(groups=groups, group_hash=digest, armed=armed)
                    previous = profile
                    self.install_profile(uid, candidate)
                    automation = session.automation
                    try:
                        if automation is not None:
                            await automation.configure(self.runtime_profile(session, candidate))
                        owners = tuple(s for s in self.active_sessions()
                                       if s.uid == uid)
                        if owners != (session,) or session.automation is not automation:
                            self.install_profile(uid, previous)
                            return 409, {'error': 'game session changed'}
                    except asyncio.CancelledError:
                        self.install_profile(uid, previous)
                        raise
                    except Exception:
                        self.install_profile(uid, previous)
                        if automation is not None and not session.closed:
                            try:
                                await automation.configure(self.runtime_profile(session, previous))
                            except Exception:
                                LOG.exception('group configuration rollback failed')
                        raise
                    profile = candidate
                    # Indices have new meanings. Never carry outstanding
                    # switches across a different group list.
                    session.group_switch_floor = profile.get('state_revision', 0)
                    session.group_switch_revisions = {}
                # Even a byte-identical newer configuration supersedes delayed
                # edits. It must not restart the currently active groups.
                if revision is not None:
                    profile['groups_revision'] = revision
                if changed or revision is not None:
                    self._save_state()
                self._require_state_saved(uid)
                return 200, {'ok': True, 'session': session.id,
                             'automation': self._automation_status(session, profile)}
        if method == 'POST' and path == '/v1/groups/state':
            data = json.loads(body)
            uid = int(data['uid'])
            index = int(data['index'])
            active = bool(data['active'])
            revision = int(data['revision'])
            async with self.profile_lock(uid):
                session = self.find_uid(uid)
                if data.get('session') not in (None, session.id):
                    return 409, {'error': 'game session changed'}
                profile = self.profile_for(uid)
                if not 0 <= index < len(profile.get('groups', [])):
                    raise ValueError('invalid group index')
                # Updated clients pin the group list. Within that list a
                # delayed click on A is independent of a newer click on B.
                # Legacy clients retain a single ordered state stream.
                scoped = 'expected_groups_revision' in data
                if scoped and (type(data['expected_groups_revision']) is not int or
                               data['expected_groups_revision'] != profile.get('groups_revision', 0)):
                    return 409, {'error': 'group configuration changed'}
                high = profile.get('state_revision', 0)
                floor = vars(session).get('group_switch_floor', high)
                switches = vars(session).get('group_switch_revisions', {})
                current = max(floor, switches.get(str(index), 0)) if scoped else high
                if revision > current:
                    candidate = self.profile_snapshot(uid)
                    candidate['state_revision'] = max(high, revision)
                    if active:
                        candidate['armed'].add(index)
                    else:
                        candidate['armed'].discard(index)
                    self.install_profile(uid, candidate)
                    try:
                        if session.automation is not None:
                            if session.automation.set_group_state(index, active) is False:
                                self.install_profile(uid, profile)
                                return 409, {'error': 'group unavailable'}
                    except Exception:
                        self.install_profile(uid, profile)
                        raise
                    profile = candidate
                    current = revision
                    session.group_switch_floor = floor if scoped else revision
                    session.group_switch_revisions = ({**switches, str(index): revision}
                                                      if scoped else {})
                    session.group_snapshot_no = vars(session).get('group_snapshot_no', 0) + 1
                    self._save_state()
                self._require_state_saved(uid)
                return 200, {'ok': True, 'session': session.id,
                             'switch_revision': current, 'stale': revision < current,
                             'automation': self._automation_status(session, profile)}
        if method == 'POST' and path == '/v1/groups/stop':
            data = json.loads(body)
            uid = int(data['uid'])
            revision = int(data['revision'])
            async with self.profile_lock(uid):
                session = self.find_uid(uid)
                if data.get('session') not in (None, session.id):
                    return 409, {'error': 'game session changed'}
                profile = self.profile_for(uid)
                high = profile.get('state_revision', 0)
                floor = vars(session).get('group_switch_floor', high)
                if revision > floor:
                    # A lost stop can be retried after a newer press. Fence
                    # only older switches and preserve newer explicit intent.
                    keep = {key: value for key, value in
                            vars(session).get('group_switch_revisions', {}).items()
                            if value > revision}
                    candidate = self.profile_snapshot(uid)
                    candidate['state_revision'] = max(high, revision)
                    removed = {i for i in candidate['armed'] if str(i) not in keep}
                    candidate['armed'].difference_update(removed)
                    self.install_profile(uid, candidate)
                    try:
                        if session.automation is not None:
                            if keep:
                                for index in sorted(removed):
                                    session.automation.set_group_state(index, False)
                            else:
                                session.automation.stop_all()
                    except Exception:
                        self.install_profile(uid, profile)
                        raise
                    profile = candidate
                    session.group_switch_floor = revision
                    session.group_switch_revisions = keep
                    session.group_snapshot_no = vars(session).get('group_snapshot_no', 0) + 1
                    self._save_state()
                self._require_state_saved(uid)
                return 200, {'ok': True, 'session': session.id,
                             'automation': self._automation_status(session, profile)}
        if method == 'POST' and path == '/v1/autopilot/config':
            data = json.loads(body)
            uid = int(data['uid'])
            revision = int(data['revision'])
            if revision <= 0:
                raise ValueError('invalid revision')
            settings = validate_autopilot_config(data['settings'])
            async with self.profile_lock(uid):
                session = self.find_uid(uid)
                profile = self.runtime_profile(session, self.profile_for(uid))
                if data.get('session') != session.id:
                    return 409, {
                        'error': 'game session changed',
                        'session': session.id,
                        'revision': profile.get('autopilot_revision', 0),
                        'automation': self._automation_status(session, profile),
                    }
                current = profile.get('autopilot_revision', 0)
                if revision <= current:
                    reply = {
                        'ok': True, 'session': session.id,
                        'revision': current,
                        'stale': revision < current,
                        'automation': self._automation_status(session, profile),
                    }
                    if revision == current:
                        self._require_state_saved(uid)
                    return 200, reply
                candidate = self.profile_snapshot(uid)
                candidate['autopilot_revision'] = revision
                candidate['autopilot'] = dict(settings, enabled=False)
                previous = profile
                try:
                    if session.automation is not None:
                        session.automation.set_autopilot(settings)
                except Exception:
                    if session.automation is not None and not session.closed:
                        session.automation.set_autopilot(
                            previous.get('autopilot', {}))
                    raise
                session.autopilot_override = (uid, revision, settings)
                self.install_profile(uid, candidate)
                self._save_state()
                self._require_state_saved(uid)
                return 200, {
                    'ok': True, 'session': session.id,
                    'revision': revision,
                    'automation': self._automation_status(session, candidate),
                }
        if method == 'POST' and path == '/v1/repair/health':
            data = json.loads(body)
            uid = int(data['uid'])
            hp = data.get('hp')
            maximum = data.get('max_hp')
            if (type(maximum) is not int or
                    not 0 < maximum <= 100_000_000 or
                    (hp is not None and
                     (type(hp) is not int or not 0 <= hp <= maximum))):
                raise ValueError('invalid player health')
            session = self.find_uid(uid)
            async with session.upstream_lock:
                if (session.closed or session.id != data.get('session') or
                        session.uid != uid):
                    return 409, {'error': 'game session changed'}
                now = time.monotonic()
                if restore_game_health(session):
                    self.event('repair_health_restored', session=session.id, uid=uid,
                               hp=session.player_hp, max_hp=session.player_max_hp)
                old_hp, old_maximum = session.player_hp, session.player_max_hp
                # The desktop world snapshot is not in the game data path and
                # can retain an old HP value. Current HP therefore comes only
                # from relayed game packets. The heartbeat may fill a missing
                # maximum after login/ship change, but cannot overwrite either
                # value once the relay has learned it from the game.
                if old_maximum is None and (old_hp is None or old_hp <= maximum):
                    session.player_max_hp = maximum
                issue = None
                if hp is not None:
                    if old_hp is None:
                        issue = 'server_missing_hp'
                    elif old_hp != hp or (old_maximum is not None and
                                          old_maximum != maximum):
                        issue = 'mismatch'
                elif ((old_maximum is not None and old_maximum != maximum)
                      or (old_hp is not None and old_hp > maximum)):
                    issue = 'mismatch'
                previous_issue = getattr(session, 'health_sync_issue', None)
                last_issue_at = getattr(session, 'health_sync_issue_logged_at', 0.0)
                if issue is not None:
                    if issue != previous_issue or now - last_issue_at >= 30.0:
                        self.warning(
                            'repair_health_server_missing' if
                            issue == 'server_missing_hp' else
                            'repair_health_mismatch',
                            session=session.id, uid=uid,
                            server_hp=old_hp, server_max_hp=old_maximum,
                            client_hp=hp, client_max_hp=maximum)
                        session.health_sync_issue_logged_at = now
                    session.health_sync_issue = issue
                elif previous_issue is not None and hp is not None:
                    self.event('repair_health_sync_recovered', session=session.id,
                               uid=uid, server_hp=old_hp,
                               server_max_hp=old_maximum,
                               client_hp=hp, client_max_hp=maximum,
                               previous_issue=previous_issue)
                    session.health_sync_issue = None
                    session.health_sync_issue_logged_at = 0.0
                if session.automation is not None:
                    session.automation.health_changed(now)
                changed = ((old_hp, old_maximum) !=
                           (session.player_hp, session.player_max_hp))
                if changed:
                    self.event('repair_health_reconciled', session=session.id,
                               uid=uid, previous_hp=old_hp,
                               previous_max_hp=old_maximum,
                               hp=session.player_hp,
                               max_hp=session.player_max_hp)
            profile = self.profile_for(uid)
            return 200, {'ok': True, 'session': session.id,
                         'automation': self._automation_status(session, profile)}
        if method == 'POST' and path == '/v1/repair/config':
            data = json.loads(body)
            uid = int(data['uid'])
            revision = int(data['revision'])
            enabled = bool(data['enabled'])
            one_shot = bool(data.get('one_shot', False))
            delay_ms = max(0, min(10000, int(data['delay_ms'])))
            distance = data.get('distance') is True
            settings = {}
            if distance or 'retry_interval_ms' in data or 'shot_delay_ms' in data:
                try:
                    values = timings(data)
                    if not distance and 'shot_delay_ms' in data:
                        settings['shot_delay_ms'] = data['shot_delay_ms']
                    if distance:
                        settings = dict(zip(('far_ms', 'near_ms', 'radius'), values))
                    if distance and 'retry_after_reject_ms' in data:
                        settings['retry_after_reject_ms'] = data['retry_after_reject_ms']
                    if 'retry_interval_ms' in data:
                        settings['retry_interval_ms'] = data['retry_interval_ms']
                except ValueError as exc:
                    return 400, {'error': str(exc)}
            async with self.profile_lock(uid):
                session = self.find_uid(uid)
                if data.get('session') not in (None, session.id):
                    return 409, {'error': 'game session changed'}
                profile = self.profile_for(uid)
                if revision > profile.get('repair_revision', 0):
                    candidate = self.profile_snapshot(uid)
                    candidate.update(repair_revision=revision,
                                     repair_distance=distance,
                                     repair_timings=settings,
                                     repair_enabled=enabled,
                                     repair_delay_ms=delay_ms,
                                     repair_one_shot=one_shot if enabled else False)
                    self.install_profile(uid, candidate)
                    try:
                        if session.automation is not None:
                            session.automation.set_repair(
                                enabled, delay_ms, one_shot, distance, settings)
                    except Exception:
                        self.install_profile(uid, profile)
                        raise
                    profile = candidate
                    self._save_state()
                self._require_state_saved(uid)
                return 200, {'ok': True, 'session': session.id,
                             'automation': self._automation_status(session, profile)}
        return 404, {'error': 'not found'}
