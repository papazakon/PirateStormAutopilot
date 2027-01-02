"""Pure tactical estimates for Snowy Ballad. No I/O or hidden world information."""

import math


class TurnClock:
    """Compare two motion clocks against confirmed positions, not ACK latency."""

    def __init__(self):
        self.previous = None
        self.votes = []
        self.by_write = False

    def observe(self, seq, points, written, received, duration_ms):
        previous = self.previous
        self.previous = (seq, points, written, received, duration_ms)
        if previous is None or not points:
            return
        old_seq, path, sent, ack, ms = previous
        if seq != old_seq + 1 or len(path) != 2 or ms <= 0 or written <= sent:
            return
        first, end = path
        length = math.dist(first, end)
        travelled = math.dist(first, points[0])
        remaining = math.dist(points[0], end)
        # Exclude finished legs, diversions and samples with no power to
        # discriminate the two clocks. They must not move the decision.
        if (remaining < 45 or travelled + remaining > length + 4 or
                travelled < 18 or received < written):
            return
        speed = length * 1000 / ms
        a = abs(travelled - speed * (written - sent))
        b = abs(travelled - speed * (received - ack))
        if min(a, b) > 10 or abs(a - b) < 6:
            return
        self.votes = self.votes[-9:] + [1 if a < b else -1]
        support = sum(self.votes)
        if support >= 3:
            self.by_write = True
        elif support <= -3:
            self.by_write = False


class PassageMemory:
    """Short-lived failed approaches on this map, never permanent terrain."""

    def __init__(self):
        self.marks = []
        self.restart()

    def restart(self):
        self.origin = None
        self.attempts = 0

    def sent(self, pos, goal, now):
        # Count actual writes only. A single missing reply is inconclusive.
        if (self.origin is None or now - self.last > 1.5 or
                math.dist(self.origin, pos) > 24):
            self.origin = pos
            self.since = now
            self.attempts = 0
        self.last = now
        self.goal = goal
        self.attempts += 1

    def stalled(self, pos, now):
        if self.marks and now >= self.marks[0][0]:
            self.marks = [m for m in self.marks if m[0] > now]
        if self.origin is None:
            return False
        if math.dist(pos, self.origin) > 24 or now - self.last > 1.5:
            self.restart()
            return False
        if (self.attempts < 2 or now - self.since < .85 or
                (self.attempts == 2 and now - self.last < .25) or
                math.dist(pos, self.goal) <= 36):
            return False
        self.marks = self.marks[-15:] + [(now + 45, pos, self.goal)]
        self.restart()
        return True

    def blocked(self, pos, goal, *, visible_pickup=False):
        for _, origin, end in reversed(self.marks):
            # Avoid the failed endpoint too, even on a longer pickup pass.
            if not visible_pickup and math.dist(goal, end) < 58:
                return True
            if math.dist(origin, pos) > 155:
                continue
            ax, ay = end[0] - origin[0], end[1] - origin[1]
            bx, by = goal[0] - pos[0], goal[1] - pos[1]
            if ax * bx + ay * by > .84 * math.hypot(ax, ay) * math.hypot(bx, by):
                return True
        return False

    def bypass(self, pos, goal, center, clamp):
        """Try lateral waypoints first, back out of a pocket if needed."""
        angle = math.atan2(goal[1] - pos[1], goal[0] - pos[0])
        choices = []
        for turn in (70, -70, 105, -105, 145, -145, 180):
            a = angle + math.radians(turn)
            point = clamp((pos[0] + 235 * math.cos(a), pos[1] + 235 * math.sin(a)))
            if math.dist(pos, point) > 165 and not self.blocked(pos, point):
                cost = math.dist(goal, point) + .35 * math.dist(center, point)
                choices.append((cost, point))
        if choices:
            return min(choices)[1]
        # An outage can make all bearings look bad. Expire the oldest
        # evidence first and never deadlock navigation on guessed geometry.
        self.marks.pop(0)
        return self.bypass(pos, goal, center, clamp) if self.marks else goal


class ApproachWatch:
    """Track actual lack of progress, independent of NPC age and our own turns."""

    def __init__(self):
        self.samples = {}

    def reset(self):
        self.samples.clear()

    def update(self, alive, now):
        for uid in self.samples.keys() - alive.keys():
            del self.samples[uid]
        stalled = set()
        for uid, npc in alive.items():
            pos = npc.position(now)
            origin, since, seen = self.samples.get(uid, (pos, now, npc.first_seen))
            if seen != npc.first_seen or math.dist(pos, origin) >= 24:
                origin, since = pos, now
            self.samples[uid] = origin, since, npc.first_seen
            if now - since >= 9 and math.dist(pos, npc.position(now + .75)) < 8:
                stalled.add(uid)
        return stalled


