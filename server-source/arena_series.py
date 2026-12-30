"""Native match rules and offline preview. Times are monotonic milliseconds.

The game owns combat resolution. A cast result must refer to the issued turn
and the original opponent. The scheduler has no networking or input hooks.
"""

from math import isfinite


def new_arena_profile():
    return {
        "first": ["item", 46],
        "delay_ms": 0,
        "retries": 0,
        "step_retries": 10,
        "gap_ms": 800,
        "reserve": False,
        "reserve_ms": 800,
        "counter": False,
        "series": True,
        "radius": 110,
        "steps": [["item", i, 3000, True, True] for i in (59, 82, 119)],
    }


def check_arena_profile(profile, catalog):
    """Validate before replacing a saved profile or starting a match."""
    expected = new_arena_profile()
    if type(profile) is not dict or set(profile) != set(expected):
        raise ValueError("Неверный формат профиля")
    for key, low, high in [
        ("delay_ms", 0, 10000),
        ("retries", 0, 10),
        ("step_retries", 0, 10),
        ("gap_ms", 1, 10000),
        ("reserve_ms", 0, 10000),
        ("radius", 1, 110),
    ]:
        n = profile[key]
        if type(n) is not int or not low <= n <= high:
            raise ValueError(f"{key} · от {low} до {high}")
    if any(type(profile[k]) is not bool for k in ("reserve", "counter", "series")):
        raise ValueError("Некорректный переключатель")
    if type(profile["steps"]) is not list or len(profile["steps"]) > 20:
        raise ValueError("Допустимо до 20 дополнительных действий")
    for i, row in enumerate([profile["first"], *profile["steps"]]):
        if (
            type(row) is not list
            or len(row) != (5 if i else 2)
            or row[0] not in ("item", "order")
            or type(row[1]) is not int
            or tuple(row[:2]) not in catalog
        ):
            raise ValueError(f"Неизвестное действие · {i + 1}")
        if i and (type(row[2]) is not int or not 0 <= row[2] <= 60000):
            raise ValueError("Интервал после попадания · от 0 до 60000 мс")
        if i and (type(row[3]) is not bool or type(row[4]) is not bool):
            raise ValueError("Ожидание защиты задается для каждого шага")
    return {
        **profile,
        "first": list(profile["first"]),
        "steps": [list(row) for row in profile["steps"]],
    }


