"""Session-local finisher. All socket writes run under the session's upstream lock."""
import asyncio
import random
import struct
import time
from dataclasses import dataclass

ROCKET_IDS = frozenset((7, 8, 10, 23, 36, 38, 43, 45, 53, 55, 59, 66,
                        68, 69, 71, 74, 82, 89, 90, 91, 93, 99, 107, 108, 112))
ROCKET_RESULT_TIMEOUT = 2.0
ROCKET_TOMBSTONE_SECONDS = 5.0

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
    pending_target: int | None = None
    pending_since: float = 0.0


@dataclass
class RocketAttempt:
    serial: int
    target: int
    rocket_id: int
    threshold: int
    sent_at: float
    quantity_before: int | None
    retries: int = 0
    cannon_confirmed: bool = False
    accepted: bool = False
    awaiting_result: bool = True


class FinisherMixin:
    @property
    def finisher_pending(self):
        return bool(self.rule and self.rule.pending_target is not None)

    @property
    def finisher_unconfirmed(self):
        return getattr(self, '_finisher_unconfirmed_target', None) is not None

    def _ensure_rocket_state(self):
        if not hasattr(self, '_finisher_rocket_serial'):
            self._finisher_rocket_serial = 0
            self._finisher_rocket_attempt = None
            self._finisher_rocket_tombstones = []
            self._finisher_rocket_timer = None
            self._finisher_unconfirmed_target = None

    def _cancel_rocket_timer(self):
        self._ensure_rocket_state()
        timer = self._finisher_rocket_timer
        self._finisher_rocket_timer = None
        if timer is not None:
            timer.cancel()

    def _purge_rocket_tombstones(self, now):
        self._ensure_rocket_state()
        self._finisher_rocket_tombstones = [
            row for row in self._finisher_rocket_tombstones
            if row['until'] > now][-16:]

    def _retire_rocket_attempt(self, reason, now=None):
        self._ensure_rocket_state()
        attempt = self._finisher_rocket_attempt
        if attempt is None:
            return None
        now = time.monotonic() if now is None else now
        self._cancel_rocket_timer()
        self._finisher_rocket_attempt = None
        # Only an unresolved write can still produce a late 1131. Resolved
        # rejection/acceptance attempts must not shadow the next target that
        # happens to use the same rocket.
        if attempt.awaiting_result:
            self._purge_rocket_tombstones(now)
            self._finisher_rocket_tombstones.append({
                'serial': attempt.serial,
                'target': attempt.target,
                'rocket_id': attempt.rocket_id,
                'reason': reason,
                'until': now + ROCKET_TOMBSTONE_SECONDS,
            })
        return attempt

    def _rocket_result_timeout(self, serial):
        self._ensure_rocket_state()
        attempt = self._finisher_rocket_attempt
        if attempt is None or attempt.serial != serial:
            return
        rule = self.rule
        unconfirmed = not attempt.accepted
        if (rule is not None and rule.pending_target == attempt.target and
                not attempt.cannon_confirmed):
            # Release the pending indicator without making another item use.
            # fired_target stays set, so a later HP packet cannot resend it.
            rule.pending_target = None
            rule.pending_since = 0.0
            unconfirmed = True
        if unconfirmed:
            self._finisher_unconfirmed_target = attempt.target
        self._retire_rocket_attempt(
            'accepted_timeout' if attempt.accepted else 'result_timeout')
        self.relay.event(
            'finisher_rocket_timeout', session=self.id, uid=self.uid,
            target=attempt.target, rocket_id=attempt.rocket_id,
            accepted=attempt.accepted, retries=attempt.retries)

    def _schedule_rocket_timeout(self, attempt):
        self._cancel_rocket_timer()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._finisher_rocket_timer = loop.call_later(
            ROCKET_RESULT_TIMEOUT,
            self._rocket_result_timeout, attempt.serial)

    def _rocket_quantity(self, rocket_id):
        groups = getattr(getattr(self, 'automation', None), 'groups', None)
        state = getattr(groups, 'inventory', {}).get(rocket_id, {}) if groups else {}
        quantity = state.get('qty')
        return quantity if type(quantity) is int and quantity >= 0 else None

    def _begin_rocket_attempt(self, rule, target, sent_at):
        self._ensure_rocket_state()
        if self._finisher_rocket_attempt is not None:
            self._retire_rocket_attempt('superseded', sent_at)
        self._finisher_rocket_serial += 1
        attempt = RocketAttempt(
            self._finisher_rocket_serial, target, rule.rocket_id,
            rule.threshold, sent_at, self._rocket_quantity(rule.rocket_id))
        self._finisher_rocket_attempt = attempt
        self._finisher_unconfirmed_target = None
        self._schedule_rocket_timeout(attempt)
        return attempt

    def _accept_rocket_attempt(self, attempt, reason, now):
        if self._finisher_rocket_attempt is not attempt:
            return
        attempt.awaiting_result = False
        attempt.accepted = True
        self.relay.event(
            'finisher_rocket_accepted', session=self.id, uid=self.uid,
            target=attempt.target, rocket_id=attempt.rocket_id,
            reason=reason, retries=attempt.retries)
        if attempt.cannon_confirmed:
            self._retire_rocket_attempt('accepted', now)

    def _consume_rocket_tombstone(self, rocket_id, now):
        self._purge_rocket_tombstones(now)
        for index, row in enumerate(self._finisher_rocket_tombstones):
            if row['rocket_id'] == rocket_id:
                return self._finisher_rocket_tombstones.pop(index)
        return None

    def _retarget_finisher_locked(self, target):
        """Move an armed rule to the current selection without a stale-shot gate."""
        self._cancel_attack_pulse_locked()
        self._retire_rocket_attempt('target_changed')
        self._finisher_unconfirmed_target = None
        rule = self.rule
        if rule is None:
            return
        rule.target = target
        rule.fired_target = None
        rule.pending_target = None
        rule.pending_since = 0.0

    def _expire(self, rule):
        if self.rule is rule and rule.expires is not None:
            if time.monotonic() < rule.expires:
                self.expiry_timer = asyncio.get_running_loop().call_later(
                    rule.expires - time.monotonic(), self._expire, rule)
                return
            self._cancel_attack_pulse_locked()
            self._retire_rocket_attempt('rule_expired')
            self._finisher_unconfirmed_target = None
            self.rule = None
            self.relay.event('expired', session=self.id, uid=self.uid, target=rule.target)

    def confirm_attack(self, target, now):
        rule = self.rule
        if not rule or rule.pending_target != target:
            return
        if rule.expires is not None and now >= rule.expires:
            self._expire(rule)
            return
        self._ensure_rocket_state()
        attempt = self._finisher_rocket_attempt
        if attempt is not None and attempt.target == target:
            attempt.cannon_confirmed = True
        self.finisher_fire_revision += 1
        self.last_finisher_fired_at = time.time()
        self.rule = None
        self._cancel_attack_pulse_locked()
        self._finisher_unconfirmed_target = None
        self.relay.event('finisher_one_shot_completed', session=self.id, uid=self.uid,
                         target=target, fire_revision=self.finisher_fire_revision)
        if attempt is not None and attempt.accepted:
            self._retire_rocket_attempt('accepted', now)

    def _eligible(self, target):
        return (not self.closed and self.in_harbor is False and self.player_hp != 0
                and target != self.uid and self.selected == target
                and target in self.last_hp)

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
            previous = self.rule
            self._cancel_attack_pulse_locked()
            # The proxied game socket is the authoritative source of selection.
            # The control channel's target is only an optional initial hint.
            current_target = self.selected
            self.rule = Rule(current_target, threshold,
                             time.monotonic() + ttl if ttl > 0 else None,
                             order_id, rocket_id, bool(one_shot))
            if previous is not None and previous.target == current_target:
                # Reconfiguring an armed rule must not repeat an action that
                # was already sent for the currently selected target.
                self.rule.fired_target = previous.fired_target
                self.rule.last_fired_at = previous.last_fired_at
                if one_shot and previous.one_shot:
                    self.rule.pending_target = previous.pending_target
                    self.rule.pending_since = previous.pending_since
            if self.expiry_timer:
                self.expiry_timer.cancel()
            if ttl > 0:
                self.expiry_timer = asyncio.get_running_loop().call_later(
                    ttl, self._expire, self.rule)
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
            self._retire_rocket_attempt('cancelled')
            self._finisher_unconfirmed_target = None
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
                    if rule and rule.expires is not None and time.monotonic() >= rule.expires:
                        self._expire(rule)
                        return
                    if (rule is None or rule.target != target or not self._eligible(target) or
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
            self._expire(rule)
            return
        if not self._eligible(target) or rule.pending_target is not None:
            return
        if hp is None or hp <= 0:
            self._cancel_attack_pulse_locked()
            return
        if hp >= rule.threshold:
            self._cancel_attack_pulse_locked()
            rule.fired_target = None
            return
        if rule.fired_target == target:
            if not rule.one_shot and (not self.attack_pulse_task or self.attack_pulse_task.done()):
                self._start_attack_pulse_locked(target)
            return
        if self.up_writer is None or self.last_forwarded_seq is None:
            return
        messages = []
        if rule.order_id is not None:
            messages.append((1579, struct.pack('>i', rule.order_id)))
        # Start the selected cannon/harpoon attack before the one-shot rocket.
        # A lethal rocket can otherwise invalidate the target before the attack
        # command is processed, so no shell appears.
        messages.append((1023, b''))
        if rule.rocket_id is not None:
            messages.append((1130, struct.pack('>h', rule.rocket_id)))
        result = await self._inject_locked(messages, 'finisher')
        if not result.get('ok') or self.rule is not rule:
            return
        sent_mono = float(result.get('write_mono', time.monotonic()))
        rule.fired_target = target
        if rule.rocket_id is not None:
            self._begin_rocket_attempt(rule, target, sent_mono)
        if rule.one_shot:
            rule.pending_target = target
            rule.pending_since = sent_mono
        else:
            rule.last_fired_at = time.time()
            self.finisher_fire_revision += 1
            self.last_finisher_fired_at = rule.last_fired_at
        self.relay.event('attack_sent', session=self.id, uid=self.uid,
                         target=target, hp=hp, threshold=rule.threshold,
                         order_id=rule.order_id, rocket_id=rule.rocket_id,
                         seq=self.last_forwarded_seq)
        if not rule.one_shot:
            self._start_attack_pulse_locked(target)

    async def _retry_rejected_rocket_locked(self, attempt, status, now):
        if self._finisher_rocket_attempt is not attempt or attempt.accepted:
            return False
        # 1131 resolves the preceding 1130. A retry creates exactly one new
        # outstanding write; lack of a later result only clears that wait.
        attempt.awaiting_result = False
        self._cancel_rocket_timer()
        hp = self.last_hp.get(attempt.target)
        if (self.closed or self.in_harbor is not False or
                self.selected != attempt.target or hp is None or hp <= 0 or
                hp >= attempt.threshold):
            self._retire_rocket_attempt('rejected_unavailable', now)
            return False
        result = await self._inject_locked(
            [(1130, struct.pack('>h', attempt.rocket_id))], 'finisher')
        if not result.get('ok'):
            self._retire_rocket_attempt('retry_transport_failed', now)
            self._finisher_unconfirmed_target = attempt.target
            return False
        attempt.retries += 1
        attempt.sent_at = float(result.get('write_mono', now))
        attempt.awaiting_result = True
        quantity = self._rocket_quantity(attempt.rocket_id)
        if quantity is not None:
            attempt.quantity_before = quantity
        self._schedule_rocket_timeout(attempt)
        self.relay.event(
            'finisher_rocket_retried', session=self.id, uid=self.uid,
            target=attempt.target, rocket_id=attempt.rocket_id,
            status=status, retry=attempt.retries)
        return True

    async def observe_finisher_results_locked(self, records, now):
        """Consume only authoritative results for the outstanding rocket."""
        self._ensure_rocket_state()
        attempt = self._finisher_rocket_attempt
        if attempt is not None:
            hp = self.last_hp.get(attempt.target)
            if (self.closed or self.selected != attempt.target or
                    hp is None or hp <= 0):
                self._retire_rocket_attempt('target_unavailable', now)
                attempt = None
        for kind, body in records:
            if kind == 1131 and len(body) == 3:
                rocket_id, status = struct.unpack('>hB', body)
                if rocket_id not in ROCKET_IDS:
                    continue
                stale = self._consume_rocket_tombstone(rocket_id, now)
                if stale is not None:
                    self.relay.event(
                        'finisher_rocket_late_result', session=self.id,
                        uid=self.uid, rocket_id=rocket_id, status=status,
                        old_target=stale['target'], reason=stale['reason'])
                    continue
                attempt = self._finisher_rocket_attempt
                if attempt is None or attempt.rocket_id != rocket_id:
                    continue
                # 1131 is the explicit item refusal message. Status zero is
                # still a refusal in captured traffic; accepted use is proven
                # by 1133 quantity or the matching 1025 impact.
                if attempt.accepted:
                    self.relay.event(
                        'finisher_rocket_late_result', session=self.id,
                        uid=self.uid, rocket_id=rocket_id, status=status,
                        old_target=attempt.target, reason='already_accepted')
                elif attempt.awaiting_result:
                    await self._retry_rejected_rocket_locked(
                        attempt, status, now)
            elif kind == 1133 and len(body) == 6:
                rocket_id, quantity = struct.unpack('>hI', body)
                stale = self._consume_rocket_tombstone(rocket_id, now)
                if stale is not None:
                    self.relay.event(
                        'finisher_rocket_late_quantity', session=self.id,
                        uid=self.uid, rocket_id=rocket_id, quantity=quantity,
                        old_target=stale['target'], reason=stale['reason'])
                    continue
                attempt = self._finisher_rocket_attempt
                if attempt is None or attempt.rocket_id != rocket_id:
                    continue
                if (attempt.quantity_before is None or
                        quantity < attempt.quantity_before):
                    self._accept_rocket_attempt(attempt, 'quantity', now)
            elif kind == 1025 and len(body) == 17:
                source, target, _attack, ammo, _impact, _hp, _flags = (
                    struct.unpack('>IIBhBiB', body))
                attempt = self._finisher_rocket_attempt
                if (attempt is not None and source == self.uid and
                        target == attempt.target and ammo == attempt.rocket_id):
                    self._accept_rocket_attempt(attempt, 'impact', now)

    def close_finisher_state(self):
        self._cancel_attack_pulse_locked()
        self._retire_rocket_attempt('session_closed')
        self._cancel_rocket_timer()
        self._finisher_unconfirmed_target = None
