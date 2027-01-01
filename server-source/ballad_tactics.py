"""Pure tactical estimates for Snowy Ballad. No I/O or hidden world information."""

import math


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
                            direct, density, speed):
    """Estimate extra path to firing range after crossing a pickup circle."""
    path = math.dist(pos, pickup)
    future = target.position(turn_at + path / speed)
    gap = max(0., math.dist(pickup, future) - attack_range)
    # A dense group can justify at most about one extra second.
    allowance = min(360., 80 * density + .12 * direct)
    return path + gap <= direct + allowance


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
