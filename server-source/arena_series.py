"""Deterministic arena sequence scheduler. All times are monotonic milliseconds."""

from math import isfinite

MIN_GAP_MS = 801
DEFAULT_RESULT_TIMEOUT_MS = 500
PROTECTION_EFFECTS = frozenset((1, 6))
# EffectsProxy.EFFECT_STUN and MINE_FROSTWOLF_STUN on our own ship.
STUN_EFFECTS = frozenset((7, 53))


def _step(kind, ident, delay_ms, guard=False, radius=None, opening="wait"):
    return {"kind": kind, "id": ident, "delay_ms": delay_ms,
            "guard": guard, "radius": radius, "opening": opening}


def new_arena_profile():
    return {
        "schema": 2,
        "gap_ms": MIN_GAP_MS,
        "result_timeout_ms": DEFAULT_RESULT_TIMEOUT_MS,
        "step_retries": 10,
        "reserve": False,
        "counter": False,
        "steps": [
            _step("item", 46, 0, False, None, "skip"),
            _step("item", 59, MIN_GAP_MS, True),
            _step("item", 82, 3000, True),
            _step("item", 119, 3000, True, 110),
        ],
    }


def _migrate(profile):
    """Convert profiles written by builds up to 2026.12.30.18."""
    if type(profile) is not dict:
        raise ValueError("Неверный формат профиля")
    expected = new_arena_profile()
    v2_keys = set(expected) - {"schema"}
    if v2_keys.issubset(profile) and all(
            type(row) is dict for row in profile.get("steps", ())):
        if profile.get("schema") == 2:
            return {key: profile[key] for key in expected}
        # Builds .19-.22 accidentally migrated a disabled legacy series to
        # one row. Restore the documented default once, then schema 2 keeps
        # an intentionally shortened list unchanged.
        migrated = expected
        for key in v2_keys - {"steps"}:
            migrated[key] = profile[key]
        if len(profile["steps"]) > 1:
            migrated["steps"] = profile["steps"]
        return migrated
    if "first" not in profile or "steps" not in profile:
        raise ValueError("Неверный формат профиля")
    old_steps, first = profile.get("steps"), profile.get("first")
    if type(first) is not list or len(first) < 2 or type(old_steps) is not list:
        raise ValueError("Неверный формат профиля")
    gap = max(MIN_GAP_MS, int(profile.get("gap_ms", MIN_GAP_MS)))
    rows = [_step(first[0], first[1], int(profile.get("delay_ms", 0)),
                  False, None, "skip")]
    previous_delay = gap
    radius = int(profile.get("radius", 110))
    for old in old_steps:
        if type(old) is not list or len(old) < 2:
            raise ValueError("Неверный формат профиля")
        kind, ident = old[:2]
        guard = bool(old[3] or old[4]) if len(old) >= 5 else False
        rows.append(_step(kind, ident, previous_delay, guard,
                          radius if (kind, ident) == ("item", 119) else None))
        if len(old) >= 3 and type(old[2]) is int:
            previous_delay = max(gap, old[2])
    return {
        "schema": 2,
        "gap_ms": gap,
        "result_timeout_ms": DEFAULT_RESULT_TIMEOUT_MS,
        "step_retries": int(profile.get("step_retries", profile.get("retries", 0))),
        "reserve": bool(profile.get("reserve", False)),
        "counter": bool(profile.get("counter", False)),
        "steps": rows,
    }


