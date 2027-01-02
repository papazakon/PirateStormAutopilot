"""Gold repair state driven by game events and authoritative HP snapshots."""

import json
import time
from collections import deque
from pathlib import Path


def repair_events(event):
    """Find repair acknowledgements in a server frame, including nested ones."""
    if event.get('dir') != 'in':
        return []
    msg_id = event.get('id')
    if msg_id == 1073:
        try:
            payload = bytes.fromhex(event.get('detail', ''))
        except ValueError:
            payload = b''
        return [(1073, payload[0] if payload and payload[0] <= 10 else None)]
    if msg_id == 1072:
        return [(msg_id, None)]
    if msg_id != 0 or ' | ' not in event.get('detail', ''):
        return []
    try:
        raw = bytes.fromhex(event['detail'].rsplit(' | ', 1)[-1])
    except ValueError:
        return []
    found = []
    for pos in range(2, len(raw) - 2):
        if raw[pos:pos + 2] == b'\x04\x30' and pos + 5 <= len(raw):
            interval = int.from_bytes(raw[pos + 3:pos + 5], 'big')
            if raw[pos + 2] in (0, 1) and 100 <= interval <= 10000:
                found.append((1072, None))
        elif raw[pos:pos + 2] == b'\x04\x31' and raw[pos + 2] <= 10:
            found.append((1073, raw[pos + 2]))
    return found


