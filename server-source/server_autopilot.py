"""Deterministic server-side autopilot decisions for one game session.

This module has no sockets, HTTP, persistence or UI.  It accepts validated
game records and a complete configuration snapshot, then returns commands for
the relay's shared command gateway.  Entering a map remains a desktop action.
"""

from __future__ import annotations

import math
import random
import struct
from collections import deque
from dataclasses import dataclass

if __package__:
    from .autopilot_settings import normalize_autopilot_settings
else:
    from autopilot_settings import normalize_autopilot_settings


LOOT_GRAPHICS = frozenset((1, 4, 5, 6, 11, 12, 13, 14, 15, 30))
BONUS_ATTACK_RANGE = 720
BONUS_FINAL_WAVE = 9
MOVE_RESPONSE_TIMEOUT = 0.43
MANUAL_MOVE_QUIET = 2.5
SUPERSEDED_MOVE_GRACE = 3.0
CHEST_PICKUP_RADIUS = 36.0
CHEST_CLUSTER_LINK = 320.0
MOVE_PHASE_SECONDS = 0.250
MOVE_PHASE_LEAD = 0.010
CENTRAL_RADIUS_FRACTION = 0.22
FAST_CENTER_INNER_RADIUS = 380.0
FAST_CENTER_OUTER_RADIUS = 620.0
FAST_CENTER_PATROL_RADIUS = 240.0


def validate_autopilot_config(source=None):
    """Return the complete shared settings snapshot plus server ownership."""
    if source is None:
        source = {}
    if not isinstance(source, dict):
        raise ValueError('invalid autopilot settings')
    enabled = source.get('enabled', False)
    mode = source.get('mode', 'bonus_fast')
    if type(enabled) is not bool:
        raise ValueError('invalid autopilot enabled flag')
    if mode not in ('loot', 'bonus_fast'):
        raise ValueError('invalid autopilot mode')
    shared = source.get('settings', source)
    if not isinstance(shared, dict):
        raise ValueError('invalid autopilot settings')
    result = {'enabled': enabled, 'mode': mode,
              **normalize_autopilot_settings(shared)}
    return result


@dataclass(frozen=True)
class AutopilotCommand:
    kind: str
    messages: tuple[tuple[int, bytes], ...]
    reason: str
    target: int | tuple[int, int] | None = None
    retry_delay: float = 0.0
    response_timeout: float = 0.0


@dataclass
class Npc:
    uid: int
    hp: int
    maximum: int
    x: int
    y: int
    human: bool
    first_seen: float
    move: tuple[list[tuple[int, int]], float, int] | None = None

    def position(self, now):
        return moving_position(*self.move, now) if self.move else (self.x, self.y)


def moving_position(points, began, duration_ms, now):
    if not points:
        return None
    if len(points) == 1 or duration_ms <= 0:
        return tuple(points[-1])
    lengths = [math.dist(a, b) for a, b in zip(points, points[1:])]
    total = sum(lengths)
    if total <= 0:
        return tuple(points[-1])
    remaining = max(0.0, min(1.0, (now - began) * 1000 / duration_ms)) * total
    for (start, end), length in zip(zip(points, points[1:]), lengths):
        if remaining <= length and length > 0:
            fraction = remaining / length
            return (round(start[0] + (end[0] - start[0]) * fraction),
                    round(start[1] + (end[1] - start[1]) * fraction))
        remaining -= length
    return tuple(points[-1])


def _read_fields(fmt, data):
    values, pos = [], 0
    try:
        for field in fmt:
            if field == 'i':
                values.append(struct.unpack_from('>i', data, pos)[0])
                pos += 4
            elif field == 's':
                values.append(struct.unpack_from('>h', data, pos)[0])
                pos += 2
            elif field == 'b':
                values.append(data[pos])
                pos += 1
            elif field == 't':
                size = struct.unpack_from('>H', data, pos)[0]
                pos += 2
                if size > 4096 or pos + size > len(data):
                    return None
                values.append(data[pos:pos + size])
                pos += size
            else:
                return None
    except (IndexError, struct.error):
        return None
    return values if pos == len(data) else None


def read_object(data):
    values = _read_fields('issbiitsbiibtsss', data)
    if values is None:
        return None
    uid, kind, graphic, _avatar, hp, maximum = values[:6]
    flags, x, y = values[8], values[14], values[15]
    if not (0 < uid < 2**31 and 0 <= kind <= 5 and
            0 <= hp <= maximum <= 100_000_000 and
            0 <= x < 30_000 and 0 <= y < 30_000):
        return None
    return {'uid': uid, 'kind': kind, 'graphic': graphic, 'hp': hp,
            'maximum': maximum, 'human': bool(flags & 1), 'x': x, 'y': y}


def read_move(data):
    try:
        uid, count = struct.unpack_from('>IH', data)
        if not (0 < uid < 2**31 and 1 <= count <= 40):
            return None
        pos, points = 6, []
        for _ in range(count):
            if data[pos:pos + 2] != b'\x03\xf8':
                return None
            points.append(struct.unpack_from('>hh', data, pos + 2))
            pos += 6
        duration = struct.unpack_from('>I', data, pos)[0]
        pos += 4
    except (IndexError, struct.error):
        return None
    if pos != len(data) or duration > 120_000:
        return None
    if any(not (0 <= x < 30_000 and 0 <= y < 30_000) for x, y in points):
        return None
    return uid, points, duration


