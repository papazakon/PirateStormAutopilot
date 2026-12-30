"""Server-side bind groups and gold repair for the PirateStorm relay."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

try:
    from ..auto_repair import AutoRepair
    from ..group_controller import GroupController, validate_group
except ImportError:  # Deployed beside server.py on the VPS.
    from auto_repair import AutoRepair
    from group_controller import GroupController, validate_group


def wire_event(direction, message_id, payload=b'', source=None, event_time=None):
    detail = (' | ' + payload.hex()) if message_id == 0 else payload.hex()
    event = {'dir': direction, 'id': message_id, 'detail': detail,
             'time': time.time() if event_time is None else event_time}
    if source:
        event['source'] = source
    return event


class ServerKeeper:
    """The small keeper surface consumed by the existing group controller."""

    def __init__(self, session):
        self.session = session
        self.lock = threading.RLock()
        self.running = True
        self.connected = True
        self.seen_login = True
        self.ready = True
        self.enabled = True
        self.in_harbor = False
        self.response_driven = True
        self.precise_server_schedule = True
        self.global_until = 0.0
        self.last_send_at = 0.0
        self.history = []

    def note(self, message):
        self.history.append((time.strftime('%H:%M:%S'), message))
        self.history = self.history[-25:]
        self.session.relay.event('group_note', session=self.session.id,
                                 uid=self.session.uid, message=message)


class ServerAutomation:
    """Run the mature local schedulers next to the game server connection."""

    def __init__(self, session, state_dir: Path | None):
        self.session = session
        self.keeper = ServerKeeper(session)
        self.groups = GroupController(self.keeper)
        self.groups.groups = []
        calibration = (state_dir / f'repair-{session.uid}.json'
                       if state_dir is not None and session.uid else None)
        self.repair = AutoRepair(calibration)
        self.repair_enabled = False
        self.repair_one_shot = False
        self.profile = None
        self.configured = False
        self.closed = False
        self.last_rtt_update = 0.0
        self.loop_task = asyncio.create_task(self._loop())

    def _send_from_group_thread(self, _path, payload):
        if self.closed or self.session.closed:
            return {'ok': False, 'error': 'game session closed'}
        future = asyncio.run_coroutine_threadsafe(
            self.session.send_automation_messages(payload.get('messages', []),
                                                  source='group',
                                                  send_at_mono=payload.get(
                                                      'send_at_mono')),
            self.session.relay.loop)
        try:
            return future.result(timeout=3)
        except Exception as error:
            return {'ok': False, 'error': type(error).__name__}

    async def configure(self, profile):
        self.configured = False
        self.profile = profile
        self.groups.stop()
        deadline = time.monotonic() + 1.0
        while self.groups.busy and time.monotonic() < deadline:
            await asyncio.sleep(.01)
        with self.keeper.lock:
            self.groups.groups = [validate_group(row)
                                  for row in profile.get('groups', [])[:30]]
            self.groups.armed_indices.clear()
            self.groups.one_shot_indices.clear()
            self.groups.repeat_sender = None
            self.repair_enabled = bool(profile.get('repair_enabled', False))
            self.repair_one_shot = bool(
                self.repair_enabled and profile.get('repair_one_shot', False))
            self.repair.set_manual_quiet_delay(
                max(.1, min(10.0, int(profile.get('repair_delay_ms', 1000)) / 1000)))
            wanted = set(profile.get('armed', []))
            wanted.update(i for i, group in enumerate(self.groups.groups)
                          if group.get('auto_start'))
        for index in sorted(wanted):
            self.set_group_state(index, True)
        self.configured = True

    def set_group_state(self, index, active):
        with self.keeper.lock:
            if not 0 <= index < len(self.groups.groups):
                raise ValueError('invalid group index')
            armed = index in self.groups.armed_indices
        if active and not armed:
            if not self.groups.arm(index, self._send_from_group_thread):
                return False
            self.groups.trigger(index, self._send_from_group_thread)
        elif not active and armed:
            self.groups.disarm(index)
        return True

    def stop_all(self):
        self.groups.stop()

    def update_target(self):
        with self.keeper.lock:
            target = self.session.selected
            self.groups.selected = target
            self.groups.target_valid = bool(
                target and self.session.last_hp.get(target, 0) > 0)

    def observe(self, direction, message_id, payload=b'', source=None,
                event_time=None):
        event = wire_event(direction, message_id, payload, source, event_time)
        with self.keeper.lock:
            self.groups.apply(event)
            was_active = self.repair.active
            self.repair.observe(event)
            completed = (self.repair_enabled and self.repair_one_shot and
                         not was_active and self.repair.active)
            if completed:
                self.repair_enabled = False
                self.repair_one_shot = False
        self.update_target()
        if completed:
            self.session.relay.runtime_repair_one_shot_completed(
                self.session.uid)

    def set_repair(self, enabled, delay_ms, one_shot=False):
        with self.keeper.lock:
            self.repair_enabled = bool(enabled)
            self.repair_one_shot = bool(enabled and one_shot)
            self.repair.set_manual_quiet_delay(
                max(.1, min(10.0, int(delay_ms) / 1000)))
            completed = bool(self.repair_enabled and self.repair_one_shot and
                             self.repair.active)
            if completed:
                self.repair_enabled = False
                self.repair_one_shot = False
        if completed:
            self.session.relay.runtime_repair_one_shot_completed(
                self.session.uid)

    def status(self):
        with self.keeper.lock:
            return {
                'armed': sorted(self.groups.armed_indices),
                'busy': self.groups.busy,
                'busy_name': self.groups.busy_name,
                'history': list(self.keeper.history[-5:]),
                'repair_enabled': self.repair_enabled,
                'repair_active': self.repair.active,
                'repair_pending': self.repair.pending,
                'repair_one_shot': self.repair_one_shot,
                'repair_delay_ms': round(self.repair.manual_quiet_delay * 1000),
                'repair_rtt_ms': round(self.repair.network_rtt * 1000, 3),
            }

    async def _loop(self):
        last_armed = None
        try:
            while not self.closed:
                await asyncio.sleep(.05)
                if not self.configured:
                    continue
                with self.keeper.lock:
                    now = time.monotonic()
                    if now - self.last_rtt_update >= .5:
                        self.repair.set_network_rtt(
                            self.session.upstream_rtt_seconds())
                        self.last_rtt_update = now
                    armed = tuple(sorted(self.groups.armed_indices))
                    snapshot = {'player': {
                        'id': self.session.uid,
                        'hp': self.session.player_hp,
                        'max_hp': self.session.player_max_hp,
                    }}
                    message_id = self.repair.next_message(
                        snapshot, self.repair_enabled, not self.session.closed,
                        self.session.uid is not None)
                if armed != last_armed:
                    last_armed = armed
                    self.session.relay.runtime_armed_changed(
                        self.session.uid, set(armed))
                if message_id is not None:
                    payload = b'\x00' if message_id == 1070 else b''
                    result = await self.session.send_automation_messages(
                        [{'id': message_id, 'hex': payload.hex()}], source='repair')
                    if not result.get('ok'):
                        with self.keeper.lock:
                            self.repair.send_failed()
        except asyncio.CancelledError:
            pass

    def close(self):
        self.closed = True
        self.keeper.running = False
        self.groups.stop()
        self.loop_task.cancel()


def canonical_groups(rows):
    groups = [validate_group(row) for row in rows[:30]]
    return groups, json.dumps(groups, ensure_ascii=False, sort_keys=True,
                              separators=(',', ':'))