class AutoRepair:
    """Start gold repair quickly and learn only from unambiguous attempts."""

    CALIBRATION_VERSION = 1
    CLEAN_WINDOW = 5.0
    ACTIVE_PROGRESS_TIMEOUT = 2.5

    def __init__(self, calibration_path=None):
        self.calibration_path = (Path(calibration_path)
                                 if calibration_path is not None else None)
        self.manual_quiet_delay = 1.00
        self.quiet_delay = 1.00
        self.response_timeout = 1.20
        self.failure_floor = 0.0
        self.success_samples = deque(maxlen=32)
        self.response_samples = deque(maxlen=32)
        self.network_rtt = 0.0
        self.distance_policy = None
        self.retry_interval_ms = None
        self.shot_delay = None
        self.rejected_at = None
        self._load_calibration()
        self.active = False
        self.pending = False
        self.last_sent = 0.0
        self.last_hp = None
        self.last_hp_gain = 0.0
        self.last_attack = 0.0
        self.last_damage = 0.0
        self.retry_after = 0.0
        self.wait_for_quiet = False
        self.attempts = []
        self.current_attempt = None
        self.last_decision = ''

    def _load_calibration(self):
        if self.calibration_path is None:
            return
        try:
            payload = json.loads(self.calibration_path.read_text(encoding='utf-8'))
            if payload.get('version') != self.CALIBRATION_VERSION:
                return
            self.quiet_delay = max(
                0.0, min(10.0, float(payload.get('quiet_delay_s', 1.00))))
            self.manual_quiet_delay = max(
                0.0, min(10.0, float(payload.get(
                    'manual_quiet_delay_s', 1.00))))
            self.quiet_delay = self.manual_quiet_delay
            self.response_timeout = max(
                0.60, min(3.0, float(payload.get('response_timeout_s', 1.20))))
            # The explicit user setting is authoritative. Older builds could
            # learn a permanent 6+ second floor from an ambiguous rejection.
            self.failure_floor = 0.0
            self.success_samples.extend(
                max(0.0, min(5.0, float(value)))
                for value in payload.get('success_samples_s', [])[-32:])
            self.response_samples.extend(
                max(0.01, min(3.0, float(value)))
                for value in payload.get('response_samples_s', [])[-32:])
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return

    def _save_calibration(self):
        if self.calibration_path is None:
            return
        payload = {
            'version': self.CALIBRATION_VERSION,
            'quiet_delay_s': round(self.quiet_delay, 3),
            'manual_quiet_delay_s': round(self.manual_quiet_delay, 3),
            'response_timeout_s': round(self.response_timeout, 3),
            'failure_floor_s': round(self.failure_floor, 3),
            'success_samples_s': [round(value, 3)
                                  for value in self.success_samples],
            'response_samples_s': [round(value, 3)
                                   for value in self.response_samples],
            'updated_at': time.time(),
        }
        try:
            self.calibration_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.calibration_path.with_suffix('.tmp')
            temporary.write_text(json.dumps(payload, ensure_ascii=False,
                                            indent=2), encoding='utf-8')
            temporary.replace(self.calibration_path)
        except OSError:
            pass

    def set_manual_quiet_delay(self, seconds):
        """Set the user-controlled minimum delay after attack or damage."""
        self.manual_quiet_delay = max(0.0, min(10.0, float(seconds)))
        self.failure_floor = 0.0
        self.quiet_delay = self.manual_quiet_delay
        self._save_calibration()

    def set_network_rtt(self, seconds):
        """Update measured round-trip time used only for incoming damage."""
        self.network_rtt = max(0.0, min(0.50, float(seconds)))

    def reset(self):
        self.rejected_at = None
        if self.distance_policy is not None:
            self.distance_policy.reset()
        self.active = False
        self.pending = False
        self.last_hp = None
        self.last_hp_gain = 0.0
        self.last_attack = 0.0
        self.last_damage = 0.0
        self.retry_after = 0.0
        self.wait_for_quiet = False
        self.attempts.clear()
        self.current_attempt = None
        self.last_decision = 'reset'

    def _mark_combat(self, now):
        for attempt in self.attempts:
            if attempt['sent_at'] <= now <= attempt['sent_at'] + self.CLEAN_WINDOW:
                attempt['combat_after'] = True

    def _begin_attempt(self, now):
        last_combat = max(self.last_attack, self.last_damage)
        quiet_before = (max(0.0, now - last_combat)
                        if last_combat else self.quiet_delay)
        attempt = {
            'sent_at': now,
            'quiet_before': quiet_before,
            'ack_at': None,
            'outcome': None,
            'hp_grew': False,
            'combat_after': False,
        }
        self.attempts.append(attempt)
        self.current_attempt = attempt

    def _record_response(self, now):
        attempt = self.current_attempt
        if attempt is None or now < attempt['sent_at']:
            return
        latency = now - attempt['sent_at']
        if latency <= 3.0:
            self.response_samples.append(latency)
            ordered = sorted(self.response_samples)
            high = ordered[max(0, round((len(ordered) - 1) * 0.9))]
            self.response_timeout = max(0.60, min(3.0, high + 0.30))

    def _finalize_attempts(self, now):
        changed = False
        keep = []
        for attempt in self.attempts:
            if now < attempt['sent_at'] + self.CLEAN_WINDOW:
                keep.append(attempt)
                continue
            if not attempt['combat_after']:
                quiet = attempt['quiet_before']
                if attempt['hp_grew']:
                    self.success_samples.append(quiet)
                    self.failure_floor = 0.0
                    self.quiet_delay = self.manual_quiet_delay
                    changed = True
                elif attempt['outcome'] == 'rejected':
                    # A rejection may be caused by a later combat event or a
                    # delayed response. Retry after the same configured delay
                    # instead of silently increasing the user's setting.
                    self.failure_floor = 0.0
                    self.quiet_delay = self.manual_quiet_delay
                    changed = True
            if attempt is self.current_attempt:
                self.current_attempt = None
        self.attempts = keep
        if changed:
            self._save_calibration()

    def observe(self, event, now=None):
        direction, msg_id = event.get('dir'), event.get('id')
        now = time.monotonic() if now is None else now
        self._finalize_attempts(now)
        if direction == 'agent' and any(
                marker in event.get('detail', '')
                for marker in ('"kind": "socket"', '"kind": "socket_closed"')):
            self.reset()
        if direction == 'out':
            if msg_id == 1023:
                self.last_attack = now
                self._mark_combat(now)
                # Firing can interrupt gold repair without a matching 1073
                # packet.  The next scheduler pass must judge the request
                # from the configured post-shot delay, not from stale state.
                if self.active or self.pending:
                    self.active = False
                    self.pending = False
                    self.wait_for_quiet = True
                    self.rejected_at = None
                    self.retry_after = 0.0
                    self.last_decision = 'interrupted_by_attack'
            elif msg_id == 1070:
                self.rejected_at = None
                if (self.current_attempt is None or
                        abs(self.current_attempt['sent_at'] - now) > 0.05):
                    self._begin_attempt(now)
                self.pending = True
                self.last_sent = now
            elif msg_id == 1071:
                self.active = self.pending = False
        elif direction == 'in':
            for repair_id, reason in repair_events(event):
                # Only a first response to an outstanding start measures
                # latency. A subsequent stop can arrive many seconds later.
                if self.pending and (repair_id == 1072 or reason in (2, 5)):
                    self._record_response(now)
                if repair_id == 1072:
                    if self.active and not self.pending:
                        # Repeated state notifications are not HP progress.
                        continue
                    self.rejected_at = None
                    self.active = True
                    self.pending = False
                    self.wait_for_quiet = False
                    self.last_hp_gain = now
                    if self.current_attempt is not None:
                        self.current_attempt['ack_at'] = now
                        self.current_attempt['outcome'] = 'accepted'
                elif repair_id == 1073:
                    if self.current_attempt and self.current_attempt['outcome'] == 'timeout':
                        self.current_attempt['outcome'] = 'stopped'
                    was_active = self.active
                    rejected = self.pending and not was_active and reason in (2, 5)
                    if self.retry_interval_ms is not None and not was_active and not rejected:
                        # A duplicate stop or an unknown reason cannot authorize a retry.
                        continue
                    self.active = self.pending = False
                    self.wait_for_quiet = reason in (2, 5)
                    policy = self.distance_policy if rejected else None
                    if rejected and self.retry_interval_ms is not None:
                        self.rejected_at = now
                        self.retry_after = 0.0
                    elif was_active and self.retry_interval_ms is not None:
                        self.rejected_at = None
                        self.retry_after = max(now, self.last_sent + self.retry_interval_ms / 1000)
                    elif policy and policy.retry_interval_ms is not None:
                        # Do not retry until rejection, or add a delay to a late reply.
                        self.retry_after = max(now, self.last_sent + policy.retry_interval_ms / 1000)
                    else:
                        self.retry_after = now + (policy.retry_after_reject_ms if policy else 100) / 1000
                    if (self.current_attempt is not None and not was_active and
                            not self.current_attempt['hp_grew'] and reason in (2, 5)):
                        self.current_attempt['outcome'] = 'rejected'

    def retry_slot(self, now):
        """Skip elapsed slots while waiting for an explicit rejection."""
        step = self.retry_interval_ms / 1000
        n = max(1, int((now - self.last_sent) / step))
        deadline = self.last_sent + n * step
        return deadline if deadline >= now else self.last_sent + (n + 1) * step

    def record_health(self, hp, now, source=None):
        if hp is None:
            return
        if hp <= 0:
            self.reset()
            self.last_hp = 0
            return
        if self.last_hp is not None and hp < self.last_hp:
            self.last_damage = now if self.retry_interval_ms is not None else now - self.network_rtt
            if self.distance_policy is not None:
                self.distance_policy.damage(source, now)
            self._mark_combat(self.last_damage)
            # PirateStorm does not consistently emit a repair-stop response
            # when incoming damage interrupts an already accepted repair. Do
            # not remain stuck in active state forever: wait for the configured
            # quiet window, then start repair again.
            if self.active:
                self.active = False
                self.pending = False
                self.wait_for_quiet = True
                self.rejected_at = None
                self.retry_after = 0.0
                self.last_decision = 'interrupted_by_damage'
            elif self.pending:
                # Damage after the start request invalidates that attempt even
                # when the game omits both acknowledgement and stop packets.
                self.pending = False
                self.wait_for_quiet = True
                self.rejected_at = None
                self.retry_after = 0.0
                self.last_decision = 'pending_interrupted_by_damage'
        # A late heal may beat the retry even though the response deadline
        # already elapsed. Limit this evidence to the same uninterrupted
        # attempt, within the retry window plus one scheduler tick.
        attempt = self.current_attempt
        late_gain = (attempt and attempt['outcome'] == 'timeout'
                     and not attempt['combat_after'] and now <= self.retry_after + .25)
        if self.last_hp is not None and hp > self.last_hp and (self.pending or self.active or late_gain):
            self.active = True
            self.pending = False
            self.rejected_at = None
            self.last_hp_gain = now
            if self.current_attempt is not None:
                self.current_attempt['hp_grew'] = True
                self.current_attempt['outcome'] = 'accepted'
        self.last_hp = hp

    def _combat_deadline(self, now):
        shot = self.quiet_delay if self.shot_delay is None else self.shot_delay
        attack = self.last_attack + shot if self.last_attack else 0
        if self.distance_policy is not None and self.distance_policy.hits:
            return max(attack, self.distance_policy.deadline(now))
        damage = self.last_damage + self.quiet_delay if self.last_damage else 0
        deadline = max(attack, damage)
        if self.rejected_at is not None and self.retry_interval_ms is not None:
            return self.retry_slot(max(deadline, self.rejected_at))
        return deadline

    def next_deadline(self, hp, maximum):
        if not hp or (maximum is not None and hp >= maximum):
            return None
        if self.active:
            return self.last_hp_gain + self.ACTIVE_PROGRESS_TIMEOUT
        if self.pending:
            return self.last_sent + self.response_timeout
        return max(self.retry_after, self._combat_deadline(time.monotonic()))

    def next_message(self, snapshot, enabled, connected, ready, now=None):
        now = time.monotonic() if now is None else now
        self._finalize_attempts(now)
        if not (enabled and connected and ready):
            return None
        player = snapshot.get('player') or {}
        hp, maximum = player.get('hp'), player.get('max_hp')
        if (not isinstance(hp, int) or hp < 0 or
                (maximum is not None and
                 (not isinstance(maximum, int) or maximum <= 0))):
            return None
        self.record_health(hp, now)
        if hp == 0 or (maximum is not None and hp > maximum):
            return None
        if maximum is not None and hp == maximum:
            self.wait_for_quiet = False
            if self.active or self.pending:
                self.active = self.pending = False
                self.last_decision = 'full_hp_stop'
                return 1071
            return None
        if self.active:
            if now - self.last_hp_gain < self.ACTIVE_PROGRESS_TIMEOUT:
                return None
            self.active = self.pending = False
            self.retry_after = now + 0.10
            self.last_decision = 'active_without_hp_progress'
            return 1071
        if self.pending and now - self.last_sent < self.response_timeout:
            return None
        if self.pending:
            self.pending = False
            if self.current_attempt is not None:
                self.current_attempt['outcome'] = 'timeout'
            self.rejected_at = now if self.retry_interval_ms is not None else None
            self.retry_after = now + 0.10
            self.last_decision = 'response_timeout'
        if now < self._combat_deadline(now):
            return None
        if now < self.retry_after:
            return None
        self.pending = True
        self.rejected_at = None
        self.last_sent = now
        self.retry_after = now + self.response_timeout
        self._begin_attempt(now)
        self.last_decision = 'start_requested'
        return 1070

    def send_failed(self):
        self.pending = False
        self.retry_after = time.monotonic() + 1.0
        self.last_decision = 'send_failed'