class AutopilotWorld:
    """Authoritative subset needed by navigation and bonus-map combat."""

    def __init__(self, owner_uid=None):
        self.owner_uid = owner_uid
        self.map_id = None
        self.map_size = None
        self.wave = 0
        self.position_value = None
        self.move = None
        self.move_confirmation_seq = 0
        self.last_move_confirmation = None
        self.move_phase_samples = deque(maxlen=80)
        self.npcs = {}
        self.chests = {}
        self.reward_available = False
        self.generation = 0
        self.attack_abort_seq = 0
        self.last_attack_abort = None

    def reset(self, map_id, map_size, wave=0):
        self.map_id = map_id
        self.map_size = tuple(map_size) if map_size is not None else None
        self.wave = int(wave or 0)
        self.position_value = None
        self.move = None
        self.move_confirmation_seq = 0
        self.last_move_confirmation = None
        self.move_phase_samples.clear()
        self.npcs.clear()
        self.chests.clear()
        self.reward_available = False
        self.attack_abort_seq = 0
        self.last_attack_abort = None
        self.generation += 1

    def sync_map(self, map_id, map_size, wave):
        size = tuple(map_size) if map_size is not None else None
        if self.map_id != map_id or self.map_size != size:
            self.reset(map_id, size, wave)
            return True
        next_wave = int(wave or 0)
        if (map_id == 13 and 0 < next_wave < self.wave):
            # Records arrive over one ordered TCP stream.  A lower positive
            # wave on the same bonus map is therefore a new attempt, not a
            # delayed old plan, and must invalidate targets and routes.
            self.reset(map_id, size, next_wave)
            return True
        self.wave = next_wave
        return False

    def position(self, now):
        return moving_position(*self.move, now) if self.move else self.position_value

    def apply(self, kind, data, now):
        if kind == 1012:
            row = read_object(data)
            if row is None:
                return False
            uid = row['uid']
            if uid == self.owner_uid:
                self.position_value = row['x'], row['y']
                self.move = None
            elif row['kind'] in (0, 1) and not row['human']:
                self.npcs[uid] = Npc(
                    uid, row['hp'], row['maximum'], row['x'], row['y'],
                    False, now)
            return True
        if kind == 1015:
            row = read_move(data)
            if row is None:
                return False
            uid, points, duration = row
            if uid == self.owner_uid:
                self.position_value = tuple(points[0])
                self.move = points, now, duration
                self.move_phase_samples.append(now % MOVE_PHASE_SECONDS)
                self.move_confirmation_seq += 1
                self.last_move_confirmation = {
                    'seq': self.move_confirmation_seq,
                    'destination': tuple(points[-1]),
                    'began': now,
                    'duration_ms': duration,
                }
            elif uid in self.npcs:
                self.npcs[uid].move = points, now, duration
            return True
        if kind in (1014, 1031) and len(data) >= 4:
            uid = struct.unpack_from('>I', data)[0]
            self.npcs.pop(uid, None)
            return True
        if kind == 1153 and len(data) >= 8:
            uid, hp = struct.unpack_from('>II', data)
            if uid in self.npcs and hp <= self.npcs[uid].maximum:
                self.npcs[uid].hp = hp
                if hp == 0:
                    self.npcs.pop(uid, None)
                return True
        if kind == 1152 and len(data) >= 13:
            uid, _graphic, hp, maximum = struct.unpack_from('>IBII', data)
            if uid in self.npcs and 0 <= hp <= maximum <= 100_000_000:
                self.npcs[uid].hp = hp
                self.npcs[uid].maximum = maximum
                if hp == 0:
                    self.npcs.pop(uid, None)
                return True
        if kind == 1025 and len(data) >= 17:
            _source, target, _kind, _ammo, _impact, hp, _flags = (
                struct.unpack_from('>IIBhBiB', data))
            if target in self.npcs and 0 <= hp <= self.npcs[target].maximum:
                self.npcs[target].hp = hp
                if hp == 0:
                    self.npcs.pop(target, None)
                return True
        if kind == 1024 and len(data) >= 1:
            self.attack_abort_seq += 1
            self.last_attack_abort = {
                'seq': self.attack_abort_seq,
                'reason': data[0],
                'time': now,
            }
            return True
        if kind == 1066 and len(data) >= 9:
            uid, graphic, x, y = struct.unpack_from('>IBhh', data)
            if (graphic in LOOT_GRAPHICS and 0 < uid < 2**31 and
                    0 <= x < 30_000 and 0 <= y < 30_000):
                self.chests[uid] = (x, y, now)
                return True
        if kind == 1067 and len(data) >= 4:
            self.chests.pop(struct.unpack_from('>I', data)[0], None)
            return True
        if kind == 1186 and self.map_id == 13:
            # The bonus-result frame contains 1186 immediately before 1187.
            # The latter has no standalone decoder, while 1186 is a stable
            # parsed record and is sufficient to hand the visible reward
            # dialog back to the desktop client.
            self.reward_available = True
            return True
        return False


