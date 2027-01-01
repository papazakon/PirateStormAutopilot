import asyncio
import math
import random
import struct
import time
import unittest
from types import SimpleNamespace

from server_autopilot import (
    AutopilotPlanner, AutopilotWorld, read_move, read_object,
    validate_autopilot_config,
)
from server_runtime import ServerAutomation


def object_body(uid, hp=1000, maximum=1000, x=2400, y=2400,
                kind=0, human=False):
    name = b'npc'
    guild = b''
    return (struct.pack('>IHHBiiH', uid, kind, 12, 0, hp, maximum, len(name)) +
            name + struct.pack('>HBIIBH', 0, int(human), 0, 0, 0, len(guild)) +
            guild + struct.pack('>Hhh', 0, x, y))


def move_body(uid, points, duration=1000):
    return (struct.pack('>IH', uid, len(points)) +
            b''.join(struct.pack('>Hhh', 1016, *point) for point in points) +
            struct.pack('>I', duration))


def confirm_move(world, command, now, duration=1000):
    goal = struct.unpack('>hh', command.messages[0][1])
    origin = world.position(now)
    world.apply(1015, move_body(world.owner_uid, [origin, goal], duration), now)
    return goal


def settings(**changes):
    result = {
        'enabled': True,
        'mode': 'bonus_fast',
        'bonus_strategy': 'fast_center',
        'map_ready_ms': [0, 0],
        'target_acquire_ms': [0, 0],
        'target_switch_ms': [0, 0],
        'attack_retry_ms': [100, 100],
        'idle_ms': [350, 350],
        'idle_chance_percent': 0,
        'patrol_radius': [180, 400],
        'chest_pass_distance': [240, 360],
    }
    result.update(changes)
    return result


class ConfigTests(unittest.TestCase):
    def test_defaults_match_existing_client_delays(self):
        value = validate_autopilot_config()
        self.assertEqual(value['target_acquire_ms'], [400, 700])
        self.assertEqual(value['target_switch_ms'], [400, 700])
        self.assertEqual(value['attack_retry_ms'], [100, 200])
        self.assertEqual(value['chest_pass_distance'], [240, 360])
        self.assertEqual(value['idle_chance_percent'], 5)

    def test_zero_target_delay_and_equal_bounds_are_valid(self):
        value = validate_autopilot_config(settings())
        self.assertEqual(value['target_switch_ms'], [0, 0])

    def test_reversed_or_unknown_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_autopilot_config({'target_acquire_ms': [10, 5]})
        with self.assertRaises(ValueError):
            validate_autopilot_config({'mode': 'wrong'})


class ParserTests(unittest.TestCase):
    def test_object_and_movement_are_strict(self):
        row = read_object(object_body(77, x=110, y=220))
        self.assertEqual((row['uid'], row['x'], row['y']), (77, 110, 220))
        self.assertIsNone(read_object(object_body(77) + b'junk'))
        move = read_move(move_body(77, [(110, 220), (330, 440)]))
        self.assertEqual(move, (77, [(110, 220), (330, 440)], 1000))
        self.assertIsNone(read_move(move_body(77, [(110, 220)])[:-1]))

    def test_world_tracks_owner_npcs_chests_and_removals(self):
        world = AutopilotWorld(5)
        world.sync_map(13, (4800, 4800), 2)
        self.assertTrue(world.apply(1012, object_body(5, x=100, y=200), 1.0))
        self.assertTrue(world.apply(1012, object_body(7, x=300, y=400), 1.0))
        self.assertEqual(world.position(1.0), (100, 200))
        self.assertIn(7, world.npcs)
        self.assertTrue(world.apply(1066, struct.pack('>IBhh', 9, 1, 500, 600), 1.0))
        self.assertEqual(world.chests[9][:2], (500, 600))
        self.assertTrue(world.apply(1015, move_body(5, [(100, 200), (200, 200)]), 1.0))
        self.assertEqual(world.position(1.5), (150, 200))
        world.apply(1014, struct.pack('>I', 7), 2.0)
        world.apply(1067, struct.pack('>I', 9), 2.0)
        self.assertNotIn(7, world.npcs)
        self.assertNotIn(9, world.chests)

    def test_bonus_result_record_stops_server_owned_actions(self):
        world = AutopilotWorld(5)
        world.sync_map(13, (4800, 4800), 9)
        world.position_value = (2400, 2400)
        world.npcs[7] = __import__('server_autopilot').Npc(
            7, 1000, 1000, 2450, 2400, False, 0.0)
        self.assertTrue(world.apply(1186, b'', 1.0))
        self.assertTrue(world.reward_available)
        planner = AutopilotPlanner(settings(), random.Random(1))
        self.assertEqual(planner.decide(world, 1.0), ())


