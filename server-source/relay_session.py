"""Connection lifecycle and framing for one relay connection."""

from __future__ import annotations

import asyncio
import socket
import struct
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    if __package__:
        from .server import Relay
    else:
        from server import Relay

try:
    from .arena import Arena
    from .command_gateway import CommandGateway
    from .item_details import ItemDetails
    from .finisher import FinisherMixin, Rule, ROCKET_IDS
    from .server_runtime import ServerAutomation
except ImportError:
    from arena import Arena
    from command_gateway import CommandGateway
    from item_details import ItemDetails
    from finisher import FinisherMixin, Rule, ROCKET_IDS
    from server_runtime import ServerAutomation


MAGIC = bytes.fromhex('deadc0de')
HEADER = 13
MAX_FRAME = 65536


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
    DRAIN_TIMEOUT = 10.0
    CLOSE_TIMEOUT = 2.0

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
        self.game_health = None
        self.player_hp: int | None = None
        self.player_max_hp: int | None = None
        self.player_hp_seen_at = 0.0
        self.health_sync_issue: str | None = None
        self.health_sync_issue_logged_at = 0.0
        self.last_forwarded_seq: int | None = None
        self.seq_offset = 0
        self.rule: Rule | None = None
        self.attack_pulse_task: asyncio.Task | None = None
        # Control edits and observed completions use independent counters.
        self.finisher_lock = asyncio.Lock()
        self.finisher_revision = 0
        self.finisher_reply = None
        self.finisher_fire_revision = 0
        self.last_finisher_fired_at: float | None = None
        self.automation: ServerAutomation | None = None
        self.automation_configured = False
        self.closed = False
        self._closing_writers = []
        self._drain_timed_out = asyncio.Event()
        self.bytes_up = 0
        self.bytes_down = 0
        self.upstream_attempted = False
        self.upstream_confirmed = False
        self.command_gateway = CommandGateway(self, make_game_frame)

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

    def _transport_timeout(self, writer, operation):
        self.relay.event('connection_error', session=self.id,
                         error='TimeoutError', operation=operation,
                         endpoint='client' if writer is self.writer else 'upstream')

    async def _drain(self, writer):
        """Bound socket backpressure only. This never waits for a game result."""
        try:
            await asyncio.wait_for(writer.drain(), self.DRAIN_TIMEOUT)
        except asyncio.TimeoutError:
            # A background write can time out with both readers idle. Wake
            # run() even if the caller handles the exception independently.
            if not self._drain_timed_out.is_set():
                self._drain_timed_out.set()
                self._transport_timeout(writer, 'drain')
                self.close_streams()
            raise

    async def _wait_writer_closed(self, writer):
        try:
            await asyncio.wait_for(writer.wait_closed(), self.CLOSE_TIMEOUT)
        except asyncio.TimeoutError:
            self._transport_timeout(writer, 'wait_closed')
            transport = getattr(writer, 'transport', None)
            if transport is not None:
                transport.abort()
        except OSError:
            pass

    async def _inject_locked(self, messages, source):
        # Compatibility surface for feature modules. The socket boundary and
        # cross-feature reservation policy now have one owner.
        return await self.command_gateway.inject_locked(messages, source)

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

    async def _retire_runtime(self):
        """Detach the current owner before awaiting any of its workers."""
        runtime, self.automation = self.automation, None
        self.automation_configured = False
        self.arena.close()
        self.details.close()
        if self.expiry_timer:
            self.expiry_timer.cancel()
            self.expiry_timer = None
        pulse = self.attack_pulse_task
        self._cancel_attack_pulse_locked()
        self._retire_rocket_attempt('session_changed')
        self._finisher_unconfirmed_target = None
        self.rule = None
        pending = [self.arena.wait_closed()]
        if pulse is not None:
            pending.append(pulse)
        if runtime is not None:
            runtime.close()
            if hasattr(runtime, 'wait_closed'):
                pending.append(runtime.wait_closed())
            elif getattr(runtime, 'repair_task', None) is not None:
                pending.append(runtime.repair_task)
        # A disconnect can cancel the upload while it is changing owners.
        # The detached tasks must still finish before the session disappears.
        cleanup = asyncio.gather(*pending, return_exceptions=True)
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise

    @asynccontextmanager
    async def _login_lock(self, uid):
        # Use the same acquisition order as the control endpoints. Hide the
        # old identity while workers drain, including on a same-UID reconnect.
        async with self.finisher_lock, self.upstream_lock:
            previous, self.uid = self.uid, None
            self.autopilot_override = None
            await self._retire_runtime()
            if self.closed:
                yield
                return
            if previous != uid:
                self.finisher_revision = 0
            # The next runtime takes its revision floor from the saved profile.
            # No per-index state belongs to a replacement group list.
            vars(self).pop('group_switch_floor', None)
            vars(self).pop('group_switch_revisions', None)
            vars(self).pop('_reported_armed', None)
            self.finisher_reply = None
            self.selected = None
            self.last_hp.clear()
            self.hp_seen.clear()
            self.in_harbor = None
            self.map_id = None
            self.map_size = None
            self.bonus_wave = 0
            self.arena = Arena()
            self.details = ItemDetails()
            self.game_health = None
            self.player_hp = self.player_max_hp = None
            self.player_hp_seen_at = 0.0
            self.health_sync_issue = None
            self.health_sync_issue_logged_at = 0.0
            self.seq_offset = 0
            self.last_forwarded_seq = None
            self.uid = uid
            self.relay.event('login_frame', session=self.id, uid=self.uid)
            # Keep both locks through drain. A queued reader cannot publish
            # a partial snapshot between the ownership reset and the write.
            yield

    async def _client_to_game(self):
        pending = bytearray()
        while raw := await self.reader.read(65536):
            pending.extend(raw)
            if len(pending) > MAX_FRAME + HEADER + 65536:
                raise ProtocolError('client buffer overflow')
            while frame := take_frame(pending):
                msg_id = int.from_bytes(frame[13:15], 'big')
                original_seq = int.from_bytes(frame[4:6], 'big')
                login = msg_id == 1003 and len(frame) >= 19
                gate = (self._login_lock(struct.unpack_from('>i', frame, 15)[0])
                        if login else self.upstream_lock)
                async with gate:
                    if self.closed:
                        return
                    await self._connect_upstream()
                    if msg_id == 1108:
                        self.in_harbor = False
                    if msg_id == 1019 and len(frame) >= 19:
                        target = struct.unpack_from('>i', frame, 15)[0]
                        previous = self.selected
                        self.selected = target if target > 0 else None
                        if (previous != self.selected and
                                (self.rule is not None or
                                 getattr(self, '_finisher_rocket_attempt', None)
                                 is not None)):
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
                    if msg_id in (1017,1130,1579):
                        self.arena.other_send(self, msg_id, frame[15:])
                    self.up_writer.write(frame)
                    self.last_forwarded_seq = (original_seq + self.seq_offset) & 65535
                    self.bytes_up += len(frame)
                    await self._drain(self.up_writer)
                    if login:
                        if self.closed:
                            return
                        self.automation = ServerAutomation(
                            self, self.relay.state_file.parent
                            if self.relay.state_file is not None else None)
                        self.automation_configured = False
                    elif (msg_id == 1011 and self.automation is not None and
                          not self.automation_configured):
                        # 1011 is sent by the real client only after it has
                        # received the initial 0/1153/1154 login state.
                        # Automatic actions must never enter authentication.
                        await self._configure_automation()
                    elif (self.automation is not None and
                          self.automation_configured):
                        self.automation.observe('out', msg_id, bytes(frame[15:]),
                                                'client', write_mono=write_mono)
                    if msg_id == 1019 and self.selected is not None:
                        await self._maybe_fire_locked(
                            self.selected, self.last_hp.get(self.selected))
        if pending:
            self.relay.event('truncated_client_frame', session=self.id)

    async def _configure_automation(self):
        runtime = self.automation
        uid = self.uid
        if self.closed or runtime is None or runtime.closed:
            return
        profile = self.relay.runtime_profile(self, self.relay.profile_for(uid))
        if not getattr(runtime, 'configured', False) and profile.get('armed'):
            # A process-local profile can outlive a disconnected controller.
            # Apply the same persistence rules as the on-disk profile. Live
            # edits and switches in this runtime are not a reconnect.
            rows = profile.get('groups', ())
            retained = {i for i in profile['armed'] if 0 <= i < len(rows)
                        and (rows[i].get('activation') == 'toggle' or
                             rows[i].get('auto_start'))}
            profile = dict(profile, armed=retained)
        await runtime.configure(profile)
        if (not self.closed and self.automation is runtime and not runtime.closed
                and self.uid == uid):
            self.automation_configured = True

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
                    await self.observe_finisher_results_locked(records, now)
                    if self.automation is not None:
                        for kind, body in records:
                            self.automation.observe('in', kind, body, 'server')
                    # Arena scheduling consumes the authoritative cooldowns
                    # from this very server batch. Process automation state
                    # first so an opening refusal can use the nearest real
                    # free window instead of adding a fresh full 801 ms gate.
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
                await self._drain(self.writer)
        if pending:
            self.relay.event('truncated_server_frame', session=self.id)

    async def run(self):
        tasks = set()
        try:
            peer = self.writer.get_extra_info('peername')
            self.relay.event('client_connected', session=self.id,
                             address=peer[0] if peer else None)
            upload = asyncio.create_task(self._client_to_game())
            tasks.add(upload)
            while not upload.done() and self.up_writer is None:
                await asyncio.sleep(.005)
            if self.up_writer is not None:
                tasks.add(asyncio.create_task(self._game_to_client()))
            tasks.add(asyncio.create_task(self._drain_timed_out.wait()))
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                try:
                    task.result()
                except (OSError, ProtocolError, asyncio.TimeoutError) as error:
                    if not self._drain_timed_out.is_set():
                        # ProtocolError has a fixed set of local reasons. Never
                        # include payload, peer address or arbitrary exceptions.
                        reason = str(error) if isinstance(error, ProtocolError) else None
                        self.relay.event('connection_error', session=self.id,
                                         error=type(error).__name__,
                                         direction='up' if task is upload else 'down',
                                         reason=reason if reason in (
                                             'invalid game frame header', 'invalid game frame size',
                                             'client buffer overflow', 'server buffer overflow') else None)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            self.close_streams()
            # A relay shutdown can coincide with a normal EOF. Finish draining
            # the children even if the outer callback is cancelled while waiting.
            cleanup = asyncio.create_task(self._finish(tasks))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise

    def close_streams(self):
        self.closed = True
        self.automation_configured = False
        self.close_finisher_state()
        for writer in (self.writer, self.up_writer):
            if writer is not None and writer not in self._closing_writers:
                self._closing_writers.append(writer)
                writer.close()

    async def _finish(self, tasks):
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
            # A pending connect may have completed during cancellation.
            self.close_streams()
            if (self.upstream_attempted and not self.upstream_confirmed and
                    not self._drain_timed_out.is_set()):
                self.relay.record_upstream_failure(self.uid)
            await self._retire_runtime()
            await asyncio.gather(*(self._wait_writer_closed(writer)
                                   for writer in self._closing_writers))
        finally:
            self.relay.sessions.pop(self.id, None)
            self.relay.event('client_closed', session=self.id, uid=self.uid,
                             bytes_up=self.bytes_up, bytes_down=self.bytes_down)
