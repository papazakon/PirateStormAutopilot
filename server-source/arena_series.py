"""Deterministic arena sequence scheduler. All times are monotonic milliseconds."""

from math import isfinite

MIN_GAP_MS = 801
DEFAULT_RESULT_TIMEOUT_MS = 500
PROTECTION_EFFECTS = frozenset((1, 6))
# EffectsProxy.EFFECT_STUN and MINE_FROSTWOLF_STUN on our own ship.
STUN_EFFECTS = frozenset((7, 53))
STUN_ITEMS = {("item", 59): 7, ("item", 82): 7, ("item", 119): 53}


def arena_guild_tag(value):
    """Canonical display tag. Brackets are a client-side decoration."""
    if type(value) is not str:
        raise ValueError("Нужен тег гильдии")
    tag = value.strip()
    if tag.startswith("[") and tag.endswith("]"):
        tag = tag[1:-1].strip()
    if (not tag or not tag.isprintable() or any(c in tag for c in "[]")
            or len(tag.encode('utf8')) > 80):
        raise ValueError("Неверный тег гильдии")
    return tag


def arena_exclusions(values):
    if type(values) is not list:
        raise ValueError("Нужен список тегов")
    tags = {}
    for value in values:
        tag = arena_guild_tag(value)
        tags.setdefault(tag.casefold(), tag)
    if len(tags) > 256:
        raise ValueError("Можно добавить до 256 гильдий")
    return list(tags.values())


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
        if type(row) is not dict or set(row) - {"alternatives"} != fields:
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
        clean.append(_step(kind, ident, delay, guard and (kind, ident) in STUN_ITEMS, radius,
                           opening if index == 0 else "wait"))
        options = row.get("alternatives", [])
        if type(options) is not list or len(options) >= len(catalog):
            raise ValueError("Неверный список вариантов шага")
        seen = {(kind, ident)}
        for option in options:
            if type(option) is not dict or set(option) != {"kind", "id", "guard", "radius"}:
                raise ValueError("Неверный формат варианта")
            name, number = option["kind"], option["id"]
            radius = option["radius"]
            if (name not in ("item", "order") or type(number) is not int
                    or (name, number) not in catalog or (name, number) in seen
                    or type(option["guard"]) is not bool
                    or radius is not None and (type(radius) is not int or not 1 <= radius <= 10000)):
                raise ValueError("Неверный или повторяющийся вариант")
            if ((name, number) in STUN_ITEMS) != ((kind, ident) in STUN_ITEMS):
                raise ValueError("Ослепления и обычные действия должны быть в разных шагах")
            seen.add((name, number))
            clean[-1].setdefault("alternatives", []).append(dict(
                option, guard=option["guard"] and (name, number) in STUN_ITEMS))
    return {key: profile[key] for key in expected - {"steps"}} | {"steps": clean}