def check_arena_profile(profile, catalog):
    """Migrate, validate and detach an arena profile before it becomes live."""
    profile = _migrate(profile)
    expected = set(new_arena_profile())
    if set(profile) != expected:
        raise ValueError("Неверный формат профиля")
    if profile["schema"] != 2:
        raise ValueError("Неверная версия профиля")
    for key, low, high in (("gap_ms", MIN_GAP_MS, 10000),
                           ("result_timeout_ms", 50, 10000),
                           ("step_retries", 0, 10)):
        value = profile[key]
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{key} · от {low} до {high}")
    if any(type(profile[key]) is not bool for key in ("reserve", "counter")):
        raise ValueError("Некорректный переключатель")
    steps = profile["steps"]
    if type(steps) is not list or not 1 <= len(steps) <= 20:
        raise ValueError("В последовательности должно быть от 1 до 20 действий")
    clean = []
    fields = {"kind", "id", "delay_ms", "guard", "radius", "opening"}
    for index, row in enumerate(steps):
        if type(row) is not dict or set(row) != fields:
            raise ValueError(f"Неверный формат действия · {index + 1}")
        kind, ident = row["kind"], row["id"]
        if kind not in ("item", "order") or type(ident) is not int or (kind, ident) not in catalog:
            raise ValueError(f"Неизвестное действие · {index + 1}")
        delay = row["delay_ms"]
        if type(delay) is not int or not 0 <= delay <= 60000:
            raise ValueError("Задержка действия · от 0 до 60000 мс")
        if index and delay < profile["gap_ms"]:
            delay = profile["gap_ms"]
        guard, radius, opening = row["guard"], row["radius"], row["opening"]
        if type(guard) is not bool or opening not in ("skip", "wait"):
            raise ValueError("Некорректные параметры действия")
        if radius is not None and (type(radius) is not int or not 1 <= radius <= 10000):
            raise ValueError("Радиус · от 1 до 10000")
        clean.append(_step(kind, ident, delay, guard, radius,
                           opening if index == 0 else "wait"))
    return {key: profile[key] for key in expected - {"steps"}} | {"steps": clean}


