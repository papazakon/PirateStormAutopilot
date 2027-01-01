"""Pure tactical estimates for Snowy Ballad. No I/O or hidden world information."""

import math


# Conservative inner ellipses from the original 13:4800:4800 navigation
# map. Observed water overlaps some of the old outlines. Use these ONLY
# for marker placement, never to discard a pickup or clip a sailing area.
_ISLAND_CORES = (
    (710, 1660, 205, 158), (1230, 1460, 194, 151),
    (2450, 1210, 470, 350), (3380, 960, 205, 162),
    (320, 2830, 205, 169), (4070, 3070, 194, 162),
    (1400, 3380, 91, 69), (3780, 3450, 144, 108),
    (1320, 4210, 644, 460), (2210, 4160, 212, 184),
)


def island_marker(point, size):
    if tuple(size) != (4800, 4800):
        return False
    x, y = point
    return any(abs(x - cx) < rx and ((x - cx) / rx) ** 2 + ((y - cy) / ry) ** 2 < 1
               for cx, cy, rx, ry in _ISLAND_CORES)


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

    def blocked(self, pos, goal):
        for _, origin, end in reversed(self.marks):
            # Avoid the failed endpoint too, even on a longer pickup pass.
            if math.dist(goal, end) < 58:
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


class EdgeCoverage:
    """Track visited shoreline sectors. A sector is never a confirmed chest."""

    def __init__(self):
        self.size = None
        self.points = ()
        self.observed = {}
        self.next_check = 0.

    def observe(self, size, pos, now):
        if self.size != size:
            self.__init__()
            self.size = size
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

    def discovery(self, pickup, now):
        """Bounded tie-breaker for actual pickups that reveal unvisited areas."""
        value = 0.
        for i, point in enumerate(self.points):
            gap = math.dist(pickup, point)
            if gap < 1050:
                age = max(0., now - self.observed.get(i, now - 60))
                value += min(1., age / 60) * min(1., (1050 - gap) / 350)
        return min(1., value)
