"""One fixed-destination PirateStorm TCP relay with an authenticated control API.

No account credentials or game payloads are logged. The upstream socket is
opened only after a client sends a complete game frame.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import struct
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

try:
    from .arena import Arena
    from .item_details import ItemDetails
    from .finisher import FinisherMixin, Rule, ROCKET_IDS
    from .server_runtime import ServerAutomation, canonical_groups, timings
except ImportError:  # Running as /opt/ps-game-relay/server.py.
    from arena import Arena
    from item_details import ItemDetails
    from finisher import FinisherMixin, Rule, ROCKET_IDS
    from server_runtime import ServerAutomation, canonical_groups, timings


MAGIC = bytes.fromhex('deadc0de')
HEADER = 13
MAX_FRAME = 65536
POLICY = (b'<?xml version="1.0"?>\n<cross-domain-policy>'
          b'<allow-access-from domain="*" to-ports="722" secure="false"/>'
          b'</cross-domain-policy>\x00')
LOG = logging.getLogger('ps-game-relay')


class ProtocolError(Exception):
    pass


def take_frame(pending: bytearray) -> bytearray | None:
    if len(pending) < HEADER:
        return None
    if pending[:4] != MAGIC:
        raise ProtocolError('invalid game frame header')
    size = int.from_bytes(pending[9:13], 'big')
    if not 2 <= size <= MAX_FRAME:
        raise ProtocolError('invalid game frame size')
    total = HEADER + size
    if len(pending) < total:
        return None
    frame = pending[:total]
    del pending[:total]
    return frame


def make_game_frame(seq: int, msg_id: int, payload: bytes = b'') -> bytes:
    return (MAGIC + struct.pack('>HHBIH', seq & 65535, 0, 240,
                                2 + len(payload), msg_id) + payload)


if __package__:
    from .server_events import health_states, incoming_records, update_world
else:
    from server_events import health_states, incoming_records, update_world


def health_updates(msg_id: int, frame: bytes) -> list[tuple[int, int]]:
    """Compatibility view used by the threshold-finishing tests."""
    return [(target, hp) for target, hp, _maximum in health_states(msg_id, frame)
            if hp is not None]


class GameSession(FinisherMixin):
    def __init__(self, relay: 'Relay', ident: str, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter):
        self.relay = relay
        self.id = ident
        self.reader = reader
        self.writer = writer
        self.up_reader: asyncio.StreamReader | None = None
        self.up_writer: asyncio.StreamWriter | None = None
        self.upstream_lock = asyncio.Lock()
        self.uid: int | None = None
        self.selected: int | None = None
        self.last_hp: dict[int, int] = {}
        self.hp_seen = {}
        self.in_harbor = None
        self.map_id: int | None = None
        self.map_size: tuple[int, int] | None = None
        self.bonus_wave = 0
        self.arena = Arena()
        self.details = ItemDetails()
        self.expiry_timer = None
        self.player_hp: int | None = None
        self.player_max_hp: int | None = None
        self.player_hp_seen_at = 0.0
        self.health_sync_issue: str | None = None
        self.health_sync_issue_logged_at = 0.0
        self.last_forwarded_seq: int | None = None
        self.seq_offset = 0
        self.rule: Rule | None = None
        self.attack_pulse_task: asyncio.Task | None = None
        self.finisher_fire_revision = 0
        self.last_finisher_fired_at: float | None = None
        self.automation: ServerAutomation | None = None
        self.automation_configured = False
        self.closed = False
        self.bytes_up = 0
        self.bytes_down = 0
        self.upstream_attempted = False
        self.upstream_confirmed = False

    def upstream_rtt_seconds(self):
        """Return Linux TCP's smoothed RTT for the VPS-to-game socket."""
        if self.up_writer is None or not hasattr(socket, 'TCP_INFO'):
            return 0.0
        try:
            sock = self.up_writer.get_extra_info('socket')
            if sock is None:
                return 0.0
            info = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 104)
            if len(info) < 72:
                return 0.0
            rtt_us = struct.unpack_from('=I', info, 68)[0]
            return min(0.5, max(0.0, rtt_us / 1_000_000.0))
        except (OSError, struct.error, AttributeError):
            return 0.0

    async def _connect_upstream(self):
        if self.up_writer is not None:
            return
        remaining = self.relay.upstream_backoff_remaining()
        if remaining > 0:
            self.relay.event('upstream_backoff', session=self.id, uid=self.uid,
                             remaining_ms=round(remaining * 1000))
            raise OSError('upstream reconnect backoff is active')
        kwargs = {}
        if self.relay.source_ip:
            kwargs['local_addr'] = (self.relay.source_ip, 0)
        self.upstream_attempted = True
        self.up_reader, self.up_writer = await asyncio.wait_for(
            asyncio.open_connection(self.relay.up_host, self.relay.up_port, **kwargs), 5)
        for writer in (self.writer, self.up_writer):
            sock = writer.get_extra_info('socket')
            if sock is not None:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self.relay.event('upstream_connected', session=self.id, uid=self.uid)

    async def _inject_locked(self, messages, source):
        if self.up_writer is None or self.last_forwarded_seq is None:
            return {'ok': False, 'error': 'game socket is not ready'}
        seq = (self.last_forwarded_seq + 1) & 65535
        frames = []
        normalized = []
        for message_id, payload in messages:
            message_id = int(message_id)
            payload = bytes(payload)
            if not 1 <= message_id <= 65535 or len(payload) > 4096:
                raise ValueError('invalid injected message')
            frames.append(make_game_frame(seq, message_id, payload))
            normalized.append((message_id, payload))
            seq = (seq + 1) & 65535
        if not frames:
            return {'ok': True, 'sent': 0}
        if source != 'arena' and any(kind in (1130, 1579) for kind, _body in normalized):
            if self.arena.reserved():
                self.relay.event('arena_order_blocked', session=self.id,
                                 uid=self.uid, source=source)
                return {'ok': False, 'error': 'arena order reserve'}
            if self.arena.awaiting is not None:
                for kind, body in normalized:
                    self.arena.other_send(self, kind, body)
        sent_at = time.time()
        write_mono = time.monotonic()
        self.up_writer.write(b''.join(frames))
        self.last_forwarded_seq = (seq - 1) & 65535
        self.seq_offset = (self.seq_offset + len(frames)) & 65535
        await self.up_writer.drain()
        if self.automation is not None:
            for message_id, payload in normalized:
                self.automation.observe('out', message_id, payload, source,
                                        event_time=sent_at, write_mono=write_mono)
        return {'ok': True, 'sent': len(frames),
                'last_seq': self.last_forwarded_seq}

    async def send_automation_messages(self, rows, source='group',
                                       send_at_mono=None, cancelled=None):
        allowed = ({1579, 1130} if source == 'group' else
                   {1070, 1071} if source == 'repair' else set())
        messages = []
        try:
            for row in rows[:20]:
                message_id = int(row['id'])
                if message_id not in allowed:
                    raise ValueError('message is not allowed for this automation')
                messages.append((message_id, bytes.fromhex(row.get('hex', ''))))
        except (KeyError, TypeError, ValueError):
            return {'ok': False, 'error': 'invalid automation message'}
        if send_at_mono is not None:
            while (left := float(send_at_mono) - time.monotonic()) > 0:
                await asyncio.sleep(left)
        async with self.upstream_lock:
            if self.closed or (cancelled is not None and cancelled.is_set()):
                return {'ok': False, 'error': 'cancelled'}
            return await self._inject_locked(messages, source)

    async def _client_to_game(self):
        pending = bytearray()
        while raw := await self.reader.read(65536):
            pending.extend(raw)
            if len(pending) > MAX_FRAME + HEADER + 65536:
                raise ProtocolError('client buffer overflow')
            while frame := take_frame(pending):
                msg_id = int.from_bytes(frame[13:15], 'big')
                original_seq = int.from_bytes(frame[4:6], 'big')
                if msg_id == 1003 and len(frame) >= 19:
                    self._cancel_attack_pulse_locked()
                    self.uid = struct.unpack_from('>i', frame, 15)[0]
                    self.selected = None
                    self.rule = None
                    self.last_hp.clear()
                    self.hp_seen.clear()
                    self.in_harbor = None
                    self.map_id = None
                    self.map_size = None
                    self.bonus_wave = 0
                    self.arena.close()
                    self.arena = Arena()
                    self.details.close()
                    self.details = ItemDetails()
                    self.player_hp = self.player_max_hp = None
                    self.player_hp_seen_at = 0.0
                    self.health_sync_issue = None
                    self.health_sync_issue_logged_at = 0.0
                    self.seq_offset = 0
                    self.last_forwarded_seq = None
                    self.relay.event('login_frame', session=self.id, uid=self.uid)
                async with self.upstream_lock:
                    await self._connect_upstream()
                    if msg_id == 1108:
                        self.in_harbor = False
                    if msg_id == 1019 and len(frame) >= 19:
                        target = struct.unpack_from('>i', frame, 15)[0]
                        previous = self.selected
                        self.selected = target if target > 0 else None
                        if self.rule and previous != self.selected:
                            self._retarget_finisher_locked(self.selected)
                            self.relay.event('selection_changed', session=self.id,
                                             uid=self.uid, selected=self.selected)
                    if msg_id in (1130, 1579) and self.arena.reserved():
                        # The client sequence still advances, while the game
                        # socket does not see this reserved command.
                        self.seq_offset = (self.seq_offset - 1) & 65535
                        self.relay.event('arena_order_blocked', session=self.id,
                                         uid=self.uid, source='client', message_id=msg_id)
                        continue
                    if self.seq_offset:
                        struct.pack_into('>H', frame, 4,
                                         (original_seq + self.seq_offset) & 65535)
                    write_mono = time.monotonic() if msg_id == 1070 else None
                    if msg_id in (1130,1579):
                        self.arena.other_send(self, msg_id, frame[15:])
                    self.up_writer.write(frame)
                    self.last_forwarded_seq = (original_seq + self.seq_offset) & 65535
                    self.bytes_up += len(frame)
                    await self.up_writer.drain()
                    if msg_id == 1003:
                        if self.automation is not None:
                            self.automation.close()
                        self.automation = ServerAutomation(
                            self, self.relay.state_file.parent
                            if self.relay.state_file is not None else None)
                        self.automation_configured = False
                    elif (msg_id == 1011 and self.automation is not None and
                          not self.automation_configured):
                        # 1011 is sent by the real client only after it has
                        # received the initial 0/1153/1154 login state.
                        # Automatic actions must never enter authentication.
                        self.automation_configured = True
                        await self.automation.configure(
                            self.relay.profile_for(self.uid))
                    elif (self.automation is not None and
                          self.automation_configured):
                        self.automation.observe('out', msg_id, bytes(frame[15:]),
                                                'client', write_mono=write_mono)
                    if msg_id == 1019 and self.selected is not None:
                        await self._maybe_fire_locked(
                            self.selected, self.last_hp.get(self.selected))
        if pending:
            self.relay.event('truncated_client_frame', session=self.id)

    async def _game_to_client(self):
        assert self.up_reader is not None
        pending = bytearray()
        while raw := await self.up_reader.read(65536):
            if not self.upstream_confirmed:
                self.upstream_confirmed = True
                self.relay.record_upstream_success()
            pending.extend(raw)
            if len(pending) > MAX_FRAME + HEADER + 65536:
                raise ProtocolError('server buffer overflow')
            while frame := take_frame(pending):
                msg_id = int.from_bytes(frame[13:15], 'big')
                records = incoming_records(msg_id, bytes(frame[15:]))
                async with self.upstream_lock:
                    now = time.monotonic()
                    target_updated = update_world(self, records, now)
                    if self.automation is not None:
                        for kind, body in records:
                            self.automation.observe('in', kind, body, 'server')
                    # Arena scheduling consumes the authoritative cooldowns
                    # from this very server batch. Process automation state
                    # first so an opening refusal can use the nearest real
                    # free window instead of adding a fresh full 800 ms gate.
                    await self.arena.react_locked(self, records, now)
                    self.details.observe(records)
                    if target_updated:
                        await self._maybe_fire_locked(self.selected, self.last_hp.get(self.selected))
                if msg_id == 1131 and len(frame) >= 18:
                    item_id, status = struct.unpack_from('>hB', frame, 15)
                    if item_id in ROCKET_IDS:
                        self.relay.event('rocket_result', session=self.id,
                                         uid=self.uid, rocket_id=item_id,
                                         status=status)
                self.writer.write(frame)
                self.bytes_down += len(frame)
                await self.writer.drain()
        if pending:
            self.relay.event('truncated_server_frame', session=self.id)

    async def run(self):
        peer = self.writer.get_extra_info('peername')
        self.relay.event('client_connected', session=self.id,
                         address=peer[0] if peer else None)
        upload = asyncio.create_task(self._client_to_game())
        download = None
        try:
            while not upload.done() and self.up_writer is None:
                await asyncio.sleep(.005)
            if self.up_writer is not None:
                download = asyncio.create_task(self._game_to_client())
            tasks = {upload} | ({download} if download else set())
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in done:
                try:
                    task.result()
                except (OSError, ProtocolError, asyncio.TimeoutError) as error:
                    self.relay.event('connection_error', session=self.id,
                                     error=type(error).__name__)
        finally:
            if self.upstream_attempted and not self.upstream_confirmed:
                self.relay.record_upstream_failure(self.uid)
            self.closed = True
            self.arena.close()
            self.details.close()
            if self.expiry_timer:
                self.expiry_timer.cancel()
            self._cancel_attack_pulse_locked()
            self.rule = None
            if self.automation is not None:
                self.automation.close()
                self.automation = None
            for writer in (self.writer, self.up_writer):
                if writer is not None:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except OSError:
                        pass
            self.relay.sessions.pop(self.id, None)
            self.relay.event('client_closed', session=self.id, uid=self.uid,
                             bytes_up=self.bytes_up, bytes_down=self.bytes_down)