class ArenaSeries:
    """One run of the user-defined response sequence."""

    def __init__(self, profile, catalog, impact_actions=()):
        self.profile = check_arena_profile(profile, catalog)
        self.rows = [(row["kind"], row["id"], row["delay_ms"], row["guard"],
                      row["radius"], row["opening"])
                     for row in self.profile["steps"]]
        self.impact_actions = frozenset(impact_actions)
        self.serial = 0
        self.stop()

    def stop(self):
        self.target = self.pending = self.deadline = None
        self.index = self.tries = 0
        self.started = self.sent = None
        self.interval = None
        self.waiting = self.counter_done = False
        self.until = None
        self.accepted = False
        self.bypass_global_once = False
        self.shot = None
        self.counter_retry = None
        self.stunned = False
        self.stun_until = None
        self._timed_out = set()

    def begin(self, now, attacker):
        if self.target is not None or not attacker:
            return []
        self.target, self.started = attacker, now
        self.deadline = now + self.rows[0][2]
        return []

    @property
    def current(self):
        return self.rows[self.index] if self.target is not None and self.index < len(self.rows) else None

    def reserved(self, now):
        if self.stunned or not self.profile["reserve"] or self.deadline is None:
            return False
        if self.waiting and self.until is None:
            return False
        if self.pending is not None:
            return self.index + 1 < len(self.rows)
        due = self.until if self.waiting and self.until is not None else self.deadline
        return due - self.profile["gap_ms"] <= now <= due

    def defer(self, due):
        if self.pending is None and self.deadline is not None:
            self.deadline = max(self.deadline, due)

    def update_settings(self, replacement):
        """Retain the in-flight action and the time of its original send."""
        self.profile, self.rows = replacement.profile, replacement.rows
        if self.pending is not None:
            self.deadline = self.sent + self.profile["result_timeout_ms"]
        elif self.current is not None and not self.tries:
            if self.index == 0:
                self.deadline = self.started + self.current[2]
            elif self.interval:
                gap = self.profile["gap_ms"]
                delay = max(gap, self.current[2]) if self.interval == "hit" else gap
                self.deadline = self.sent + delay
        # A guard edit can release a wait without another incoming event.
        self.waiting = False
        self.until = None

    def _next(self, due, interval=None):
        self.interval = interval
        self.pending = None
        self.accepted = False
        self.waiting = False
        self.until = None
        self.index += 1
        self.tries = 0
        if self.index >= len(self.rows):
            self.deadline = None
            if self.shot is None and self.counter_retry is None:
                self.stop()
        else:
            self.deadline = due

    def _counter(self, now, ammo, attempt):
        self.serial += 1
        self.shot = {"event": "counter", "at": now, "target": self.target,
                     "ammo": ammo, "serial": self.serial, "attempt": attempt}
        return self.shot.copy()

    def _maybe_counter(self, now, ammo):
        if not self.profile["counter"] or self.counter_done or ammo is None:
            return []
        self.counter_done = True
        if self.stunned:
            # The opening item can be skipped while our ship is stunned.
            # Retain the independent shot without starting its timeout.
            self.counter_retry = (ammo, 1)
            return []
        return [self._counter(now, ammo, 1)]

    def skip_current(self, now, reason):
        if self.target is None or self.pending is not None:
            return []
        event = {"event": "skip", "at": now, "slot": self.index,
                 "reason": reason, "action": self.current[:2]}
        first = self.index == 0
        actions = [event]
        if first:
            actions.extend(self._maybe_counter(now, True))
        # Create the counter while the attacker is still retained. If the
        # skipped row is the only row, _next keeps the series alive until the
        # counter result arrives instead of building a packet with target None.
        self._next(now)
        return actions

    def resolve_counter(self, now, serial, target, result, *, defer_retry=False):
        shot = self.shot
        if not shot or serial != shot["serial"] or target != self.target:
            return []
        self._timed_out.discard(serial)
        self.shot = None
        if result == "refused" and shot["attempt"] <= self.profile["step_retries"]:
            retry = (shot["ammo"], shot["attempt"] + 1)
            if defer_retry or self.stunned:
                # No serial or timeout until the whole batch has been observed.
                self.counter_retry = retry
                return []
            return [self._counter(now, *retry)]
        if self.deadline is None:
            self.stop()
        return []

    def mark_dispatched(self, serial, target, sent_at):
        """Anchor one pending step to the gateway's actual socket write."""
        if (self.pending != serial or self.target != target or
                type(sent_at) not in (int, float) or not isfinite(sent_at)):
            return False
        self.sent = sent_at
        self.deadline = sent_at + self.profile["result_timeout_ms"]
        return True

    def mark_counter_dispatched(self, serial, target, sent_at):
        """Anchor the parallel counter timeout to its actual socket write."""
        if (not self.shot or self.shot["serial"] != serial or
                self.shot["target"] != target or
                type(sent_at) not in (int, float) or not isfinite(sent_at)):
            return False
        self.shot["at"] = sent_at
        return True

    def resolve(self, now, serial, target, result):
        if self.pending is None or serial != self.pending or target != self.target:
            return False
        if result not in ("hit", "miss", "refused", "active", "timeout"):
            return False
        if result == "active" and self.current[:2] in self.impact_actions:
            self.accepted = True
            return "pending"
        sent = self.sent
        self._timed_out.discard(serial)
        self.pending = None
        self.accepted = False
        if result in ("refused", "timeout"):
            if self.tries <= self.profile["step_retries"]:
                self.deadline = now
                return "retry"
            self._next(now)
            self.bypass_global_once = self.target is not None
            return "skipped" if self.target is not None else "done"
        if result == "miss":
            self._next(sent + self.profile["gap_ms"], "gap")
            return "advanced" if self.target is not None else "done"
        next_delay = (max(self.profile["gap_ms"], self.rows[self.index + 1][2])
                      if self.index + 1 < len(self.rows) else 0)
        self._next(sent + next_delay, "hit")
        return "advanced" if self.target is not None else "done"

    def advance(self, now, *, distance=None, effects=None, ammo=None, available=True,
                ready_at=0, personal_ready_at=0, missing=False, player=True,
                own_effects=(), stun_hint_until=0):
        actions = []
        if not available or self.target is None:
            self.stop()
            return actions
        # A confirmed stun is event-driven. Only a refusal without a matching
        # effect has a bounded grace period for the out-of-order notification.
        confirmed = not STUN_EFFECTS.isdisjoint(own_effects)
        self.stun_until = stun_hint_until if not confirmed and stun_hint_until > now else None
        self.stunned = confirmed or self.stun_until is not None
        if self.counter_retry and not self.stunned:
            retry, self.counter_retry = self.counter_retry, None
            actions.append(self._counter(now, *retry))
        if self.shot and now >= self.shot["at"] + self.profile["result_timeout_ms"]:
            shot = self.shot.copy()
            if shot["serial"] not in self._timed_out:
                self._timed_out.add(shot["serial"])
                actions.append({"event": "counter_timeout", "at": now,
                                "target": shot["target"], "attempt": shot["attempt"],
                                "elapsed_ms": now - shot["at"]})
            if not self.stunned:
                actions.extend(self.resolve_counter(now, shot["serial"], shot["target"], "refused"))
        if self.target is None or self.deadline is None:
            return actions
        if self.pending is not None:
            if now < self.deadline:
                return actions
            serial, target, sent, slot, attempt = self.pending, self.target, self.sent, self.index, self.tries
            # Retain correlation during stun. A late hit can still settle this
            # attempt before it becomes legal to send a retry.
            if serial not in self._timed_out:
                self._timed_out.add(serial)
                actions.append({"event": "timeout", "at": now, "slot": slot,
                                "action": self.current[:2], "serial": serial,
                                "target": target, "attempt": attempt, "sent_at": sent,
                                "elapsed_ms": now - sent,
                                "timeout_ms": self.profile["result_timeout_ms"]})
            if self.stunned and self.accepted:
                return actions
            if self.accepted or personal_ready_at > now + .001 or missing:
                # The impact is unknown. An accepted activation or a known
                # personal cooldown must not generate a second consumption.
                # Preserve the shared window from the actual accepted write.
                due = max(now, sent + self.profile["gap_ms"]) if self.accepted else now
                self._timed_out.discard(serial)
                self.pending = None
                reason = ("personal_cooldown" if personal_ready_at > now + .001
                          else "missing" if missing else "activation_confirmed")
                actions.append({"event": "skip", "at": now, "slot": slot,
                                "reason": reason, "action": self.current[:2]})
                self._next(due, "gap" if self.accepted else None)
            elif not self.stunned:
                self.resolve(now, serial, target, "timeout")
            return actions
        if now < self.deadline:
            return actions

        kind, ident, _delay, guard, radius, opening = self.current
        if missing or personal_ready_at > now + .001:
            return actions + self.skip_current(now, "missing" if missing else "personal_cooldown")
        active = [] if effects is not None else [None]
        if guard and effects is not None:
            for effect in PROTECTION_EFFECTS.intersection(effects):
                end = effects[effect]
                if type(end) not in (int, float) or not isfinite(end):
                    active.append(None)
                elif end > now:
                    active.append(end)
        self.waiting = bool(guard and active)
        self.until = max(active) if self.waiting and None not in active else None
        if self.stunned or self.waiting:
            return actions
        if ready_at > now + .001 and not self.bypass_global_once:
            # Opening policy only decides whether to start the first action.
            # A refusal does not turn its retry into a new opening decision.
            if self.index == 0 and self.tries == 0 and opening == "skip":
                return actions + self.skip_current(now, "global_cooldown")
            self.deadline = max(self.deadline, ready_at)
            return actions
        if radius is not None and (not player or type(distance) not in (int, float)
                                   or not isfinite(distance) or not 0 <= distance <= radius):
            return actions + self.skip_current(now, "radius" if player else "npc")

        self.serial += 1
        self.bypass_global_once = False
        self.pending, self.sent = self.serial, now
        self.deadline = now + self.profile["result_timeout_ms"]
        self.tries += 1
        actions.append({"event": "cast", "at": now, "slot": self.index,
                        "action": (kind, ident), "serial": self.serial,
                        "target": self.target, "attempt": self.tries})
        if self.index == 0:
            actions.extend(self._maybe_counter(now, ammo))
        return actions

    @property
    def wake_at(self):
        deadlines = []
        if self.stun_until is not None:
            deadlines.append(self.stun_until)
        if self.shot and self.shot["serial"] not in self._timed_out:
            deadlines.append(self.shot["at"] + self.profile["result_timeout_ms"])
        if self.pending is not None:
            if self.pending not in self._timed_out:
                deadlines.append(self.deadline)
        elif not self.stunned and self.deadline is not None:
            if not self.waiting:
                deadlines.append(self.deadline)
            elif self.until is not None:
                deadlines.append(max(self.deadline, self.until))
        return min(deadlines, default=None)