class ArenaSeries:
    """One run of the user-defined response sequence."""

    def __init__(self, profile, catalog, impact_actions=()):
        self.profile = check_arena_profile(profile, catalog)
        self.choices = [
            [(choice["kind"], choice["id"], row["delay_ms"], choice["guard"],
              choice["radius"], row["opening"])
             for choice in (row, *row.get("alternatives", ()))]
            for row in self.profile["steps"]]
        self.rows = [choices[0] for choices in self.choices]
        self.layout = tuple(tuple(action[:2] for action in choices) for choices in self.choices)
        self.impact_actions = frozenset(impact_actions)
        self.serial = 0
        self.stop()

    def stop(self):
        self.priority = 0
        self._spent = set()
        self._late_stun = None
        self.target = self.pending = self.deadline = None
        self.index = self.tries = 0
        self.started = self.sent = self.anchor = None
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
        if self.target is None or self.index >= len(self.rows):
            return None
        return self.choices[self.index][self.priority]

    @property
    def stun_effect(self):
        return STUN_ITEMS.get(self.current[:2]) if self.current else None

    def _fallback(self, due, interval, *, rescan=False):
        """Skip unavailable options now. Recheck unspent ones at a new window."""
        if rescan:
            self._spent.add(self.priority)
        start = 0 if rescan else self.priority + 1
        candidate = next((i for i in range(start, len(self.choices[self.index]))
                          if i not in self._spent), None)
        if candidate is None:
            return False
        self.priority = candidate
        self.pending = self.until = None
        self.waiting = self.accepted = self.bypass_global_once = False
        self.tries = 0
        self.deadline, self.interval = due, interval
        return True

    def refresh_priority(self, now):
        # A previous scan may have paused behind a guard or a shared window.
        # Never revisit an already fired control, or change an in-flight retry.
        if (self.priority and self.current and self.pending is None and not self.tries
                and self.deadline is not None and now >= self.deadline):
            self.priority = next(i for i in range(self.priority + 1) if i not in self._spent)

    def _advance_slot(self, sent=None):
        # Unavailable slots contribute no time. A fired attempt (even a
        # miss) consumes a window, unlike a rejected or skipped action.
        if sent is not None:
            self.anchor = sent
        following = self.index + 1
        delay = (max(self.profile["gap_ms"], self.rows[following][2])
                 if following < len(self.rows) else 0)
        if self.anchor is None:
            # No real action yet. The first usable option can start now.
            self._next(self.started)
        else:
            self._next(self.anchor + delay, "step")

    def late_stun(self, target, effect):
        # A delayed effect can cancel a replacement up to its actual dispatch.
        if self._late_stun is None or self.target != target or self.pending is not None:
            return False
        expected, sent = self._late_stun
        if effect != expected:
            return False
        self._late_stun = None
        self._advance_slot(sent)
        return True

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
        self.choices = replacement.choices
        if self.pending is not None:
            self.deadline = self.sent + self.profile["result_timeout_ms"]
        elif self.current is not None and not self.tries:
            if self.interval:
                gap = self.profile["gap_ms"]
                delay = max(gap, self.rows[self.index][2]) if self.interval == "step" else gap
                self.deadline = self.anchor + delay
            elif self.index == 0:
                self.deadline = self.started + self.rows[0][2]
        # A guard edit can release a wait without another incoming event.
        self.waiting = False
        self.until = None

    def _next(self, due, interval=None):
        self.priority = 0
        self._spent.clear()
        self._late_stun = None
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
        if reason in ("radius", "npc", "missing", "personal_cooldown") and self._fallback(
                now, self.interval):
            event["replacement"] = self.current[:2]
            return actions
        if first:
            actions.extend(self._maybe_counter(now, True))
        # Create the counter while the attacker is still retained. If the
        # skipped row is the only row, _next keeps the series alive until the
        # counter result arrives instead of building a packet with target None.
        self._advance_slot()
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
        if result == "active" and self.stun_effect is not None:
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
            self._spent.add(self.priority)
            if self._fallback(now, None):
                return "advanced"
            self._advance_slot()
            if self.deadline is not None:
                self.deadline = max(now, self.deadline)
            return "skipped" if self.target is not None else "done"
        if result == "miss":
            self.anchor = sent
            due = sent + self.profile["gap_ms"]
            if self.stun_effect is None or not self._fallback(due, "gap", rescan=True):
                self._advance_slot(sent)
            return "advanced" if self.target is not None else "done"
        self._advance_slot(sent)
        return "advanced" if self.target is not None else "done"

    def advance(self, now, *, distance=None, effects=None, ammo=None, available=True,
                ready_at=0, personal_ready_at=0, missing=False, player=True,
                own_effects=(), stun_hint_until=0, shared_until=0):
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
        # A counter is independent of the first control's radius, protection
        # and delay. Never issue it twice when a different control takes over.
        if self.index == 0 and self.stun_effect is not None and not self.stunned:
            actions.extend(self._maybe_counter(now, ammo))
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
            if self.stunned:
                return actions
            if self.accepted or self.stun_effect is not None or personal_ready_at > now + .001 or missing:
                # The impact is unknown. An accepted activation or a known
                # personal cooldown must not generate a second consumption.
                # Preserve the shared window from the actual accepted write.
                interval = "gap" if self.accepted or self.stun_effect else None
                due = max(now, sent + self.profile["gap_ms"]) if interval else now
                self._timed_out.discard(serial)
                self.pending = None
                reason = ("personal_cooldown" if personal_ready_at > now + .001
                          else "missing" if missing else "activation_confirmed"
                          if self.accepted else "stun_unconfirmed")
                actions.append({"event": "skip", "at": now, "slot": slot,
                                "reason": reason, "action": self.current[:2]})
                self.anchor = sent
                previous = (self.stun_effect, sent) if self.stun_effect else None
                if self.stun_effect is not None and self._fallback(due, interval, rescan=True):
                    self._late_stun = previous
                    actions[-1]["replacement"] = self.current[:2]
                else:
                    self._advance_slot(sent)
            elif not self.stunned:
                self.resolve(now, serial, target, "timeout")
            return actions
        if now < self.deadline:
            return actions

        kind, ident, _delay, guard, radius, _opening = self.current
        opening = self.rows[self.index][5]
        if not self.stunned and (missing or personal_ready_at > now + .001):
            return actions + self.skip_current(now, "missing" if missing else "personal_cooldown")
        # Only an otherwise usable control can open the secondary series.
        # During our own stun wait for a fresh distance at release.
        if (not self.stunned and radius is not None
                and (not player or type(distance) not in (int, float)
                     or not isfinite(distance) or not 0 <= distance <= radius)):
            return actions + self.skip_current(now, "radius" if player else "npc")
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
        if shared_until > now + .001:
            self.deadline = shared_until
            return actions
        if ready_at > now + .001 and not self.bypass_global_once:
            # Opening policy only decides whether to start the first action.
            # A refusal does not turn its retry into a new opening decision.
            if self.index == 0 and self.tries == 0 and self.interval is None and opening == "skip":
                return actions + self.skip_current(now, "global_cooldown")
            self.deadline = max(self.deadline, ready_at)
            return actions
        self.serial += 1
        self._late_stun = None
        self.bypass_global_once = False
        self.pending, self.sent = self.serial, now
        self.deadline = now + self.profile["result_timeout_ms"]
        self.tries += 1
        actions.append({"event": "cast", "at": now, "slot": self.index,
                        "priority": self.priority + 1,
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
