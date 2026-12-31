"""Session-local finisher. All socket writes run under the session's upstream lock."""
import asyncio
import random
import struct
import time
from dataclasses import dataclass

ROCKET_IDS = frozenset((7, 8, 10, 23, 36, 38, 43, 45, 53, 55, 59, 66,
                        68, 69, 71, 74, 82, 89, 90, 91, 93, 99, 107, 108, 112))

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


class FinisherMixin:
    @property
    def finisher_pending(self):
        return bool(self.rule and self.rule.pending_target is not None)

    @property
    def finisher_unconfirmed(self):
        return False

    def _retarget_finisher_locked(self, target):
        """Move an armed rule to the current selection without a stale-shot gate."""
        self._cancel_attack_pulse_locked()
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
            self.rule = None
            self.relay.event('expired', session=self.id, uid=self.uid, target=rule.target)

    def confirm_attack(self, target, now):
        rule = self.rule
        if not rule or rule.pending_target != target:
            return
        if rule.expires is not None and now >= rule.expires:
            self._expire(rule)
            return
        self.finisher_fire_revision += 1
        self.last_finisher_fired_at = time.time()
        self.rule = None
        self._cancel_attack_pulse_locked()
        self.relay.event('finisher_one_shot_completed', session=self.id, uid=self.uid,
                         target=target, fire_revision=self.finisher_fire_revision)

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
        sent_mono = time.monotonic()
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
        rule.fired_target = target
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
