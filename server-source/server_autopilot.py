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
    from .ballad_chart import BalladChart
    from .autopilot_settings import (PATROL_MAX, ballad_progress,
                                     normalize_autopilot_settings, patrol_distance)
    from .ballad_tactics import (ApproachWatch, EdgeCoverage, MotionBudget, PassageMemory, TurnClock,
                                  pickup_before_intercept)
else:
    from ballad_chart import BalladChart
    from autopilot_settings import (PATROL_MAX, ballad_progress,
                                    normalize_autopilot_settings, patrol_distance)
    from ballad_tactics import (ApproachWatch, EdgeCoverage, MotionBudget, PassageMemory, TurnClock,
                                 pickup_before_intercept)


LOOT_GRAPHICS = frozenset((1, 4, 5, 6, 11, 12, 13, 14, 15, 30))
BONUS_ATTACK_RANGE = 720
BONUS_FINAL_WAVE = 9
# Observed Ballad wave sizes. A hint for choosing loot while ships close,
# never evidence of a kill, a wave change or a completed map.
BALLAD_WAVE_SIZES = (21, 17, 16, 16, 16, 16, 12, 15, 2)
MOVE_RESPONSE_TIMEOUT = 0.43
MANUAL_MOVE_QUIET = 2.5
SUPERSEDED_MOVE_GRACE = 3.0
CHEST_PICKUP_RADIUS = 36.0
CHEST_CLUSTER_LINK = 320.0
CHEST_DEFER_SECONDS = 1.65
LOOT_MEMORY_SECONDS = 270.0
LOOT_VISIBILITY_EXIT = 850.0
LOOT_RECHECK_DISTANCE = 720.0
MOVE_PHASE_SECONDS = 0.250
# A ship at the visibility edge can return on the next world update.
VISIBILITY_GRACE = MOVE_PHASE_SECONDS + .065
TAIL_SEARCH_SECONDS = 4.
SPAWN_SPREAD_SECONDS = 6 * MOVE_PHASE_SECONDS
OPTIONAL_STEER_SECONDS = (.27, .69)
STEER_PERIOD = .495
CENTRAL_RADIUS_FRACTION = 0.22
FAST_CENTER_INNER_RADIUS = 380.0
FAST_CENTER_OUTER_RADIUS = 620.0
FAST_CENTER_PATROL_RADIUS = PATROL_MAX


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
        self.chart = BalladChart()
        self.map_id = None
        self.map_size = None
        self.wave = 0
        self.position_value = None
        self.move = None
        self.move_confirmation_seq = 0
        self.last_move_confirmation = None
        self.move_phase_samples = deque(maxlen=80)
        self.travel_speed = 381.
        self.npcs = {}
        self.wave_seen = set()
        self.wave_kills = set()
        self.lost_positions = {}
        self.last_kill_at = None
        self.last_hidden = None
        self.last_near_removal = None
        self.chests = {}
        self.unseen_loot = {}
        self.reward_available = False
        self.generation = 0
        self.attack_abort_seq = 0
        self.last_attack_abort = None

    def ballad_chart_active(self):
        return self.map_id == 13 and self.map_size == (4800, 4800)

    def reset(self, map_id, map_size, wave=0):
        self.map_id = map_id
        self.map_size = tuple(map_size) if map_size is not None else None
        self.wave = int(wave or 0)
        self.position_value = None
        self.move = None
        self.move_confirmation_seq = 0
        self.last_move_confirmation = None
        self.move_phase_samples.clear()
        self.travel_speed = 381.
        self.npcs.clear()
        self._reset_wave_progress()
        self.last_hidden = None
        self.last_near_removal = None
        self.chests.clear()
        self.unseen_loot.clear()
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
        if self.wave != next_wave:
            self._reset_wave_progress()
            self.last_hidden = None
            self.last_near_removal = None
        self.wave = next_wave
        return False

    def _reset_wave_progress(self):
        self.wave_seen.clear()
        self.wave_kills.clear()
        self.lost_positions.clear()
        self.last_kill_at = None

    def briefly_hidden(self, uid, now):
        hidden = self.last_hidden
        return bool(hidden and uid == hidden[0] and self.wave == hidden[1]
                    and not self.npcs and now < hidden[2])

    def _hidden_kill(self, uid, hp):
        if hp == 0:
            self.lost_positions.pop(uid, None)
        if hp == 0 and self.last_hidden and uid == self.last_hidden[0]:
            self.last_hidden = None
            return True
        return False

    def position(self, now):
        return moving_position(*self.move, now) if self.move else self.position_value

    def apply(self, kind, data, now):
        if kind == 1077 and len(data) == 8 and self.map_id == 13 and self.map_size:
            # StopShip also supplies the stationary spawn before the first path.
            uid, x, y = struct.unpack('>Ihh', data)
            if (uid != self.owner_uid or not uid or
                    not (0 <= x < self.map_size[0] and 0 <= y < self.map_size[1])):
                return False
            self.position_value = (x, y)
            if self.ballad_chart_active():
                self.chart.water(self.position_value)
            self.move = None
            return True
        if kind == 1012:
            row = read_object(data)
            if row is None:
                return False
            uid = row['uid']
            if uid == self.owner_uid:
                self.position_value = row['x'], row['y']
                if self.ballad_chart_active():
                    self.chart.water(self.position_value)
                self.move = None
            elif row['kind'] in (0, 1) and not row['human']:
                self.lost_positions.pop(uid, None)
                if self.map_id == 13:
                    self.wave_seen.add(uid)
                self.last_hidden = None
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
                if self.ballad_chart_active():
                    for point in points:
                        self.chart.water(point)
                self.move = points, now, duration
                if duration >= 250:
                    speed = sum(math.dist(a, b) for a, b in zip(points, points[1:])) * 1000 / duration
                    if speed > 0:
                        self.travel_speed = speed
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
            removed = self.npcs.pop(uid, None)
            # Visibility loss is not a kill. Never keep a hidden NPC in
            # the attack list, only protect the course we already chose.
            if kind == 1014 and removed and removed.hp > 0:
                # The penultimate opponent can still be visible at this
                # point. Remember the sighting separately from firing state.
                if self.map_id == 13 and uid in self.wave_seen and uid not in self.wave_kills:
                    self.lost_positions[uid] = (removed.position(now), now)
                    if len(self.lost_positions) > 4:
                        self.lost_positions.pop(next(iter(self.lost_positions)))
                if not self.npcs:
                    self.last_hidden = (uid, self.wave, now + VISIBILITY_GRACE)
            elif kind == 1031:
                # HP may already be zero and the NPC removed. A visibility
                # loss alone or a duplicate destruction must not count.
                if uid in self.wave_seen and uid not in self.wave_kills:
                    self.wave_kills.add(uid)
                    self.last_kill_at = now
                self._hidden_kill(uid, 0)
            return True
        if kind == 1153 and len(data) >= 8:
            uid, hp = struct.unpack_from('>II', data)
            if self._hidden_kill(uid, hp):
                return True
            if uid in self.npcs and hp <= self.npcs[uid].maximum:
                self.npcs[uid].hp = hp
                if hp == 0:
                    self.npcs.pop(uid, None)
                return True
        if kind == 1152 and len(data) >= 13:
            uid, _graphic, hp, maximum = struct.unpack_from('>IBII', data)
            if maximum <= 100_000_000 and self._hidden_kill(uid, hp):
                return True
            if uid in self.npcs and 0 <= hp <= maximum <= 100_000_000:
                self.npcs[uid].hp = hp
                self.npcs[uid].maximum = maximum
                if hp == 0:
                    self.npcs.pop(uid, None)
                return True
        if kind == 1025 and len(data) >= 17:
            _source, target, _kind, _ammo, _impact, hp, _flags = (
                struct.unpack_from('>IIBhBiB', data))
            if self._hidden_kill(target, hp):
                return True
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
                self.unseen_loot.pop(uid, None)
                self.chests[uid] = (x, y, now)
                if self.ballad_chart_active():
                    self.chart.water((x, y))
                return True
        if kind == 1067 and len(data) >= 4:
            uid = struct.unpack_from('>I', data)[0]
            row = self.chests.pop(uid, None)
            pos = self.position(now)
            if row and pos and math.dist(pos, row[:2]) <= CHEST_PICKUP_RADIUS:
                self.last_near_removal = now
            if (self.map_id == 13 and row and pos and
                    math.dist(pos, row[:2]) >= LOOT_VISIBILITY_EXIT):
                # Removal at the edge often means loss of sight. Keep a
                # search hint only; never let hints postpone the final NPC.
                self.unseen_loot[uid] = (row[:2], now, self.wave)
                if len(self.unseen_loot) > 512:
                    self.unseen_loot.pop(next(iter(self.unseen_loot)))
            return True
        if kind == 1186 and self.map_id == 13:
            self.lost_positions.clear()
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
        self.in_range_since = {}
        self.range_margin = {}
        self.watch = ApproachWatch()
        self.coverage = EdgeCoverage()
        self.motion = MotionBudget()
        self.passage = PassageMemory()
        self.turn_clock = TurnClock()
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
        self.refresh_at = 0.0
        self.steer_budget_at = 0.0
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
        self.deferred_chests = {}
        self.loot_heading = None
        self.chest_route = []
        self.chest_route_signature = None
        self.crossing = None
        self.stall_event = None
        self.failed_markers = deque(maxlen=4)
        self.suspect_markers = ()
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
            self.passage.restart()
            self.deferred_chests.clear()
            self.loot_heading = None
            self.chest_route.clear()
            self.chest_route_signature = None
        return changed

    def reset(self):
        self.generation = None
        self.map_ready_at = 0.0
        self.target = None
        self.in_range_since.clear()
        self.range_margin.clear()
        self.watch.reset()
        self.coverage = EdgeCoverage()
        self.motion = MotionBudget()
        self.passage = PassageMemory()
        self.turn_clock = TurnClock()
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
        self.refresh_at = 0.0
        self.steer_budget_at = 0.0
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
        self.deferred_chests.clear()
        self.loot_heading = None
        self.chest_route.clear()
        self.chest_route_signature = None
        self.crossing = None
        self.stall_event = None
        self.failed_markers = deque(maxlen=4)
        self.suspect_markers = ()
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
        configured = self.settings['route_radius']
        return min(configured, min(size) * CENTRAL_RADIUS_FRACTION)

    def _working_radius(self, world, alive_count):
        """Return the shared combat/loot radius for the fast centre mode."""
        if world.wave != self.wave_number:
            self.wave_number = world.wave
            self.wave_peak_alive = 0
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
        maturity, cleared = ballad_progress(
            world.wave, alive_count, self.wave_peak_alive, BONUS_FINAL_WAVE)
        weight = (1.1 - 1.04 * maturity ** 2) * (1 - .5 * cleared)
        return weight * (1 - .24 * (1 - maturity))

    def _fast_chest_margin(self, world, pos, point, neighbours, alive_count):
        """Price the outward trip, return and extra travel for incoming NPCs."""
        center = tuple(v / 2 for v in world.map_size)
        nearest = math.dist(pos, point)
        radial = math.dist(center, point)
        radius = math.dist(pos, center)
        detour = max(0., nearest + radial - radius)
        maturity, cleared = ballad_progress(
            world.wave, alive_count, self.wave_peak_alive, BONUS_FINAL_WAVE)
        weight = self._center_loot_weight(world, alive_count)
        # Later on, the return journey is only a fraction of a round trip.
        # Nearby drops add value with diminishing returns, even beyond four.
        density = math.log1p(neighbours)
        budget = (1080 + 410 * cleared + 480 * maturity +
                  (390 + 590 * maturity ** 2 + 190 * cleared) * density)
        farthest = math.hypot(*(half + abs(value - half)
                                for half, value in zip(center, point)))
        delay = ((farthest - math.hypot(*center)) * (1 - cleared) *
                 alive_count / (alive_count + 2) * min(1., detour / max(1., nearest)))
        cost = (nearest * .34 + (.34 - .30 * maturity ** 2) * detour +
                weight * (radial ** 2 / (min(world.map_size) / 4) + delay) -
                .9 * max(0, radius - radial))
        return budget - cost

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
        floor = ordered[0]
        return phase, strength, max(.005, min(.180, floor / 1000.0))

    def _movement_phase_ready(self, world, now):
        # The phase predicts where the turn takes effect, not when to click.
        return now >= self.next_steer_at

    def _turn_at(self, world, now):
        if self.turn_clock.by_write:
            return now
        timing = self._phase_timing(world)
        if timing is None:
            return now
        phase, _, floor = timing
        return now + floor + (phase - now - floor) % MOVE_PHASE_SECONDS

    def _steering_waypoint(self, pos, goal, center, size, reason,
                           allow_edges=False, boundary_radius=None, pickups=()):
        """Turn one useful route into a bounded, believable route leg."""
        distance = math.dist(pos, goal)
        if reason == 'chest':
            # The optimizer has already produced a pass beyond one or more
            # 36-unit pickup circles.  Cutting that pass into an arbitrary
            # 650-900 unit leg made the partial endpoint look like a missed
            # chest and caused the planner to turn toward another object.
            if distance <= 45:
                waypoint = goal
            else:
                ux = (goal[0] - pos[0]) / distance
                uy = (goal[1] - pos[1]) / distance
                if self.rng.random() < .58:
                    self.steer_sign *= -1
                # Vary the overrun more than the heading. Check every
                # intersected pickup after rounding and map-edge clipping.
                covered = [p for p in pickups if
                           self._segment_distance(p, pos, goal) <= CHEST_PICKUP_RADIUS]
                previous = self.move_goal if self.move_reason == reason else None
                spread = min(115, distance * .24) * self.rng.uniform(.75, 1)
                angle = math.radians(self.rng.uniform(3, 10))
                back, ahead = min(180, distance * .40), min(110, distance * .08)
                if covered:
                    # Preserve enough runway for the removal and next turn.
                    far = max(self._segment_progress(p, pos, goal) for p in covered)
                    back = min(back, max(0., distance * (1 - far) - 125))
                offsets = (self.rng.uniform(-back, ahead), -back, ahead, 0)
                # On long solo approaches even 8% of the heading correction
                # can miss the inner pickup margin. Halve it before falling
                # back to a straight line. Keep multi-pickup corridors intact.
                factors = ((1, -.65, .35, -.15, .08, -.04, .02, -.01, 0)
                           if len(covered) == 1 else (1, -.65, .35, -.15, .08, 0))
                waypoint = goal
                best = math.dist(previous, goal) if previous else -1
                for longitudinal in offsets:
                    lateral = (distance + longitudinal) * math.tan(angle) * self.steer_sign
                    if not covered:
                        lateral = max(-32, min(32, lateral))
                    for factor in factors:
                        candidate = self._clamp((
                            goal[0] + ux * longitudinal - uy * lateral * factor,
                            goal[1] + uy * longitudinal + ux * lateral * factor), size)
                        delta = math.dist(previous, candidate) if previous else spread
                        if delta < best and delta < spread:
                            continue
                        if (math.dist(pos, candidate) <= distance * 1.10 and
                                all(self._segment_distance(p, pos, candidate)
                                    <= max(13, self._segment_distance(p, pos, goal)) and
                                    self._segment_progress(p, pos, candidate) <= 1
                                    for p in covered)):
                            waypoint, best = candidate, delta
                            break
                    if best >= spread:
                        break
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
            elif reason == 'attack_range':
                # Only bend intermediate legs. Keep the final firing position,
                # obstacle clearance and any pickups on the original course.
                margin = min(CHEST_PICKUP_RADIUS / 3, (distance - step) * .04)
                if margin >= 1:
                    side = self.rng.uniform(.5, 1.) * margin * self.steer_sign
                    trial = self._clamp((base[0] - uy * side, base[1] + ux * side), size)
                    if (not self.passage.blocked(pos, trial)
                            and not self.passage.blocked(trial, goal)
                            and all(self._segment_distance(p, pos, goal) > CHEST_PICKUP_RADIUS
                                    or self._segment_distance(p, pos, trial) <= CHEST_PICKUP_RADIUS
                                    or self._segment_distance(p, trial, goal) <= CHEST_PICKUP_RADIUS
                                    for p in pickups)):
                        base = trial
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

    def _water_marker(self, world, pos, point, reason, target):
        """Shorten a risky overrun without cutting off a pickup disk."""
        size = world.map_size
        if not world.ballad_chart_active() or not world.chart.risky(point):
            return point
        length = math.dist(pos, point)
        if length < 1:
            return point
        # A visible pickup is evidence of water even if the old outline
        # is wrong. Keep every disk that the original course would cross.
        disks = []
        if reason == 'chest':
            disks = [row[:2] for row in world.chests.values()
                     if self._segment_distance(row[:2], pos, point) <= CHEST_PICKUP_RADIUS]
        def preserves(candidate):
            return all(self._segment_distance(p, pos, candidate) <= CHEST_PICKUP_RADIUS
                       for p in disks)

        ux, uy = (point[0] - pos[0]) / length, (point[1] - pos[1]) / length
        for back in range(24, int(length) - 60, 24):
            short = self._clamp((point[0] - ux * back, point[1] - uy * back), size)
            if (not world.chart.risky(short) and not self.passage.blocked(pos, short)
                    and preserves(short)):
                return short
        if disks:
            # Try the last projection, then the actual visible pickup.
            last = max(disks, key=lambda p: self._segment_progress(p, pos, point))
            t = max(0., min(1., self._segment_progress(last, pos, point)))
            foot = self._clamp((pos[0] + ux * length * t, pos[1] + uy * length * t), size)
            for candidate in sorted((foot, last), key=world.chart.risky):
                if (math.dist(candidate, pos) > CHEST_PICKUP_RADIUS and
                        not self.passage.blocked(pos, candidate) and preserves(candidate)):
                    return candidate
            if target in world.chests:
                return world.chests[target][:2]
        # No safe point along the line. Step around the obstacle.
        for theta in (.65, -.65, 1.25, -1.25, 1.8, -1.8, math.pi):
            a = math.atan2(uy, ux) + theta
            step = min(260, length)
            side = self._clamp((pos[0] + step * math.cos(a), pos[1] + step * math.sin(a)), size)
            if (math.dist(pos, side) > 60 and not world.chart.risky(side)
                    and not self.passage.blocked(pos, side)):
                return side
        return point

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

    def _select_chest_cluster(self, pos, rows, center,
                              center_weight=.72, exploration=None):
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
            # Compare travel per expected pickup. Cap the benefit of a long
            # chain by weighting only neighbours of the first pickup.
            first = min(cluster, key=lambda row: math.dist(pos, row[2]))[2]
            yield_units = sum(1 / (1 + (math.dist(first, row[2]) /
                                     CHEST_CLUSTER_LINK) ** 2) for row in cluster)
            # Price the first leg separately from the discounted neighbours.
            # A distant chain should not routinely displace a nearby pickup.
            cost = (nearest + 70) / (1 + .40 * (yield_units - 1))
            cost += .44 * center_weight * center_distance * (
                .65 + center_distance / max(1, min(center)))
            if exploration:
                cost *= 1 - .30 * max(exploration[row[1]] for row in cluster)
            cost *= self.rng.uniform(.97, 1.03)
            if self.loot_heading is not None and nearest > 120:
                target = min(cluster, key=lambda row: math.dist(pos, row[2]))[2]
                vector = (target[0] - pos[0], target[1] - pos[1])
                length = math.hypot(*vector)
                if length:
                    dot = ((vector[0] / length) * self.loot_heading[0] +
                           (vector[1] / length) * self.loot_heading[1])
                    if dot < -.25:
                        # A full reversal costs more than a lateral turn.
                        cost += (310 if count == 1 else 180) * (-dot)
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
            first = locked_prefix if route else 0
            def insertion_cost(at):
                prev = positions[route[at - 1]] if at else pos
                extra = math.dist(prev, positions[uid])
                if at < len(route):
                    nxt = positions[route[at]]
                    extra += math.dist(positions[uid], nxt) - math.dist(prev, nxt)
                return extra
            route.insert(min(range(first, len(route) + 1), key=insertion_cost), uid)

        # A small deterministic 2-opt pass removes obvious crossings without
        # solving an expensive travelling-salesman cycle or forcing a return
        # to the start.  The active first leg remains fixed.
        if 4 <= len(route) <= 80:
            improved = True
            passes = 0
            while improved and passes < 2:
                improved = False
                passes += 1
                for left in range(max(1, locked_prefix), len(route) - 1):
                    for right in range(left + 1, len(route)):
                        # Reversal preserves every internal edge length.
                        prev = positions[route[left - 1]]
                        a, b = positions[route[left]], positions[route[right]]
                        gain = math.dist(prev, a) - math.dist(prev, b)
                        if right + 1 < len(route):
                            nxt = positions[route[right + 1]]
                            gain += math.dist(b, nxt) - math.dist(a, nxt)
                        if gain > 1:
                            route[left:right + 1] = reversed(route[left:right + 1])
                            improved = True
        self.chest_route = route
        self.chest_route_signature = signature
        return list(route)

    def _route_has_collectible(self, world, pos, goal):
        return any(
            0.0 <= self._segment_progress((x, y), pos, goal) <= 1.15 and
            self._segment_distance((x, y), pos, goal) <= CHEST_PICKUP_RADIUS
            for x, y, _seen in world.chests.values())

    def _pickup_corridor(self, pos, anchor, points, size, tail, required=()):
        """Find a common heading through as many pickup disks as possible.

        Each disk subtends one angular interval. Between consecutive endpoints
        membership is constant. Use the midpoint for clearance, then validate
        the rounded, map-clipped segment. Never sacrifice the locked pickups.
        """
        axis = math.atan2(anchor[1] - pos[1], anchor[0] - pos[0])
        intervals = []
        cuts = set()
        for point in points:
            gap = math.dist(pos, point)
            if gap <= CHEST_PICKUP_RADIUS:
                continue
            angle = math.remainder(
                math.atan2(point[1] - pos[1], point[0] - pos[0]) - axis, math.tau)
            width = math.asin((CHEST_PICKUP_RADIUS - 1) / gap)
            lo, hi = angle - width, angle + width
            intervals.append((lo, hi, point, gap))
            cuts.update((lo, hi))
        best = None
        ordered = sorted(cuts)
        for left, right in zip(ordered, ordered[1:]):
            mid = (left + right) / 2
            if abs(mid) > math.pi / 2:
                continue
            hits = [(gap, p) for lo, hi, p, gap in intervals if lo < mid < hi]
            if len(hits) < 2:
                continue
            length = max(hits)[0] + tail
            dx, dy = math.cos(axis + mid), math.sin(axis + mid)
            for x, step, limit in zip(pos, (dx, dy), size):
                if abs(step) > 1e-8:
                    length = min(length, ((limit - 5 if step > 0 else 5) - x) / step)
            goal = self._clamp((pos[0] + dx * length, pos[1] + dy * length), size)
            if not all(self._segment_distance(p, pos, goal) <= CHEST_PICKUP_RADIUS
                       for p in (anchor, *required)):
                continue
            count = sum(self._segment_distance(p, pos, goal) <= CHEST_PICKUP_RADIUS
                        for _, p in hits)
            key = (-count, -(right - left), length, goal)
            if best is None or key < best:
                best = key
        return best[-1] if best else None

    def _refresh_pickups(self, world, pos, goal, uid):
        """Include new pickups when the active line can still be completed."""
        if uid not in world.chests:
            return goal
        anchor = world.chests[uid][:2]
        distance = math.dist(pos, goal)
        if distance <= 120 or math.dist(pos, anchor) <= CHEST_PICKUP_RADIUS:
            return goal
        points = [p[:2] for p in world.chests.values()
                  if 0 < self._segment_progress(p[:2], pos, goal) <= 1 and
                  self._segment_distance(p[:2], pos, goal) <= 2 * CHEST_PICKUP_RADIUS]
        required = [p for p in points if
                    self._segment_distance(p, pos, goal) <= CHEST_PICKUP_RADIUS]
        if len(points) <= max(1, len(required)):
            return goal
        tail = max(0, distance - max(math.dist(pos, p) for p in points))
        candidate = self._pickup_corridor(pos, anchor, points, world.map_size,
                                          tail, required)
        if (candidate and math.dist(pos, candidate) <= distance * 1.05 and
                math.dist(goal, candidate) <= distance * .17 and
                sum(self._segment_distance(p, pos, candidate) <= CHEST_PICKUP_RADIUS
                    for p in points) > len(required)):
            return candidate
        return goal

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
        # A manual sweep typically continued ~293 units beyond the pickup.
        # Allow tighter turns inside a group, but leave more runway after
        # forced stops. Never widen the configured pass interval.
        if len(rows) == 1 and not self.motion.allows(0., 5):
            tail = low + (high - low) * self.rng.random() ** (1 / 3)
        else:
            preferred = min(high, max(low, 430 - math.dist(pos, base)))
            tail = self.rng.triangular(low, high, preferred)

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
        if self._segment_distance(base, pos, base_goal) > CHEST_PICKUP_RADIUS:
            base_goal = self._clamp(base, size)
        candidates = [candidate(base_goal, base_uid)]
        local = [p for _, _, p in rows if math.dist(p, base) <= CHEST_CLUSTER_LINK]
        if len(local) > 1:
            corridor = self._pickup_corridor(pos, base, local, size, tail)
            if corridor is not None:
                candidates.append(candidate(corridor, base_uid))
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

    def _search_loot(self, world, pos, now):
        """Check a previously seen group only up to the visibility area."""
        center = tuple(d / 2 for d in world.map_size)
        candidates = []
        for uid, (point, lost, wave) in tuple(world.unseen_loot.items()):
            distance = math.dist(pos, point)
            if (now - lost > LOOT_MEMORY_SECONDS or
                    distance <= LOOT_RECHECK_DISTANCE):
                del world.unseen_loot[uid]
                continue
            candidates.append((distance, uid, point))
        best = None
        for distance, uid, point in candidates:
            count = sum(math.dist(other, point) <= CHEST_CLUSTER_LINK
                        for _, _, other in candidates)
            if count < 3:
                continue
            travel = distance - LOOT_RECHECK_DISTANCE
            goal = self._clamp(tuple(a + (b - a) * travel / distance
                                     for a, b in zip(pos, point)), world.map_size)
            margin = self._fast_chest_margin(world, pos, point, count - 1, 0)
            if margin < 0:
                continue
            cost = travel + math.dist(point, center) * self._center_loot_weight(world, 0)
            _, lost, hint_wave = world.unseen_loot[uid]
            age = now - lost + 25 * max(0, world.wave - hint_wave)
            rank = (cost * (1 + age / LOOT_MEMORY_SECONDS) / min(6, count),
                    uid, goal)
            if best is None or rank < best:
                best = rank
        return (best[2], 'search', best[1]) if best else None

    def _movement(self, world, pos, now, working_radius,
                  combat_active=False, alive_count=0, focus_pos=None, intercept=None,
                  reaction_pickup=False):
        size = world.map_size
        center = (size[0] / 2, size[1] / 2)
        rows = []
        for uid, (x, y, _seen) in world.chests.items():
            chest = (x, y)
            if reaction_pickup and math.dist(pos, chest) > 460:
                continue
            # Rank compatible pickups first. A large cluster on the wrong
            # side must not hide a small pickup on the way to the last ship.
            if intercept is not None:
                if self._segment_distance(chest, pos, intercept) > CHEST_PICKUP_RADIUS:
                    continue
            elif (focus_pos is not None and
                  math.dist(focus_pos, chest) > self.attack_range - CHEST_PICKUP_RADIUS):
                continue
            if (self.deferred_chests.get(uid, 0.) > now or
                    self.passage.blocked(pos, chest, visible_pickup=True)):
                continue
            center_distance = math.dist(center, chest)
            rows.append((math.dist(pos, chest) + center_distance * .08,
                         uid, chest))

        selected = []
        if rows:
            # Keep some return cost even on late waves. The score allows
            # more detours once the current wave is almost finished.
            weight = self._center_loot_weight(world, alive_count)
            maturity, cleared = ballad_progress(
                world.wave, alive_count, self.wave_peak_alive, BONUS_FINAL_WAVE)
            curiosity = maturity ** 3 * (.72 + .28 * cleared)
            exploration = {}
            # A long connected chain can span the entire viewport. Evaluate
            # the actual first pickup, with only local neighbours as a bonus.
            useful = []
            for _, uid, point in rows:
                neighbours = sum(other != uid and math.dist(q, point) <= CHEST_CLUSTER_LINK
                                 for _, other, q in rows)
                potential = self.coverage.potential(pos, point)
                bonus = (curiosity * self.coverage.discovery(point, now)
                         + .72 * maturity ** 2 * potential)
                margin = self._fast_chest_margin(world, pos, point, neighbours, alive_count)
                # Price a short local pickup by its incremental trip, even
                # when the ship is already well outside the centre.
                local = 1 / (1 + (math.dist(pos, point) / 345) ** 3)
                local += .08 * min(4, neighbours) * (.4 + .6 * maturity)
                if margin + bonus * 400 + local * (1300 + 3000 * maturity) < 0:
                    continue
                exploration[uid] = bonus
                # The cluster already pays for the return. Within it, prefer
                # a nearby pickup, especially if other disks lie on the way.
                distance = math.dist(pos, point)
                cost = distance + .28 * weight * math.dist(center, point)
                if self.loot_heading and distance > CHEST_PICKUP_RADIUS:
                    dot = sum((p - x) * h for p, x, h in zip(point, pos, self.loot_heading))
                    cost += 200 * max(0., -dot / distance)
                useful.append((cost, uid, point))
            if useful:
                selected = self._select_chest_cluster(
                    pos, useful, center, center_weight=weight, exploration=exploration)
                if len(selected) > 1:
                    def leg_cost(row):
                        cost, _, point = row
                        crossed = sum(
                            self._segment_distance(p, pos, point) <= CHEST_PICKUP_RADIUS
                            for _, _, p in selected)
                        return cost / (1 + .65 * (crossed - 1))
                    ordered = self._update_loot_route(pos, selected)
                    best = min(selected, key=lambda row: leg_cost(row) *
                               (.83 if row[1] == ordered[0] else 1.))
                    selected = [(-1., best[1], best[2])] + [
                        row for row in selected if row[1] != best[1]]
        else:
            self.chest_route.clear()
            self.chest_route_signature = None

        if selected:
            self.idle_until = 0.0
            self.patrol_goal = None
            goal, uid = self._chest_pass(pos, selected, size)
            return goal, 'chest', uid

        if reaction_pickup:
            return None
        # Do not turn towards a random patrol in the middle of crossing
        # a pickup while waiting for the removal. Combat may still preempt.
        if (self.deferred_chests and world.move and
                now < world.move[1] + world.move[2] / 1000 and
                max(self.deferred_chests.values()) - now > CHEST_DEFER_SECONDS - .3):
            return None
        if (world.unseen_loot and not combat_active and
                self.wave_peak_alive):
            search = self._search_loot(world, pos, now)
            if search:
                self.idle_until = 0.0
                self.patrol_goal = None
                return search

        if self.passage.marks and math.dist(pos, self.passage.marks[-1][1]) < 155:
            return self.passage.marks[-1][2], 'bypass', None
        # A nearby removal often precedes the next drop by one or two
        # updates. During combat, suppress only the optional patrol. Any
        # useful pickup, interception or correction remains eligible now.
        if self.target in world.npcs and (
                (world.last_near_removal is not None and
                 now - world.last_near_removal < 2 * MOVE_PHASE_SECONDS) or
                (world.move and now < world.move[1] + world.move[2] / 1000.
                 and math.dist(pos, world.move[0][-1]) <= CHEST_CLUSTER_LINK)):
            self.patrol_goal = None
            return None
        if now < self.idle_until:
            return None
        if self.patrol_goal is None or math.dist(pos, self.patrol_goal) <= 100:
            if (not combat_active and math.dist(pos, center) <= FAST_CENTER_PATROL_RADIUS
                    and self.settings['idle_chance_percent'] and
                    self.rng.randrange(100) < self.settings['idle_chance_percent']):
                pause = self._seconds('idle_ms')
                if self.motion.allows(pause, self.settings['idle_chance_percent']):
                    self.idle_until = now + pause
                    self.patrol_goal = None
                    return None
            angle = self.rng.uniform(0, math.tau)
            radius = patrol_distance(self.settings, self.rng, combat_active=combat_active)
            self.patrol_goal = self._clamp(
                (center[0] + math.cos(angle) * radius,
                 center[1] + math.sin(angle) * radius), size)
        return self.patrol_goal, 'patrol', None

    def _lost_course(self, world, pos, now, remaining):
        """One short look toward a recent sighting, never an attack."""
        if world.npcs or not 1 <= remaining <= 2 or now < self.manual_quiet_until:
            return None
        choices = []
        for uid, (point, seen) in tuple(world.lost_positions.items()):
            distance = math.dist(pos, point)
            age = now - seen
            if age >= TAIL_SEARCH_SECONDS or distance <= self.attack_range:
                del world.lost_positions[uid]
                continue
            if age < VISIBILITY_GRACE or self.passage.blocked(pos, point):
                continue
            choices.append((distance, uid, point))
        if not choices:
            return None
        distance, uid, point = min(choices)
        stride = min(540., max(180., distance - self.attack_range + 60.))
        goal = self._clamp(tuple(a + (b-a)*stride/distance for a, b in zip(pos, point)),
                           world.map_size)
        return goal, 'reacquire', uid

    def _finish_course(self, world, pos, npc, turn_at, movement, approach, committed):
        """Only take incidental loot when closing on the last one or two ships."""
        if movement and movement[1] == 'bypass':
            return movement
        row = world.chests.get(movement[2]) if movement and movement[1] == 'chest' else None
        if approach:
            if row:
                # Finish crossing a disk already reachable on this turn.
                if (committed and self.move_goal and
                        math.dist(pos, row[:2]) <= CHEST_PICKUP_RADIUS +
                        min(120., world.travel_speed * MOVE_PHASE_SECONDS) and
                        self._segment_distance(row[:2], pos, self.move_goal) <= CHEST_PICKUP_RADIUS):
                    return movement
                if (self._segment_distance(row[:2], pos, approach[0]) <= CHEST_PICKUP_RADIUS
                        and 0 < self._segment_progress(row[:2], pos, approach[0]) <= 1
                        and self._segment_progress(movement[0], pos, approach[0]) > 0):
                    # Trim a long overrun so the route cannot sail past the firing point.
                    if self._segment_progress(movement[0], pos, approach[0]) > 1:
                        return row[:2], 'chest', movement[2]
                    return movement
            return approach
        # Already firing. Do not start a long outward pass, or keep one
        # accepted before the other ships died. Check the overrun too.
        target = npc.position(turn_at)
        if movement and math.dist(movement[0], target) <= self.attack_range - CHEST_PICKUP_RADIUS:
            return movement
        if row and math.dist(row[:2], target) <= self.attack_range - CHEST_PICKUP_RADIUS:
            return row[:2], 'chest', movement[2]
        if (not world.move or not world.move[0] or
                math.dist(world.move[0][-1], target) <= self.attack_range):
            return None
        distance = math.dist(pos, target)
        if distance < 1:
            return self._clamp(pos, world.map_size), 'attack_range', npc.uid
        step = min(110., distance * .5)
        point = tuple(a + (b-a)*step/distance for a, b in zip(pos, target))
        return self._clamp(point, world.map_size), 'attack_range', npc.uid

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
        # A tiny approach ends before the shot result arrives. Continue
        # along the firing line while combat checks range independently.
        if travel < 280 and distance > 300:
            travel = min(280., distance - 300.)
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
            pending['written'] = True
            self.passage.sent(pending['origin'], goal, write_mono)
            # Draw once per actual write. A pickup or course change can
            # preempt an optional refresh once the current turn is confirmed.
            self.next_steer_at = write_mono + MOVE_PHASE_SECONDS - .04
            # Turns consume the same rolling allowance as cosmetic markers.
            # Only the latter may be delayed when a cluster needs quick turns.
            debt = min(.60, max(0., self.steer_budget_at - write_mono))
            self.steer_budget_at = write_mono + debt + STEER_PERIOD
            self.refresh_at = write_mono + debt + self.rng.uniform(*OPTIONAL_STEER_SECONDS)

    def manual_movement(self, now):
        """Let a human movement override server navigation, not combat."""
        self.pending_move = None
        self.move_goal = None
        self.move_reason = ''
        self.move_target = None
        self.patrol_goal = None
        self.crossing = None
        self.passage.restart()
        self.failed_markers.clear()
        self.suspect_markers = ()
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
        hint = world.lost_positions.get(pending['target'])
        target_gone = (
            pending['reason'] == 'reacquire' and (
                bool(world.npcs) or not hint or now - hint[1] >= TAIL_SEARCH_SECONDS) or
            pending['reason'] == 'chest' and
            pending['target'] not in world.chests and
            not self._route_has_collectible(
                world, world.position(now), pending['goal']) or
            pending['reason'] == 'attack_range' and
            pending['target'] not in world.npcs and
            not world.briefly_hidden(pending['target'], now))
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
                # A successful alternative distinguishes a blocked approach
                # from a total outage. Never learn from a timeout alone.
                if world.ballad_chart_active():
                    for stamp, point in self.suspect_markers:
                        if now - stamp <= 5 and math.dist(confirmation['destination'], point) > 90:
                            world.chart.rejected(point)
                self.suspect_markers = ()
                self.failed_markers.clear()
                sent_at = pending.get('sent_at')
                if sent_at is not None and confirmation['began'] >= sent_at:
                    if (pending.get('written') and world.move and
                            world.move[1] == confirmation['began']):
                        points, began, duration = world.move
                        # A confirmed origin can show real progress even on
                        # a slow leg. Never use a predicted endpoint for this.
                        origin = self.passage.origin
                        progress = min(24., max(1.5, world.travel_speed * .2))
                        if origin is not None and math.dist(points[0], origin) >= progress:
                            self.passage.restart()
                        self.turn_clock.observe(confirmation['seq'], points, sent_at,
                                                began, duration)
                        if self.turn_clock.by_write:
                            world.move = (points, sent_at, duration)
                    self.move_response_ms.append(
                        (confirmation['began'] - sent_at) * 1000.0)
                self.pending_move = None
                self.move_goal = pending['goal']
                self.move_reason = pending['reason']
                self.move_target = pending['target']
                self.next_steer_at = max(
                    self.next_steer_at,
                    (sent_at if sent_at is not None else confirmation['began'])
                    + MOVE_PHASE_SECONDS - .04)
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
            if pending.get('written'):
                self.failed_markers.append((now, pending['origin'], pending['goal']))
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

    def _crossing_pickup(self, world, pos, now):
        """Keep moving through a live disk. No delay on removal or on shots."""
        uid = self.move_target
        if self.move_reason != 'chest' or uid not in world.chests:
            self.crossing = None
            return False
        pickup = world.chests[uid][:2]
        gap = math.dist(pos, pickup)
        finished = world.move and now >= world.move[1] + world.move[2] / 1000. + .15
        if not self.crossing or self.crossing[0] != uid:
            self.crossing = None
            if gap <= CHEST_PICKUP_RADIUS:
                self.crossing = (uid, now + MOVE_PHASE_SECONDS + .035)
        if self.crossing and now < self.crossing[1]:
            # With a write-timed turn, wait until we actually pass the
            # pickup, not just its near edge. Shots remain independent.
            if not world.move or self._segment_progress(pickup, pos, self.move_goal) > 0:
                return True
        if self.crossing or finished:
            # Crossing is an estimate, never proof of collection. Allow
            # a later cleanup, without instantly reversing on late removals.
            self.deferred_chests[uid] = now + CHEST_DEFER_SECONDS
            self.crossing = None
            self.move_goal = self.move_target = None
            self.move_reason = ''
        return False

    def decide(self, world, now):
        self.stall_event = None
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
            if world.position(now) is not None:
                self.motion.observe(now, world.move)
            return ()
        pos = world.position(now)
        if pos is None:
            return ()
        self._observe_pending_move(world, now)
        if self.turn_clock.by_write:
            pos = world.position(now) or pos
        self.motion.observe(now, world.move)
        if world.reward_available:
            self.target = None
            self.pending_move = None
            self.move_goal = None
            self.move_reason = ''
            self.move_target = None
            self.patrol_goal = None
            return ()
        commands = []

        if (world.briefly_hidden(self.target, now) or
                (self.route_reason == 'attack_range' and
                 world.briefly_hidden(self.route_target, now))):
            # The ACK has already been processed. Do not send another
            # command until visibility settles or a kill is confirmed.
            return ()

        center = (world.map_size[0] / 2, world.map_size[1] / 2)
        alive = {uid: npc for uid, npc in world.npcs.items() if npc.hp > 0}
        self.coverage.observe(world.map_size, pos, now, world.wave)
        combat_active = bool(alive)
        if combat_active != self.combat_active:
            self.combat_active = combat_active
            # A chest leg remains useful while combat starts because attack
            # packets are independent.  Only an aimless patrol is replanned.
            if self.move_reason in ('patrol', 'search') or (
                    self.pending_move is not None and
                    self.pending_move['reason'] in ('patrol', 'search')):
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
        if world.wave != self.wave_number:
            self.watch.reset()
            self.in_range_since.clear()
            self.range_margin.clear()
            self.target_ready.clear()
            # A previously useful outward leg cannot own the new wave.
            self._remember_pending_move(now)
            self.pending_move = self.move_goal = self.route_goal = None
            self.move_reason = self.route_reason = ''
            self.move_target = self.route_target = self.patrol_goal = None
            self.idle_until = 0.0
            self.loot_heading = None
        if (self.pending_move is None and now >= self.manual_quiet_until and
                self.passage.stalled(pos, now)):
            rejected = [(t, q) for t, origin, q in self.failed_markers
                        if now - t < 1.6 and math.dist(origin, pos) <= 24
                        and (math.dist(q, self.passage.goal) < 225 or
                             self._segment_distance(self.passage.goal, origin, q)
                             <= CHEST_PICKUP_RADIUS)]
            # A visible chest proves water. If the short retry also failed,
            # avoid this approach and the failed overrun, not the chest from
            # every direction for the lifetime of the obstacle record.
            live = {row[:2] for row in world.chests.values()}
            self.suspect_markers = (tuple((t, q) for t, q in rejected if q not in live)
                                    if len(rejected) >= 2 else ())
            self.failed_markers.clear()
            self.stall_event = dict(
                wave=world.wave, position=tuple(map(round, pos)),
                marker=self.passage.goal, reason=self.route_reason,
                stationary_ms=round((now - self.passage.since) * 1000),
                visible_chests=len(world.chests), visible_npcs=len(alive))
            self.move_goal = self.route_goal = self.patrol_goal = None
            self.move_reason = self.route_reason = ''
            self.move_target = self.route_target = None
            self.chest_route_signature = self.loot_heading = None
            self.chest_route.clear()
            self.idle_until = 0.
        working_radius = self._working_radius(world, len(alive))
        maturity, cleared = ballad_progress(
            world.wave, len(alive), self.wave_peak_alive, BONUS_FINAL_WAVE)
        # A few visible ships often represent only the leading edge of a
        # wave. Use the estimate only while actual kills keep arriving.
        expected = (BALLAD_WAVE_SIZES[world.wave - 1]
                    if 1 <= world.wave <= len(BALLAD_WAVE_SIZES) else 0)
        remaining = expected - len(world.wave_kills)
        quiet = now - world.last_kill_at if world.last_kill_at is not None else None
        pickup_window = (0 < len(alive) <= 3 and remaining > 3
                         and quiet is not None and 0 <= quiet < 3.
                         and self.move_reason == 'chest'
                         and self.move_target in world.chests
                         and self._accepted_route_active(world, pos, now))
        finish_now = 0 < len(alive) <= 3 and not pickup_window
        stalled = self.watch.update(alive, now)
        # A partial spawn can look like the tail of a wave. Limit only the
        # initial chase away from the centre, never shots or inward travel.
        forming = (finish_now and world.wave < BONUS_FINAL_WAVE and
                   self.wave_peak_alive == len(alive) and
                   now - min(n.first_seen for n in alive.values()) < SPAWN_SPREAD_SECONDS)
        eligible = {}
        for uid, npc in alive.items():
            npc_position = npc.position(now)
            if (forming and math.dist(center, npc_position) >
                    max(2 * self.attack_range, math.dist(center, pos)) and
                    math.dist(pos, npc_position) > self.attack_range):
                continue
            gap = math.dist(pos, npc_position)
            in_range = gap <= self.attack_range
            if in_range:
                self.in_range_since.setdefault(uid, now)
            if (pickup_window and uid != self.target and npc.move
                    and in_range and gap > self.attack_range * .66
                    and now - self.in_range_since[uid] < .8):
                future = now + .5
                predicted = npc.position(future)
                if (math.dist(pos, predicted) < gap and
                        math.dist(world.position(future), predicted) < gap - 24):
                    continue
            # One small inward margin per approaching ship. This overlaps
            # acquisition and the center wait, never extending the shot range.
            if (in_range and len(alive) > 3 and uid != self.target and npc.move
                    and gap > self.attack_range - 20
                    and now - self.in_range_since[uid] < MOVE_PHASE_SECONDS
                    and math.dist(pos, npc.position(now + MOVE_PHASE_SECONDS)) < gap):
                if uid not in self.range_margin:
                    self.range_margin[uid] = self.rng.uniform(2., 20.)
                if gap > self.attack_range - self.range_margin[uid]:
                    continue
            if (in_range and uid != self.target and len(alive) > 3 and npc.move and
                    now - self.in_range_since[uid] < 1.65 * (1 - maturity) * (1 - cleared) and
                    math.dist(center, npc_position) > working_radius and
                    math.dist(center, npc.position(now + .5)) + 15 <
                    math.dist(center, npc_position)):
                # Let early inbound ships bring their drops to the sweep.
                # Never hold an already engaged target or a stationary NPC.
                continue
            if finish_now or in_range or uid in stalled:
                eligible[uid] = npc
        rows = []
        for uid, npc in eligible.items():
            npc_position = npc.position(now)
            distance = math.dist(pos, npc_position)
            center_distance = math.dist(center, npc_position)
            priority = distance if finish_now else distance + center_distance * .3
            if distance > self.attack_range:
                priority += 2 * math.hypot(*world.map_size)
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
        focus = None
        reaction_pickup = False
        if rows:
            locked = next((row for row in rows if row[2] == self.target and
                           row[1] <= self.attack_range), None)
            # Never give up a ready shot just to close on a tougher ship.
            prefer_hp = final_wave and len(rows) == 2 and rows[0][1] > self.attack_range
            selected = max(rows, key=lambda row: row[3].hp) if prefer_hp else rows[0]
            _priority, distance, uid, npc = locked or selected
            ready = self.target_ready.get(uid)
            if ready is None:
                ready = npc.first_seen + self._seconds(
                    'target_acquire_ms')
                self.target_ready[uid] = ready
            reaction_ready = now >= max(ready, self.switch_ready_at)
            if finish_now and len(alive) <= 2 and reaction_ready:
                focus = npc
            if distance <= self.attack_range:
                if self.target != uid and reaction_ready:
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
            elif reaction_ready or (not finish_now and now >= ready):
                approach = self._attack_approach(world, pos, uid, npc, now)
            if finish_now and len(alive) <= 2 and not reaction_ready:
                # Attack timing is independent of collecting a compatible
                # nearby drop. Never start a chase before the reaction ends.
                if not world.chests or self._accepted_route_active(world, pos, now):
                    return tuple(commands)
                reaction_pickup = True
                focus = npc

        if self._crossing_pickup(world, pos, now):
            return tuple(commands)
        self.deferred_chests = {
            uid: expires for uid, expires in self.deferred_chests.items()
            if uid in world.chests and expires > now}

        urgent_finish = bool(finish_now and approach is not None)
        if (urgent_finish and self.pending_move is not None
                and self.pending_move['reason'] != 'bypass'):
            pending_route = (self.pending_move['goal'],
                             self.pending_move['reason'],
                             self.pending_move['target'])
            # Do not replace an almost identical accepted destination.  Apart
            # from visible twitching, two goals inside the 1015 tolerance are
            # impossible to disambiguate when the older reply arrives late.
            same_destination = math.dist(
                self.pending_move['goal'], approach[0]) <= 120
            if (pending_route != approach and not same_destination and
                    (pending_route[1] != 'chest' or
                     (focus and self._segment_progress(pending_route[0], pos, approach[0]) <= 0))):
                self._remember_pending_move(now)
                self.pending_move = None
                self.move_goal = None
                self.move_reason = ''
                self.move_target = None
                self.patrol_goal = None
                self.idle_until = 0.0
        if self.pending_move is not None or now < self.manual_quiet_until:
            return tuple(commands)
        if not self._movement_phase_ready(world, now):
            return tuple(commands)
        # Advance only movement geometry. Combat uses the current position.
        turn_at = self._turn_at(world, now)
        pos = world.position(turn_at) or pos
        # A sidestep is short and has already been accepted. Replacing it
        # mid-turn can send the ship straight back through the same obstacle.
        # A stop, new wave, manual order or genuine stall clears this leg.
        if (self.move_reason == 'bypass' and world.move and self.move_goal
                and math.dist(world.move[0][-1], self.move_goal) <= 40
                and turn_at < world.move[1] + min(.85, world.move[2] / 1000.)
                and math.dist(pos, self.move_goal) > CHEST_PICKUP_RADIUS):
            return tuple(commands)
        if not reaction_pickup and (approach is not None or focus) and turn_at > now:
            approach = self._attack_approach(world, pos, uid, npc, turn_at)
            urgent_finish = finish_now and approach is not None
        accepted_route = (self._accepted_route_active(world, pos, turn_at) and
                          (not urgent_finish or self.move_reason in ('chest', 'bypass')))
        if accepted_route and self.move_reason == 'chest':
            accepted_route = (self.move_target in world.chests or
                              self._route_has_collectible(world, pos, self.move_goal))
        if accepted_route and self.move_reason == 'attack_range':
            accepted_route = approach is not None and approach[2] == self.move_target
        if accepted_route and self.move_reason in ('patrol', 'search') and world.chests:
            accepted_route = False
        if accepted_route and self.move_reason == 'search':
            hint = world.unseen_loot.get(self.move_target)
            accepted_route = bool(hint and now - hint[1] <= LOOT_MEMORY_SECONDS and
                                  math.dist(pos, hint[0]) > LOOT_RECHECK_DISTANCE)
        lost = self._lost_course(world, pos, now, remaining) if not alive else None
        if accepted_route and self.move_reason == 'reacquire':
            accepted_route = bool(lost and lost[2] == self.move_target)
        elif lost and self.move_reason != 'bypass':
            # Retain useful pickups on this heading. A large cluster on
            # the opposite side must not carry us out of sight for a wave.
            if accepted_route and self.move_reason == 'chest' and self.move_target in world.chests:
                pickup = world.chests[self.move_target][:2]
                accepted_route = (math.dist(pos, pickup) <= CHEST_PICKUP_RADIUS + 100
                                  or self._segment_distance(pickup, pos, lost[0]) <= CHEST_PICKUP_RADIUS)
            else:
                accepted_route = False
        if accepted_route:
            # Keep the accepted sweep until a better pickup line or a
            # mandatory turn warrants an update.
            loot_movement = (
                self.route_goal or self.move_goal,
                self.route_reason or self.move_reason,
                self.route_target if self.route_reason else self.move_target)
        elif lost:
            self.patrol_goal = None
            self.idle_until = 0.
            loot_movement = self._movement(world, pos, now, working_radius,
                                           intercept=lost[0], reaction_pickup=True) or lost
        else:
            loot_movement = self._movement(
                world, pos, now, working_radius,
                combat_active=combat_active, alive_count=len(alive),
                focus_pos=focus.position(turn_at) if focus else None,
                intercept=approach[0] if focus and approach else None,
                reaction_pickup=reaction_pickup)
        movement = loot_movement
        if reaction_pickup:
            if not movement or movement[1] != 'chest' or movement[2] not in world.chests:
                return tuple(commands)
            point = world.chests[movement[2]][:2]
            if math.dist(movement[0], focus.position(turn_at)) > self.attack_range - CHEST_PICKUP_RADIUS:
                movement = (point, 'chest', movement[2])
        elif focus:
            movement = self._finish_course(world, pos, focus, turn_at, movement,
                                           approach, accepted_route)
        elif (approach is not None and
                not (accepted_route and self.move_reason == 'bypass') and
                not (loot_movement and loot_movement[1] == 'chest' and
                     self.passage.blocked(pos, approach[0]))):
            self.idle_until = 0.0
            movement = approach
            # Take productive lines while distant enemies close in. Compare
            # only the last pickup, not the marker beyond it. Finishers
            # still get immediate shots once in range.
            if (loot_movement and loot_movement[1] == 'chest' and
                    loot_movement[2] in world.chests):
                pickup = world.chests[loot_movement[2]][:2]
                direct = math.dist(pos, approach[0])
                extra = math.dist(pos, pickup) + math.dist(pickup, approach[0]) - direct
                density = sum(math.dist(pickup, p[:2]) <= CHEST_CLUSTER_LINK
                              for p in world.chests.values())
                budget = (100 + min(650, direct * .30) +
                          (1 - cleared) * (200 + 480 * maturity) *
                          math.log1p(max(0, density - 1)))
                committed = accepted_route and self.move_target == loot_movement[2]
                take_pickup = (pickup_before_intercept(
                    pos, pickup, npc, turn_at, self.attack_range, direct, density,
                    world.travel_speed, committed=committed) if finish_now else
                    committed or extra <= budget)
                if take_pickup:
                    movement = loot_movement
        if movement is None:
            return tuple(commands)
        goal, reason, target = movement
        # At the end of a wave an intercept often reaches firing range
        # just before a kill. Do not start a U-turn for distant loot in
        # that gap. Keep incidental pickups and immediate shots.
        if (finish_now and len(alive) > 1 and approach is None
                and self.move_reason == 'attack_range' and world.move
                and self._accepted_route_active(world, pos, turn_at)
                and reason in ('chest', 'patrol', 'search')
                and self._segment_progress(goal, pos, self.move_goal) < 0
                and math.dist(pos, goal) > CHEST_CLUSTER_LINK):
            return tuple(commands)
        if accepted_route and reason == 'chest' and not focus:
            goal = self._refresh_pickups(world, pos, goal, target)
            movement = (goal, reason, target)
        on_pickup = (reason == 'chest' and target in world.chests and
                     goal == world.chests[target][:2])
        if self.passage.blocked(pos, goal, visible_pickup=on_pickup):
            goal = self.passage.bypass(
                pos, goal, center, lambda point: self._clamp(point, world.map_size))
            reason, target = 'bypass', None
            movement = goal, reason, target
        logical_route = (
            self.route_goal, self.route_reason, self.route_target)
        same_leg = (movement == logical_route or
                    (reason == 'attack_range' and target == self.move_target and
                     self.route_goal and math.dist(goal, self.route_goal) <= 100))
        if (now < self.refresh_at and same_leg and self.move_reason == reason and
                self._accepted_route_active(world, pos, turn_at) and
                (reason != 'chest' or target in world.chests)):
            return tuple(commands)
        if not accepted_route or movement != logical_route:
            self.route_goal = goal
            self.route_reason = reason
            self.route_target = target
        # The useful goal is already center-weighted.  Clamp only to the real
        # map, never to an artificial circle.
        command_goal = self._steering_waypoint(
            pos, goal, center, world.map_size, reason,
            allow_edges=True,
            pickups=(row[:2] for row in world.chests.values()))
        if reason == 'bypass' or self.passage.blocked(pos, command_goal):
            command_goal = goal
        command_goal = self._water_marker(world, pos, command_goal, reason, target)
        if reason in ('patrol', 'attack_range', 'search', 'bypass', 'reacquire') and self.failed_markers:
            # One timeout is not evidence of an island. If the next leg
            # would try almost the same point from rest, use a known
            # nearby water sample instead. No persistent chart edit here.
            stamp, origin, failed = self.failed_markers[-1]
            if (now - stamp < 1.5 and math.dist(pos, origin) < 24
                    and math.dist(command_goal, failed) < 145):
                alternate = self._nearby_water(world, pos, command_goal, failed)
                if alternate != command_goal:
                    command_goal, reason, target = alternate, 'bypass', None
        if reason == 'chest' and self.failed_markers and target in world.chests:
            # A long overrun can land on an island even when the chest is
            # reachable. Try the visible pickup itself after a missed ACK,
            # preserving all other disks on this sweep. Do not learn land
            # from a single timeout.
            stamp, origin, failed = self.failed_markers[-1]
            anchor = world.chests[target][:2]
            # The prior leg can still be moving when a new endpoint
            # times out. Don't repeat that same overrun from the new origin.
            if (now - stamp < 1.6 and (math.dist(pos, origin) <= 24
                                      or math.dist(command_goal, failed) < 75)
                    and math.dist(failed, anchor) > 40
                    and self._segment_distance(anchor, origin, failed) <= CHEST_PICKUP_RADIUS
                    and not self.passage.blocked(pos, anchor, visible_pickup=True)
                    and all(self._segment_distance(p[:2], pos, anchor) <= CHEST_PICKUP_RADIUS
                            for p in world.chests.values()
                            if self._segment_distance(p[:2], pos, command_goal) <= CHEST_PICKUP_RADIUS)):
                command_goal = anchor
        if (focus and approach is None and reason not in ('attack_range', 'bypass')
                and math.dist(command_goal, focus.position(turn_at)) > self.attack_range):
            # A varied marker can overrun a safe route. Use the original
            # endpoint only if it remains navigable and in range.
            if (math.dist(goal, focus.position(turn_at)) > self.attack_range
                    or world.chart.risky(goal) or self.passage.blocked(pos, goal)):
                return tuple(commands)
            command_goal = goal
        # A stop after an ACK can leave the same marker cached forever.
        interrupted = world.move is None and math.dist(pos, command_goal) > 36
        if (command_goal != self.move_goal or reason != self.move_reason or
                target != self.move_target or accepted_route or interrupted):
            commands.append(AutopilotCommand(
                'move', ((1017, struct.pack('>hh', *command_goal)),), reason, target,
                response_timeout=MOVE_RESPONSE_TIMEOUT))
            self.pending_move = {
                'goal': command_goal,
                'origin': world.position(now),
                'reason': reason,
                'target': target,
                'generation': world.generation,
                'confirmation_seq': world.move_confirmation_seq,
                'deadline': now + MOVE_RESPONSE_TIMEOUT,
                'sent_at': now,
            }
        return tuple(commands)

    def _nearby_water(self, world, pos, goal, failed):
        chart = world.chart
        x, y = chart._cell(goal)
        avoid = [point for stamp, origin, point in self.failed_markers
                 if self.last_decide_at - stamp < 1.6 and math.dist(pos, origin) <= 24]
        candidates = []
        for i in range(x - 10, x + 11):
            for j in range(y - 10, y + 11):
                point = chart.green.get((i, j))
                if (not point or math.dist(pos, point) < 155 or
                        math.dist(failed, point) < 75 or self.passage.blocked(pos, point)
                        or any(math.dist(point, old) < 75 for old in avoid)):
                    continue
                cost = math.dist(goal, point) + .25 * math.dist(pos, point)
                candidates.append((cost, point))
        return min(candidates)[1] if candidates else goal
