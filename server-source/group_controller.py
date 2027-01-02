"""Inventory state and explicitly triggered action groups for buff_keeper."""

import ctypes
import json
import os
import statistics
import threading
import time

from buff_protocol import ITEM_GRAPHICS, ITEM_TO_BUFF
from group_protocol import ORDER_TO_BUFF, observations
from runtime_paths import asset, data as data_path

CONFIG = data_path('action_groups.json')
ITEM_NAMES = {int(k): v for k, v in json.loads(
    asset('item_names_ru.json').read_text(encoding='utf-8'))['items'].items()}

if not CONFIG.exists():
    default_config = asset('action_groups.json')
    if default_config.exists():
        CONFIG.write_bytes(default_config.read_bytes())
ORDER_NAMES = {
    1: 'Снаряд Дэйви Джонса', 2: 'Благословение Нептуна',
    3: 'Проклятие судового домового', 4: 'Шторм Мограна',
    5: 'Власть Штертебекера', 6: 'Прыть Хоукина',
    7: 'Террор Беллами', 8: 'Гнев Черной Бороды',
    9: 'Песнь сирены', 10: 'Промедление Калико',
}
ORDER_NEEDS_TARGET = {1, 3, 4, 7, 10}
ITEM_IDS = set(ITEM_NAMES)


def action_name(action):
    ident = int(action['id'])
    return (ORDER_NAMES if action['type'] == 'order' else ITEM_NAMES).get(ident, str(ident))


def validate_group(source):
    actions = []
    for row in source.get('actions', [])[:20]:
        kind, ident = row.get('type'), int(row.get('id', 0))
        if (kind == 'item' and ident in ITEM_IDS) or (kind == 'order' and ident in ORDER_NAMES):
            actions.append({'type': kind, 'id': ident})
    legacy_step = max(1, min(1000, int(source.get('burst_step_ms', 5))))
    legacy_count = max(1, min(21, int(source.get('burst_count', 5))))
    if not any(k in source for k in ('burst_center_ms', 'burst_start_ms', 'burst_count', 'burst_step_ms')):
        center = 801
    elif 'burst_center_ms' in source:
        center = max(0, min(10000, int(source['burst_center_ms'])))
    else:
        legacy_start = max(0, min(10000, int(source.get('burst_start_ms', 801))))
        center = max(0, min(10000, round(
            legacy_start + (legacy_count - 1) * legacy_step / 2)))
    # Response-driven mode sends one request and waits for the server result.
    # The old symmetric burst controls no longer have any effect.
    step = 1
    side_count = 0
    permanent = bool(source.get('auto_start', False))
    activation = source.get('activation')
    if activation not in ('single', 'toggle', 'hold'):
        activation = 'single'
    return {
        'name': str(source.get('name', 'Группа'))[:32],
        'bind': '' if permanent else str(source.get('bind', ''))[:40],
        'actions': actions,
        'activation': 'toggle' if permanent else activation,
        'auto_start': permanent,
        'mode': 'aggressive',
        'skip_active': True if permanent else bool(source.get('skip_active', True)),
        'threshold': (0 if permanent else
                      max(0, min(300, int(source.get('threshold', 20))))),
        'safe_gap_ms': max(801, min(10000, int(source.get('safe_gap_ms', 801)))),
        'burst_center_ms': center,
        'burst_side_count': side_count,
        'burst_step_ms': step,
        # Keep derived legacy values readable by older saved configurations.
        'burst_start_ms': max(0, center - side_count * step),
        'burst_count': side_count * 2 + 1,
    }


class _DispatchGuard:
    """One run only. Re-evaluate priority after the final scheduled wait."""
    def __init__(self, controller):
        self.controller = controller
        self.cancel = controller.cancel

    def is_set(self):
        c = self.controller
        with c.keeper.lock:
            return (self.cancel.is_set() or self.cancel is not c.cancel
                    or c._yield_to_priority())