def pickup_before_intercept(pos, pickup, target, turn_at, attack_range,
                            direct, density, speed, *, committed=False):
    """Estimate extra path to firing range after crossing a pickup circle."""
    path = math.dist(pos, pickup)
    future = target.position(turn_at + path / speed)
    gap = max(0., math.dist(pickup, future) - attack_range)
    # Account for the pickup disk and allow a little more time to finish
    # a confirmed sweep. Bound the detour even for a very dense field.
    allowance = min(365., 80 * density + .12 * direct + (130 if committed else 0))
    return max(0., path - 36) + gap <= direct + allowance


class MotionBudget:
    """Track all stationary time, including failed moves, across one attempt."""

    def __init__(self):
        self.started = self.last = self.moving_until = None
        self.stopped = 0.

    def observe(self, now, move):
        if self.started is None:
            self.started = self.last = self.moving_until = now
        if now < self.last:
            return
        finish = now
        if move and len(move[0]) > 1 and move[2] > 0 and move[0][0] != move[0][-1]:
            _, began, ms = move
            finish = began + ms / 1000.
            # A late confirmation may cover time already counted as stopped.
            if began < self.last and finish > self.moving_until:
                credit = min(self.last, finish) - max(self.moving_until, began, self.started)
                self.stopped = max(0., self.stopped - max(0., credit))
        else:
            began = now
        prior_end = min(now, self.moving_until)
        self.stopped += max(0., min(now, began) - max(self.last, prior_end))
        self.stopped += max(0., now - max(self.last, prior_end, finish, began))
        self.moving_until = finish if move else min(self.moving_until, now)
        self.last = now

    def allows(self, duration, percent):
        if percent >= 100:
            return True
        elapsed = self.last - self.started if self.started is not None else 0.
        return (self.stopped + duration) * 100 <= percent * (elapsed + duration)


class EdgeCoverage:
    """Track visited shoreline sectors. A sector is never a confirmed chest."""

    def __init__(self):
        self.size = None
        self.points = ()
        self.observed = {}
        self.next_check = 0.
        self.cells = ()
        self.visits = {}
        self.bias = (0., 0.)

    def observe(self, size, pos, now, wave=0):
        if self.size != size:
            self.__init__()
            self.size = size
            self.cells = tuple((size[0] * (x + .5) / 8, size[1] * (y + .5) / 8)
                               for x in range(8) for y in range(8))
            # Four sample points along each side, short of the map boundary.
            self.points = tuple((size[0] * x, size[1] * y)
                                for edge in (.075, .925)
                                for s in (.15, .38, .62, .85)
                                for x, y in ((edge, s), (s, edge)))
        if now < self.next_check:
            return
        self.next_check = now + .20
        for i, point in enumerate(self.points):
            if math.dist(pos, point) <= 900:
                self.observed[i] = now
        # A new wave replenishes observed areas too. Unseen sectors have
        # more potential drops, not a guaranteed number of chests.
        dx = dy = total = 0.
        for i, point in enumerate(self.cells):
            if math.dist(pos, point) <= 825:
                self.visits[i] = (wave, now)
            last_wave, stamp = self.visits.get(i, (0, now))
            age = max(0, wave - last_wave) + min(1., (now - stamp) / 45.)
            dx += age * (point[0] / size[0] - .5)
            dy += age * (point[1] / size[1] - .5)
            total += age
        self.bias = (dx / max(1., total), dy / max(1., total))

    def potential(self, pos, point):
        """Signed preference for real pickup routes toward less swept water."""
        dx, dy = point[0] - pos[0], point[1] - pos[1]
        score = 6 * (dx * self.bias[0] + dy * self.bias[1]) / max(350., math.hypot(dx, dy))
        return max(-1., min(1., score))

    def discovery(self, pickup, now):
        """Bounded tie-breaker for actual pickups that reveal unvisited areas."""
        value = 0.
        for i, point in enumerate(self.points):
            gap = math.dist(pickup, point)
            if gap < 1050:
                age = max(0., now - self.observed.get(i, now - 60))
                value += min(1., age / 60) * min(1., (1050 - gap) / 350)
        return min(1., value)
