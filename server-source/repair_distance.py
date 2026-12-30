"""Per-connection movement estimates for optional distance-based repair."""
from math import hypot
from struct import unpack_from


DEFAULT_TIMINGS = (1650, 2000, 800)


def timings(settings):
    shot = settings.get('shot_delay_ms', 0)
    if type(shot) is not int or not 0 <= shot <= 10000:
        raise ValueError('invalid repair shot delay')
    interval = settings.get('retry_interval_ms')
    if interval is not None and (type(interval) is not int or not 1 <= interval <= 10000):
        raise ValueError('invalid repair send interval')
    retry = settings.get('retry_after_reject_ms', 100)
    if type(retry) is not int or not 1 <= retry <= 10000:
        raise ValueError('invalid repair rejection delay')
    far, near, radius = (settings.get(k, default) for k, default in
                         zip(('far_ms', 'near_ms', 'radius'), DEFAULT_TIMINGS))
    if not (all(type(v) is int for v in (far, near, radius)) and
            0 <= far <= near <= 10000 and 0 <= radius <= 30000):
        raise ValueError('invalid distance repair settings')
    return far, near, radius


def _route(data, now):
    # MoveList contains an object ID, counted MoveMessage points, duration.
    if len(data) < 16:
        return None
    count = unpack_from('>H', data, 4)[0]
    duration = unpack_from('>I', data, len(data) - 4)[0] / 1000
    if not 1 <= count <= 128 or len(data) != 10 + 6 * count or duration > 120:
        return None
    path = []
    length = 0.0
    for pos in range(6, len(data) - 4, 6):
        kind, x, y = unpack_from('>Hhh', data, pos)
        if kind != 1016 or not (0 <= x < 30000 and 0 <= y < 30000):
            return None
        if path:
            length += hypot(x - path[-1][0], y - path[-1][1])
        path.append((x, y, length))
    return now, duration, path


def _position(route, now):
    if route is None:
        return None
    start, duration, path = route
    age = now - start
    if age < 0 or age > duration + 3:
        return None
    if age >= duration:
        return path[-1][:2]
    distance = path[-1][2] * age / duration
    x0, y0, prev = path[0]
    for x, y, end in path[1:]:
        if end > distance:
            fraction = (distance - prev) / (end - prev)
            return x0 + (x - x0) * fraction, y0 + (y - y0) * fraction
        x0, y0, prev = x, y, end
    return path[-1][:2]


class RepairDistance:
    def __init__(self):
        self.settings = DEFAULT_TIMINGS
        self.retry_after_reject_ms = 100
        self.retry_interval_ms = None
        self.routes = {}
        self.hits = {}
        self.player = None
        self.last_distance = None
        self.last_delay_ms = None

    def reset(self):
        self.routes.clear()
        self.hits.clear()
        self.last_distance = self.last_delay_ms = None

    def movement(self, uid, kind, data, now):
        if kind in (1010, 1107, 1271) or uid != self.player:
            self.reset()
            self.player = uid
        if kind not in (1012, 1014, 1015) or len(data) < 4:
            return
        entity = unpack_from('>I', data)[0]
        self.routes.pop(entity, None)
        if kind == 1014 or not uid:
            return
        if kind == 1015:
            route = _route(data, now)
        else:
            if len(data) < 39:
                return
            x, y = unpack_from('>hh', data, len(data) - 4)
            route = (now, 0, [(x, y, 0)]) if 0 <= x < 30000 and 0 <= y < 30000 else None
        if route:
            if len(self.routes) >= 512:
                self.routes.pop(next(iter(self.routes)))
            self.routes[entity] = route

    def damage(self, source, now):
        self.hits = {k: v for k, v in self.hits.items() if now - v < 10}
        self.hits[source] = now
        self.last_distance = self.last_delay_ms = None

    def deadline(self, now):
        """One decision at the configured early deadline."""
        if not self.hits:
            return 0
        last = max(self.hits.values())
        far, near, radius = self.settings
        if now < last + far / 1000:
            return last + far / 1000
        if self.last_delay_ms is None:
            player = _position(self.routes.get(self.player), now)
            nearest = None
            if player:
                for source, hit in self.hits.items():
                    if hit + near / 1000 <= now:
                        continue
                    other = _position(self.routes.get(source), now) if source else None
                    if other is None:
                        nearest = None
                        break
                    d = hypot(player[0] - other[0], player[1] - other[1])
                    nearest = d if nearest is None else min(nearest, d)
            self.last_distance = None if nearest is None else round(nearest, 1)
            self.last_delay_ms = far if nearest is not None and nearest > radius else near
        return last + self.last_delay_ms / 1000
