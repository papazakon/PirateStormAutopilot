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
import random
import secrets
import socket
import struct
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

try:
    from .server_runtime import ServerAutomation, canonical_groups
except ImportError:  # Running as /opt/ps-game-relay/server.py.
    from server_runtime import ServerAutomation, canonical_groups


MAGIC = bytes.fromhex('deadc0de')
HEADER = 13
MAX_FRAME = 65536
ROCKET_IDS = frozenset((7, 8, 10, 23, 36, 38, 43, 45, 53, 55, 59, 66,
                        68, 69, 71, 74, 82, 89, 90, 91, 93, 99, 107, 108, 112))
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


def health_states(
        msg_id: int, frame: bytes
) -> list[tuple[int, int | None, int | None]]:
    """Read current and maximum HP from authoritative server messages."""
    body = frame[15:]
    if msg_id == 1025 and len(body) >= 17:
        _source, target, _kind, _ammo, _impact, hp, _flags = (
            struct.unpack_from('>IIBhBiB', body))
        return [(target, hp, None)] if target > 0 and hp >= 0 else []
    if msg_id == 1153 and len(body) >= 8:
        target, hp = struct.unpack_from('>II', body)
        return [(target, hp, None)] if target > 0 else []
    if msg_id == 1154 and len(body) >= 8:
        target, maximum = struct.unpack_from('>II', body)
        return [(target, None, maximum)] if target > 0 and maximum > 0 else []
    if msg_id not in (0, 1012):
        return []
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


def health_updates(msg_id: int, frame: bytes) -> list[tuple[int, int]]:
    """Compatibility view used by the threshold-finishing tests."""
    return [(target, hp) for target, hp, _maximum in health_states(msg_id, frame)
            if hp is not None]


@dataclass
class Rule:
    target: int | None
    threshold: int
    expires: float | None
    order_id: int | None = None
    rocket_id: int | None = None
    one_shot: bool = False
    fired_target: int | None = None
    last_fired_at: float | None = None


