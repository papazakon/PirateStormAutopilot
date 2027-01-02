"""Server-side bind groups and gold repair for the PirateStorm relay."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

if __package__:
    from .server_events import restore_game_health
    from .ballad_chart import maintain_chart
    from .repair_distance import RepairDistance, timings
    from .server_autopilot import (AutopilotPlanner, AutopilotWorld,
                                   validate_autopilot_config)
else:
    from server_events import restore_game_health
    from ballad_chart import maintain_chart
    from repair_distance import RepairDistance, timings
    from server_autopilot import (AutopilotPlanner, AutopilotWorld,
                                  validate_autopilot_config)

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
        self._group_futures = set()
        self._group_tasks = set()
        self.last_rtt_update = 0.0
        self.repair_health_issue = ''
        self.repair_health_issue_logged_at = 0.0
        self.repair_changed = asyncio.Event()
        self.autopilot_world = AutopilotWorld(session.uid)
        self.autopilot = AutopilotPlanner()
        self._chart_closing = asyncio.Event()
        self._chart_task = None
        if state_dir is not None and type(session.uid) is int and session.uid > 0:
            self._chart_task = asyncio.create_task(maintain_chart(
                self.autopilot_world, state_dir / f'ballad-{session.uid}.json',
                self._chart_closing, session.relay.warning))
        self.autopilot_changed = asyncio.Event()
        self.repair_task = asyncio.create_task(self._repair_loop())
        self.autopilot_task = asyncio.create_task(self._autopilot_loop())
        loop = asyncio.get_running_loop()
        self.keeper.armed_changed = lambda: loop.call_soon_threadsafe(self._publish_armed)
        self._health_timer = loop.call_later(1.0, self._health_tick)

    def _health_tick(self):
        """Run independently of the desktop, repair switch and map planner."""
        s = self.session
        if self.closed or s.closed:
            return
        self._health_timer = asyncio.get_running_loop().call_later(1.0, self._health_tick)
        if (getattr(s, 'automation', None) is not self or not s.uid
                or s.upstream_lock.locked()):
            return
        if restore_game_health(s):
            self.repair_changed.set()
            s.relay.event('repair_health_restored', session=s.id, uid=s.uid,
                          hp=s.player_hp, max_hp=s.player_max_hp)

    async def _owned_group_send(self, payload, cancelled):
        if self.closed or self.session.closed:
            return {'ok': False, 'error': 'game session closed'}
        task = asyncio.current_task()
        self._group_tasks.add(task)
        try:
            return await self.session.send_automation_messages(
                payload.get('messages', []), source='group',
                send_at_mono=payload.get('send_at_mono'), cancelled=cancelled)
        finally:
            self._group_tasks.discard(task)

    def _send_from_group_thread(self, _path, payload):
        with self.keeper.lock:
            if self.closed or self.session.closed:
                return {'ok': False, 'error': 'game session closed'}
            future = asyncio.run_coroutine_threadsafe(
                self._owned_group_send(payload, self.groups.dispatch_guard()),
                self.session.relay.loop)
            self._group_futures.add(future)
        try:
            return future.result(timeout=3)
        except Exception as error:
            future.cancel()
            return {'ok': False, 'error': type(error).__name__}
        finally:
            with self.keeper.lock:
                self._group_futures.discard(future)

    async def configure(self, profile):
        if self.closed:
            return
        self.configured = False
        self.profile = profile
        self.groups.stop()
        deadline = time.monotonic() + 1.0
        while not self.closed and self.groups.busy and time.monotonic() < deadline:
            await asyncio.sleep(.01)
        if self.closed:
            return
        with self.keeper.lock:
            self.groups.groups = [validate_group(row)
                                  for row in profile.get('groups', [])[:30]]
            self.groups.armed_indices.clear()
            self.groups.one_shot_indices.clear()
            self.groups.repeat_sender = None
            self.repair_enabled = bool(profile.get('repair_enabled', False))
            self._distance_mode(profile.get('repair_distance', False),
                                profile.get('repair_timings', {}))
            self.repair_one_shot = bool(
                self.repair_enabled and profile.get('repair_one_shot', False))
            self.repair.set_manual_quiet_delay(
                max(0.0, min(10.0, int(profile.get('repair_delay_ms', 1000)) / 1000)))
            self.autopilot.configure(profile.get('autopilot', {}))
            wanted = set(profile.get('armed', []))
            wanted.update(i for i, group in enumerate(self.groups.groups)
                          if group.get('auto_start'))
        for index in sorted(wanted):
            self.set_group_state(index, True)
        self.configured = True
        self.repair_changed.set()
        self.autopilot_changed.set()
        self._publish_armed()

    def set_autopilot(self, settings):
        """Apply one complete settings snapshot without changing sessions."""
        value = validate_autopilot_config(settings)
        changed = self.autopilot.configure(value)
        self.autopilot_changed.set()
        return changed

    def set_group_state(self, index, active):
        with self.keeper.lock:
            if not 0 <= index < len(self.groups.groups):
                raise ValueError('invalid group index')
            armed = index in self.groups.armed_indices
            if active and not armed:
                if not self.groups.arm(index, self._send_from_group_thread):
                    return False
                self.groups.trigger(index, self._send_from_group_thread, require_armed=True)
            elif not active and armed:
                self.groups.disarm(index)
        self._publish_armed()
        return True

    def stop_all(self):
        self.groups.stop()
        self._publish_armed()

    def update_target(self):
        with self.keeper.lock:
            target = self.session.selected
            previous = (self.groups.selected, self.groups.target_valid)
            self.groups.selected = target
            self.groups.target_valid = bool(
                target and self.session.last_hp.get(target, 0) > 0)
            if previous != (target, self.groups.target_valid):
                self.groups.repeat_signal.set()

    def observe(self, direction, message_id, payload=b'', source=None,
                event_time=None, write_mono=None):
        event = wire_event(direction, message_id, payload, source, event_time)
        with self.keeper.lock:
            self.groups.apply(event)
            was_active = self.repair.active
            was_pending = self.repair.pending
            if message_id == 1070 and write_mono is not None:
                self.repair.observe(event, now=write_mono)
            else:
                self.repair.observe(event)
            interrupted_by_attack = (
                direction == 'out' and message_id == 1023 and
                (was_active or was_pending) and
                not self.repair.active and not self.repair.pending)
            completed = (self.repair_enabled and self.repair_one_shot and
                         not was_active and self.repair.active)
            if completed:
                self.repair_enabled = False
                self.repair_one_shot = False
        self.update_target()
        if (direction == 'out' and message_id == 1017 and
                source == 'client'):
            self.autopilot.manual_movement(
                write_mono if write_mono is not None else time.monotonic())
            self.autopilot_changed.set()
        if direction == 'in':
            map_changed = self.autopilot_world.sync_map(
                self.session.map_id, self.session.map_size,
                self.session.bonus_wave)
            autopilot_changed = self.autopilot_world.apply(
                message_id, payload, time.monotonic())
            if map_changed or autopilot_changed:
                self.autopilot_changed.set()
        if interrupted_by_attack:
            self.session.relay.event(
                'repair_interrupted_by_attack', session=self.session.id,
                uid=self.session.uid, was_active=was_active,
                was_pending=was_pending,
                shot_delay_ms=round((self.repair.shot_delay or 0.0) * 1000))
        if (direction == 'out' and message_id == 1108) or (
                direction == 'in' and message_id in (1107, 1271)):
            with self.keeper.lock:
                self.groups.repeat_blocked_until.clear()
                self.groups.repeat_signal.set()
        if message_id in (0, 1023, 1070, 1071, 1072, 1073):
            self.repair_changed.set()
        if completed:
            self.session.relay.runtime_repair_one_shot_completed(
                self.session.uid)

    def health_changed(self, now, source=None):
        with self.keeper.lock:
            if now - self.last_rtt_update >= .5:
                self.repair.set_network_rtt(self.session.upstream_rtt_seconds())
                self.last_rtt_update = now
            was_active = self.repair.active
            self.repair.record_health(self.session.player_hp, now, source)
            interrupted = was_active and not self.repair.active
        if interrupted:
            self.session.relay.event(
                'repair_interrupted_by_damage', session=self.session.id,
                uid=self.session.uid, hp=self.session.player_hp,
                max_hp=self.session.player_max_hp,
                quiet_delay_ms=round(self.repair.manual_quiet_delay * 1000))
        self.repair_changed.set()

    def reset_repair_state(self, reason, **fields):
        """Forget ship-specific repair state without changing the user setting."""
        with self.keeper.lock:
            was_active = self.repair.active
            was_pending = self.repair.pending
            self.repair.reset()
        self.repair_changed.set()
        self.session.relay.event(
            'repair_state_reset', session=self.session.id, uid=self.session.uid,
            reason=reason, was_active=was_active, was_pending=was_pending,
            **fields)

    def _distance_mode(self, enabled, settings=None):
        shot = (settings or {}).get('shot_delay_ms')
        self.repair.shot_delay = None if enabled or shot is None else shot / 1000
        self.repair.retry_interval_ms = None if enabled else (settings or {}).get('retry_interval_ms')
        if enabled and self.repair.distance_policy is None:
            self.repair.distance_policy = RepairDistance()
            self.repair.distance_policy.player = self.session.uid
        elif not enabled:
            self.repair.distance_policy = None
        policy = self.repair.distance_policy
        if policy is not None:
            values = timings(settings or {})
            policy.retry_after_reject_ms = (settings or {}).get('retry_after_reject_ms', 100)
            policy.retry_interval_ms = (settings or {}).get('retry_interval_ms')
            if policy.settings != values:
                policy.settings = values
                policy.last_distance = policy.last_delay_ms = None

    def set_repair(self, enabled, delay_ms, one_shot=False, distance=False, settings=None):
        self.repair_changed.set()
        with self.keeper.lock:
            self._distance_mode(distance, settings)
            self.repair_enabled = bool(enabled)
            self.repair_one_shot = bool(enabled and one_shot)
            self.repair.set_manual_quiet_delay(
                max(0.0, min(10.0, int(delay_ms) / 1000)))
            completed = bool(self.repair_enabled and self.repair_one_shot and
                             self.repair.active)
            if completed:
                self.repair_enabled = False
                self.repair_one_shot = False
        if completed:
            self.session.relay.runtime_repair_one_shot_completed(
                self.session.uid)

    def catalog(self):
        """Snapshot the current session without triggering any game action."""
        with self.keeper.lock:
            return {
                'uid': self.session.uid,
                'revision': self.groups.catalog_revision,
                'orders': {i: row['unlocked'] for i, row in self.groups.orders.items()
                           if 'unlocked' in row},
                'items': {i: row['qty'] for i, row in self.groups.inventory.items()
                          if row.get('qty') is not None},
            }

    def status(self):
        with self.keeper.lock:
            policy = self.repair.distance_policy
            autopilot = dict(self.autopilot.settings)
            autopilot_active = bool(
                self.configured and not self.closed and
                autopilot.get('enabled') and
                autopilot.get('mode') == 'bonus_fast' and
                self.autopilot_world.map_id == 13 and
                self.autopilot_world.map_size is not None and
                (self.autopilot_world.position_value is not None or
                 self.autopilot_world.move is not None))
            return {
                'armed': sorted(self.groups.armed_indices),
                'busy': self.groups.busy,
                'busy_name': self.groups.busy_name,
                'catalog_revision': self.groups.catalog_revision,
                'history': list(self.keeper.history[-5:]),
                'player_hp': self.session.player_hp,
                'player_max_hp': self.session.player_max_hp,
                'in_harbor': getattr(self.session, 'in_harbor', None),
                'finisher_pending': self.session.finisher_pending,
                'finisher_unconfirmed': self.session.finisher_unconfirmed,
                'repair_enabled': self.repair_enabled,
                'repair_active': self.repair.active,
                'repair_pending': self.repair.pending,
                'repair_one_shot': self.repair_one_shot,
                'repair_delay_ms': round(self.repair.manual_quiet_delay * 1000),
                'repair_shot_delay_ms': (None if self.repair.shot_delay is None
                                         else round(self.repair.shot_delay * 1000)),
                'repair_distance': policy is not None,
                'repair_retry_interval_ms': policy.retry_interval_ms if policy else self.repair.retry_interval_ms,
                'repair_retry_after_reject_ms': (None if self.repair.retry_interval_ms or (policy and policy.retry_interval_ms)
                                                 else policy.retry_after_reject_ms if policy else 100),
                'repair_timings': dict(zip(('far_ms', 'near_ms', 'radius'), policy.settings)) if policy else {},
                'repair_distance_units': policy.last_distance if policy else None,
                'repair_damage_delay_ms': policy.last_delay_ms if policy else None,
                'repair_rtt_ms': round(self.repair.network_rtt * 1000, 3),
                'repair_health_issue': self.repair_health_issue,
                'autopilot': autopilot,
                'autopilot_enabled': bool(autopilot.get('enabled')),
                'autopilot_active': autopilot_active,
                'autopilot_mode': autopilot.get('mode', 'bonus_fast'),
                'autopilot_settings': {
                    key: value for key, value in autopilot.items()
                    if key not in ('enabled', 'mode')},
                'autopilot_generation': self.autopilot_world.generation,
                'autopilot_npcs': len(self.autopilot_world.npcs),
                'autopilot_chests': len(self.autopilot_world.chests),
                'ballad_history': (self.autopilot_world.chart.history()
                                   if self.autopilot_world.ballad_chart_active() else None),
                'ballad_points': (self.autopilot_world.chart.display()
                                  if self.autopilot_world.ballad_chart_active() else None),
                'autopilot_reward_available': bool(
                    self.autopilot_world.reward_available),
            }

    def _report_repair_health(self, hp, maximum, now):
        issue = ('missing_hp' if hp is None else
                 'missing_max_hp' if maximum is None else
                 'invalid_hp_range' if hp < 0 or hp > maximum else '')
        previous = self.repair_health_issue
        self.repair_health_issue = issue
        if not issue:
            if previous:
                self.session.relay.event(
                    'repair_health_recovered', session=self.session.id,
                    uid=self.session.uid, previous_issue=previous,
                    hp=hp, max_hp=maximum)
            return
        if (issue != previous or
                now - self.repair_health_issue_logged_at >= 30.0):
            self.repair_health_issue_logged_at = now
            report = getattr(self.session.relay, 'warning',
                             self.session.relay.event)
            report('repair_health_incomplete', session=self.session.id,
                   uid=self.session.uid, issue=issue, hp=hp,
                   max_hp=maximum, enabled=self.repair_enabled)

    def _publish_armed(self):
        if self.configured and not self.closed:
            with self.keeper.lock:
                armed = set(self.groups.armed_indices)
            self.session.relay.runtime_armed_changed(self.session.uid, armed)

    async def _repair_loop(self):
        # Events wake immediately. While enabled, also check the cached HP pair
        # for missed notifications without polling the game or taking the send
        # lock on unchanged snapshots.
        while not self.closed:
            self.repair_changed.clear()
            deadline = snapshot = None
            if self.configured and self.repair_enabled and not self.session.closed:
                async with self.session.upstream_lock:
                    if (not self.configured or not self.repair_enabled or
                            self.session.closed or self.closed):
                        continue
                    hp, maximum = self.session.player_hp, self.session.player_max_hp
                    self._report_repair_health(hp, maximum, time.monotonic())
                    with self.keeper.lock:
                        was_pending = self.repair.pending
                        was_active = self.repair.active
                        message_id = self.repair.next_message(
                            {'player': {'hp': hp, 'max_hp': maximum}},
                            True, True, self.session.uid is not None)
                        decision = self.repair.last_decision
                        timed_out = (was_pending and not self.repair.pending and
                                     message_id is None and
                                     decision == 'response_timeout')
                    if message_id is not None:
                        payload = bytes(1) if message_id == 1070 else b''
                        try:
                            result = await self.session._inject_locked(
                                [(message_id, payload)], 'repair')
                        except Exception as error:
                            # The transport may raise instead of returning an
                            # error. Share the existing failure and retry path.
                            result = {'ok': False, 'error': type(error).__name__}
                        if not result.get('ok'):
                            self.repair.send_failed()
                            self.session.relay.warning(
                                'repair_send_failed', session=self.session.id,
                                uid=self.session.uid,
                                error=result.get('error', 'unknown'))
                        elif message_id == 1070:
                            self.session.relay.event(
                                'repair_start_sent', session=self.session.id,
                                uid=self.session.uid, hp=hp, max_hp=maximum,
                                quiet_delay_ms=round(
                                    self.repair.manual_quiet_delay * 1000))
                        elif message_id == 1071:
                            report = (self.session.relay.event
                                      if decision == 'full_hp_stop'
                                      else self.session.relay.warning)
                            report(
                                'repair_full_hp' if decision == 'full_hp_stop'
                                else 'repair_stalled_restart',
                                session=self.session.id, uid=self.session.uid,
                                hp=hp, max_hp=maximum, reason=decision)
                    elif timed_out:
                        self.session.relay.warning(
                            'repair_response_timeout', session=self.session.id,
                            uid=self.session.uid, hp=hp, max_hp=maximum,
                            timeout_ms=round(self.repair.response_timeout * 1000))
                    deadline = self.repair.next_deadline(hp, maximum)
                    if self.repair.retry_interval_ms is not None:
                        snapshot = (hp, maximum)
            while not self.closed:
                delay = None if snapshot is None else .250
                if deadline is not None:
                    remaining = max(.001, deadline - time.monotonic())
                    delay = remaining if delay is None else min(delay, remaining)
                try:
                    await asyncio.wait_for(self.repair_changed.wait(), delay)
                    break
                except asyncio.TimeoutError:
                    if (self.session.closed or not self.repair_enabled or
                            snapshot != (self.session.player_hp, self.session.player_max_hp) or
                            (deadline is not None and time.monotonic() >= deadline)):
                        break

    async def _autopilot_loop(self):
        """Wake on game state and use the shared gateway for every command."""
        while not self.closed:
            self.autopilot_changed.clear()
            enabled = (self.configured and self.autopilot.settings['enabled']
                       and self.autopilot.settings['mode'] == 'bonus_fast'
                       and not self.session.closed)
            if enabled:
                async with self.session.upstream_lock:
                    if (self.closed or self.session.closed or not self.configured or
                            not self.autopilot.settings['enabled'] or
                            self.autopilot.settings['mode'] != 'bonus_fast'):
                        continue
                    now = time.monotonic()
                    self.autopilot_world.sync_map(
                        self.session.map_id, self.session.map_size,
                        self.session.bonus_wave)
                    commands = self.autopilot.decide(self.autopilot_world, now)
                    if self.autopilot.stall_event:
                        self.session.relay.event(
                            'autopilot_navigation_stalled', session=self.session.id,
                            **self.autopilot.stall_event)
                    for command in commands:
                        if (self.closed or self.session.closed or
                                not self.configured or
                                not self.autopilot.settings['enabled'] or
                                self.autopilot.settings['mode'] != 'bonus_fast'):
                            break
                        result = await self.session._inject_locked(
                            command.messages, 'autopilot')
                        if not result.get('ok'):
                            self.autopilot.command_failed(command, now)
                        else:
                            self.autopilot.mark_dispatched(
                                command, result.get('write_mono', now))
                            if (command.kind == 'attack' and
                                    command.reason == 'target_selected'):
                                previous = self.session.selected
                                self.session.selected = int(command.target)
                                self.update_target()
                                if (self.session.rule and
                                        previous != self.session.selected):
                                    self.session._retarget_finisher_locked(
                                        self.session.selected)
                        report = (self.session.relay.event if result.get('ok')
                                  else self.session.relay.warning)
                        report(
                            'autopilot_command_sent' if result.get('ok')
                            else 'autopilot_command_failed',
                            session=self.session.id, uid=self.session.uid,
                            command=command.kind, reason=command.reason,
                            target=command.target,
                            error=result.get('error'))
            try:
                await asyncio.wait_for(
                    self.autopilot_changed.wait(), .01 if enabled else None)
            except asyncio.TimeoutError:
                pass

    def close(self):
        with self.keeper.lock:
            if self.closed:
                return
            self.closed = True
            self.configured = False
            self.keeper.running = False
            self.groups.stop()
            pending = tuple(self._group_futures)
        for future in pending:
            future.cancel()
        self._health_timer.cancel()
        self.repair_task.cancel()
        self.autopilot_task.cancel()
        self._chart_closing.set()

    async def wait_closed(self):
        await asyncio.gather(self.repair_task, self.autopilot_task,
                             return_exceptions=True)
        if self._chart_task is not None:
            await self._chart_task
        await asyncio.to_thread(self.groups.join_workers)
        # A cancelled thread-safe future can complete before the loop task's
        # finally block. Wait for that cleanup before exposing another owner.
        if self._group_tasks:
            await asyncio.gather(*tuple(self._group_tasks), return_exceptions=True)


def canonical_groups(rows):
    groups = [validate_group(row) for row in rows[:30]]
    return groups, json.dumps(groups, ensure_ascii=False, sort_keys=True,
                              separators=(',', ':'))