class Relay:
    def __init__(self, token: str, bind: str, game_port: int, policy_port: int,
                 control_port: int, up_host: str, up_port: int, source_ip: str | None,
                 state_file: Path | None = None):
        self.token = token.strip()
        if len(self.token) < 32:
            raise ValueError('control token too short')
        self.bind = bind
        self.game_port = game_port
        self.policy_port = policy_port
        self.control_port = control_port
        self.up_host = up_host
        self.up_port = up_port
        self.source_ip = source_ip
        self.state_file = Path(state_file) if state_file is not None else None
        self.group_profiles = {}
        self.sessions: dict[str, GameSession] = {}
        self.events = deque(maxlen=200)
        self.servers = []
        self.loop = None
        self.upstream_failure_streak = 0
        self.upstream_block_until = 0.0
        self.upstream_last_failure = 0.0
        self.state_dirty = False
        self.state_error = ''
        self.state_saved_at = 0.0
        self.invalid_profiles = {}
        self.persistence_task = None
        self._load_state()

    @staticmethod
    def _new_profile():
        return {'groups': [], 'group_hash': '', 'armed': set(),
                'state_revision': 0, 'repair_enabled': False,
                'repair_delay_ms': 1000, 'repair_revision': 0,
                'repair_one_shot': False, 'repair_distance': False}

    def profile_for(self, uid):
        uid = int(uid)
        self.invalid_profiles.pop(str(uid), None)
        return self.group_profiles.setdefault(uid, self._new_profile())

    def _load_state(self):
        if self.state_file is None or not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding='utf-8'))
            if not isinstance(raw, dict):
                raise ValueError('state root must be an object')
            if raw.get('version') != 1:
                raise ValueError('unsupported state version')
            backoff = raw.get('upstream_backoff', {})
            if not isinstance(backoff, dict):
                raise ValueError('invalid upstream backoff')
            self.upstream_failure_streak = max(
                0, min(20, int(backoff.get('failure_streak', 0))))
            self.upstream_block_until = max(
                0.0, float(backoff.get('block_until', 0.0)))
            self.upstream_last_failure = max(
                0.0, float(backoff.get('last_failure', 0.0)))
            profiles = raw.get('profiles', {})
            if not isinstance(profiles, dict):
                raise ValueError('profiles must be an object')
            for raw_uid, saved in profiles.items():
                try:
                    if not isinstance(saved, dict):
                        raise TypeError('profile must be an object')
                    groups, canonical = canonical_groups(saved.get('groups', []))
                    profile = self._new_profile()
                    settings = saved.get('repair_timings', {})
                    if isinstance(settings, dict):
                        try:
                            timings(settings)
                            profile['repair_timings'] = settings
                        except ValueError:
                            pass
                    profile.update(
                        groups=groups,
                        group_hash=hashlib.sha256(canonical.encode()).hexdigest(),
                        armed={int(i) for i in saved.get('armed', [])
                               if 0 <= int(i) < len(groups)},
                        state_revision=max(0, int(saved.get('state_revision', 0))),
                        repair_enabled=bool(saved.get('repair_enabled', False)),
                        repair_distance=saved.get('repair_distance') is True,
                        repair_delay_ms=max(0, min(10000, int(
                            saved.get('repair_delay_ms', 1000)))),
                        repair_revision=max(0, int(saved.get('repair_revision', 0))),
                        repair_one_shot=bool(saved.get('repair_one_shot', False)))
                    self.group_profiles[int(raw_uid)] = profile
                except (ValueError, TypeError, KeyError):
                    self.invalid_profiles[str(raw_uid)] = saved
                    LOG.exception('could not load automation profile %s', raw_uid)
        except (OSError, ValueError, TypeError, AttributeError,
                json.JSONDecodeError) as error:
            self.state_error = str(error)
            LOG.exception('could not load persisted automation state')

    def _save_state(self):
        if self.state_file is None:
            self.state_dirty = False
            return True
        self.state_dirty = True
        profiles = dict(self.invalid_profiles)
        for uid, profile in self.group_profiles.items():
            groups = profile.get('groups', [])
            persistent_armed = [
                index for index in sorted(profile.get('armed', set()))
                if 0 <= index < len(groups) and
                (groups[index].get('activation') == 'toggle' or
                 groups[index].get('auto_start'))]
            profiles[str(uid)] = {
                'groups': groups,
                'armed': persistent_armed,
                'state_revision': profile.get('state_revision', 0),
                'repair_enabled': profile.get('repair_enabled', False),
                'repair_distance': profile.get('repair_distance', False),
                'repair_timings': profile.get('repair_timings', {}),
                'repair_delay_ms': profile.get('repair_delay_ms', 1000),
                'repair_revision': profile.get('repair_revision', 0),
                'repair_one_shot': profile.get('repair_one_shot', False),
            }
        payload = {'version': 1, 'profiles': profiles,
                   'upstream_backoff': {
                       'failure_streak': self.upstream_failure_streak,
                       'block_until': self.upstream_block_until,
                       'last_failure': self.upstream_last_failure,
                   },
                   'updated_at': time.time()}
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.state_file.with_suffix('.tmp')
            with temporary.open('w', encoding='utf-8') as stream:
                json.dump(payload, stream, ensure_ascii=False,
                          separators=(',', ':'))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.state_file)
            if os.name != 'nt':
                directory = os.open(str(self.state_file.parent), os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            self.state_dirty = False
            self.state_error = ''
            self.state_saved_at = time.time()
            return True
        except OSError as error:
            self.state_error = str(error)
            LOG.exception('could not persist automation state')
            return False

    def _require_state_saved(self):
        if self.state_dirty and not self._save_state():
            raise OSError('automation state was not persisted')

    async def _persistence_loop(self):
        try:
            while True:
                await asyncio.sleep(1)
                if self.state_dirty:
                    self._save_state()
        except asyncio.CancelledError:
            pass

    def runtime_armed_changed(self, uid, armed):
        if uid is None:
            return
        profile = self.profile_for(uid)
        armed = set(armed)
        if profile.get('armed', set()) != armed:
            profile['armed'] = armed
            self._save_state()

    def runtime_repair_one_shot_completed(self, uid):
        if uid is None:
            return
        profile = self.profile_for(uid)
        profile['repair_enabled'] = False
        profile['repair_one_shot'] = False
        profile['repair_revision'] = max(
            int(profile.get('repair_revision', 0)) + 1, time.time_ns())
        self._save_state()
        self.event('repair_one_shot_completed', uid=uid,
                   repair_revision=profile['repair_revision'])

    def upstream_backoff_remaining(self):
        return max(0.0, self.upstream_block_until - time.time())

    def record_upstream_failure(self, uid=None):
        now = time.time()
        if now - self.upstream_last_failure > 900:
            self.upstream_failure_streak = 0
        self.upstream_failure_streak = min(
            20, self.upstream_failure_streak + 1)
        delay = 30
        self.upstream_last_failure = now
        self.upstream_block_until = max(self.upstream_block_until, now + delay)
        self._save_state()
        self.event('upstream_reconnect_blocked', uid=uid,
                   failure_streak=self.upstream_failure_streak,
                   delay_seconds=delay)

    def record_upstream_success(self):
        if not (self.upstream_failure_streak or self.upstream_block_until):
            return
        self.upstream_failure_streak = 0
        self.upstream_block_until = 0.0
        self.upstream_last_failure = 0.0
        self._save_state()
        self.event('upstream_reconnect_restored')

    @staticmethod
    def _automation_status(session, profile):
        runtime = (session.automation.status() if session.automation is not None
                   else {'armed': sorted(profile.get('armed', set())),
                         'busy': False, 'busy_name': '', 'history': [],
                         'repair_enabled': profile.get('repair_enabled', False),
                         'repair_distance': profile.get('repair_distance', False),
                         'repair_timings': profile.get('repair_timings', {}),
                         'repair_active': False, 'repair_pending': False,
                         'repair_delay_ms': profile.get('repair_delay_ms', 1000),
                         'repair_one_shot': profile.get('repair_one_shot', False)})
        runtime.update(catalog_ready=bool(session.automation is not None and
                                           getattr(session, 'automation_configured', False)),
                       state_revision=profile.get('state_revision', 0),
                       group_hash=profile.get('group_hash', ''),
                       repair_revision=profile.get('repair_revision', 0),
                       repair_one_shot=runtime.get(
                           'repair_one_shot', profile.get('repair_one_shot', False)),
                       map_id=getattr(session, 'map_id', None),
                       map_size=(list(session.map_size)
                                 if getattr(session, 'map_size', None) is not None
                                 else None),
                       bonus_wave=getattr(session, 'bonus_wave', 0))
        return runtime

    def event(self, kind: str, **fields):
        row = {'time': time.time(), 'kind': kind, **fields}
        self.events.append(row)
        LOG.info('%s %s', kind, {k: v for k, v in fields.items()
                                  if k not in ('address',)})

    def warning(self, kind: str, **fields):
        row = {'time': time.time(), 'kind': kind, **fields}
        self.events.append(row)
        LOG.warning('%s %s', kind, {k: v for k, v in fields.items()
                                     if k not in ('address',)})

    def find_uid(self, uid: int) -> GameSession:
        matches = [s for s in self.sessions.values() if s.uid == uid and not s.closed]
        if len(matches) != 1:
            raise ValueError('expected one connected game session for uid')
        return matches[0]

    async def _accept_game(self, reader, writer):
        if len(self.sessions) >= 64:
            writer.close()
            return
        ident = secrets.token_hex(6)
        session = GameSession(self, ident, reader, writer)
        self.sessions[ident] = session
        await session.run()

    async def _accept_policy(self, reader, writer):
        try:
            await asyncio.wait_for(reader.read(64), 1)
            writer.write(POLICY)
            await writer.drain()
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()

    async def _accept_control(self, reader, writer):
        try:
            request = await asyncio.wait_for(reader.readline(), 3)
            if len(request) > 1024:
                raise ValueError('request line too long')
            method, raw_path, _http = request.decode('ascii').strip().split(' ', 2)
            headers = {}
            for _ in range(40):
                line = await asyncio.wait_for(reader.readline(), 3)
                if len(line) > 2048:
                    raise ValueError('header too long')
                if line in (b'\r\n', b'\n', b''):
                    break
                key, value = line.decode('latin1').split(':', 1)
                headers[key.lower().strip()] = value.strip()
            if not hmac.compare_digest(headers.get('authorization', ''),
                                       'Bearer ' + self.token):
                code, payload = 403, {'error': 'forbidden'}
            else:
                length = int(headers.get('content-length', '0'))
                if not 0 <= length <= 131072:
                    raise ValueError('request body too large')
                body = await asyncio.wait_for(reader.readexactly(length), 3) if length else b''
                code, payload = await self._request(method, urlsplit(raw_path).path, body)
        except (ValueError, UnicodeError, asyncio.IncompleteReadError, asyncio.TimeoutError,
                KeyError, TypeError) as error:
            code, payload = 400, {'error': type(error).__name__}
        except Exception:
            LOG.exception('control error')
            code, payload = 500, {'error': 'internal'}
        data = json.dumps(payload, separators=(',', ':')).encode()
        response = (f'HTTP/1.1 {code} {"OK" if code == 200 else "Error"}\r\n'
                    f'Content-Type: application/json\r\nContent-Length: {len(data)}\r\n'
                    'Cache-Control: no-store\r\nConnection: close\r\n\r\n').encode() + data
        try:
            writer.write(response)
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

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
                state = session.arena.configure(data)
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
            if self.state_dirty:
                self._save_state()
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
                 'last_finisher_fired_at': s.last_finisher_fired_at,
                 'automation': self._automation_status(
                     s, self.profile_for(s.uid)) if s.uid is not None else None,
                 'bytes_up': s.bytes_up,
                 'bytes_down': s.bytes_down}
                for s in self.sessions.values()],
                'upstream_backoff': {
                    'active': self.upstream_backoff_remaining() > 0,
                    'remaining_ms': round(
                        self.upstream_backoff_remaining() * 1000),
                    'failure_streak': self.upstream_failure_streak,
                    'source_ip': self.source_ip,
                },
                'persistence': {
                    'dirty': self.state_dirty,
                    'error': self.state_error,
                    'saved_at': self.state_saved_at,
                    'invalid_profiles': sorted(self.invalid_profiles),
                },
                'events': list(self.events)[-25:]}
        if method == 'POST' and path in ('/v1/arm', '/v1/cancel'):
            data = json.loads(body)
            uid = int(data['uid'])
            session = self.find_uid(uid)
            if path == '/v1/cancel':
                await session.cancel()
                return 200, {'state': 'cancelled', 'session': session.id}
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
            return 200, {'state': 'completed' if completed else state,
                         'session': session.id,
                         'selected': session.selected,
                         'fire_revision': session.finisher_fire_revision,
                         'completed': completed}
        if method == 'POST' and path == '/v1/groups/config':
            data = json.loads(body)
            uid = int(data['uid'])
            session = self.find_uid(uid)
            groups, canonical = canonical_groups(data.get('groups', []))
            digest = hashlib.sha256(canonical.encode()).hexdigest()
            profile = self.profile_for(uid)
            if digest != profile.get('group_hash'):
                profile['groups'] = groups
                profile['group_hash'] = digest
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
                profile['armed'] = armed
                self._save_state()
                if session.automation is not None:
                    await session.automation.configure(profile)
            self._require_state_saved()
            return 200, {'ok': True, 'session': session.id,
                         'automation': self._automation_status(session, profile)}
        if method == 'POST' and path == '/v1/groups/state':
            data = json.loads(body)
            uid = int(data['uid'])
            index = int(data['index'])
            active = bool(data['active'])
            revision = int(data['revision'])
            session = self.find_uid(uid)
            profile = self.profile_for(uid)
            if not 0 <= index < len(profile.get('groups', [])):
                raise ValueError('invalid group index')
            if revision > profile.get('state_revision', 0):
                profile['state_revision'] = revision
                if active:
                    profile['armed'].add(index)
                else:
                    profile['armed'].discard(index)
                if session.automation is not None:
                    session.automation.set_group_state(index, active)
                self._save_state()
            self._require_state_saved()
            return 200, {'ok': True, 'session': session.id,
                         'automation': self._automation_status(session, profile)}
        if method == 'POST' and path == '/v1/groups/stop':
            data = json.loads(body)
            uid = int(data['uid'])
            revision = int(data['revision'])
            session = self.find_uid(uid)
            profile = self.profile_for(uid)
            if revision > profile.get('state_revision', 0):
                profile['state_revision'] = revision
                profile['armed'].clear()
                if session.automation is not None:
                    session.automation.stop_all()
                self._save_state()
            self._require_state_saved()
            return 200, {'ok': True, 'session': session.id,
                         'automation': self._automation_status(session, profile)}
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
                old_hp, old_maximum = session.player_hp, session.player_max_hp
                # The desktop world snapshot is not in the game data path and
                # can retain an old HP value. Current HP therefore comes only
                # from relayed game packets. The heartbeat may fill a missing
                # maximum after login/ship change, but cannot overwrite either
                # value once the relay has learned it from the game.
                if old_maximum is None:
                    session.player_max_hp = maximum
                issue = None
                if hp is not None:
                    if old_hp is None:
                        issue = 'server_missing_hp'
                    elif old_hp != hp or (old_maximum is not None and
                                          old_maximum != maximum):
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
                elif previous_issue is not None:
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
            session = self.find_uid(uid)
            profile = self.profile_for(uid)
            if revision > profile.get('repair_revision', 0):
                profile.update(repair_revision=revision,
                               repair_distance=distance,
                               repair_timings=settings,
                               repair_enabled=enabled,
                               repair_delay_ms=delay_ms,
                               repair_one_shot=one_shot if enabled else False)
                if session.automation is not None:
                    session.automation.set_repair(enabled, delay_ms, one_shot, distance, settings)
                self._save_state()
            self._require_state_saved()
            return 200, {'ok': True, 'session': session.id,
                         'automation': self._automation_status(session, profile)}
        return 404, {'error': 'not found'}

    async def start(self):
        self.loop = asyncio.get_running_loop()
        self.servers = [
            await asyncio.start_server(self._accept_game, self.bind, self.game_port),
            await asyncio.start_server(self._accept_policy, self.bind, self.policy_port),
            await asyncio.start_server(self._accept_control, '127.0.0.1', self.control_port),
        ]
        self.persistence_task = asyncio.create_task(self._persistence_loop())
        for server in self.servers:
            LOG.info('listening on %s', server.sockets[0].getsockname())

    async def close(self):
        if self.persistence_task is not None:
            self.persistence_task.cancel()
            try:
                await self.persistence_task
            except asyncio.CancelledError:
                pass
        if self.state_dirty:
            self._save_state()
        for server in self.servers:
            server.close()
            await server.wait_closed()
        for session in list(self.sessions.values()):
            session.writer.close()
            if session.up_writer:
                session.up_writer.close()


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--bind', default=os.environ.get('PS_RELAY_BIND', '2.27.29.136'))
    parser.add_argument('--game-port', type=int, default=722)
    parser.add_argument('--policy-port', type=int, default=843)
    parser.add_argument('--control-port', type=int, default=18724)
    parser.add_argument('--upstream', default='170.33.13.202')
    parser.add_argument('--upstream-port', type=int, default=722)
    parser.add_argument('--source-ip', default=os.environ.get('PS_RELAY_SOURCE_IP',
                                                            '2.27.29.136'))
    parser.add_argument('--token-file', type=Path, required=True)
    parser.add_argument('--state-file', type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(message)s')
    relay = Relay(args.token_file.read_text(encoding='ascii'), args.bind,
                  args.game_port, args.policy_port, args.control_port,
                  args.upstream, args.upstream_port, args.source_ip,
                  args.state_file)
    await relay.start()
    try:
        await asyncio.gather(*(server.serve_forever() for server in relay.servers))
    finally:
        await relay.close()


if __name__ == '__main__':
    asyncio.run(main())