class PlannerTests(unittest.TestCase):
    def world(self):
        world = AutopilotWorld(5)
        world.sync_map(13, (4800, 4800), 1)
        world.position_value = (2400, 2400)
        world.npcs[7] = __import__('server_autopilot').Npc(
            7, 1000, 1000, 2450, 2400, False, 0.0)
        return world

    def test_zero_delay_attacks_new_target_immediately(self):
        world = self.world()
        planner = AutopilotPlanner(settings(), random.Random(1))
        first = planner.decide(world, 0.0)
        attack = next(row for row in first if row.kind == 'attack')
        self.assertEqual([kind for kind, _ in attack.messages], [1019, 1023])
        self.assertFalse(planner.decide(world, .05))
        retry = planner.decide(world, .1)
        self.assertEqual(next(row for row in retry if row.kind == 'attack').messages,
                         ((1023, b''),))

        world.npcs.pop(7)
        world.npcs[8] = __import__('server_autopilot').Npc(
            8, 1000, 1000, 2460, 2400, False, .1)
        switched = planner.decide(world, .1)
        attack = next(row for row in switched if row.kind == 'attack')
        self.assertEqual(struct.unpack('>I', attack.messages[0][1])[0], 8)

    def test_failed_initial_send_reselects_instead_of_retrying_bare_attack(self):
        world = self.world()
        planner = AutopilotPlanner(settings(), random.Random(1))
        command = next(row for row in planner.decide(world, 0.0)
                       if row.kind == 'attack')
        planner.command_failed(command, 0.0)
        retry = next(row for row in planner.decide(world, 0.0)
                     if row.kind == 'attack')
        self.assertEqual([kind for kind, _ in retry.messages], [1019, 1023])

    def test_nonzero_switch_delay_is_applied_once(self):
        world = self.world()
        planner = AutopilotPlanner(settings(
            target_switch_ms=[700, 700]),
            random.Random(1))
        planner.decide(world, 0.0)
        world.npcs.pop(7)
        world.npcs[8] = __import__('server_autopilot').Npc(
            8, 1000, 1000, 2460, 2400, False, 0.0)
        # The authoritative removal wakes the scheduler at this timestamp.
        planner.decide(world, 0.0)
        self.assertFalse(any(row.kind == 'attack'
                             for row in planner.decide(world, .69)))
        self.assertTrue(any(row.kind == 'attack'
                            for row in planner.decide(world, .70)))

    def test_center_mode_prefers_center_then_loots_edge_when_wave_is_clear(self):
        world = self.world()
        world.npcs.clear()
        world.chests[10] = (2600, 2400, 0.0)
        world.chests[11] = (4300, 4300, 0.0)
        planner = AutopilotPlanner(settings(), random.Random(2))
        first = next(row for row in planner.decide(world, 0.0)
                     if row.kind == 'move')
        self.assertEqual((first.reason, first.target), ('chest', 10))
        confirm_move(world, first, .05)

        world.chests.pop(10)
        second = next(row for row in planner.decide(world, .35)
                      if row.kind == 'move')
        self.assertEqual((second.reason, second.target), ('chest', 11))

        full_map = self.world()
        full_map.npcs.clear()
        full_map.wave = 9
        full_map.chests[11] = (4300, 4300, 0.0)
        cleanup = next(
            row for row in
            AutopilotPlanner(
                settings(bonus_strategy='loot_map'),
                random.Random(2)).decide(full_map, 0.0)
            if row.kind == 'move')
        self.assertEqual((cleanup.reason, cleanup.target), ('chest', 11))

    def test_collinear_cluster_is_kept_on_one_confirmed_route(self):
        world = self.world()
        world.npcs.clear()
        world.chests[10] = (2500, 2400, 0.0)
        world.chests[11] = (2680, 2400, 0.0)
        planner = AutopilotPlanner(settings(
            chest_pass_distance=[240, 240]), random.Random(21))

        first = next(row for row in planner.decide(world, 0.0)
                     if row.kind == 'move')
        goal = struct.unpack('>hh', first.messages[0][1])
        self.assertEqual((first.reason, first.target), ('chest', 11))
        self.assertLessEqual(
            planner._segment_distance((2500, 2400), (2400, 2400), goal),
            36)
        self.assertLessEqual(
            planner._segment_distance((2680, 2400), (2400, 2400), goal),
            36)

        confirm_move(world, first, .05, duration=1000)
        planner.decide(world, .05)
        world.apply(1067, struct.pack('>I', 10), .2)
        commands = planner.decide(world, .2)
        self.assertFalse(any(row.kind == 'move' for row in commands))
        self.assertEqual(planner.move_target, 11)

    def test_loot_mode_refreshes_accepted_cluster_leg_when_new_chest_appears(self):
        world = self.world()
        world.npcs.clear()
        world.chests[10] = (2900, 2400, 0.0)
        world.chests[11] = (3090, 2400, 0.0)
        planner = AutopilotPlanner(
            settings(bonus_strategy='loot_map'), random.Random(31))
        first = next(row for row in planner.decide(world, 0.0)
                     if row.kind == 'move')
        confirm_move(world, first, .05, duration=1400)
        planner.decide(world, .05)
        world.chests[12] = (2050, 2400, .1)
        commands = planner.decide(world, .30)
        refreshed = next(row for row in commands if row.kind == 'move')
        self.assertEqual(refreshed.target, first.target)
        first_goal = struct.unpack('>hh', first.messages[0][1])
        new_goal = struct.unpack('>hh', refreshed.messages[0][1])
        self.assertLess(math.dist(first_goal, new_goal), 45)
        self.assertEqual(planner.move_reason, 'chest')

    def test_fast_mode_waits_for_central_enemy_until_last_three(self):
        world = self.world()
        world.npcs.clear()
        npc_type = __import__('server_autopilot').Npc
        for uid, y in enumerate((1200, 1800, 3000, 3600), 10):
            world.npcs[uid] = npc_type(
                uid, 1000, 1000, 3800, y, False, 0.0)
        planner = AutopilotPlanner(settings(), random.Random(32))
        first = planner.decide(world, 0.0)
        self.assertFalse(any(row.kind == 'attack' for row in first))
        world.npcs[20] = npc_type(
            20, 1000, 1000, 2700, 2400, False, .1)
        second = planner.decide(world, .1)
        attack = next(row for row in second if row.kind == 'attack')
        self.assertEqual(attack.target, 20)

    def test_fast_mode_takes_dense_nearby_cluster_then_uses_soft_patrol(self):
        world = self.world()
        world.npcs.clear()
        for uid, point in enumerate(
                ((3050, 2320), (3100, 2400),
                 (3150, 2480), (3200, 2400)), 30):
            world.chests[uid] = (*point, 0.0)
        planner = AutopilotPlanner(settings(), random.Random(33))
        first = next(row for row in planner.decide(world, 0.0)
                     if row.kind == 'move')
        self.assertEqual(first.reason, 'chest')
        planner.pending_move = None
        planner.move_goal = None
        planner.move_reason = ''
        planner.move_target = None
        planner.next_steer_at = 0.0
        world.chests.clear()
        returned = next(row for row in planner.decide(world, .6)
                        if row.kind == 'move')
        self.assertEqual((returned.reason, returned.target), ('patrol', None))
        goal = struct.unpack('>hh', returned.messages[0][1])
        self.assertLessEqual(math.dist(goal, (2400, 2400)), 400)

    def test_loot_mode_holds_final_enemy_until_known_chests_are_collected(self):
        world = self.world()
        world.npcs[7].x = 3900
        world.chests[50] = (2500, 2400, 0.0)
        planner = AutopilotPlanner(
            settings(bonus_strategy='loot_map'), random.Random(34))
        commands = planner.decide(world, 0.0)
        movement = next(row for row in commands if row.kind == 'move')
        self.assertEqual((movement.reason, movement.target), ('chest', 50))
        self.assertFalse(any(row.kind == 'attack' for row in commands))
        planner.pending_move = None
        planner.move_goal = None
        planner.move_reason = ''
        planner.move_target = None
        planner.next_steer_at = 0.0
        world.chests.clear()
        resumed = planner.decide(world, .1)
        self.assertTrue(any(row.kind == 'move' and
                            row.reason == 'attack_range' for row in resumed))

    def test_far_chest_is_looted_when_current_wave_is_clear(self):
        world = self.world()
        world.chests[11] = (4500, 4500, 0.0)
        planner = AutopilotPlanner(settings(), random.Random(12))
        first = planner.decide(world, 0.0)
        self.assertTrue(any(row.kind == 'attack' for row in first))
        self.assertFalse(any(row.reason == 'chest' for row in first))
        world.npcs.clear()
        second = planner.decide(world, .1)
        self.assertTrue(any(row.reason == 'chest' for row in second))

    def test_fast_chest_utility_expands_smoothly_with_progress(self):
        world = self.world()
        planner = AutopilotPlanner(settings(), random.Random(40))
        planner.wave_peak_alive = 10
        cluster = [(0.0, 9, (4200, 4200))]
        world.wave = 1
        early = planner._fast_chest_probability(
            world, (2400, 2400), cluster, 10)
        end_of_wave = planner._fast_chest_probability(
            world, (2400, 2400), cluster, 0)
        world.wave = 8
        late = planner._fast_chest_probability(
            world, (2400, 2400), cluster, 10)
        self.assertLess(early, end_of_wave)
        self.assertLess(early, late)

    def test_final_wave_prioritizes_high_hp_and_approaches_it(self):
        world = self.world()
        world.wave = 9
        world.npcs.clear()
        npc_type = __import__('server_autopilot').Npc
        world.npcs[7] = npc_type(7, 100, 100, 2450, 2400, False, 0.0)
        world.npcs[8] = npc_type(8, 5000, 5000, 3600, 2400, False, 0.0)
        planner = AutopilotPlanner(settings(), random.Random(13))
        commands = planner.decide(world, 0.0)
        approach = next(row for row in commands
                        if row.kind == 'move' and row.reason == 'attack_range')
        self.assertEqual(approach.target, 8)
        goal = struct.unpack('>hh', approach.messages[0][1])
        self.assertLess(math.dist(goal, (3600, 2400)), 900)
        self.assertGreater(math.dist(goal, (3600, 2400)), 600)

    def test_distant_npc_is_approached_on_an_ordinary_wave(self):
        world = self.world()
        world.npcs[7].x = 3600
        planner = AutopilotPlanner(settings(
            idle_chance_percent=100, idle_ms=[10_000, 10_000]),
            random.Random(14))
        commands = planner.decide(world, 0.0)
        approach = next(row for row in commands
                        if row.kind == 'move' and row.reason == 'attack_range')
        self.assertEqual(approach.target, 7)
        self.assertEqual(planner.idle_until, 0.0)
        self.assertFalse(any(row.kind == 'attack' for row in commands))

    def test_unconfirmed_attack_approach_is_not_resent_each_tick(self):
        world = self.world()
        world.npcs[7].x = 3600
        planner = AutopilotPlanner(settings(), random.Random(18))
        first = next(row for row in planner.decide(world, 0.0)
                     if row.kind == 'move')
        self.assertEqual(first.reason, 'attack_range')
        self.assertFalse(any(row.kind == 'move'
                             for row in planner.decide(world, .1)))
        self.assertIsNotNone(planner.pending_move)
        self.assertFalse(any(row.kind == 'move'
                             for row in planner.decide(world, .43)))
        self.assertTrue(any(row.kind == 'move'
                            for row in planner.decide(world, .60)))

    def test_near_identical_combat_goal_refreshes_existing_chest_route(self):
        world = self.world()
        world.npcs.clear()
        world.chests[9] = (2600, 2400, 0.0)
        planner = AutopilotPlanner(settings(), random.Random(19))
        old_route = next(row for row in planner.decide(world, 0.0)
                         if row.kind == 'move')

        npc_type = __import__('server_autopilot').Npc
        for uid, y in enumerate((2200, 2350, 2500, 2650), 7):
            world.npcs[uid] = npc_type(
                uid, 1000, 1000, 3000, y, False, .1)
        commands = planner.decide(world, .1)
        self.assertFalse(any(row.kind == 'move' for row in commands))
        self.assertEqual(planner.pending_move['reason'], 'chest')

        confirm_move(world, old_route, .2)
        commands = planner.decide(world, .2)
        self.assertEqual(planner.manual_quiet_until, 0.0)
        self.assertIsNone(planner.pending_move)
        self.assertEqual(planner.move_reason, 'chest')
        planner.next_steer_at = .45
        commands = planner.decide(world, .45)
        self.assertIsNotNone(planner.pending_move)
        refreshed = next(row for row in commands if row.kind == 'move')
        self.assertEqual(refreshed.target, old_route.target)
        old_goal = struct.unpack('>hh', old_route.messages[0][1])
        new_goal = struct.unpack('>hh', refreshed.messages[0][1])
        self.assertLess(math.dist(old_goal, new_goal), 45)

    def test_selected_approach_is_not_clipped_to_center_circle(self):
        world = self.world()
        planner = AutopilotPlanner(settings(), random.Random(39))
        npc_type = __import__('server_autopilot').Npc
        npc = npc_type(9, 1000, 1000, 3600, 2400, False, 0.0)
        planner.attack_range = 300
        goal, reason, target = planner._attack_approach(
            world, (2400, 2400), 9, npc, 0.0, center_limit=380)
        self.assertEqual((reason, target), ('attack_range', 9))
        self.assertGreater(goal[0], 2400 + 380)

    def test_chest_marker_corrections_keep_pickup_line_and_low_overhead(self):
        planner = AutopilotPlanner(settings(), random.Random(42))
        pos = (2400, 2400)
        chest = (3400, 2400)
        goal = (3700, 2400)
        direct = math.dist(pos, goal)
        points = [planner._steering_waypoint(
            pos, goal, (2400, 2400), (4800, 4800), 'chest',
            allow_edges=True) for _ in range(24)]
        self.assertGreater(len(set(points)), 8)
        for point in points:
            self.assertLessEqual(math.dist(pos, point), direct * 1.10)
            self.assertLessEqual(
                planner._segment_distance(chest, pos, point), 36)

    def test_movement_phase_gate_never_delays_attack(self):
        world = self.world()
        world.chests[9] = (2600, 2400, 0.0)
        planner = AutopilotPlanner(settings(), random.Random(43))
        planner._movement_phase_ready = lambda _world, _now: False
        commands = planner.decide(world, 0.0)
        self.assertTrue(any(row.kind == 'attack' for row in commands))
        self.assertFalse(any(row.kind == 'move' for row in commands))

    def test_out_of_range_abort_replans_closer_instead_of_spamming_attack(self):
        world = self.world()
        world.npcs[7].x = 3100
        planner = AutopilotPlanner(settings(), random.Random(16))
        first = planner.decide(world, 0.0)
        self.assertTrue(any(row.reason == 'target_selected' for row in first))
        world.apply(1024, b'\x01', .01)
        commands = planner.decide(world, .01)
        self.assertEqual(planner.attack_range, 675)
        self.assertFalse(any(row.kind == 'attack' for row in commands))
        self.assertTrue(any(row.kind == 'move' and
                            row.reason == 'attack_range' for row in commands))

    def test_lower_wave_on_same_map_starts_new_generation(self):
        world = self.world()
        world.wave = 9
        generation = world.generation
        self.assertTrue(world.sync_map(13, (4800, 4800), 1))
        self.assertEqual(world.wave, 1)
        self.assertEqual(world.generation, generation + 1)
        self.assertFalse(world.npcs)

    def test_map_generation_cancels_old_target_and_route(self):
        world = self.world()
        planner = AutopilotPlanner(settings(), random.Random(3))
        planner.decide(world, 0.0)
        self.assertEqual(planner.target, 7)
        world.reset(31, (4800, 4800))
        self.assertEqual(planner.decide(world, .1), ())
        self.assertIsNone(planner.target)
        self.assertIsNone(planner.move_goal)

    def test_move_waits_for_matching_1015_and_does_not_repeat_active_route(self):
        world = self.world()
        world.npcs.clear()
        world.chests[9] = (2500, 2400, 0.0)
        planner = AutopilotPlanner(settings(), random.Random(7))
        first = next(row for row in planner.decide(world, 0.0)
                     if row.kind == 'move')
        goal = confirm_move(world, first, .05, duration=1000)
        self.assertFalse(any(row.kind == 'move'
                             for row in planner.decide(world, .10)))
        self.assertEqual(planner.move_goal, goal)
        self.assertEqual(planner.move_target, 9)

    def test_confirmed_chest_pass_refreshes_same_destination(self):
        world = self.world()
        world.npcs.clear()
        world.chests[9] = (3600, 2400, 0.0)
        planner = AutopilotPlanner(
            settings(bonus_strategy='loot_map'), random.Random(37))
        first = next(row for row in planner.decide(world, 0.0)
                     if row.kind == 'move')
        goal = struct.unpack('>hh', first.messages[0][1])
        self.assertGreater(goal[0], 3600)
        confirm_move(world, first, .05, duration=2000)
        planner.decide(world, .05)
        planner.next_steer_at = .25
        refreshed = next(row for row in planner.decide(world, .25)
                         if row.kind == 'move')
        self.assertEqual((refreshed.reason, refreshed.target), ('chest', 9))
        refreshed_goal = struct.unpack('>hh', refreshed.messages[0][1])
        self.assertLess(math.dist(refreshed_goal, goal), 45)
        self.assertEqual(planner.route_target, 9)

    def test_loot_route_finishes_corner_cluster_before_new_center_chest(self):
        planner = AutopilotPlanner(
            settings(bonus_strategy='loot_map'), random.Random(41))
        corner = {
            10: (4200, 4200),
            11: (4380, 4200),
            12: (4380, 4380),
        }
        initial = [(math.dist((3900, 3900), point), uid, point)
                   for uid, point in corner.items()]
        route = planner._update_loot_route((3900, 3900), initial)
        self.assertEqual(set(route[:3]), set(corner))
        rows = initial + [(0.0, 20, (2400, 2400))]
        updated = planner._update_loot_route((4050, 4050), rows)
        self.assertEqual(set(updated[:3]), set(corner))
        self.assertEqual(updated[3], 20)

    def test_center_preference_weakens_with_wave_and_wave_completion(self):
        world = self.world()
        planner = AutopilotPlanner(settings(), random.Random(38))
        planner.wave_peak_alive = 10
        world.wave = 1
        early = planner._center_loot_weight(world, 10)
        end_of_wave = planner._center_loot_weight(world, 1)
        world.wave = 8
        late = planner._center_loot_weight(world, 10)
        self.assertGreater(early, end_of_wave)
        self.assertGreater(end_of_wave, late)

    def test_unconfirmed_move_times_out_then_replans(self):
        world = self.world()
        world.npcs.clear()
        world.chests[9] = (2500, 2400, 0.0)
        planner = AutopilotPlanner(settings(), random.Random(8))
        planner.decide(world, 0.0)
        self.assertFalse(any(row.kind == 'move'
                             for row in planner.decide(world, .43)))
        self.assertTrue(any(row.kind == 'move'
                            for row in planner.decide(world, .60)))

    def test_actual_write_time_reanchors_attack_and_move_deadlines(self):
        world = self.world()
        planner = AutopilotPlanner(settings(), random.Random(20))
        commands = planner.decide(world, 10.0)
        attack = next(row for row in commands if row.kind == 'attack')
        move = next(row for row in commands if row.kind == 'move')
        planner.mark_dispatched(attack, 10.4)
        planner.mark_dispatched(move, 10.8)
        self.assertAlmostEqual(planner.attack_retry_at, 10.5)
        self.assertAlmostEqual(planner.pending_move['deadline'], 11.23)
        self.assertFalse(any(row.kind == 'move'
                             for row in planner.decide(world, 11.23)))
        self.assertTrue(any(row.kind == 'move'
                            for row in planner.decide(world, 11.35)))

    def test_chest_removal_cancels_pending_route_immediately(self):
        world = self.world()
        world.npcs.clear()
        world.chests[9] = (2500, 2400, 0.0)
        planner = AutopilotPlanner(settings(), random.Random(9))
        planner.decide(world, 0.0)
        world.apply(1067, struct.pack('>I', 9), .1)
        commands = planner.decide(world, .1)
        self.assertTrue(any(row.kind == 'move' and row.reason == 'patrol'
                            for row in commands))

    def test_unmatched_movement_suppresses_navigation_but_not_attack(self):
        world = self.world()
        planner = AutopilotPlanner(settings(), random.Random(10))
        first = planner.decide(world, 0.0)
        move = next(row for row in first if row.kind == 'move')
        requested = struct.unpack('>hh', move.messages[0][1])
        other = (requested[0] + 100, requested[1])
        world.apply(1015, move_body(world.owner_uid,
                                    [world.position(.05), other]), .05)
        commands = planner.decide(world, .10)
        self.assertFalse(any(row.kind == 'move' for row in commands))
        self.assertTrue(any(row.kind == 'attack' for row in commands))
        self.assertFalse(any(row.kind == 'move'
                             for row in planner.decide(world, 2.54)))
        self.assertTrue(any(row.kind == 'move'
                            for row in planner.decide(world, 2.56)))

    def test_map_ready_delay_blocks_both_combat_and_movement(self):
        world = self.world()
        planner = AutopilotPlanner(settings(map_ready_ms=[1000, 1000]),
                                   random.Random(4))
        self.assertEqual(planner.decide(world, 0.0), ())
        self.assertEqual(planner.decide(world, .999), ())
        kinds = {row.kind for row in planner.decide(world, 1.0)}
        self.assertEqual(kinds, {'attack', 'move'})

    def test_idle_pause_is_interrupted_immediately_by_a_chest(self):
        world = self.world()
        world.npcs.clear()
        planner = AutopilotPlanner(settings(
            idle_chance_percent=100, idle_ms=[10_000, 10_000]),
            random.Random(5))
        first = planner.decide(world, 0.0)
        self.assertFalse(any(row.kind == 'move' for row in first))
        self.assertEqual(planner.idle_until, 10.0)
        planner.pending_move = None
        planner.move_goal = None
        planner.next_steer_at = 0.0
        world.chests[9] = (2500, 2400, .1)
        commands = planner.decide(world, .1)
        self.assertTrue(any(row.kind == 'move' and row.reason == 'chest'
                            for row in commands))
        self.assertEqual(planner.idle_until, 0.0)

    def test_live_settings_replan_route_without_reselecting_target(self):
        world = self.world()
        planner = AutopilotPlanner(settings(patrol_radius=[180, 180]),
                                   random.Random(6))
        planner.decide(world, 0.0)
        self.assertEqual(planner.target, 7)
        planner.configure(settings(patrol_radius=[400, 400]))
        commands = planner.decide(world, .01)
        self.assertFalse(any(row.reason == 'target_selected'
                             for row in commands))
        move = next(row for row in commands if row.kind == 'move')
        goal = struct.unpack('>hh', move.messages[0][1])
        self.assertLessEqual(math.dist((2400, 2400), goal), 260)

    def test_mode_change_drops_server_owned_plan(self):
        world = self.world()
        planner = AutopilotPlanner(settings(), random.Random(15))
        planner.decide(world, 0.0)
        self.assertEqual(planner.target, 7)
        planner.configure(settings(mode='loot'))
        self.assertIsNone(planner.target)
        self.assertIsNone(planner.pending_move)
        planner.configure(settings(mode='bonus_fast'))
        commands = planner.decide(world, .1)
        self.assertTrue(any(row.reason == 'target_selected'
                            for row in commands))

    def test_large_patrol_setting_is_clamped_to_a_small_map(self):
        world = AutopilotWorld(5)
        world.sync_map(13, (1000, 1000), 1)
        world.position_value = (500, 500)
        planner = AutopilotPlanner(settings(patrol_radius=[2400, 2400]),
                                   random.Random(17))
        move = next(row for row in planner.decide(world, 0.0)
                    if row.kind == 'move')
        goal = struct.unpack('>hh', move.messages[0][1])
        self.assertTrue(5 <= goal[0] <= 995)
        self.assertTrue(5 <= goal[1] <= 995)


class RuntimeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_runtime_uses_gateway_surface_and_stops_cleanly(self):
        sent = []

        async def inject(messages, source):
            sent.append((tuple(messages), source))
            return {'ok': True, 'sent': len(messages)}

        noop = lambda *args, **kwargs: None
        relay = SimpleNamespace(
            loop=asyncio.get_running_loop(), event=noop, warning=noop,
            runtime_armed_changed=noop,
            runtime_repair_one_shot_completed=noop)
        session = SimpleNamespace(
            id='fixture', uid=5, closed=False, relay=relay,
            upstream_lock=asyncio.Lock(), selected=None, last_hp={},
            player_hp=None, player_max_hp=None, in_harbor=False,
            map_id=13, map_size=(4800, 4800), bonus_wave=1,
            rule=None, finisher_pending=False, finisher_unconfirmed=False,
            upstream_rtt_seconds=lambda: 0.0,
            _inject_locked=inject)
        runtime = ServerAutomation(session, None)
        session.automation = runtime
        try:
            await runtime.configure({'groups': [], 'autopilot': settings()})
            status = runtime.status()
            self.assertTrue(status['autopilot_enabled'])
            self.assertFalse(status['autopilot_active'])
            self.assertEqual(status['autopilot_mode'], 'bonus_fast')
            self.assertEqual(status['autopilot_settings']['schema'], 1)
            runtime.observe('in', 1012, object_body(5, x=2400, y=2400))
            runtime.observe('in', 1012, object_body(7, x=2450, y=2400))
            self.assertTrue(runtime.status()['autopilot_active'])
            self.assertEqual(runtime.status()['autopilot_generation'], 1)
            for _ in range(20):
                if any(source == 'autopilot' for _messages, source in sent):
                    break
                await asyncio.sleep(.01)
            packet_ids = [kind for messages, source in sent
                          if source == 'autopilot'
                          for kind, _payload in messages]
            self.assertIn(1019, packet_ids)
            self.assertIn(1023, packet_ids)
            self.assertIn(1017, packet_ids)
            self.assertEqual(session.selected, 7)
            stamp = time.monotonic()
            runtime.observe('out', 1017, struct.pack('>hh', 2300, 2300),
                            'client', write_mono=stamp)
            self.assertGreaterEqual(runtime.autopilot.manual_quiet_until,
                                    stamp + 2.5)
        finally:
            runtime.close()
            await runtime.wait_closed()
        self.assertTrue(runtime.autopilot_task.done())


if __name__ == '__main__':
    unittest.main()