class AutopilotPlanner:
    """Stateful decisions; one instance belongs to exactly one session."""

    def __init__(self, settings=None, rng=None):
        self.settings = validate_autopilot_config(settings)
        self.rng = rng or random.Random()
        self.generation = None
        self.map_ready_at = 0.0
        self.target = None
        self.target_ready = {}
        self.switch_ready_at = 0.0
        self.attack_retry_at = 0.0
        self.attack_range = BONUS_ATTACK_RANGE
        self.attack_abort_seq = 0
        self.target_since = 0.0
        self.target_distance = 0.0
        self.move_goal = None
        self.move_reason = ''
        self.move_target = None
        self.route_goal = None
        self.route_reason = ''
        self.route_target = None
        self.pending_move = None
        self.move_response_ms = deque(maxlen=80)
        self.next_steer_at = 0.0
        self.steer_sign = 1
        self.superseded_move_goals = []
        self.patrol_goal = None
        self.idle_until = 0.0
        self.manual_quiet_until = 0.0
        self.final_combat_started = False
        self.final_anchor = None
        self.combat_active = False
        self.wave_number = 0
        self.wave_peak_alive = 0
        self.excursion_target = None
        self.return_to_center = False
        self.next_excursion_at = 0.0
        self.deferred_chests = {}
        self.loot_heading = None
        self.sector_visits = {}
        self.chest_route = []
        self.chest_route_signature = None
        self.last_decide_at = 0.0

    def configure(self, settings):
        updated = validate_autopilot_config(settings)
        changed = updated != self.settings
        was_enabled = self.settings['enabled']
        was_mode = self.settings['mode']
        self.settings = updated
        if changed and (was_enabled != updated['enabled'] or
                        was_mode != updated['mode'] or
                        not updated['enabled']):
            self.reset()
        elif changed:
            # Retain an already selected target, but discard all deadlines and
            # route geometry derived from the previous snapshot.  This makes a
            # live edit effective without creating a duplicate select/attack.
            self.target_ready.clear()
            self.move_goal = None
            self.move_reason = ''
            self.move_target = None
            self.route_goal = None
            self.route_reason = ''
            self.route_target = None
            self._remember_pending_move(self.last_decide_at)
            self.pending_move = None
            self.patrol_goal = None
            self.idle_until = 0.0
            self.deferred_chests.clear()
            self.loot_heading = None
            self.sector_visits.clear()
            self.chest_route.clear()
            self.chest_route_signature = None
        return changed

    def reset(self):
        self.generation = None
        self.map_ready_at = 0.0
        self.target = None
        self.target_ready.clear()
        self.switch_ready_at = 0.0
        self.attack_retry_at = 0.0
        self.attack_range = BONUS_ATTACK_RANGE
        self.attack_abort_seq = 0
        self.target_since = 0.0
        self.target_distance = 0.0
        self.move_goal = None
        self.move_reason = ''
        self.move_target = None
        self.route_goal = None
        self.route_reason = ''
        self.route_target = None
        self.pending_move = None
        self.move_response_ms.clear()
        self.next_steer_at = 0.0
        self.steer_sign = 1
        self.superseded_move_goals.clear()
        self.patrol_goal = None
        self.idle_until = 0.0
        self.manual_quiet_until = 0.0
        self.final_combat_started = False
        self.final_anchor = None
        self.combat_active = False
        self.wave_number = 0
        self.wave_peak_alive = 0
        self.excursion_target = None
        self.return_to_center = False
        self.next_excursion_at = 0.0
        self.deferred_chests.clear()
        self.loot_heading = None
        self.sector_visits.clear()
        self.chest_route.clear()
        self.chest_route_signature = None
        self.last_decide_at = 0.0

    def _seconds(self, name):
        low, high = self.settings[name]
        return self.rng.uniform(low, high) / 1000.0

    @staticmethod
    def _clamp(point, size):
        return (round(max(5, min(size[0] - 5, point[0]))),
                round(max(5, min(size[1] - 5, point[1]))))

    def _central_radius(self, size):
        """Keep normal Snowy Ballad movement in the productive centre."""
        configured = self.settings['patrol_radius'][1]
        return min(configured, min(size) * CENTRAL_RADIUS_FRACTION)

    def _working_radius(self, world, alive_count):
        """Return the shared combat/loot radius for the fast centre mode."""
        if world.wave != self.wave_number:
            self.wave_number = world.wave
            self.wave_peak_alive = 0
            self.excursion_target = None
            self.return_to_center = False
        self.wave_peak_alive = max(self.wave_peak_alive, alive_count)
        outer = min(self._central_radius(world.map_size),
                    FAST_CENTER_OUTER_RADIUS)
        inner = min(outer, FAST_CENTER_INNER_RADIUS)
        if alive_count <= 0:
            return outer
        peak = max(1, self.wave_peak_alive)
        ratio = alive_count / peak
        if alive_count <= 3 or ratio <= .30:
            return inner
        if ratio >= .65:
            return outer
        blend = (ratio - .30) / .35
        return inner + (outer - inner) * blend

    def _center_loot_weight(self, world, alive_count):
        """Return a smooth centre preference, never an inside/outside rule."""
        peak = max(1, self.wave_peak_alive)
        alive_ratio = min(1.0, max(0.0, alive_count / peak))
        wave_progress = min(1.0, max(
            0.0, (world.wave - 1) / max(1, BONUS_FINAL_WAVE - 1)))
        weight = (.86 * (1.0 - .88 * wave_progress) *
                  (.24 + .76 * alive_ratio))
        if world.wave >= BONUS_FINAL_WAVE - 1:
            weight *= .12
        return weight

    def _fast_chest_probability(self, world, pos, cluster, alive_count):
        """Score whether a loot detour is worth its completion-time cost.

        This is deliberately continuous: distance from the centre never
        switches a chest from allowed to forbidden.  Early/full waves demand
        a short or dense route, while an empty wave and late waves make long
        cleanup passes increasingly worthwhile.
        """
        if not cluster:
            return 0.0
        center = (world.map_size[0] / 2, world.map_size[1] / 2)
        nearest = min(math.dist(pos, row[2]) for row in cluster)
        center_distance = sum(
            math.dist(center, row[2]) for row in cluster) / len(cluster)
        peak = max(1, self.wave_peak_alive)
        alive_ratio = min(1.0, max(0.0, alive_count / peak))
        wave_progress = min(1.0, max(
            0.0, (world.wave - 1) / max(1, BONUS_FINAL_WAVE - 1)))
        freedom = .55 * (1.0 - alive_ratio) + .45 * wave_progress
        budget = 700.0 + 5000.0 * freedom + 430.0 * (len(cluster) - 1)
        cost = (nearest * .70 + center_distance *
                self._center_loot_weight(world, alive_count))
        value = max(-40.0, min(40.0, (budget - cost) / 350.0))
        return 1.0 / (1.0 + math.exp(-value))

    @classmethod
    def _project_radius(cls, point, center, radius, size):
        distance = math.dist(center, point)
        if distance <= radius or distance <= 0:
            return cls._clamp(point, size)
        scale = radius / distance
        return cls._clamp(
            (center[0] + (point[0] - center[0]) * scale,
             center[1] + (point[1] - center[1]) * scale), size)

    def _phase_timing(self, world):
        """Return the observed movement phase, confidence and response floor."""
        samples = tuple(world.move_phase_samples)
        if len(samples) < 6 or len(self.move_response_ms) < 3:
            return None
        angles = [value * math.tau / MOVE_PHASE_SECONDS for value in samples]
        vector_x = sum(math.cos(angle) for angle in angles)
        vector_y = sum(math.sin(angle) for angle in angles)
        strength = math.hypot(vector_x, vector_y) / len(angles)
        if strength < .72:
            return None
        phase = (math.atan2(vector_y, vector_x) % math.tau / math.tau *
                 MOVE_PHASE_SECONDS)
        ordered = sorted(self.move_response_ms)
        floor = ordered[min(len(ordered) - 1, max(0, len(ordered) // 10))]
        return phase, strength, max(.005, min(.180, floor / 1000.0))

    def _movement_phase_ready(self, world, now):
        timing = self._phase_timing(world)
        if timing is None:
            return True
        incoming_phase, _strength, response_floor = timing
        target_phase = ((incoming_phase - response_floor - MOVE_PHASE_LEAD) %
                        MOVE_PHASE_SECONDS)
        delta = ((now % MOVE_PHASE_SECONDS - target_phase +
                  MOVE_PHASE_SECONDS / 2) % MOVE_PHASE_SECONDS -
                 MOVE_PHASE_SECONDS / 2)
        return abs(delta) <= .018

    def _steering_waypoint(self, pos, goal, center, size, reason,
                           allow_edges=False, boundary_radius=None):
        """Turn one useful route into a bounded, believable route leg."""
        distance = math.dist(pos, goal)
        if reason == 'chest':
            # The optimizer has already produced a pass beyond one or more
            # 36-unit pickup circles.  Cutting that pass into an arbitrary
            # 650-900 unit leg made the partial endpoint look like a missed
            # chest and caused the planner to turn toward another object.
            if distance <= 120:
                waypoint = goal
            else:
                ux = (goal[0] - pos[0]) / distance
                uy = (goal[1] - pos[1]) / distance
                if self.rng.random() < .58:
                    self.steer_sign *= -1
                lateral = self.rng.uniform(6, 16) * self.steer_sign
                longitudinal = self.rng.uniform(-14, 14)
                waypoint = (goal[0] + ux * longitudinal - uy * lateral,
                            goal[1] + uy * longitudinal + ux * lateral)
        elif distance <= 150:
            waypoint = goal
        else:
            # Randomness is sampled here, once per command which is actually
            # eligible for transmission.  Sampling it in ``_movement`` made
            # a 10 ms scheduler tick repeatedly change its mind before the
            # next 250 ms movement phase.
            diversion = (reason == 'patrol' and distance > 320 and
                         self.rng.random() < .12)
            step = min(distance, self.rng.uniform(
                230 if diversion else 340,
                430 if diversion else 560))
            ux = (goal[0] - pos[0]) / distance
            uy = (goal[1] - pos[1]) / distance
            base = (pos[0] + ux * step, pos[1] + uy * step)
            # About twelve percent of eligible central routes take one short
            # side of a broad triangle before converging again.  Normal legs
            # keep a smaller alternating bias.  Both retain positive progress
            # towards the useful goal, so the variation cannot turn into a
            # long backwards route or an edge excursion.
            if diversion:
                if self.rng.random() < .55:
                    self.steer_sign *= -1
                lateral = self.rng.uniform(90, 140) * self.steer_sign
            elif reason in ('chest', 'attack_range'):
                lateral = 0.0
            else:
                if self.rng.random() < .72:
                    self.steer_sign *= -1
                lateral = self.rng.uniform(28, 86) * self.steer_sign
            waypoint = (base[0] - uy * lateral, base[1] + ux * lateral)
        waypoint = self._clamp(waypoint, size)
        if not allow_edges:
            waypoint = self._project_radius(
                waypoint, center,
                self._central_radius(size) if boundary_radius is None
                else boundary_radius, size)
        return waypoint

    def _accepted_route_active(self, world, pos, now):
        """Keep one accepted leg until it is almost complete.

        The previous planner replaced an already accepted route after nearly
        every 1015 reply.  With several visible chests that repeatedly changed
        the closest target and made the ship reverse before collecting either
        one.  A newly visible chest may still replace patrol, but a useful
        accepted leg itself is allowed to finish.
        """
        if self.move_goal is None or world.move is None:
            return False
        points, began, duration_ms = world.move
        if (not points or
                math.dist(tuple(points[-1]), self.move_goal) > 40):
            return False
        finish = began + duration_ms / 1000.0
        return now < finish - .04 and math.dist(pos, self.move_goal) > 90

    @staticmethod
    def _segment_distance(point, start, end):
        length_sq = ((end[0] - start[0]) ** 2 +
                     (end[1] - start[1]) ** 2)
        if length_sq <= 0:
            return math.dist(point, start)
        fraction = (((point[0] - start[0]) * (end[0] - start[0]) +
                     (point[1] - start[1]) * (end[1] - start[1])) /
                    length_sq)
        fraction = max(0.0, min(1.0, fraction))
        projection = (start[0] + (end[0] - start[0]) * fraction,
                      start[1] + (end[1] - start[1]) * fraction)
        return math.dist(point, projection)

    @staticmethod
    def _segment_progress(point, start, end):
        """Return the unclamped progress of *point* along one route leg."""
        dx, dy = end[0] - start[0], end[1] - start[1]
        length_sq = dx * dx + dy * dy
        if length_sq <= 0:
            return 0.0
        return ((point[0] - start[0]) * dx +
                (point[1] - start[1]) * dy) / length_sq

    @staticmethod
    def _chest_clusters(rows):
        """Group nearby pickup circles without depending on packet order."""
        remaining = list(rows)
        clusters = []
        while remaining:
            cluster = [remaining.pop(0)]
            changed = True
            while changed:
                changed = False
                for row in tuple(remaining):
                    if any(math.dist(row[2], member[2]) <= CHEST_CLUSTER_LINK
                           for member in cluster):
                        cluster.append(row)
                        remaining.remove(row)
                        changed = True
            clusters.append(cluster)
        return clusters

    def _select_chest_cluster(self, pos, rows, center, strategy,
                              center_weight=.72):
        """Select a productive cluster, not merely the nearest old chest.

        Cluster size reduces route cost because one straight pass can collect
        several pickup circles.  A sharp reversal is penalized, especially
        for a lone chest, so completing a corner does not immediately send
        the ship back there for one stale object.
        """
        best = None
        for cluster in self._chest_clusters(rows):
            nearest = min(math.dist(pos, row[2]) for row in cluster)
            center_distance = sum(math.dist(center, row[2])
                                  for row in cluster) / len(cluster)
            count = len(cluster)
            cost = nearest / (1.0 + .62 * (count - 1))
            if strategy == 'fast_center':
                # Centre preference is a score, never a geometric boundary.
                # The caller reduces this weight both across waves and as the
                # current wave empties.  A small bounded variation avoids a
                # repeated mechanical route without overpowering loot value.
                cost += center_distance * max(0.0, center_weight)
                cost *= self.rng.uniform(.94, 1.06)
            if self.loot_heading is not None and nearest > 120:
                target = min(cluster, key=lambda row: math.dist(pos, row[2]))[2]
                vector = (target[0] - pos[0], target[1] - pos[1])
                length = math.hypot(*vector)
                if length:
                    dot = ((vector[0] / length) * self.loot_heading[0] +
                           (vector[1] / length) * self.loot_heading[1])
                    if dot < -.25:
                        cost += 620 if count == 1 else 180
            key = (cost, -count, nearest)
            if best is None or key < best[0]:
                best = (key, cluster)
        return best[1] if best is not None else []

    @staticmethod
    def _route_length(start, route, positions):
        total = 0.0
        point = start
        for uid in route:
            total += math.dist(point, positions[uid])
            point = positions[uid]
        return total

    @staticmethod
    def _locked_cluster_prefix(route, positions):
        """Keep the active connected chest cluster at the route front."""
        if not route:
            return route, 0
        cluster = {route[0]}
        changed = True
        while changed:
            changed = False
            for uid in route:
                if uid in cluster:
                    continue
                if any(math.dist(positions[uid], positions[member]) <=
                       CHEST_CLUSTER_LINK for member in cluster):
                    cluster.add(uid)
                    changed = True
        prefix = [uid for uid in route if uid in cluster]
        return prefix + [uid for uid in route if uid not in cluster], len(prefix)

    def _update_loot_route(self, pos, rows):
        """Keep a stable near-shortest open route through visible chests."""
        positions = {row[1]: row[2] for row in rows}
        signature = tuple(sorted((uid, point) for uid, point in positions.items()))
        if signature == self.chest_route_signature:
            return [uid for uid in self.chest_route if uid in positions]

        route = [uid for uid in self.chest_route if uid in positions]
        additions = [uid for uid in positions if uid not in route]
        if not route and additions:
            # Nearest-neighbour gives a good open route and, unlike choosing
            # the globally nearest chest every tick, retains its direction.
            point = pos
            pending = set(additions)
            route = []
            while pending:
                uid = min(pending, key=lambda item: math.dist(
                    point, positions[item]))
                pending.remove(uid)
                route.append(uid)
                point = positions[uid]
            additions = []

        route, locked_prefix = self._locked_cluster_prefix(route, positions)

        # A newly spawned chest which belongs to the active corner/cluster is
        # also completed before leaving that area.  Other discoveries are
        # inserted only after the locked prefix.
        if route and additions:
            attached = []
            locked = route[:locked_prefix]
            for uid in tuple(additions):
                if any(math.dist(positions[uid], positions[member]) <=
                       CHEST_CLUSTER_LINK for member in locked):
                    attached.append(uid)
                    additions.remove(uid)
            for uid in attached:
                route.insert(locked_prefix, uid)
                locked_prefix += 1

        # Insert newly spawned chests at the cheapest future position.  The
        # first leg is locked, so a discovery behind the ship cannot reverse
        # a route which is already being executed.
        for uid in additions:
            options = []
            first = locked_prefix if route else 0
            for at in range(first, len(route) + 1):
                candidate = route[:at] + [uid] + route[at:]
                options.append((self._route_length(pos, candidate, positions),
                                at, candidate))
            route = min(options)[2]

        # A small deterministic 2-opt pass removes obvious crossings without
        # solving an expensive travelling-salesman cycle or forcing a return
        # to the start.  The active first leg remains fixed.
        if 4 <= len(route) <= 80:
            best_length = self._route_length(pos, route, positions)
            improved = True
            passes = 0
            while improved and passes < 2:
                improved = False
                passes += 1
                for left in range(max(1, locked_prefix), len(route) - 1):
                    for right in range(left + 1, len(route)):
                        candidate = (route[:left] +
                                     list(reversed(route[left:right + 1])) +
                                     route[right + 1:])
                        length = self._route_length(pos, candidate, positions)
                        if length + 1 < best_length:
                            route, best_length = candidate, length
                            improved = True
        self.chest_route = route
        self.chest_route_signature = signature
        return list(route)

    def _route_has_collectible(self, world, pos, goal):
        return any(
            0.0 <= self._segment_progress((x, y), pos, goal) <= 1.15 and
            self._segment_distance((x, y), pos, goal) <= CHEST_PICKUP_RADIUS
            for x, y, _seen in world.chests.values())

    def _chest_pass(self, pos, rows, size):
        """Choose one short leg which can cross a local chest cluster.

        The closest useful chest remains the anchor.  A second endpoint is
        considered only inside a small local link and only when the straight
        server route still passes through the anchor's pickup circle.  The
        route target is the furthest chest on that line, so collecting the
        first chest does not cause an unnecessary 1017 replacement before
        the remaining chest is crossed.
        """
        _score, base_uid, base = min(rows)
        low, high = self.settings['chest_pass_distance']
        tail = self.rng.uniform(low, high)

        def extend(origin, target):
            gap = math.dist(origin, target)
            if gap <= 1:
                return target
            return (target[0] + (target[0] - origin[0]) * tail / gap,
                    target[1] + (target[1] - origin[1]) * tail / gap)

        def candidate(goal, fallback):
            covered = []
            for _row_score, uid, chest in rows:
                progress = self._segment_progress(chest, pos, goal)
                if (0.0 <= progress <= 1.0 and
                        self._segment_distance(chest, pos, goal) <=
                        CHEST_PICKUP_RADIUS):
                    covered.append((progress, uid))
            route_target = max(covered)[1] if covered else fallback
            return (max(1, len(covered)), math.dist(pos, goal),
                    goal, route_target)

        base_goal = self._clamp(extend(pos, base), size)
        candidates = [candidate(base_goal, base_uid)]
        for _other_score, _other_uid, other in rows:
            if other == base or math.dist(base, other) > CHEST_CLUSTER_LINK:
                continue
            goal = self._clamp(extend(base, other), size)
            if self._segment_distance(base, pos, goal) > CHEST_PICKUP_RADIUS:
                continue
            row = candidate(goal, base_uid)
            if row[0] < 2:
                continue
            candidates.append(row)
        _count, _length, goal, target = min(
            candidates, key=lambda row: (-row[0], row[1], row[3]))
        length = math.dist(pos, goal)
        if length > 1:
            self.loot_heading = ((goal[0] - pos[0]) / length,
                                 (goal[1] - pos[1]) / length)
        return goal, target

    def _movement(self, world, pos, now, working_radius,
                  combat_active=False, strategy='fast_center',
                  allow_excursion=False, alive_count=0):
        size = world.map_size
        center = (size[0] / 2, size[1] / 2)
        rows = []
        for uid, (x, y, _seen) in world.chests.items():
            chest = (x, y)
            center_distance = math.dist(center, chest)
            rows.append((math.dist(pos, chest) + center_distance * .08,
                         uid, chest))
        active_rows = [row for row in rows
                       if self.deferred_chests.get(row[1], 0.0) <= now]
        if active_rows:
            rows = active_rows

        selected = []
        if strategy == 'loot_map' and rows:
            route = self._update_loot_route(pos, rows)
            if route:
                by_uid = {row[1]: row for row in rows}
                locked = by_uid[route[0]]
                # One straight leg may cross the locked pickup circle and
                # nearby members of its cluster.  The lock is represented by
                # the smallest score so the optimizer cannot silently choose
                # a different first destination.
                selected = [(-1.0, locked[1], locked[2])]
                selected.extend(
                    row for row in rows if row[1] != locked[1] and
                    math.dist(locked[2], row[2]) <= CHEST_CLUSTER_LINK)
        elif strategy == 'fast_center' and rows:
            # Strongest near the beginning of early waves, then continuously
            # weakens as that wave empties and as the run advances.  The last
            # two waves are practically full-map loot.  There is no radius or
            # inside/outside branch, so no visible circle can emerge.
            selected = self._select_chest_cluster(
                pos, rows, center, strategy,
                center_weight=self._center_loot_weight(
                    world, alive_count))
            probability = self._fast_chest_probability(
                world, pos, selected, alive_count)
            if probability < .65 and self.rng.random() >= probability:
                selected = []
            self.excursion_target = None
        elif strategy == 'loot_map':
            self.chest_route.clear()
            self.chest_route_signature = None

        if selected:
            self.idle_until = 0.0
            self.patrol_goal = None
            goal, uid = self._chest_pass(pos, selected, size)
            return goal, 'chest', uid

        if now < self.idle_until:
            return None
        if self.patrol_goal is None or math.dist(pos, self.patrol_goal) <= 100:
            if (self.settings['idle_chance_percent'] and
                    self.rng.randrange(100) <
                    self.settings['idle_chance_percent']):
                self.idle_until = now + self._seconds('idle_ms')
                self.patrol_goal = None
                return None
            if strategy == 'loot_map' and not combat_active:
                # Explore a least-recently-used map sector only when neither
                # an enemy nor a known chest provides a useful destination.
                candidates = []
                for sx in range(1, 5):
                    for sy in range(1, 5):
                        point = (size[0] * sx / 5, size[1] * sy / 5)
                        sector = (sx, sy)
                        candidates.append((self.sector_visits.get(sector, 0.0),
                                           -math.dist(pos, point), sector,
                                           point))
                _seen, _distance, sector, point = min(candidates)
                self.sector_visits[sector] = now
                self.patrol_goal = self._clamp(point, size)
            else:
                angle = self.rng.uniform(0, math.tau)
                low, high = self.settings['patrol_radius']
                if strategy == 'fast_center':
                    # Most quiet time is spent moving in a very small central
                    # area.  Rare configured pauses let approaching NPCs enter
                    # the same drop zone without making the ship a statue.
                    bounded_high = min(high, FAST_CENTER_PATROL_RADIUS)
                else:
                    bounded_high = min(high, working_radius)
                bounded_low = min(low, bounded_high)
                radius = self.rng.uniform(bounded_low, bounded_high)
                self.patrol_goal = self._clamp(
                    (center[0] + math.cos(angle) * radius,
                     center[1] + math.sin(angle) * radius), size)
        return self.patrol_goal, 'patrol', None

    def _attack_approach(self, world, pos, uid, npc, now, center_limit=None):
        if (self.pending_move is not None and
                self.pending_move['reason'] == 'attack_range' and
                self.pending_move['target'] == uid):
            return (self.pending_move['goal'], 'attack_range', uid)
        target = npc.position(now)
        distance = math.dist(pos, target)
        if distance <= self.attack_range or distance <= 0:
            return None
        stop_range = max(380, self.attack_range - 70)
        travel = max(0.0, distance - stop_range)
        goal = (pos[0] + (target[0] - pos[0]) * travel / distance,
                pos[1] + (target[1] - pos[1]) * travel / distance)
        # Target selection already applies the current centre preference.
        # Projecting a chosen approach onto one exact radius created the
        # visible circular wall reported in the live game.
        self.idle_until = 0.0
        self.patrol_goal = None
        return self._clamp(goal, world.map_size), 'attack_range', uid

    def command_failed(self, command, now):
        """Make a transport failure retry the full logical command safely."""
        if command.kind == 'attack':
            if command.reason == 'target_selected':
                self.target = None
                self.switch_ready_at = now
            else:
                self.attack_retry_at = now
        elif command.kind == 'move':
            self.pending_move = None
            self.move_goal = None
            self.move_reason = ''
            self.move_target = None

    def mark_dispatched(self, command, write_mono):
        """Anchor feature deadlines to the actual game-socket write.

        The attack command is written before a movement command from the same
        decision.  A slow drain must not consume the movement ACK timeout or
        the attack retry interval before that later command reaches the
        socket.
        """
        write_mono = float(write_mono)
        if command.kind == 'attack':
            if command.reason == 'target_selected' and self.target == command.target:
                self.target_since = write_mono
            if self.target == command.target:
                self.attack_retry_at = write_mono + command.retry_delay
            return
        if command.kind != 'move' or self.pending_move is None:
            return
        try:
            goal = struct.unpack('>hh', command.messages[0][1])
        except (IndexError, struct.error):
            return
        pending = self.pending_move
        if (pending['goal'] == goal and pending['reason'] == command.reason and
                pending['target'] == command.target):
            pending['deadline'] = write_mono + command.response_timeout
            pending['sent_at'] = write_mono

    def manual_movement(self, now):
        """Let a human movement override server navigation, not combat."""
        self.pending_move = None
        self.move_goal = None
        self.move_reason = ''
        self.move_target = None
        self.patrol_goal = None
        self.manual_quiet_until = max(
            self.manual_quiet_until, now + MANUAL_MOVE_QUIET)

    def _remember_pending_move(self, now):
        """Keep enough history to distinguish a late VPS route reply.

        A combat-state change can supersede an unconfirmed server movement.
        The old 1015 may then arrive after the replacement was written.  It
        is not manual movement and must not impose the 2.5 second manual
        quiet period while an NPC is waiting out of range.
        """
        pending = self.pending_move
        if pending is None:
            return
        expires = now + SUPERSEDED_MOVE_GRACE
        self.superseded_move_goals = [
            row for row in self.superseded_move_goals if row[1] > now]
        self.superseded_move_goals.append((pending['goal'], expires))
        self.superseded_move_goals = self.superseded_move_goals[-8:]

    def _observe_pending_move(self, world, now):
        self.superseded_move_goals = [
            row for row in self.superseded_move_goals if row[1] > now]
        pending = self.pending_move
        if pending is None:
            return
        target_gone = (
            pending['reason'] == 'chest' and
            pending['target'] not in world.chests or
            pending['reason'] == 'attack_range' and
            pending['target'] not in world.npcs)
        if pending['generation'] != world.generation or target_gone:
            self._remember_pending_move(now)
            self.pending_move = None
            self.move_goal = None
            self.move_reason = ''
            self.move_target = None
            return
        confirmation = world.last_move_confirmation
        if (confirmation is not None and
                confirmation['seq'] > pending['confirmation_seq']):
            if math.dist(confirmation['destination'], pending['goal']) <= 40:
                sent_at = pending.get('sent_at')
                if sent_at is not None and confirmation['began'] >= sent_at:
                    self.move_response_ms.append(
                        (confirmation['began'] - sent_at) * 1000.0)
                self.pending_move = None
                self.move_goal = pending['goal']
                self.move_reason = pending['reason']
                self.move_target = pending['target']
                self.next_steer_at = max(
                    self.next_steer_at,
                    confirmation['began'] + self.rng.uniform(.20, .29))
            elif any(math.dist(confirmation['destination'], goal) <= 40
                     for goal, _expires in self.superseded_move_goals):
                # This is the ordered reply to a route which the planner
                # intentionally superseded.  Keep waiting for the current
                # route instead of treating our own late ACK as a person.
                pending['confirmation_seq'] = confirmation['seq']
            else:
                # Another movement superseded this route.  Replan from the
                # new authoritative path after the normal manual quiet time.
                self.pending_move = None
                self.manual_movement(confirmation['began'])
            return
        if now >= pending['deadline']:
            # There is no matching 1015 acknowledgement.  Invalidate the
            # route and choose it again from current authoritative geometry.
            self._remember_pending_move(now)
            self.pending_move = None
            self.move_goal = None
            self.move_reason = ''
            self.move_target = None
            # A timeout of exactly two 250 ms slots can retry forever at the
            # same rejected phase.  This short non-periodic delay guarantees
            # another phase even before enough samples exist for calibration.
            self.next_steer_at = now + self.rng.uniform(.025, .11)

    def decide(self, world, now):
        self.last_decide_at = now
        settings = self.settings
        if (not settings['enabled'] or settings['mode'] != 'bonus_fast' or
                world.map_id != 13 or world.map_size is None):
            if self.target is not None or self.move_goal is not None:
                self.reset()
            return ()
        if self.generation != world.generation:
            self.reset()
            self.generation = world.generation
            self.map_ready_at = now + self._seconds('map_ready_ms')
        if now < self.map_ready_at:
            return ()
        pos = world.position(now)
        if pos is None:
            return ()
        self._observe_pending_move(world, now)
        if world.reward_available:
            self.target = None
            self.pending_move = None
            self.move_goal = None
            self.move_reason = ''
            self.move_target = None
            self.patrol_goal = None
            return ()
        commands = []

        strategy = settings['bonus_strategy']
        center = (world.map_size[0] / 2, world.map_size[1] / 2)
        alive = {uid: npc for uid, npc in world.npcs.items() if npc.hp > 0}
        combat_active = bool(alive)
        if combat_active != self.combat_active:
            self.combat_active = combat_active
            # A chest leg remains useful while combat starts because attack
            # packets are independent.  Only an aimless patrol is replanned.
            if self.move_reason == 'patrol' or (
                    self.pending_move is not None and
                    self.pending_move['reason'] == 'patrol'):
                self._remember_pending_move(now)
                self.pending_move = None
                self.move_goal = None
                self.move_reason = ''
                self.move_target = None
            self.patrol_goal = None
            self.idle_until = 0.0
        abort = world.last_attack_abort
        if abort is not None and abort['seq'] > self.attack_abort_seq:
            self.attack_abort_seq = abort['seq']
            if (self.target is not None and abort['reason'] == 1 and
                    abort['time'] >= self.target_since):
                self.attack_range = max(
                    560.0, min(self.attack_range,
                               self.target_distance - 25))
                self.target = None
                self.switch_ready_at = now + self._seconds(
                    'target_switch_ms')
        working_radius = (math.hypot(*world.map_size)
                          if strategy == 'loot_map'
                          else self._working_radius(world, len(alive)))
        hold_final_for_loot = bool(
            strategy == 'loot_map' and len(alive) == 1 and world.chests)
        finish_now = 0 < len(alive) <= 3
        eligible = {}
        for uid, npc in alive.items():
            if hold_final_for_loot:
                continue
            npc_position = npc.position(now)
            if (strategy == 'loot_map' or finish_now or
                    math.dist(center, npc_position) <= working_radius):
                eligible[uid] = npc
        rows = []
        for uid, npc in eligible.items():
            npc_position = npc.position(now)
            distance = math.dist(pos, npc_position)
            center_distance = math.dist(center, npc_position)
            priority = (distance if strategy == 'loot_map' else
                        center_distance * 1.35 + distance * .35)
            rows.append((priority, distance, uid, npc))
        rows.sort()
        final_wave = world.wave >= BONUS_FINAL_WAVE
        if final_wave and rows:
            anchor = rows[0][3].position(now)
            if (self.final_anchor is None or
                    math.dist(anchor, self.final_anchor) > 300):
                self.patrol_goal = None
            self.final_anchor = anchor
        if final_wave and 0 < len(rows) <= 2:
            self.final_combat_started = True
        if self.target not in eligible:
            if self.target is not None:
                self.switch_ready_at = now + self._seconds(
                    'target_switch_ms')
            self.target = None
        approach = None
        if rows:
            locked = next((row for row in rows if row[2] == self.target and
                           row[1] <= self.attack_range), None)
            _priority, distance, uid, npc = (locked or
                (max(rows, key=lambda row: row[3].hp)
                 if final_wave and len(rows) == 2 else rows[0]))
            ready = self.target_ready.get(uid)
            if ready is None:
                ready = npc.first_seen + self._seconds(
                    'target_acquire_ms')
                self.target_ready[uid] = ready
            if distance <= self.attack_range:
                if self.target != uid and now >= max(ready, self.switch_ready_at):
                    retry_delay = self._seconds('attack_retry_ms')
                    commands.append(AutopilotCommand(
                        'attack', ((1019, struct.pack('>I', uid)), (1023, b'')),
                        'target_selected', uid, retry_delay=retry_delay))
                    self.target = uid
                    self.target_since = now
                    self.target_distance = distance
                    self.attack_retry_at = now + retry_delay
                elif self.target == uid and now >= self.attack_retry_at:
                    retry_delay = self._seconds('attack_retry_ms')
                    commands.append(AutopilotCommand(
                        'attack', ((1023, b''),), 'attack_retry', uid,
                        retry_delay=retry_delay))
                    self.attack_retry_at = now + retry_delay
            elif distance > self.attack_range and now >= ready:
                center_limit = (None if strategy == 'loot_map' else
                                working_radius)
                approach = self._attack_approach(
                    world, pos, uid, npc, now, center_limit=center_limit)

        # If a completed chest leg did not remove its target, defer that lone
        # stale object before choosing another route.  This prevents a sharp
        # U-turn to the corner just traversed while still allowing a later
        # cleanup if it remains useful.
        if (self.move_reason == 'chest' and
                self.move_target in world.chests and world.move is not None):
            _points, began, duration_ms = world.move
            if now >= began + duration_ms / 1000.0 + .15:
                self.deferred_chests[self.move_target] = now + 8.0
                self.move_goal = None
                self.move_reason = ''
                self.move_target = None
        self.deferred_chests = {
            uid: expires for uid, expires in self.deferred_chests.items()
            if uid in world.chests and expires > now}

        # A collected target does not invalidate a useful multi-chest line.
        # It is superseded only when no remaining pickup circle intersects it.
        if (self.pending_move is not None and
                self.pending_move['reason'] == 'chest' and
                self.pending_move['target'] not in world.chests and
                not self._route_has_collectible(
                    world, pos, self.pending_move['goal'])):
            self._remember_pending_move(now)
            self.pending_move = None
            self.move_goal = None
            self.move_reason = ''
            self.move_target = None
        urgent_finish = bool(finish_now and approach is not None)
        if urgent_finish and self.pending_move is not None:
            pending_route = (self.pending_move['goal'],
                             self.pending_move['reason'],
                             self.pending_move['target'])
            # Do not replace an almost identical accepted destination.  Apart
            # from visible twitching, two goals inside the 1015 tolerance are
            # impossible to disambiguate when the older reply arrives late.
            same_destination = math.dist(
                self.pending_move['goal'], approach[0]) <= 120
            if pending_route != approach and not same_destination:
                self._remember_pending_move(now)
                self.pending_move = None
                self.move_goal = None
                self.move_reason = ''
                self.move_target = None
                self.patrol_goal = None
                self.idle_until = 0.0
        if self.pending_move is not None or now < self.manual_quiet_until:
            return tuple(commands)
        accepted_route = (self._accepted_route_active(world, pos, now) and
                          not urgent_finish)
        if accepted_route:
            # Refresh the same productive route on the next observed 250 ms
            # movement phase.  Do not rerun chest selection while a useful
            # pass is active.
            loot_movement = (
                self.route_goal or self.move_goal,
                self.route_reason or self.move_reason,
                self.route_target if self.route_reason else self.move_target)
        else:
            central_enemy = any(
                math.dist(center, npc.position(now)) <= working_radius
                for npc in alive.values()) if strategy == 'fast_center' else False
            loot_movement = self._movement(
                world, pos, now, working_radius,
                combat_active=combat_active, strategy=strategy,
                allow_excursion=not central_enemy,
                alive_count=len(alive))
        movement = loot_movement
        if approach is not None:
            self.idle_until = 0.0
            movement = approach
            # In the map-loot mode one productive chest line may be taken on
            # the way to an out-of-range enemy.  Combat still wins whenever
            # the detour would materially delay reaching attack range.
            if (strategy == 'loot_map' and not finish_now and
                    loot_movement is not None and
                    loot_movement[1] == 'chest'):
                chest_goal = loot_movement[0]
                attack_goal = approach[0]
                direct = max(1.0, math.dist(pos, attack_goal))
                via = (math.dist(pos, chest_goal) +
                       math.dist(chest_goal, attack_goal))
                if via <= direct * 1.24:
                    movement = loot_movement
        if movement is None:
            return tuple(commands)
        goal, reason, target = movement
        logical_route = (
            self.route_goal, self.route_reason, self.route_target)
        if not accepted_route or movement != logical_route:
            self.route_goal = goal
            self.route_reason = reason
            self.route_target = target
        if (now < self.next_steer_at or
                not self._movement_phase_ready(world, now)):
            return tuple(commands)
        # The useful goal is already center-weighted.  Clamp only to the real
        # map, never to an artificial circle.
        allow_edges = True
        command_goal = self._steering_waypoint(
            pos, goal, center, world.map_size, reason,
            allow_edges=allow_edges,
            boundary_radius=None if allow_edges else working_radius)
        if (command_goal != self.move_goal or reason != self.move_reason or
                target != self.move_target or accepted_route):
            commands.append(AutopilotCommand(
                'move', ((1017, struct.pack('>hh', *command_goal)),), reason, target,
                response_timeout=MOVE_RESPONSE_TIMEOUT))
            self.pending_move = {
                'goal': command_goal,
                'reason': reason,
                'target': target,
                'generation': world.generation,
                'confirmation_seq': world.move_confirmation_seq,
                'deadline': now + MOVE_RESPONSE_TIMEOUT,
                'sent_at': now,
            }
        return tuple(commands)