class GameSession:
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
        self.player_hp: int | None = None
        self.player_max_hp: int | None = None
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

    async def arm(self, target: int | None, threshold: int, ttl: int,
                  order_id: int | None = None, rocket_id: int | None = None,
                  one_shot: bool = False):
        if (target is not None and not 0 < target < 2**31) or not 1 <= threshold <= 10_000_000:
            raise ValueError('invalid target or threshold')
        if order_id is not None and not 1 <= order_id <= 10:
            raise ValueError('invalid captain order')
        if rocket_id is not None and rocket_id not in ROCKET_IDS:
            raise ValueError('invalid rocket')
        async with self.upstream_lock:
            self._cancel_attack_pulse_locked()
            # The proxied game socket is the authoritative source of selection.
            # The control channel's target is only an optional initial hint.
            current_target = self.selected
            self.rule = Rule(current_target, threshold,
                             time.monotonic() + ttl if ttl > 0 else None,
                             order_id, rocket_id, bool(one_shot))
            state = 'armed' if current_target is not None else 'waiting_for_selection'
            self.relay.event('armed', session=self.id, uid=self.uid,
                             target=current_target, threshold=threshold,
                             order_id=order_id, rocket_id=rocket_id,
                             one_shot=bool(one_shot), state=state)
            if current_target is not None:
                await self._maybe_fire_locked(
                    current_target, self.last_hp.get(current_target))
            return state

    async def cancel(self):
        async with self.upstream_lock:
            self._cancel_attack_pulse_locked()
            self.rule = None
            self.relay.event('cancelled', session=self.id, uid=self.uid)

    def _cancel_attack_pulse_locked(self):
        task = self.attack_pulse_task
        self.attack_pulse_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _start_attack_pulse_locked(self, target: int):
        self._cancel_attack_pulse_locked()
        self.attack_pulse_task = asyncio.create_task(self._attack_pulse(target))
        self.relay.event('attack_pulse_started', session=self.id, uid=self.uid,
                         target=target, interval_ms_min=100,
                         interval_ms_max=150)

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
        sent_at = time.time()
        self.up_writer.write(b''.join(frames))
        self.last_forwarded_seq = (seq - 1) & 65535
        self.seq_offset = (self.seq_offset + len(frames)) & 65535
        await self.up_writer.drain()
        if self.automation is not None:
            for message_id, payload in normalized:
                self.automation.observe('out', message_id, payload, source,
                                        event_time=sent_at)
        return {'ok': True, 'sent': len(frames),
                'last_seq': self.last_forwarded_seq}

    async def send_automation_messages(self, rows, source='group',
                                       send_at_mono=None):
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
            deadline = float(send_at_mono)
            left = deadline - time.monotonic()
            if left > 0.003:
                await asyncio.sleep(left - 0.002)
        async with self.upstream_lock:
            if send_at_mono is not None:
                deadline_ns = int(float(send_at_mono) * 1_000_000_000)
                while time.monotonic_ns() < deadline_ns:
                    pass
            return await self._inject_locked(messages, source)

    async def _send_attack_locked(self):
        result = await self._inject_locked([(1023, b'')], 'finisher')
        return result.get('ok', False)

    async def _attack_pulse(self, target: int):
        try:
            while True:
                await asyncio.sleep(random.uniform(.1, .15))
                async with self.upstream_lock:
                    rule = self.rule
                    hp = self.last_hp.get(target)
                    if (rule is None or rule.target != target or
                            self.selected != target or hp is None or hp <= 0 or
                            hp >= rule.threshold):
                        if self.attack_pulse_task is asyncio.current_task():
                            self.attack_pulse_task = None
                        self.relay.event('attack_pulse_stopped', session=self.id,
                                         uid=self.uid, target=target, hp=hp)
                        return
                    if not await self._send_attack_locked():
                        return
        except asyncio.CancelledError:
            pass

    async def _maybe_fire_locked(self, target: int, hp: int | None):
        rule = self.rule
        if rule is None or rule.target != target or self.selected != target:
            return
        if rule.expires is not None and time.monotonic() >= rule.expires:
            self.rule = None
            self.relay.event('expired', session=self.id, uid=self.uid, target=target)
            return
        if hp is None or hp <= 0:
            self._cancel_attack_pulse_locked()
            return
        if hp >= rule.threshold:
            self._cancel_attack_pulse_locked()
            rule.fired_target = None
            return
        if rule.fired_target == target:
            return
        if self.up_writer is None or self.last_forwarded_seq is None:
            return
        rule.fired_target = target
        rule.last_fired_at = time.time()
        messages = []
        if rule.order_id is not None:
            messages.append((1579, struct.pack('>i', rule.order_id)))
        # Start the selected cannon/harpoon attack before the one-shot rocket.
        # A lethal rocket can otherwise invalidate the target before the attack
        # command is processed, so no shell appears.
        messages.append((1023, b''))
        if rule.rocket_id is not None:
            messages.append((1130, struct.pack('>h', rule.rocket_id)))
        await self._inject_locked(messages, 'finisher')
        self.finisher_fire_revision += 1
        self.last_finisher_fired_at = rule.last_fired_at
        self.relay.event('attack_sent', session=self.id, uid=self.uid,
                         target=target, hp=hp, threshold=rule.threshold,
                         order_id=rule.order_id, rocket_id=rule.rocket_id,
                         seq=self.last_forwarded_seq)
        if rule.one_shot:
            self.rule = None
            self._cancel_attack_pulse_locked()
            self.relay.event(
                'finisher_one_shot_completed', session=self.id, uid=self.uid,
                target=target, fire_revision=self.finisher_fire_revision)
        else:
            self._start_attack_pulse_locked(target)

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
                    self.player_hp = self.player_max_hp = None
                    self.seq_offset = 0
                    self.last_forwarded_seq = None
                    self.relay.event('login_frame', session=self.id, uid=self.uid)
                async with self.upstream_lock:
                    await self._connect_upstream()
                    if msg_id == 1019 and len(frame) >= 19:
                        target = struct.unpack_from('>i', frame, 15)[0]
                        previous = self.selected
                        self.selected = target if target > 0 else None
                        if self.rule and previous != self.selected:
                            self._cancel_attack_pulse_locked()
                            self.rule.target = self.selected
                            self.rule.fired_target = None
                            self.relay.event('selection_changed', session=self.id,
                                             uid=self.uid, selected=self.selected)
                    if self.seq_offset:
                        struct.pack_into('>H', frame, 4,
                                         (original_seq + self.seq_offset) & 65535)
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
                                                'client')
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
                updates = health_states(msg_id, frame)
                if updates:
                    async with self.upstream_lock:
                        for target, hp, maximum in updates:
                            if hp is not None:
                                self.last_hp[target] = hp
                            if target == self.uid:
                                if hp is not None:
                                    self.player_hp = hp
                                if maximum is not None:
                                    self.player_max_hp = maximum
                            if hp is not None:
                                await self._maybe_fire_locked(target, hp)
                if msg_id == 1014 and len(frame) >= 19:
                    removed = struct.unpack_from('>I', frame, 15)[0]
                    async with self.upstream_lock:
                        self.last_hp.pop(removed, None)
                        if self.selected == removed:
                            self._cancel_attack_pulse_locked()
                            self.selected = None
                            if self.rule is not None:
                                self.rule.target = None
                                self.rule.fired_target = None
                            self.relay.event('selected_target_removed',
                                             session=self.id, uid=self.uid,
                                             target=removed)
                if self.automation is not None:
                    self.automation.observe('in', msg_id, bytes(frame[15:]),
                                            'server')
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
                'repair_one_shot': False}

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
                    profile.update(
                        groups=groups,
                        group_hash=hashlib.sha256(canonical.encode()).hexdigest(),
                        armed={int(i) for i in saved.get('armed', [])
                               if 0 <= int(i) < len(groups)},
                        state_revision=max(0, int(saved.get('state_revision', 0))),
                        repair_enabled=bool(saved.get('repair_enabled', False)),
                        repair_delay_ms=max(100, min(10000, int(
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
                         'repair_active': False, 'repair_pending': False,
                         'repair_delay_ms': profile.get('repair_delay_ms', 1000),
                         'repair_one_shot': profile.get('repair_one_shot', False)})
        runtime.update(state_revision=profile.get('state_revision', 0),
                       group_hash=profile.get('group_hash', ''),
                       repair_revision=profile.get('repair_revision', 0),
                       repair_one_shot=runtime.get(
                           'repair_one_shot', profile.get('repair_one_shot', False)))
        return runtime

    def event(self, kind: str, **fields):
        row = {'time': time.time(), 'kind': kind, **fields}
        self.events.append(row)
        LOG.info('%s %s', kind, {k: v for k, v in fields.items()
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
        if method == 'GET' and path == '/v1/status':
            if self.state_dirty:
                self._save_state()
            return 200, {'sessions': [
                {'id': s.id, 'uid': s.uid, 'selected': s.selected,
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
                # Indexes may have been reordered or deleted. Never carry an
                # armed bit onto a different group after a configuration edit.
                profile['armed'] = {i for i, group in enumerate(groups)
                                    if group.get('auto_start')}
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
        if method == 'POST' and path == '/v1/repair/config':
            data = json.loads(body)
            uid = int(data['uid'])
            revision = int(data['revision'])
            enabled = bool(data['enabled'])
            one_shot = bool(data.get('one_shot', False))
            delay_ms = max(100, min(10000, int(data['delay_ms'])))
            session = self.find_uid(uid)
            profile = self.profile_for(uid)
            if revision > profile.get('repair_revision', 0):
                profile.update(repair_revision=revision,
                               repair_enabled=enabled,
                               repair_delay_ms=delay_ms,
                               repair_one_shot=one_shot if enabled else False)
                if session.automation is not None:
                    session.automation.set_repair(enabled, delay_ms, one_shot)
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