class ArenaSeries:
    """One match participant, one run per armed first attack.

    Call advance after resolving all outcomes at this timestamp.
    Resolution is authoritative, distinct from item consumption. A missing
    result skips forward at the short deadline, never retries the same action.
    """

    def __init__(self, profile, catalog):
        self.profile = p = check_arena_profile(profile, catalog)
        self.rows = [
            (p["first"][0], p["first"][1], p["gap_ms"], False, False),
            *(tuple(row) for row in p["steps"] if p["series"]),
        ]
        self.serial = 0
        self.stop()

    def stop(self):
        self.target = self.pending = self.deadline = None
        self.index = self.tries = 0
        self.started = self.sent = None
        self.waiting = self.counter_done = False
        self.shot = None
        self.until = None

    def begin(self, now, attacker):
        if self.target is not None or not attacker:
            return []
        self.target = attacker
        self.started = now
        self.deadline = now + self.profile["delay_ms"]
        return []

    def reserved(self, now):
        """For the match's shared manual, group and hotkey order dispatcher."""
        if not self.profile["reserve"] or not self.profile["reserve_ms"] or self.deadline is None:
            return False
        if self.waiting:
            return (
                self.until is not None
                and self.until - self.profile["reserve_ms"] <= now < self.until
            )
        if self.pending is not None and self.index + 1 == len(self.rows):
            return False
        return self.deadline - self.profile["reserve_ms"] <= now <= self.deadline

    def _next(self, due):
        self.pending = None
        self.waiting = False
        self.until = None
        self.index += 1
        self.tries = 0
        if self.index >= len(self.rows):
            self.deadline = None
            if self.shot is None:
                self.stop()
        else:
            self.deadline = due

    def _counter(self, now, ammo, attempt):
        self.serial += 1
        self.shot = {
            "event": "counter",
            "at": now,
            "target": self.target,
            "ammo": ammo,
            "serial": self.serial,
            "attempt": attempt,
        }
        return self.shot.copy()

    def resolve_counter(self, now, serial, target, result):
        """Only an unambiguous rejection of this shot may repeat it."""
        shot = self.shot
        if (
            not shot
            or serial != shot["serial"]
            or target != self.target
            or not shot["at"] <= now < shot["at"] + self.profile["gap_ms"]
            or result not in ("refused", "hit", "miss", "active")
        ):
            return []
        if result == "refused" and shot["attempt"] <= self.profile["retries"]:
            return [self._counter(now, shot["ammo"], shot["attempt"] + 1)]
        self.shot = None
        if self.deadline is None:
            self.stop()
        return []

    def resolve(self, now, serial, target, result, ready_at=None):
        if (
            self.pending is None
            or serial != self.pending
            or target != self.target
            or not self.sent <= now <= self.deadline
        ):
            return False
        if result not in ("hit", "miss", "refused", "active"):
            return False
        key = self.rows[self.index][:2]
        if result == "active" and key in (("item", 59), ("item", 82), ("item", 119)):
            # An accepted launch alone says nothing about the victim.
            return False
        self.pending = None
        retry_limit = self.profile["step_retries"]
        if result == "refused" and self.index == 0 and self.profile["series"]:
            # A refused opening defence must not hold the blindness chain.
            # If another accepted action already owns the shared gate, use
            # its authoritative deadline. The live caller always supplies
            # that remembered window; the fallback is only for callers that
            # have no live cooldown state.
            fallback = self.sent + self.profile["gap_ms"]
            known = (
                ready_at
                if type(ready_at) in (int, float)
                and isfinite(ready_at)
                and ready_at >= now
                else fallback
            )
            self._next(max(now, known))
        elif (
            result == "refused"
            and self.index == 0
            and self.tries <= self.profile["retries"]
        ):
            self.deadline = now
        elif result == "refused" and self.tries <= retry_limit:
            # Series actions retry on the shared 800 ms gate so a refusal can
            # never advance the sequence or collide with the next step.
            self.deadline = max(now, self.sent + self.profile["gap_ms"])
        else:
            delay = self.profile["gap_ms"]
            if result in ("hit", "active") and self.index:
                delay = max(delay, self.rows[self.index][2])
            self._next(max(now, self.sent + delay))
        return True

    def skip_opening(self, now, ready_at, reason="unavailable", ammo=None):
        """Skip an opening action known to be unavailable before sending it."""
        if self.target is None or self.index != 0 or self.pending is not None:
            return []
        actions = [{"event": "skip", "at": now, "slot": 0, "reason": reason}]
        if self.profile["counter"] and not self.counter_done and ammo is not None:
            self.counter_done = True
            actions.append(self._counter(now, ammo, 1))
        due = max(now, ready_at)
        self._next(due)
        return actions

    def advance(
        self,
        now,
        *,
        distance=None,
        effects=None,
        ammo=None,
        available=True,
        ready_at=0,
        player=True,
    ):
        """Supply a fresh snapshot for the original opponent on each change.

        effects maps active protection IDs to expected end times (or None).
        None instead of a mapping means no reliable snapshot is available.
        """
        if not available:
            self.stop()
        actions = []
        if self.shot and now >= self.shot["at"] + self.profile["gap_ms"]:
            self.shot = None
            if self.deadline is None:
                self.stop()
        while self.deadline is not None:
            if self.pending is not None:
                if now < self.deadline:
                    break
                actions.append({"event": "unknown", "at": now, "slot": self.index})
                self._next(now)
                continue
            kind, ident, _, moon, shield = self.rows[self.index]
            if moon or shield:
                protection = [
                    effects[k]
                    for k, watched in ((1, moon), (6, shield))
                    if watched and effects is not None and k in effects
                ]
                if effects is None or protection:
                    self.waiting = True
                    self.until = None
                    if protection:
                        # Discard the long post-hit pause but respect the minimum spacing.
                        if self.sent is not None:
                            self.deadline = self.sent + self.profile["gap_ms"]
                        if all(type(t) is int for t in protection):
                            self.until = max(self.deadline, ready_at, *protection)
                    break
                self.waiting = False
                self.until = None
            self.deadline = max(self.deadline, ready_at)
            if now < self.deadline:
                break
            if (kind, ident) == ("item", 119) and (
                not player
                or type(distance) not in (int, float)
                or not 0 <= distance <= self.profile["radius"]
                or not isfinite(distance)
            ):
                actions.append(
                    {
                        "event": "skip",
                        "at": now,
                        "slot": self.index,
                        "reason": "radius" if player else "npc",
                    }
                )
                self._next(now)
                continue
            self.serial += 1
            self.pending = self.serial
            self.sent = now
            self.deadline = now + self.profile["gap_ms"]
            self.tries += 1
            actions.append(
                {
                    "event": "cast",
                    "at": now,
                    "slot": self.index,
                    "action": (kind, ident),
                    "serial": self.serial,
                    "target": self.target,
                    "attempt": self.tries,
                }
            )
            if self.index == 0 and self.profile["counter"] and not self.counter_done:
                self.counter_done = True
                if ammo is not None:
                    actions.append(self._counter(now, ammo, 1))
            break
        return actions

    @property
    def wake_at(self):
        step = None if self.waiting else self.deadline
        if self.shot is None:
            return step
        timeout = self.shot["at"] + self.profile["gap_ms"]
        return min(step, timeout) if step is not None else timeout