class GroupController:
    # Active time and personal cooldown (seconds) for the two -15% boosts.
    RELOAD_ITEMS = {52: (60, 300), 62: (30, 900)}
    RESPONSE_TIMEOUT_S = 1.2
    MAX_RESPONSE_RETRIES = 10
    RESPONSE_RETRY_WINDOW_S = 15.0

    def __init__(self, keeper):
        self.keeper = keeper
        self.groups = []
        self.inventory = {}
        self.catalog_revision = 0
        self.unknown_retry_at = {}
        self.repeat_blocked_until = {}
        self.orders = {}
        self.buffs = {}
        self._reload_buffs = set()
        self._reload_fallback = 0.0
        self.selected = None
        self.target_valid = False
        self.busy = False
        self.busy_name = ''
        self.active_group_index = None
        self.armed_indices = set()
        self.one_shot_indices = set()
        self._yielded = False
        self._released_at = None
        self.repeat_sender = None
        self.last_cycle_finished = 0.0
        self.cancel = threading.Event()
        self.response_signal = threading.Event()
        self.repeat_signal = threading.Event()
        self.confirmed = set()
        self.rejected = {}
        self.response_mono = {}
        self.last_action = None
        self.last_sent_mono = 0.0
        self.current_key = None
        self.attempts = []
        self.accepted_send_mono = None
        # Accepted requests outside the currently executing group (manual
        # clicks, another armed group or another bot subsystem) still start
        # the same server-wide 801 ms gate and the accepted order's own
        # cooldown. Keep their exact outgoing packet time as a shared anchor.
        self.external_sends = {}
        self.accepted_send_by_key = {}
        self.accepted_global_send_mono = None
        self.item_global_until = 0.0
        self.item_accepted_mono = None
        self.item_global_ms = None
        self.item_global_seen = 0.0
        self.mapping_uncertain = False
        self.send_overheads = []
        self.server_global_until = 0.0
        self.last_global_ms = None
        self.last_global_seen_mono = 0.0
        self.fast_poll_until = 0.0
        self.load()
        repeat = threading.Thread(target=self._repeat_loop, daemon=True)
        self._workers = {repeat}
        repeat.start()

    @property
    def armed_index(self):
        return min(self.armed_indices) if self.armed_indices else None

    def load(self):
        try:
            rows = json.loads(CONFIG.read_text(encoding='utf-8'))
            self.groups = [validate_group(row) for row in rows.get('groups', [])[:30]]
        except (OSError, ValueError, TypeError):
            self.groups = []

    def save(self):
        data = json.dumps({'version': 1, 'groups': self.groups}, ensure_ascii=False, indent=2)
        tmp = CONFIG.with_suffix('.tmp')
        tmp.write_text(data, encoding='utf-8')
        os.replace(tmp, CONFIG)

    def move(self, old, new):
        with self.keeper.lock:
            if not (0 <= old < len(self.groups) and 0 <= new < len(self.groups)):
                return False
            if old == new:
                return True
            row = self.groups.pop(old)
            self.groups.insert(new, row)
            def relocated(index):
                if index == old:
                    return new
                if old < index <= new:
                    return index - 1
                if new <= index < old:
                    return index + 1
                return index
            self.armed_indices = {relocated(i) for i in self.armed_indices}
            self.one_shot_indices = {relocated(i) for i in self.one_shot_indices}
            if self.active_group_index is not None:
                self.active_group_index = relocated(self.active_group_index)
            self.save()
            return True

    def reset(self):
        self.inventory.clear()
        self.unknown_retry_at.clear()
        self.repeat_blocked_until.clear()
        self.orders.clear()
        self.buffs.clear()
        self._reload_buffs.clear()
        self._reload_fallback = 0.0
        self.selected = None
        self.target_valid = False
        self.confirmed.clear()
        self.rejected.clear()
        self.response_mono.clear()
        self.last_action = None
        self.last_sent_mono = 0.0
        self.current_key = None
        self.attempts = []
        self.accepted_send_mono = None
        self.external_sends.clear()
        self.accepted_send_by_key.clear()
        self.accepted_global_send_mono = None
        self.item_global_until = 0.0
        self.item_accepted_mono = None
        self.item_global_ms = None
        self.item_global_seen = 0.0
        self.mapping_uncertain = False
        self.send_overheads = []
        self.fast_poll_until = 0.0
        self.server_global_until = 0.0
        self.last_global_ms = None
        self.last_global_seen_mono = 0.0
        self.cancel.set()
        self.armed_indices.difference_update(self.one_shot_indices)
        self.one_shot_indices.clear()
        if not self.armed_indices:
            self.repeat_sender = None

    def apply(self, event):
        if event.get('dir') == 'agent':
            detail = event.get('detail', '')
            if any(f'"kind": "{kind}"' in detail for kind in ('socket', 'socket_closed', 'login_seen')):
                self.reset()
            return
        now = event.get('time', time.time())
        changes = observations(event, ITEM_IDS)
        if changes and self.armed_indices:
            self.repeat_signal.set()
        for kind, data in changes:
            if kind in ('orders', 'inventory_snapshot', 'item_info', 'item_amount'):
                self.catalog_revision += 1
            if kind == 'inventory_snapshot':
                for ident, old in self.inventory.items():
                    if ident not in data:
                        old['qty'] = 0
                continue
            if kind == 'orders':
                safety = 0.001 if getattr(self.keeper, 'response_driven', False) else 0.0
                self.orders = {row['id']: {**row, 'cooldown_until':
                               now + row['current_cd'] / 1000 + (safety if row['current_cd'] else 0)}
                               for row in data}
                continue
            ident = data.get('id')
            if kind == 'item_info':
                old = self.inventory.get(ident, {})
                self.inventory[ident] = {**old, 'qty': data['qty'], 'cooldown_ms': data['cooldown']}
                self.unknown_retry_at.pop(ident, None)
            elif kind == 'item_amount':
                old = self.inventory.setdefault(ident, {})
                if old.get('qty') is not None and data['value'] < old['qty']:
                    if ident in self.RELOAD_ITEMS and not self.reload_remaining(ident, now):
                        self._reload_fallback = now + self.RELOAD_ITEMS[ident][0]
                    self.confirmed.add(('item', ident))
                    self._match_response(('item', ident), True)
                    if old.get('cooldown_ms'):
                        old['cooldown_until'] = self._send_based_cooldown(
                            ('item', ident), old['cooldown_ms'], now)
                old['qty'] = data['value']
            elif kind == 'item_cooldown':
                if ident in self.RELOAD_ITEMS and not self.reload_remaining(ident, now):
                    duration, cooldown = self.RELOAD_ITEMS[ident]
                    remaining = data['value'] / 1000
                    if cooldown-duration < remaining <= cooldown:
                        self._reload_fallback = now + duration - (cooldown-remaining)
                safety = 0.001 if getattr(self.keeper, 'response_driven', False) else 0.0
                self.inventory.setdefault(ident, {})['cooldown_until'] = (
                    now + data['value'] / 1000 + safety)
            elif kind == 'order_result':
                key = ('order', ident)
                self.response_mono[key] = time.monotonic()
                if data['status'] == 0:
                    self.repeat_blocked_until.pop(key, None)
                    self.confirmed.add(key)
                    matched = self._match_response(key, True)
                    if matched is None:
                        matched = self._match_external_response(key)
                    if matched is not None:
                        self._record_accepted_send(key, matched)
                    order = self.orders.get(ident)
                    if order:
                        # The server may send the individual update before the result.
                        duration = order.get('cooldown')
                        if (matched is not None and 'remaining_at' in order and
                                self._wall_to_mono(order['remaining_at']) >= matched - .001
                                and now - order['remaining_at'] < 1.2):
                            duration = order['remaining_ms']
                        if duration:
                            order['cooldown_until'] = self._send_based_cooldown(
                                key, duration, now)
                else:
                    self.rejected[key] = data['status']
                    if self._match_response(key, False) is None:
                        self._match_external_response(key)
            elif kind == 'item_result':
                self.response_mono[('item', ident)] = time.monotonic()
                self.rejected[('item', ident)] = data['status']
                self.unknown_retry_at[ident] = now + (30 if data['status'] == 0 else 120)
                self._match_response(('item', ident), False)
            elif kind == 'order_cooldown':
                order = self.orders.setdefault(ident, {})
                order['remaining_ms'] = data['ms']
                order['remaining_at'] = now
                order['cooldown_until'] = now + data['ms'] / 1000
                if data['ms']:
                    order['cooldown_until'] += .001
                    key = ('order', ident)
                    if (self.current_key == key and self.attempts and
                            self.attempts[-1].get('actual_at') is not None and
                            key not in self.rejected and key not in self.confirmed):
                        # A cooldown without a result must block further sends.
                        self.response_signal.set()
                    if key in self.confirmed:
                        order['cooldown_until'] = self._send_based_cooldown(key, data['ms'], now)
            elif kind == 'item_global_cooldown':
                self.item_global_ms = data['ms']
                self.item_global_seen = time.monotonic()
                self.item_global_until = now + data['ms'] / 1000
                self._correct_item_deadline()
            elif kind == 'global_cooldown':
                self.server_global_until = now + data['ms'] / 1000
                self.last_global_ms = data['ms']
                self.last_global_seen_mono = time.monotonic()
                self._correct_global_deadline()
            elif kind in ('buff_add', 'buff_change'):
                state = self.buffs.get(ident, {})
                state['graphics'] = data.get('graphics', state.get('graphics'))
                state['until'] = None if data['duration'] < 0 else now + data['duration']
                self.buffs[ident] = state
                if data.get('reload_boost') or ident in self._reload_buffs:
                    self._reload_buffs.add(ident)
                    self._reload_fallback = 0.0
                if kind == 'buff_add' and self.last_action and now - self.last_action[2] < 3:
                    if self.last_action[0] == 'item':
                        self.inventory.setdefault(self.last_action[1], {})['buff'] = ident
                        self.confirmed.add(('item', self.last_action[1]))
            elif kind == 'buff_remove':
                self.buffs.pop(ident, None)
                if ident in self._reload_buffs:
                    self._reload_buffs.discard(ident)
                    self._reload_fallback = 0.0
            elif kind == 'select':
                self.selected = ident if ident > 0 else None
            elif kind == 'remove_object' and ident == self.selected:
                self.selected = None
            elif kind in ('order_request', 'item_request'):
                key = (('order' if kind == 'order_request' else 'item'), ident)
                source = event.get('source')
                if source in ('bot', 'group') and self.current_key == key:
                    self._match_outgoing(key, now)
                else:
                    self._remember_external_send(key, now)
                    if source == 'client' and self.current_key == key:
                        # The accepted response can no longer be mapped to the
                        # group's own burst, but it can still be mapped to the
                        # separately recorded manual request.
                        self.mapping_uncertain = True

        if self.current_key in self.confirmed or self.current_key in self.rejected:
            self.response_signal.set()

    @staticmethod
    def _wall_to_mono(event_time):
        age = max(0.0, min(3.0, time.time() - event_time))
        return time.monotonic() - age

    def _remember_external_send(self, key, event_time):
        sends = self.external_sends.setdefault(key, [])
        sends.append(self._wall_to_mono(event_time))
        cutoff = time.monotonic() - 3.0
        self.external_sends[key] = [sent for sent in sends if sent >= cutoff][-16:]

    def _match_external_response(self, key):
        sends = self.external_sends.get(key, [])
        cutoff = time.monotonic() - 3.0
        sends = [sent for sent in sends if sent >= cutoff]
        if not sends:
            self.external_sends.pop(key, None)
            return None
        sent = sends.pop(0)
        if sends:
            self.external_sends[key] = sends
        else:
            self.external_sends.pop(key, None)
        return sent

    def _record_accepted_send(self, key, sent_mono):
        # Timers use the socket write, including for manual activations.
        self.accepted_send_by_key[key] = sent_mono
        if key[0] == 'item':
            self.item_accepted_mono = sent_mono
            self._correct_item_deadline()
            return
        self.accepted_global_send_mono = sent_mono
        self._correct_global_deadline()

    def _match_outgoing(self, key, event_time):
        if self.current_key != key:
            return
        for attempt in self.attempts:
            if attempt.get('actual_at') is None:
                overhead = event_time - attempt['wall']
                if 0 <= overhead <= 0.1:
                    attempt['actual_at'] = attempt['at'] + overhead
                    self.send_overheads.append(overhead)
                    self.send_overheads = self.send_overheads[-16:]
                    if attempt['outcome'] is True:
                        self.accepted_send_mono = attempt['actual_at']
                        self._record_accepted_send(key, self.accepted_send_mono)
                else:
                    self.mapping_uncertain = True
                return
        self.mapping_uncertain = True

    def _send_overhead(self):
        return statistics.median(self.send_overheads) if self.send_overheads else 0.0

    def _match_response(self, key, accepted):
        if self.current_key != key or self.mapping_uncertain:
            return None
        for attempt in self.attempts:
            if attempt['outcome'] is None:
                attempt['outcome'] = accepted
                if accepted:
                    self.accepted_send_mono = attempt.get('actual_at') or attempt['at']
                    self._record_accepted_send(key, self.accepted_send_mono)
                    return self.accepted_send_mono
                return attempt.get('actual_at') or attempt['at']
        self.mapping_uncertain = True
        return None

    def _correct_item_deadline(self):
        anchor = self.item_accepted_mono
        if anchor is not None and 0 <= self.item_global_seen - anchor < 1:
            remaining = anchor + self.item_global_ms / 1000 - time.monotonic()
            self.item_global_until = time.time() + max(0.0, remaining)

    def _correct_global_deadline(self):
        anchor = self.accepted_global_send_mono
        if (anchor is None or self.last_global_ms is None or
                not 0 <= self.last_global_seen_mono - anchor < 1):
            return
        # A reply arrives after the accepted request. Using reply time + CD
        # adds network round-trip delay; send time + CD keeps that delay out.
        remaining = anchor + self.last_global_ms / 1000 - time.monotonic()
        self.server_global_until = time.time() + max(0.0, remaining)

    def _send_based_cooldown(self, key, milliseconds, event_at):
        safety = 0.001 if getattr(self.keeper, 'response_driven', False) else 0.0
        accepted = self.accepted_send_by_key.get(key)
        if (accepted is None and self.current_key == key and
                self.accepted_send_mono is not None and
                not self.mapping_uncertain):
            accepted = self.accepted_send_mono
        if accepted is not None:
            elapsed = time.monotonic() - accepted
            if 0 <= elapsed <= 5:
                return event_at + max(0, milliseconds / 1000 + safety - elapsed)
        return event_at + milliseconds / 1000 + safety

    @staticmethod
    def _cooldown_until(action, orders, inventory):
        source = orders if action['type'] == 'order' else inventory
        return source.get(action['id'], {}).get('cooldown_until', 0.0)

    @staticmethod
    def _aggressive_prearm(group):
        half_window = group['burst_side_count'] * group['burst_step_ms'] / 1000
        # The repeat loop wakes every 50 ms. Arm early, then the worker uses a
        # high-resolution wait for the exact first point before the deadline.
        return half_window + 0.12

    def update_target(self, snapshot, entities):
        target = self.selected
        self.target_valid = bool(target and (
            any(n.get('id') == target and (n.get('hp') or 0) > 0 for n in snapshot.get('npcs', [])) or
            any(e.get('uid') == target and e.get('present') for e in entities.get('entities', []))))

    def reload_remaining(self, ident, now):
        if ident not in self.RELOAD_ITEMS:
            return 0.0
        until = self._reload_fallback
        for buff in self._reload_buffs:
            end = self.buffs.get(buff, {}).get('until', 0)
            if end is None:
                return float('inf')
            until = max(until, end)
        return max(0.0, until-now)

    def _active_remaining(self, action, now):
        buff = (ORDER_TO_BUFF.get(action['id']) if action['type'] == 'order' else
                self.inventory.get(action['id'], {}).get('buff', ITEM_TO_BUFF.get(action['id'])))
        state = self.buffs.get(buff)
        if not state:
            return 0
        if action['type'] == 'item' and action['id'] in ITEM_GRAPHICS:
            if state.get('graphics') != ITEM_GRAPHICS[action['id']]:
                return 0
        until = state['until']
        return float('inf') if until is None else max(0, until - now)

    def _availability(self, action, group, now):
        if action['type'] == 'item' and self.reload_remaining(action['id'], now):
            return 'skip:уже действует ускорение перезарядки'
        if group['skip_active'] and self._active_remaining(action, now) > group['threshold']:
            return 'skip'
        if action['type'] == 'order':
            state = self.orders.get(action['id'])
            if not state and not self.keeper.seen_login:
                return 'Жду подтверждение входа'
            if state and state.get('unlocked') is False:
                return 'skip:приказ не открыт'
            deadline = state.get('cooldown_until', 0) if state else 0
            prearm = (0 if getattr(self.keeper, 'response_driven', False)
                      else self._aggressive_prearm(group))
            ready_at = deadline - prearm
            if state and now < ready_at:
                return 'skip:перезарядка приказа'
            if action['id'] in ORDER_NEEDS_TARGET and not self.target_valid:
                return 'skip:нет выбранной цели'
        else:
            state = self.inventory.get(action['id'])
            if not state or state.get('qty') is None:
                if now < self.unknown_retry_at.get(action['id'], 0):
                    return 'skip:жду данных о предмете'
                return 'ready' if self.keeper.seen_login else 'Жду инвентарь'
            if state['qty'] <= 0:
                return 'skip:предмет закончился'
            deadline = state.get('cooldown_until', 0)
            prearm = (0 if getattr(self.keeper, 'response_driven', False)
                      else self._aggressive_prearm(group))
            ready_at = deadline - prearm
            if now < ready_at:
                return 'skip:перезарядка предмета'
            if 'ракет' in ITEM_NAMES[action['id']].lower() and not self.target_valid:
                return 'skip:нет выбранной цели'
        return 'ready'

    def dispatch_guard(self):
        return _DispatchGuard(self)

    def _first_ready(self, armed):
        """Under keeper.lock, list position is priority. Never queue a turn."""
        return next((i for i in sorted(armed) if self._repeat_ready(i)), None)

    def _pick_armed(self):
        index = self._first_ready(self.armed_indices)
        # A single run with no usable actions must still finish and disarm.
        if index is None:
            return min(self.one_shot_indices & self.armed_indices, default=None)
        return index

    def _yield_to_priority(self):
        """Only between actions. The next pass starts from the first row."""
        index = self.active_group_index
        if index is not None and index in self.armed_indices and not self._yielded:
            self._yielded = self._first_ready(
                i for i in self.armed_indices if i < index) is not None
        return self._yielded

    def trigger(self, index, send, *, require_armed=False):
        with self.keeper.lock:
            if not self.keeper.running or self.busy or not 0 <= index < len(self.groups):
                return False
            if require_armed and index not in self.armed_indices:
                return False
            if require_armed:
                # A higher priority press may have arrived after the wake-up.
                index = self._pick_armed()
                if index is None:
                    return False
            self._yielded = False
            self._released_at = None
            self.current_key = None
            self.attempts = []
            # A queued operation retains the cancellation of its original run.
            self.cancel = threading.Event()
            self.busy = True
            self.active_group_index = index
            reference = self.groups[index]
            group = validate_group(reference)
            one_shot = index in self.one_shot_indices
            self.busy_name = group['name']
            self.keeper.note('Группа ' + group['name'] + ': старт')
            # Register and start under the same lock used by stop(), so a
            # closing owner cannot miss a worker between creation and start.
            self._workers = {worker for worker in self._workers if worker.is_alive()}
            worker = threading.Thread(target=self._run,
                                      args=(group, send, one_shot, reference),
                                      daemon=True)
            worker.start()
            self._workers.add(worker)
        return True

    def join_workers(self):
        """Only after the keeper has stopped. Called off the asyncio loop."""
        with self.keeper.lock:
            workers = tuple(self._workers)
        for worker in workers:
            worker.join()

    def stop(self):
        with self.keeper.lock:
            self.armed_indices.clear()
            self.one_shot_indices.clear()
            self.repeat_sender = None
            self._released_at = None
            self.cancel.set()
            self.repeat_signal.set()
            self.response_signal.set()

    def arm(self, index, send):
        with self.keeper.lock:
            if not 0 <= index < len(self.groups) or not self.groups[index]['actions']:
                return False
            self.armed_indices.add(index)
            if self.groups[index].get('activation', 'toggle') == 'single':
                self.one_shot_indices.add(index)
            self.repeat_sender = send
            self.repeat_signal.set()
            self.keeper.note(f'Группа {index + 1}: включена')
            return True

    def disarm(self, index=None):
        with self.keeper.lock:
            if not self.armed_indices or (index is not None and index not in self.armed_indices):
                return False
            removed = set(self.armed_indices) if index is None else {index}
            self.armed_indices.difference_update(removed)
            self.one_shot_indices.difference_update(removed)
            if not self.armed_indices:
                self.repeat_sender = None
            if self.active_group_index in removed:
                # A release invalidates queued writes immediately. A write
                # already committed may still start the shared cooldown.
                if self.attempts and getattr(self.keeper, 'precise_server_schedule', False):
                    self._released_at = self.attempts[-1].get('actual_at')
                self.cancel.set()
                self.response_signal.set()
            self.repeat_signal.set()
            for old in sorted(removed):
                self.keeper.note(f'Группа {old + 1}: выключена')
            return True

    def _repeat_ready(self, index):
        if not 0 <= index < len(self.groups):
            return False
        group = validate_group(self.groups[index])
        now = time.time()
        for action in group['actions']:
            location_ready = (self.keeper.connected and self.keeper.seen_login and
                              ((self.keeper.ready and self.keeper.in_harbor is False) or
                               (action['type'] == 'item' and self.keeper.in_harbor is True)))
            key = (action['type'], action['id'])
            if self.repeat_blocked_until.get(key, 0) > time.monotonic():
                continue
            if location_ready and self._availability(action, group, now) == 'ready':
                return True
        return False

    def _next_wake(self, armed):
        """Wake at the first timed state change, or on an incoming event."""
        if not getattr(self.keeper, 'precise_server_schedule', False):
            return .05
        if self.busy or not armed:
            return None
        now = time.time()
        waits = []
        for index in armed:
            group = self.groups[index]
            for action in group['actions']:
                key = (action['type'], action['id'])
                blocked = self.repeat_blocked_until.get(key, 0) - time.monotonic()
                if blocked > 0:
                    waits.append(blocked)
                deadline = self._cooldown_until(action, self.orders, self.inventory)
                if deadline > now:
                    waits.append(deadline - now)
                if group['skip_active']:
                    delay = self._active_remaining(action, now) - group['threshold']
                    if 0 < delay < float('inf'):
                        waits.append(delay)
                if action['type'] == 'item':
                    remaining = self.reload_remaining(action['id'], now)
                    if 0 < remaining < float('inf'):
                        waits.append(remaining)
                    retry = self.unknown_retry_at.get(action['id'], 0)
                    if retry > now:
                        waits.append(retry - now)
        return max(.001, min(waits, default=1.0))

    def _repeat_loop(self):
        while self.keeper.running:
            with self.keeper.lock:
                self.repeat_signal.clear()
                if not self.keeper.running:
                    return
                armed = sorted(self.armed_indices)
                index = None if self.busy else self._pick_armed()
                sender = self.repeat_sender
                ready = (index is not None and sender is not None and
                         self.keeper.enabled and not self.busy)
                if ready:
                    same = self.groups[index] is getattr(self, '_last_run_reference', None)
                    wait = max(0, self.last_cycle_finished + .05 - time.monotonic()) if same else 0
                else:
                    wait = self._next_wake(armed)
            if ready and not wait:
                self.trigger(index, sender, require_armed=True)
                continue
            self.repeat_signal.wait(wait)

    def _terminal_rejection(self, key):
        code = self.rejected.get(key)
        return key not in self.confirmed and code is not None and not ((key[0] == 'order' and code == 17) or
                                         (key[0] == 'item' and code == 0))

    def _sleep_until(self, deadline, reject_key=None, *, check_priority=False):
        while not self.cancel.is_set():
            if (check_priority and self.active_group_index and len(self.armed_indices) > 1
                    and deadline - time.monotonic() > .003):
                with self.keeper.lock:
                    if self._yield_to_priority():
                        return False
            if reject_key:
                with self.keeper.lock:
                    if self._terminal_rejection(reject_key):
                        return 'rejected'
            left = deadline - time.monotonic()
            if left <= 0:
                return True
            if left > 0.003:
                self.cancel.wait(min(left - 0.002, 0.008))
            # The last 2-3 ms are a short spin. Windows' ordinary waits can
            # otherwise coalesce several configured 10 ms attempts.
        return False

    def _send(self, action, send, send_at_mono=None):
        kind, ident = action['type'], action['id']
        message = ({'id': 1579, 'hex': ident.to_bytes(4, 'big').hex()} if kind == 'order'
                   else {'id': 1130, 'hex': ident.to_bytes(2, 'big').hex()})
        with self.keeper.lock:
            if self.cancel.is_set() or (kind, ident) in self.confirmed:  # no stale retries
                return False
            now = time.time()
            previous = self.last_action
            self.last_action = (kind, ident, now)
            self.keeper.last_send_at = now
            self.fast_poll_until = time.monotonic() + 0.35
            self.last_sent_mono = time.monotonic()
            unknown = kind == 'item' and self.inventory.get(ident, {}).get('qty') is None
            if unknown:
                # Until the client supplies inventory or an explicit reply,
                # avoid a rapid repeat loop against an unknown item.
                self.unknown_retry_at[ident] = now + 60
            if self.current_key == (kind, ident):
                self.attempts.append({'at': self.last_sent_mono,
                                      'wall': now, 'actual_at': None, 'outcome': None})
        request = {'messages': [message]}
        if send_at_mono is not None:
            request['send_at_mono'] = float(send_at_mono)
        result = send('/send', request)
        if not result.get('ok'):
            with self.keeper.lock:
                if result.get('error') == 'cancelled':
                    if self.last_action == (kind, ident, now):
                        self.last_action = previous
                    if self.attempts and self.attempts[-1]['wall'] == now:
                        self.attempts.pop()
                    if unknown and self.unknown_retry_at.get(ident) == now + 60:
                        self.unknown_retry_at.pop(ident, None)
                    return False
                self.mapping_uncertain = True
            raise RuntimeError(result.get('error', 'Запрос не принят'))
        return True

    def _wait_for_response(self, key, timeout=None, *, interval_ms=801):
        """Wait for the game result belonging to the single current request."""
        deadline = time.monotonic() + (
            self.RESPONSE_TIMEOUT_S if timeout is None else max(0.0, timeout))
        while True:
            with self.keeper.lock:
                if self.cancel.is_set():
                    if (self._released_at is None or not self.keeper.running or
                            key in self.confirmed or key in self.rejected):
                        return 'cancelled', None
                    deadline = min(deadline, self._released_at + interval_ms / 1000)
                if key in self.confirmed:
                    return 'accepted', 0
                if key in self.rejected:
                    return 'rejected', self.rejected[key]
                self.response_signal.clear()
            left = deadline - time.monotonic()
            if left <= 0:
                return ('cancelled' if self.cancel.is_set() else 'timeout'), None
            self.response_signal.wait(min(0.05, left))

    def _response_inferred(self, action, group):
        """Use authoritative effect/cooldown state after a missing result."""
        with self.keeper.lock:
            key = (action['type'], action['id'])
            if key in self.confirmed:
                return True
            state = self._availability(action, group, time.time())
            return state == 'skip' or state.startswith('skip:перезарядка')

    def _response_driven_deadline(self, action, group):
        """Return a monotonic deadline for both global and personal cooldowns."""
        with self.keeper.lock:
            now_wall = time.time()
            now_mono = time.monotonic()
            personal_wall = self._cooldown_until(
                action, self.orders, self.inventory)
            server_wall = self.server_global_until
            # Keep raw domain deadlines separate, but a successful activation
            # anchors the configured inter-group interval for either type.
            accepted = max((t for t in (self.accepted_global_send_mono,
                                        self.item_accepted_mono) if t is not None),
                           default=None)
            if action['type'] == 'item':
                server_wall = self.item_global_until
            interval = group['burst_center_ms'] / 1000
        deadline = now_mono
        if accepted is not None:
            deadline = max(deadline, accepted + interval)
        deadline = max(deadline, now_mono + max(0.0, personal_wall - now_wall))
        deadline = max(deadline, now_mono + max(0.0, server_wall - now_wall))
        return deadline

    def _run_response_driven(self, group, send):
        """Send one request, wait for its result, and anchor the next to success."""
        for action in group['actions']:
            kind, ident = action['type'], action['id']
            key = (kind, ident)
            label = action_name(action)
            if self.repeat_blocked_until.get(key, 0) > time.monotonic():
                continue
            retrying = False
            retry_count = 0
            response_started = time.monotonic()
            while not self.cancel.is_set():
                with self.keeper.lock:
                    if self._yield_to_priority():
                        return
                    now = time.time()
                    ready = (self.keeper.connected and self.keeper.seen_login and
                             ((self.keeper.ready and self.keeper.in_harbor is False) or
                              (kind == 'item' and self.keeper.in_harbor is True)))
                    state = (self._availability(action, group, now) if ready else
                             'skip:приказ недоступен в гавани'
                             if self.keeper.connected and self.keeper.in_harbor is True and
                             kind == 'order' else 'Жду игру на карте')
                if state == 'skip':
                    with self.keeper.lock:
                        self.keeper.note(label + ': уже действует')
                    break
                if state.startswith('skip:перезарядка'):
                    if not retrying:
                        with self.keeper.lock:
                            self.keeper.note(label + ': ' + state.removeprefix('skip:'))
                        break
                elif state.startswith('skip:'):
                    with self.keeper.lock:
                        self.keeper.note(label + ': ' + state.removeprefix('skip:'))
                    break
                elif state != 'ready':
                    self.cancel.wait(0.05)
                    continue

                deadline = self._response_driven_deadline(action, group)
                precise = bool(getattr(
                    self.keeper, 'precise_server_schedule', False))
                # On the VPS, submit the request shortly before its deadline.
                # The event loop performs the actual socket write at the
                # absolute monotonic timestamp, avoiding cross-thread latency
                # after the 801 ms timer has already expired.
                prepare_at = max(
                    time.monotonic(), deadline - 0.010) if precise else deadline
                if not self._sleep_until(prepare_at, check_priority=True):
                    return
                # Cooldown or effect state can change while waiting.
                with self.keeper.lock:
                    now = time.time()
                    state = self._availability(action, group, now)
                if state == 'skip':
                    with self.keeper.lock:
                        self.keeper.note(label + ': уже действует')
                    break
                if state != 'ready':
                    if state.startswith('skip:перезарядка') and retrying:
                        # Recheck at the actual deadline, not at the preparation time.
                        if not self._sleep_until(deadline):
                            return
                        continue
                    if state.startswith('skip:'):
                        break
                    continue

                with self.keeper.lock:
                    if self._yield_to_priority():
                        return
                    self.current_key = key
                    self.attempts = []
                    self.accepted_send_mono = None
                    self.mapping_uncertain = False
                    self.confirmed.discard(key)
                    self.rejected.pop(key, None)
                    self.response_mono.pop(key, None)
                if not self._send(
                        action, send, deadline if precise else None):
                    if self._yielded:
                        return
                    break
                result, code = self._wait_for_response(
                    key, interval_ms=group['burst_center_ms'])
                if result == 'cancelled':
                    return
                with self.keeper.lock:
                    attempt = self.attempts[-1] if self.attempts else {}
                    sent_at = attempt.get('actual_at') or attempt.get('at')
                    response_at = self.response_mono.get(key)
                    response_ms = (round((response_at - sent_at) * 1000, 3)
                                   if sent_at is not None and response_at is not None else None)
                if result == 'accepted':
                    with self.keeper.lock:
                        self.keeper.note(
                            f'{label}: принят' +
                            (f' после {retry_count} повторов'
                             if retry_count else '') +
                            (f', ответ {response_ms} мс' if response_ms is not None else ''))
                    break
                if result == 'timeout' and self._response_inferred(action, group):
                    with self.keeper.lock:
                        self.keeper.note(
                            f'{label}: принят, подтвержден состоянием' +
                            (f' после {retry_count} повторов'
                             if retry_count else ''))
                    break
                if result == 'rejected':
                    with self.keeper.lock:
                        terminal = self._terminal_rejection(key)
                    if terminal:
                        with self.keeper.lock:
                            # Do not let a toggle turn a terminal refusal into a hot loop.
                            self.repeat_blocked_until[key] = time.monotonic() + 10
                            self.keeper.note(
                                f'{label}: отклонен сервером, код {code}')
                        break
                with self.keeper.lock:
                    self.rejected.pop(key, None)
                retry_count += 1
                retrying = True
                if (retry_count >= self.MAX_RESPONSE_RETRIES or
                        time.monotonic() - response_started >=
                        self.RESPONSE_RETRY_WINDOW_S):
                    with self.keeper.lock:
                        self.keeper.note(
                            f'{label}: нет подтверждения после '
                            f'{retry_count} попыток')
                    break
                # A retryable rejection has not started either cooldown.
                # Yield only to the event loop/thread scheduler, then retry.
                self.cancel.wait(0.001)

    def _run(self, group, send, one_shot=False, reference=None):
        high_res_timer = False
        try:
            if os.name == 'nt':
                high_res_timer = ctypes.windll.winmm.timeBeginPeriod(1) == 0
            catch_up = getattr(self.keeper, 'catch_up', None)
            if catch_up is not None and group['activation'] != 'hold':
                catch_up()
            if getattr(self.keeper, 'response_driven', False):
                self._run_response_driven(group, send)
                with self.keeper.lock:
                    self.keeper.note('Группа ' + group['name'] +
                                     (': отменена' if self.cancel.is_set()
                                      else ': уступила приоритет' if self._yielded
                                      else ': отправка завершена'))
                return
            # A new repeat cycle is gated by the server's reported global
            # cooldown below. Reusing the last attempted send here also gated
            # cooldown rejections, adding an unnecessary full 790 ms before
            # the retry even though the rejected request started no cooldown.
            previous = 0.0
            previous_key = None
            for action in group['actions']:
                kind, ident = action['type'], action['id']
                key = (kind, ident)
                label = action_name(action)
                with self.keeper.lock:
                    self.confirmed.discard(key)
                    self.rejected.pop(key, None)
                while not self.cancel.is_set():
                    with self.keeper.lock:
                        now = time.time()
                        ready = (self.keeper.connected and self.keeper.seen_login and
                                 ((self.keeper.ready and self.keeper.in_harbor is False) or
                                  (action['type'] == 'item' and self.keeper.in_harbor is True)))
                        if ready:
                            state = self._availability(action, group, now)
                        elif (self.keeper.connected and self.keeper.in_harbor is True and
                              action['type'] == 'order'):
                            state = 'skip:приказ недоступен в гавани'
                        else:
                            state = 'Жду игру на карте'
                        if previous_key and self._terminal_rejection(previous_key):
                            previous = 0.0
                            previous_key = None
                    if state == 'skip' or state.startswith('skip:'):
                        with self.keeper.lock:
                            self.keeper.note(label + ': ' + ('уже действует' if state == 'skip'
                                                             else state.removeprefix('skip:')))
                        break
                    if one_shot and state != 'ready':
                        with self.keeper.lock:
                            self.keeper.note(label + ': пропущен, ' + state)
                        break
                    if state == 'ready':
                        side_count = group['burst_side_count']
                        count = side_count * 2 + 1
                        half_window = side_count * group['burst_step_ms'] / 1000
                        if previous:
                            center_gap = group['burst_center_ms'] / 1000
                            while not self.cancel.is_set():
                                with self.keeper.lock:
                                    cooldown_rejected = (previous_key and
                                                         previous_key not in self.confirmed and
                                                         self.rejected.get(previous_key) == 17)
                                    if previous_key and self._terminal_rejection(previous_key):
                                        previous = 0.0
                                        previous_key = None
                                    elif (previous_key == self.current_key and
                                          self.accepted_send_mono is not None and
                                          not self.mapping_uncertain):
                                        previous = self.accepted_send_mono
                                    elif previous_key == self.current_key and self.attempts:
                                        previous = (self.attempts[-1].get('actual_at') or
                                                    self.attempts[-1]['at'])
                                    overhead = self._send_overhead()
                                if cooldown_rejected:
                                    # Status 17 means the previous request arrived a little
                                    # before the real server boundary. End this pass so the
                                    # repeat loop retries the same highest-priority order on
                                    # its next 50 ms tick instead of delaying all later orders.
                                    return
                                start_at = previous + center_gap - half_window - overhead
                                if not previous or time.monotonic() >= start_at:
                                    break
                                self.cancel.wait(min(0.02, start_at - time.monotonic()))
                            if self.cancel.is_set():
                                return
                            if not previous:
                                continue
                        with self.keeper.lock:
                            server_until = self.server_global_until
                            action_until = self._cooldown_until(
                                action, self.orders, self.inventory)
                            overhead = self._send_overhead()
                        deadline = max(server_until, action_until)
                        wait_seconds = deadline - time.time()
                        wait_seconds -= half_window
                        wait_seconds -= overhead
                        if wait_seconds > 0:
                            if not self._sleep_until(time.monotonic() + wait_seconds):
                                return
                            continue
                        with self.keeper.lock:
                            self.current_key = key
                            self.attempts = []
                            self.accepted_send_mono = None
                            self.mapping_uncertain = False
                        burst_base = time.monotonic()
                        sent_count = 0
                        first_attempt = None
                        last_attempt = None
                        for attempt in range(count):
                            if attempt:
                                outcome = self._sleep_until(
                                    max(burst_base + attempt * group['burst_step_ms'] / 1000,
                                        last_attempt + group['burst_step_ms'] / 1000), key)
                                if outcome == 'rejected':
                                    break
                                if not outcome:
                                    return
                            with self.keeper.lock:
                                if key in self.confirmed or self._terminal_rejection(key):
                                    break
                            if not self._send(action, send):
                                break
                            if first_attempt is None:
                                first_attempt = self.last_sent_mono
                            last_attempt = self.last_sent_mono
                            sent_count += 1
                        if last_attempt is not None:
                            previous = last_attempt
                        with self.keeper.lock:
                            self.keeper.note(label + f': отправлено {sent_count} запросов')
                        with self.keeper.lock:
                            rejected = self._terminal_rejection(key)
                        if rejected:
                            previous = 0.0
                            previous_key = None
                        else:
                            previous_key = key
                        break
                    self.cancel.wait(0.1)
            with self.keeper.lock:
                self.keeper.note('Группа ' + group['name'] +
                                 (': отменена' if self.cancel.is_set() else ': отправка завершена'))
        except Exception as exc:
            with self.keeper.lock:
                self.keeper.note('Группа ' + group['name'] + ': ' + str(exc))
        finally:
            if high_res_timer:
                ctypes.windll.winmm.timeEndPeriod(1)
            with self.keeper.lock:
                self.busy = False
                self.busy_name = ''
                self.active_group_index = None
                interrupted = self._yielded or self.cancel.is_set()
                if one_shot and reference is not None and not interrupted:
                    index = next((i for i, row in enumerate(self.groups)
                                  if row is reference), None)
                    if index is not None:
                        self.one_shot_indices.discard(index)
                        self.armed_indices.discard(index)
                    if not self.armed_indices:
                        self.repeat_sender = None
                # The anti-spin delay belongs to the group that just ran.
                # Never borrow it from a different group with a ready action.
                self.last_cycle_finished = 0.0 if interrupted else time.monotonic()
                self._last_run_reference = reference
                self.repeat_signal.set()
                if one_shot and hasattr(self.keeper, 'armed_changed'):
                    self.keeper.armed_changed()
