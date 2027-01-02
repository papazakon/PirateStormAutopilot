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
        self.assertEqual(value['reentry_delay_ms'], [7000, 9000])
        self.assertEqual(value['target_acquire_ms'], [500, 700])
        self.assertEqual(value['target_switch_ms'], [500, 700])
        self.assertEqual(value['attack_retry_ms'], [100, 300])
        self.assertEqual(value['chest_pass_distance'], [1, 360])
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
    def test_wave_progress_requires_distinct_confirmed_npcs(self):
        world = AutopilotWorld(5)
        world.sync_map(13, (4800, 4800), 1)
        world.apply(1012, object_body(7), 0.)
        world.apply(1012, object_body(8, human=True), 0.)
        world.apply(1014, struct.pack('>I', 7), .1)
        for uid in (5, 8, 99):
            world.apply(1031, struct.pack('>I', uid), .2)
        self.assertIsNone(world.last_kill_at)
        world.apply(1012, object_body(7), .3)
        world.apply(1153, struct.pack('>II', 7, 0), .4)
        self.assertNotIn(7, world.npcs)
        world.apply(1031, struct.pack('>I', 7), .5)
        world.sync_map(13, (4800, 4800), 1)
        world.apply(1031, struct.pack('>I', 7), 2.)
        self.assertEqual(world.wave_kills, {7})
        self.assertEqual(world.last_kill_at, .5)
        world.sync_map(13, (4800, 4800), 2)
        world.apply(1031, struct.pack('>I', 7), 3.)
        self.assertFalse(world.wave_kills)
        self.assertIsNone(world.last_kill_at)
        world.apply(1012, object_body(10), 4.)
        world.apply(1031, struct.pack('>I', 10), 5.)
        world.sync_map(13, (4800, 4800), 1)
        self.assertFalse(world.wave_seen)
        self.assertFalse(world.wave_kills)
        self.assertIsNone(world.last_kill_at)

    def test_nested_random_reward_does_not_hide_ballad_completion(self):
        from server_events import incoming_records
        # Fixed reward list, one random reward (message + price), initial
        # price and a sibling record in the same game update.
        data = (struct.pack('>HHHHHH', 2, 1186, 0, 1, 1187, 1006)
                + struct.pack('>BiBiii', 4, 1, 2, 10, 5, 0)
                + struct.pack('>HI', 1067, 7))
        world = AutopilotWorld(5)
        world.sync_map(13, (4800, 4800), 9)
        records = incoming_records(0, data)
        self.assertEqual([kind for kind, body in records], [1186, 1067])
        for kind, body in records:
            world.apply(kind, body, 1)
        self.assertTrue(world.reward_available)
        self.assertEqual(incoming_records(0, data[:-1]), [(0, data[:-1])])

    def test_ballad_spawn_without_manual_move(self):
        world = AutopilotWorld(5)
        world.sync_map(13, (4800, 4800), 1)
        planner = AutopilotPlanner(settings(
            map_ready_ms=[1500, 1500], idle_chance_percent=100), random.Random(1))
        self.assertEqual(planner.decide(world, 0), ())
        for data in (b'', struct.pack('>Ihh', 6, 469, 4149),
                     struct.pack('>Ihh', 5, -1, 200),
                     struct.pack('>Ihh', 5, 4900, 200)):
            self.assertFalse(world.apply(1077, data, .2))
        self.assertIsNone(world.position(.2))
        self.assertTrue(world.apply(1077, struct.pack('>Ihh', 5, 469, 4149), .25))
        self.assertEqual(world.position(.25), (469, 4149))
        self.assertFalse(planner.decide(world, 1.49))
        move, = planner.decide(world, 1.5)
        goal = struct.unpack('>hh', move.messages[0][1])
        self.assertLess(math.dist(goal, (2400, 2400)), 2605)
        self.assertEqual(world.move_confirmation_seq, 0)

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


class NavigationBudgetTests(unittest.TestCase):
    def test_confirmed_motion_credits_late_ack_once_and_counts_forced_stops(self):
        from ballad_tactics import MotionBudget
        budget = MotionBudget()
        budget.observe(0., None)
        budget.observe(1.2, None)
        leg = ([(0, 0), (600, 0)], 1., 2000)
        budget.observe(1.25, leg)
        budget.observe(2., leg)
        self.assertAlmostEqual(budget.stopped, 1.)
        budget.observe(3.35, leg)
        budget.observe(3.75, None)
        self.assertAlmostEqual(budget.stopped, 1.75)
        self.assertFalse(budget.allows(.5, 5))
        budget.observe(48., ([(600, 0), (4200, 0)], 3.75, 45000))
        self.assertTrue(budget.allows(.5, 5))
        self.assertFalse(budget.allows(1., 5))

    def test_no_motion_credit_after_interruption_or_for_zero_length(self):
        from ballad_tactics import MotionBudget
        budget = MotionBudget()
        budget.observe(0., ([(0, 0), (100, 0)], 0., 5000))
        budget.observe(.2, None)
        budget.observe(.6, ([(50, 0), (50, 0)], .4, 800))
        budget.observe(1.2, None)
        self.assertAlmostEqual(budget.stopped, 1.)

    def test_prior_waves_bias_unvisited_half_but_never_manufacture_loot(self):
        from ballad_tactics import EdgeCoverage
        coverage = EdgeCoverage()
        pos = (2400, 2400)
        for wave in range(1, 6):
            for i in range(8):
                coverage.observe((4800, 4800), (300 + i*600, 3600), wave*10+i, wave)
        coverage.observe((4800, 4800), pos, 65, 6)
        self.assertGreater(coverage.potential(pos, (2400, 1800)), 0.)
        self.assertLess(coverage.potential(pos, (2400, 3000)), 0.)
        self.assertLessEqual(len(coverage.visits), 64)
        coverage.observe((4000, 4000), (2000, 2000), 70, 1)
        self.assertAlmostEqual(coverage.potential((2000, 2000), (2000, 1000)), 0.)


class PlannerTests(unittest.TestCase):
    def hidden_tail(self):
        world = self.world()
        world.npcs.clear()
        world.sync_map(13, (4800, 4800), 9)
        world.position_value = (1868, 3354)
        world.apply(1012, object_body(7, x=2159, y=3217), 0.)
        world.apply(1012, object_body(8, x=1502, y=4482), .5)
        world.apply(1014, struct.pack('>I', 8), 1.25)
        world.apply(1031, struct.pack('>I', 7), 1.96)
        world.apply(1014, struct.pack('>I', 7), 2.)
        world.chests = {42: (2050, 3040, 2.)}
        return world

    def test_tail_hidden_before_other_kill_checks_last_position_without_blind_attack(self):
        world = self.hidden_tail()
        planner = AutopilotPlanner(settings(), random.Random(3))
        move, = planner.decide(world, 2.1)
        self.assertEqual((move.kind, move.reason), ('move', 'reacquire'))
        self.assertGreater(planner.pending_move['goal'][1], 3354)
        self.assertNotIn(8, world.npcs)
        planner.mark_dispatched(move, 2.1)
        world.apply(1012, object_body(8, x=1920, y=3380), 2.15)
        actions = planner.decide(world, 2.15)
        self.assertIn(('attack', 8), [(c.kind, c.target) for c in actions])
        self.assertIsNone(planner.pending_move)

    def test_hidden_tail_sweeps_on_course_and_disposes_of_expired_hints(self):
        for case in ('on_course', 'expiry', 'zero', 'destroyed', 'wave', 'reached'):
            with self.subTest(case=case):
                world = self.hidden_tail()
                now = 2.1
                if case == 'on_course':
                    world.chests[43] = (1780, 3625, 2.)
                elif case == 'expiry':
                    now = 10.
                elif case == 'zero':
                    world.apply(1153, struct.pack('>II', 8, 0), 2.01)
                elif case == 'destroyed':
                    world.apply(1031, struct.pack('>I', 8), 2.01)
                elif case == 'wave':
                    world.sync_map(13, (4800, 4800), 1)
                    world.position_value = (1868, 3354)
                    world.chests[42] = (2050, 3040, 2.)
                else:
                    world.position_value = (1660, 4020)
                planner = AutopilotPlanner(settings(), random.Random(5))
                move, = planner.decide(world, now)
                self.assertEqual((move.kind, move.reason), ('move', 'chest'))
                self.assertEqual(move.target, 43 if case == 'on_course' else 42)

    def test_known_water_retry_does_not_cycle_to_another_recent_failure(self):
        world = self.world()
        planner = AutopilotPlanner(settings())
        pos = (2171, 1030)
        for point in [(2250, 1190), (2008, 1199)]:
            world.chart.water(point)
        planner.failed_markers.extend([(1., pos, (2250, 1190)), (1.5, pos, (2142, 1193))])
        planner.last_decide_at = 1.56
        self.assertEqual(planner._nearby_water(world, pos, (2210, 1110), (2142, 1193)),
                         (2008, 1199))

    def test_tail_keeps_acknowledged_search_until_refresh_or_reward(self):
        world = self.hidden_tail()
        planner = AutopilotPlanner(settings(), random.Random(1))
        move, = planner.decide(world, 2.1)
        planner.mark_dispatched(move, 2.1)
        confirm_move(world, move, 2.12, 1200)
        planner.decide(world, 2.12)
        planner.refresh_at = 2.65
        self.assertFalse(planner.decide(world, 2.35))
        world.apply(1186, b'', 2.4)
        self.assertFalse(planner.decide(world, 2.8))
        self.assertFalse(world.lost_positions)

    def test_timeout_during_motion_does_not_repeat_failed_overrun(self):
        from unittest.mock import patch
        world = self.world()
        world.npcs.clear()
        world.chests = {20: (2670, 2400, 0.)}
        planner = AutopilotPlanner(settings(), random.Random(9))
        with patch.object(planner, '_steering_waypoint', return_value=(2850, 2400)):
            move, = planner.decide(world, 0.)
            planner.mark_dispatched(move, 0.)
            world.position_value = (2550, 2400)
            planner.decide(world, .44)
            retry, = planner.decide(world, .56)
            self.assertEqual(retry.reason, 'chest')
            self.assertEqual(planner.pending_move['goal'], (2670, 2400))
            self.assertFalse(world.chart.red)

    def world(self):
        world = AutopilotWorld(5)
        world.sync_map(13, (4800, 4800), 1)
        world.position_value = (2400, 2400)
        world.npcs[7] = __import__('server_autopilot').Npc(
            7, 1000, 1000, 2450, 2400, False, 0.0)
        return world

    def moving_to_loot(self, kills=1, destination=2400, duration=2800):
        world = self.world()
        world.npcs.clear()
        world.chests[100] = (3000, 2400, 0.)
        planner = AutopilotPlanner(settings(), random.Random(1))
        move, = planner.decide(world, 0.)
        self.assertEqual(move.reason, 'chest')
        planner.mark_dispatched(move, 0.)
        confirm_move(world, move, .04, duration)
        for uid in range(90, 90 + kills):
            world.apply(1012, object_body(uid), .09)
            world.apply(1031, struct.pack('>I', uid), .1)
        world.apply(1012, object_body(9, x=3100), .1)
        if destination is not None:
            path = [(3100, 2400), (destination, 2400)]
            world.apply(1015, move_body(9, path, 3000), .1)
        return planner, world

    def test_collect_compatible_loot_during_reaction_without_early_attack(self):
        world = self.world()
        world.wave = 9
        world.npcs[7].x = 2950
        world.chests[101] = (2610, 2450, 0.)
        planner = AutopilotPlanner(settings(target_acquire_ms=[600, 600]), random.Random(4))
        move, = planner.decide(world, 0.)
        self.assertEqual((move.reason, move.target), ('chest', 101))
        planner.mark_dispatched(move, 0.)
        confirm_move(world, move, .1, 1200)
        self.assertFalse(any(c.kind == 'attack' for c in planner.decide(world, .59)))
        self.assertTrue(any(c.kind == 'attack' for c in planner.decide(world, .6)))

    def test_attempt_resets_idle_budget_but_wave_and_config_do_not(self):
        world = self.world()
        planner = AutopilotPlanner(settings(map_ready_ms=[1000, 1000]))
        planner.decide(world, 0.)
        planner.decide(world, .5)
        world.sync_map(13, (4800, 4800), 2)
        planner.decide(world, 1.)
        self.assertAlmostEqual(planner.motion.stopped, 1.)
        planner.configure(settings())
        self.assertAlmostEqual(planner.motion.stopped, 1.)
        world.reset(13, (4800, 4800), 1)
        world.position_value = (2100, 2100)
        planner.decide(world, 1.5)
        self.assertEqual(planner.motion.stopped, 0.)

    def test_repeated_failed_marker_can_use_known_water_without_marking_land(self):
        world = self.world()
        planner = AutopilotPlanner(settings())
        pos, goal = (1531, 4550), (1547, 4478)
        world.chart.water((1766, 4542))
        world.chart.water((1535, 4555))
        self.assertEqual(planner._nearby_water(world, pos, goal, (1571, 4465)), (1766, 4542))
        self.assertFalse(world.chart.red)

    def test_forced_stop_cancels_optional_idle_even_with_a_winning_roll(self):
        from unittest.mock import patch
        planner = AutopilotPlanner(settings(idle_chance_percent=5), random.Random(2))
        world = self.world()
        world.npcs.clear()
        planner.motion.observe(0., None)
        planner.motion.observe(2., None)
        with patch.object(planner.rng, 'randrange', return_value=0):
            route = planner._movement(world, world.position(2.), 2., 500)
        self.assertEqual(route[1], 'patrol')
        self.assertEqual(planner.idle_until, 0.)

    def test_single_chest_after_a_stop_keeps_varied_runway_within_settings(self):
        planner = AutopilotPlanner(settings(chest_pass_distance=[1, 360]), random.Random(11))
        planner.motion.observe(0., None)
        planner.motion.observe(1., None)
        def pass_length():
            goal, uid = planner._chest_pass((2100, 2400), [(0., 8, (2400, 2400))], (4800, 4800))
            self.assertEqual(uid, 8)
            return goal[0] - 2400
        passes = [pass_length() for _ in range(100)]
        self.assertGreater(len(set(passes)), 30)
        self.assertGreater(sorted(passes)[50], 245)
        self.assertTrue(all(1 <= d <= 360 for d in passes))
        planner.configure(settings(chest_pass_distance=[42, 42]))
        self.assertEqual(pass_length(), 42)

    def test_one_visible_inbound_ship_is_not_always_the_last(self):
        planner, world = self.moving_to_loot()
        self.assertFalse(planner.decide(world, .15))
        commands = planner.decide(world, .78)
        self.assertTrue(any(c.kind == 'attack' and c.target == 9 for c in commands))
        self.assertFalse(any(c.reason == 'attack_range' for c in commands))

    def test_no_extra_hold_for_tail_static_or_receding_ship_or_lost_loot(self):
        for args in ({'kills': 18}, {'kills': 0}, {'destination': None},
                     {'destination': 3300}, {}):
            with self.subTest(args=args):
                planner, world = self.moving_to_loot(**args)
                if not args:
                    world.chests.clear()
                self.assertTrue(any(c.kind == 'attack' for c in planner.decide(world, .15)))

    def test_inbound_hold_is_bounded_even_while_following_a_slow_route(self):
        planner, world = self.moving_to_loot(destination=2900, duration=13000)
        self.assertFalse(planner.decide(world, .15))
        self.assertTrue(any(c.kind == 'attack' for c in planner.decide(world, .96)))

    def test_short_pickup_beats_a_distant_group_but_density_breaks_a_tie(self):
        pos = (2400, 2400)
        planner = AutopilotPlanner(settings(), random.Random(3))
        group = [(0., i, (x, y)) for i, (x, y) in enumerate(
            [(1880, 2400), (1830, 2380), (1880, 2470), (1790, 2420)])]
        for distance, take_single in [(170, True), (520, False)]:
            rows = group + [(0., 10, (2400 + distance, 2400))]
            selected = planner._select_chest_cluster(pos, rows, pos, center_weight=0.)
            self.assertEqual(len(selected), 1 if take_single else len(group))

    def test_prefer_side_pickup_to_doubling_back_at_similar_cost(self):
        pos = (2400, 2400)
        planner = AutopilotPlanner(settings(), random.Random(1))
        planner.loot_heading = (1., 0.)
        rows = [(0., 1, (1900, 2400)), (0., 2, (2200, 2900))]
        self.assertEqual(planner._select_chest_cluster(pos, rows, pos), [rows[1]])
        self.assertEqual(planner._select_chest_cluster(pos, rows[:1], pos), [rows[0]])

    def test_lost_wave_progress_cannot_postpone_an_attack_indefinitely(self):
        planner, world = self.moving_to_loot(duration=13000)
        world.apply(1012, object_body(9, x=3300), 3.2)
        world.apply(1015, move_body(9, [(3300, 2400), (2700, 2400)], 3000), 3.2)
        self.assertTrue(any(c.kind == 'attack' for c in planner.decide(world, 3.25)))

    def test_learned_overruns_keep_pickup_and_variation(self):
        for origin, target, failed in (((1228, 3588), (1326, 3741), (1450, 3930)),
                                        ((1876, 3534), (1678, 3716), (1527, 3914))):
            world = self.world()
            world.wave = 8
            world.npcs.clear()
            world.position_value = origin
            world.chests = {20: (*target, 0.)}
            world.chart.water(target)
            for x in range(-150, 151, 60):
                for y in range(-120, 121, 60):
                    world.chart.rejected((failed[0]+x, failed[1]+y))
            markers = set()
            for seed in range(50):
                planner = AutopilotPlanner(settings(), random.Random(seed))
                move, = planner.decide(world, 0.)
                end = struct.unpack('>hh', move.messages[0][1])
                markers.add(end)
                self.assertEqual((move.reason, move.target), ('chest', 20))
                self.assertFalse(world.chart.risky(end))
                self.assertLessEqual(planner._segment_distance(target, origin, end), 36)
            self.assertGreater(len(markers), 5)

    def test_chart_trim_preserves_disks_and_only_applies_to_ballad_size(self):
        world = self.world()
        pos, end = (1300, 3200), (1320, 4210)
        world.chests = {5: (1310, 3550, 0.), 6: (1320, 3740, 0.)}
        planner = AutopilotPlanner(settings())
        self.assertEqual(planner._water_marker(world, pos, end, 'chest', 6), end)
        world.chart.rejected(end)
        adjusted = planner._water_marker(world, pos, end, 'chest', 6)
        self.assertFalse(world.chart.risky(adjusted))
        for pt in world.chests.values():
            self.assertLessEqual(planner._segment_distance(pt[:2], pos, adjusted), 36)
        world.map_size = (5000, 5000)
        self.assertEqual(planner._water_marker(world, pos, end, 'chest', 6), end)

    def test_clock_learns_motion_from_confirmed_start_and_can_switch_back(self):
        from ballad_tactics import TurnClock
        clock = TurnClock()
        x = 0
        for seq in range(1, 21):
            t = seq * .5
            sent = t - (.2 if seq % 2 else .05)
            if seq > 1:
                x += round(400 * (sent - prev)) if seq <= 6 else 200
            clock.observe(seq, [(x,0),(x+400,0)], sent, t, 1000)
            prev = sent
            if seq == 6:
                self.assertTrue(clock.by_write)
        self.assertFalse(clock.by_write)

    def test_chest_entry_is_not_removal_and_shots_continue(self):
        world = self.world()
        world.npcs.clear()
        world.chests[20] = (2600, 2400, 0.)
        planner = AutopilotPlanner(settings(), random.Random(7))
        first, = planner.decide(world, 0.)
        planner.mark_dispatched(first, 0.)
        goal = confirm_move(world, first, .04)
        planner.decide(world, .04)
        world.move = ([(2565,2400),goal], .4, 850)
        world.apply(1012, object_body(7, x=2500, y=2400), .4)
        shot, = planner.decide(world, .4)
        self.assertEqual(shot.kind, 'attack')
        self.assertNotIn(20, planner.deferred_chests)
        world.chests = {21: (2750,2550,.43)}
        turn, = planner.decide(world, .43)
        self.assertEqual(turn.target, 21)

    def test_visible_chest_corrects_failed_destination_even_before_first_move(self):
        world = self.world()
        world.chart.rejected((1200, 1500))
        world.chart.rejected((1380, 1500))
        self.assertTrue(world.chart.risky((1290,1500)))
        self.assertFalse(world.chart.risky((1290,1700)))
        world.apply(1066, struct.pack('>IBhh', 40, 1, 1290, 1500), 0.)
        self.assertFalse(world.chart.risky((1290,1500)))
        world.apply(1066, struct.pack('>IBhh', 41, 1, 1201, 1500), .1)
        self.assertFalse(world.chart.risky((1200,1500)))
        world.chart.rejected((1200,1500))
        self.assertFalse(world.chart.risky((1200,1500)))
        world.reset(13, (4800,4800), 1)
        self.assertTrue(world.chart.risky((1380,1500)))

    def test_confirmed_short_sweep_survives_distant_monster_arrival(self):
        world = self.world()
        world.npcs.clear()
        world.chests = {20: (2400, 2580, 0.)}
        planner = AutopilotPlanner(settings(), random.Random(12))
        first, = planner.decide(world, 0.)
        planner.mark_dispatched(first, 0.)
        confirm_move(world, first, .04)
        planner.decide(world, .04)
        world.apply(1012, object_body(7, x=3500, y=2400), .1)
        self.assertFalse(any(c.reason == 'attack_range'
                             for c in planner.decide(world, .26)))
        self.assertEqual(planner.move_target, 20)

    def test_stationary_ship_changes_pickup_despite_spawn_and_wave_change(self):
        for origin, target, alternate in (
                ((1228, 3588), (1326, 3741), (1740, 3300)),
                ((1876, 3534), (1678, 3716), (2250, 3200))):
            with self.subTest(origin=origin):
                world = self.world()
                world.wave = 8
                world.position_value = origin
                world.npcs.clear()
                world.chests = {20: (*target, 0.)}
                planner = AutopilotPlanner(settings(), random.Random(31))
                for now in (0., .56):
                    move, = planner.decide(world, now)
                    self.assertEqual((move.reason, move.target), ('chest', 20))
                    planner.mark_dispatched(move, now)
                    planner.decide(world, now + .44)
                    if now == 0:
                        self.assertFalse(planner.passage.marks)
                    else:
                        self.assertEqual(planner.stall_event['position'], origin)
                world.chests[21] = (*alternate, 1.)
                world.apply(1012, object_body(7, x=origin[0]+150, y=origin[1]), 1.)
                world.wave += 1
                commands = planner.decide(world, 1.12)
                self.assertIsNone(planner.stall_event)
                self.assertIn(('attack', 7), [(c.kind, c.target) for c in commands])
                move, = [c for c in commands if c.kind == 'move']
                self.assertEqual((move.reason, move.target), ('chest', 21))
                self.assertTrue(planner.passage.blocked(origin, target))
                world.reset(13, (4800, 4800), 1)
                world.position_value = origin
                planner.decide(world, 1.2)
                self.assertFalse(planner.passage.marks)

    def test_same_approach_ack_then_stop_does_not_deadlock(self):
        world = self.world()
        world.npcs[7].x = 3190
        planner = AutopilotPlanner(settings(), random.Random(7))
        for tick in range(150):
            t = tick / 100
            for move in planner.decide(world, t):
                self.assertEqual(move.kind, 'move')
                if move.reason == 'bypass':
                    point = struct.unpack('>hh', move.messages[0][1])
                    self.assertFalse(planner.passage.blocked((2400, 2400), point))
                    self.assertGreater(abs(point[1] - 2400), 120)
                    return
                planner.mark_dispatched(move, t)
                confirm_move(world, move, t + .001)
                world.apply(1077, struct.pack('>Ihh', 5, 2400, 2400), t + .002)
        self.fail('accepted but immediately stopped route was not replaced')

    def test_last_npc_does_not_cancel_outstanding_or_accepted_bypass(self):
        world = self.world()
        world.wave = 7
        world.npcs[7].x = 3520
        planner = AutopilotPlanner(settings(), random.Random(5))
        planner.decide(world, 0)
        planner.pending_move = None
        planner.passage.marks = [(45., (2400, 2400), (2870, 2400))]
        side, = planner.decide(world, .1)
        self.assertEqual(side.reason, 'bypass')
        planner.mark_dispatched(side, .1)
        self.assertFalse(planner.decide(world, .32))
        confirm_move(world, side, .35, 650)
        planner.decide(world, .35)
        planner.refresh_at = 0.
        self.assertFalse(planner.decide(world, .63))
        world.npcs[7].x = 2490
        self.assertIn('attack', [c.kind for c in planner.decide(world, .65)])
        world.npcs[7].x = 3520
        self.assertIn('attack_range', [c.reason for c in planner.decide(world, 1.01)])

    def test_no_ack_does_not_lock_bypass_or_override_manual_input(self):
        world = self.world()
        world.wave = 7
        world.npcs[7].x = 3520
        planner = AutopilotPlanner(settings(), random.Random(5))
        planner.decide(world, 0)
        planner.pending_move = None
        planner.passage.marks = [(45., (2400, 2400), (2870, 2400))]
        side, = planner.decide(world, .1)
        planner.mark_dispatched(side, .1)
        self.assertFalse(planner.decide(world, .35))
        planner.decide(world, .54)
        self.assertIsNone(planner.pending_move)
        retry, = planner.decide(world, .7)
        self.assertEqual(retry.reason, 'bypass')
        planner.manual_movement(.71)
        self.assertFalse(planner.decide(world, .99))

    def test_timeout_on_long_chest_overrun_shortens_without_losing_pickup(self):
        world = self.world()
        world.npcs.clear()
        world.chests = {20: (2670, 2400, 0.)}
        planner = AutopilotPlanner(settings(), random.Random(9))
        first, = planner.decide(world, 0.)
        planner.mark_dispatched(first, 0.)
        planner.decide(world, .44)
        second, = planner.decide(world, .56)
        self.assertEqual(second.reason, 'chest')
        self.assertEqual(planner.pending_move['goal'], (2670, 2400))
        self.assertFalse(world.chart.red)

    def test_firing_line_is_not_abandoned_for_opposite_loot_between_kills(self):
        world = self.world()
        world.wave = 5
        world.position_value = (2642, 2301)
        world.npcs.clear()
        for uid, x, y in ((7,3452,1933),(8,3530,1800),(9,3620,1720)):
            world.apply(1012, object_body(uid,x=x,y=y), 0.)
        planner = AutopilotPlanner(settings(), random.Random(1))
        first, = planner.decide(world, 0.)
        self.assertEqual(first.reason,'attack_range')
        planner.mark_dispatched(first, 0.)
        confirm_move(world, first, .04, 850)
        planner.decide(world, .04)
        world.npcs[7].x, world.npcs[7].y = (3240, 1980)
        world.chests = {10:(2437, 2648, .25)}
        actions = planner.decide(world, .28)
        self.assertIn('attack', [c.kind for c in actions])
        self.assertNotIn('chest', [c.reason for c in actions])
        world.apply(1031, struct.pack('>I',7), .32)
        self.assertIn('attack_range', [c.reason for c in planner.decide(world,.35)])

    def test_blocked_only_pickup_takes_a_side_route_and_retries_from_new_angle(self):
        world = self.world()
        world.npcs.clear()
        world.chests = {20: (2670, 2400, 0.)}
        planner = AutopilotPlanner(settings(), random.Random(9))
        for t in (0., .56):
            move, = planner.decide(world, t)
            planner.mark_dispatched(move, t)
            planner.decide(world, t + .44)
        self.assertFalse(world.chart.red)
        side, = planner.decide(world, 1.12)
        self.assertEqual(side.reason, 'bypass')
        planner.mark_dispatched(side, 1.12)
        confirm_move(world, side, 1.2, 600)
        planner.decide(world, 1.2)
        self.assertTrue(world.chart.red)
        resumed, = planner.decide(world, 1.83)
        self.assertEqual((resumed.reason, resumed.target), ('chest', 20))

    def test_failed_pickup_approach_is_directional_for_visible_chest(self):
        planner = AutopilotPlanner(settings())
        memory = planner.passage
        origin, chest = (2400, 2400), (2670, 2400)
        memory.marks = [(45., origin, chest)]
        self.assertTrue(memory.blocked(origin, chest, visible_pickup=True))
        self.assertFalse(memory.blocked((2400, 2635), chest, visible_pickup=True))
        self.assertTrue(memory.blocked((2400, 2635), chest))

    def test_no_obstacle_from_manual_override_progress_or_failed_write(self):
        world = self.world()
        planner = AutopilotPlanner(settings(), random.Random(9))
        world.npcs.clear()
        world.chests[20] = (2800, 2400, 0.)
        first, = planner.decide(world, 0.)
        planner.command_failed(first, .02)
        self.assertEqual(planner.passage.attempts, 0)
        mem = planner.passage
        for t in (0., .5):
            mem.sent((2400, 2400), (2800, 2400), t)
        self.assertFalse(mem.stalled((2450, 2400), .96))
        for t in (1., 1.5):
            mem.sent((2450, 2400), (2800, 2400), t)
        planner.manual_movement(1.7)
        self.assertFalse(mem.stalled((2450, 2400), 2.))
        self.assertFalse(mem.marks)

    def test_blocked_directions_expire_and_do_not_exclude_other_approaches(self):
        from ballad_tactics import PassageMemory
        memory = PassageMemory()
        pos = (1100, 1350)
        for t in (0., .5):
            memory.sent(pos, (1400, 1350), t)
        self.assertTrue(memory.stalled(pos, .95))
        self.assertTrue(memory.blocked(pos, (1300, 1370)))
        self.assertFalse(memory.blocked((1250, 1100), (1300, 1370)))
        self.assertFalse(memory.blocked(pos, (1100, 1700)))
        memory.stalled(pos, 46)
        self.assertFalse(memory.blocked(pos, (1400, 1350)))

    def test_all_deferred_chests_do_not_reactivate_immediately(self):
        world = self.world()
        world.npcs.clear()
        planner = AutopilotPlanner(settings(), random.Random(1))
        planner.decide(world, 0.)
        world.chests[20] = (2650, 2400, 0.)
        planner.deferred_chests[20] = 8.
        self.assertNotEqual(planner._movement(world, world.position(1), 1., 380)[1], 'chest')
        self.assertEqual(planner._movement(world, world.position(9), 9., 380)[1], 'chest')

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

    def test_center_mode_prefers_center_and_avoids_lone_corner(self):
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
        self.assertEqual(second.reason, 'patrol')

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
        self.assertEqual(planner.route_target, first.target)
        self.assertLessEqual(planner._segment_distance(
            (2900, 2400), world.position(.30), new_goal), 36)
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

    def test_incoming_range_margin_is_stable_bounded_and_skips_last_three(self):
        samples = set()
        for seed in range(24):
            world = self.world()
            world.wave = 9
            for uid in range(8, 11):
                world.apply(1012, object_body(uid, x=4050, y=2250+uid*10), 0)
            world.npcs[7].move = ([(3120, 2400), (3040, 2400)], 0., 1000)
            planner = AutopilotPlanner(settings(), random.Random(seed))
            self.assertFalse(any(c.kind == 'attack' for c in planner.decide(world, 0.)))
            margin = planner.range_margin[7]
            self.assertTrue(2 <= margin <= 20)
            samples.add(margin)
            planner.decide(world, .01)
            self.assertEqual(planner.range_margin[7], margin)
            if seed % 2:
                world.npcs.pop(10)
            t = .02 if seed % 2 else .25
            self.assertTrue(any(c.kind == 'attack' and c.target == 7
                                for c in planner.decide(world, t)))
        self.assertGreater(len(samples), 10)

    def test_ballad_visibility_flicker_does_not_reverse_intercept(self):
        # Two one-tick losses on wave seven with loot behind our ship.
        world = self.world()
        world.wave = 7
        world.position_value = (3250, 3715)
        world.npcs.clear()
        world.chests[10] = (3395, 3931, 0.)
        enemy = object_body(7, x=2395, y=3020)
        world.apply(1012, enemy, 0.)
        planner = AutopilotPlanner(settings(), random.Random(4))
        first, = planner.decide(world, 0.)
        self.assertEqual(first.reason, 'attack_range')
        planner.mark_dispatched(first, 0.)
        world.apply(1014, struct.pack('>I', 7), .25)
        confirm_move(world, first, .25, duration=2200)
        self.assertFalse(planner.decide(world, .251))
        self.assertEqual(planner.move_target, 7)
        for t in (.5, 1.5):
            world.apply(1012, enemy, t)
            for command in planner.decide(world, t):
                self.assertEqual(command.reason, 'attack_range')
                planner.mark_dispatched(command, t)
            world.apply(1014, struct.pack('>I', 7), t+.25)
            self.assertFalse(planner.decide(world, t+.251))
        world.apply(1031, struct.pack('>I', 7), 1.8)
        self.assertEqual(planner.decide(world, 1.81)[0].reason, 'chest')

    def test_lost_ship_hold_ends_on_expiry_wave_death_or_visible_alternative(self):
        for case in ('expiry', 'wave', 'death', 'other'):
            with self.subTest(case=case):
                world = self.world()
                world.wave = 7
                world.npcs[7].x = 3500
                world.chests[10] = (2150, 2400, 0.)
                planner = AutopilotPlanner(settings(), random.Random(4))
                move, = planner.decide(world, 0.)
                self.assertEqual(move.reason, 'attack_range')
                world.apply(1014, struct.pack('>I', 7), .1)
                self.assertFalse(planner.decide(world, .11))
                if case == 'wave':
                    world.sync_map(13, (4800, 4800), 8)
                elif case == 'death':
                    world.apply(1031, struct.pack('>I', 7), .15)
                elif case == 'other':
                    world.apply(1012, object_body(8), .15)
                commands = planner.decide(world, .5 if case == 'expiry' else .2)
                if case == 'other':
                    self.assertIn(('attack', 8), [(c.kind, c.target) for c in commands])
                else:
                    self.assertEqual(commands[0].reason, 'chest')

    def test_firing_through_pickup_does_not_reverse_for_idle_patrol(self):
        world = self.world()
        world.move = ([(2200, 2400), (2500, 2400)], 0., 800)
        planner = AutopilotPlanner(settings(), random.Random(4))
        commands = planner.decide(world, .4)
        self.assertEqual([c.kind for c in commands], ['attack'])
        world.chests[10] = (2560, 2400, .45)
        self.assertIn('chest', [c.reason for c in planner.decide(world, .5)])

    def test_hidden_ship_zero_hp_and_new_map_cancel_grace(self):
        for kind, body in ((1153, struct.pack('>II', 7, 0)),
                           (1152, struct.pack('>IBII', 7, 2, 0, 1000)),
                           (1025, struct.pack('>IIBhBiB', 5, 7, 0, 1, 1, 0, 0)),
                           (None, None)):
            with self.subTest(kind=kind):
                world = self.world()
                world.apply(1014, struct.pack('>I', 7), .1)
                self.assertTrue(world.briefly_hidden(7, .35))
                if kind is None:
                    world.reset(13, (4800, 4800), 1)
                else:
                    world.apply(kind, body, .36)
                self.assertFalse(world.briefly_hidden(7, .36))

    def test_patrol_gap_does_not_block_shots_or_real_drops(self):
        for drop in (False, True):
            world = self.world()
            world.chests[10] = (2405, 2400, 0.)
            world.apply(1067, struct.pack('>I', 10), .1)
            planner = AutopilotPlanner(settings(), random.Random(4))
            self.assertEqual([c.kind for c in planner.decide(world, .11)], ['attack'])
            if drop:
                world.chests[11] = (2600, 2400, .2)
            commands = planner.decide(world, .2 if drop else .61)
            self.assertIn('chest' if drop else 'patrol', [c.reason for c in commands])

    def test_last_two_approach_after_reaction_instead_of_chasing_opposite_loot(self):
        for count in (1, 2):
            for delay in (500, 635, 700):
                with self.subTest(count=count, delay=delay):
                    world = self.world()
                    world.wave = 9
                    world.npcs[7].x = 4120
                    if count == 2:
                        world.apply(1012, object_body(8, x=3950, y=2500), 0)
                    world.chests = {i: (2250-i, 2400+i, 0.) for i in range(20, 45)}
                    planner = AutopilotPlanner(settings(target_acquire_ms=[delay, delay]),
                                               random.Random(3))
                    self.assertFalse(planner.decide(world, 0.))
                    self.assertFalse(planner.decide(world, delay / 1000 - .001))
                    move, = planner.decide(world, delay / 1000)
                    self.assertEqual(move.reason, 'attack_range')
                    self.assertGreater(planner.pending_move['goal'][0], 2400)

    def test_last_target_stays_in_range_despite_outbound_accepted_route(self):
        world = self.world()
        world.wave = 9
        enemy = world.npcs.pop(7)
        world.chests = {60: (1660, 2400, 0.)}
        planner = AutopilotPlanner(settings(), random.Random(18))
        first, = planner.decide(world, 0)
        self.assertEqual(first.reason, 'chest')
        confirm_move(world, first, .04, duration=3500)
        planner.decide(world, .04)
        enemy.x = 3020
        world.npcs[7] = enemy
        commands = planner.decide(world, .26)
        self.assertIn(('attack', 7), [(c.kind, c.target) for c in commands])
        correction, = [c for c in commands if c.kind == 'move']
        self.assertEqual(correction.reason, 'attack_range')
        self.assertLess(math.dist(planner.pending_move['goal'], enemy.position(.26)),
                        planner.attack_range)

    def test_last_ship_switch_delay_also_applies_to_approach(self):
        world = self.world()
        world.wave = 9
        world.apply(1012, object_body(8, x=3800, y=2390), 0)
        planner = AutopilotPlanner(settings(target_switch_ms=[600, 600]), random.Random(8))
        self.assertTrue(any(c.kind == 'attack' and c.target == 7
                            for c in planner.decide(world, 0)))
        world.npcs.pop(7)
        self.assertFalse(planner.decide(world, .8))
        self.assertFalse(planner.decide(world, 1.399))
        move, = planner.decide(world, 1.4)
        self.assertEqual((move.reason, move.target), ('attack_range', 8))

    def test_pickup_on_intercept_beats_dense_opposite_cluster_after_spawn(self):
        world = self.world()
        world.wave = 4
        world.npcs[7].x = 3900
        world.chests[50] = (2500, 2400, 0.0)
        world.chests.update({uid: (2200, 2350+uid, 0.) for uid in range(60, 85)})
        planner = AutopilotPlanner(settings(), random.Random(34))
        movement, = planner.decide(world, 2.)
        self.assertEqual((movement.reason, movement.target), ('chest', 50))

    def test_legacy_profile_takes_pickup_on_way_to_last_enemy(self):
        world = self.world()
        world.wave = 4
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
        resumed = planner.decide(world, 1.6)
        self.assertTrue(any(row.kind == 'move' and
                            row.reason == 'attack_range' for row in resumed))

    def test_loot_mode_last_enemy_does_not_wait_for_chests(self):
        world = self.world()
        world.chests[50] = (2600, 2400, 0)
        planner = AutopilotPlanner(settings(bonus_strategy='loot_map'))
        commands = planner.decide(world, 0)
        self.assertIn(('attack', 7), [(c.kind, c.target) for c in commands])
        self.assertIn(('chest', 50), [(c.reason, c.target) for c in commands])

    def test_partial_wave_from_multiple_edges_does_not_pull_ship_away(self):
        edges = [(60, 120), (4670, 4200), (4350, 120), (120, 4350)]
        for offset in range(4):
            world = self.world()
            world.npcs.clear()
            planner = AutopilotPlanner(settings(), random.Random(offset))
            for idx, (x, y) in enumerate(edges[offset:] + edges[:offset]):
                now = idx * .3
                world.apply(1012, object_body(10 + idx, x=x, y=y), now)
                commands = planner.decide(world, now)
                self.assertFalse(any(c.reason == 'attack_range' for c in commands))
                self.assertLessEqual(math.dist(planner.route_goal, (2400, 2400)), 240)
            world.apply(1012, object_body(15, x=2900, y=2400), 1)
            self.assertTrue(any(c.kind == 'attack' and c.target == 15
                                for c in planner.decide(world, 1)))

    def test_first_distant_enemy_alone_does_not_stall_a_wave(self):
        world = self.world()
        world.npcs[7].x = 4600
        planner = AutopilotPlanner(settings(), random.Random(30))
        first, = planner.decide(world, 0)
        self.assertEqual(first.reason, 'patrol')
        confirm_move(world, first, .02, duration=650)
        planner.decide(world, .02)
        self.assertTrue(any(c.reason == 'attack_range' for c in planner.decide(world, 1.5)))

    def test_full_wave_charges_extra_travel_from_opposite_corner(self):
        world = self.world()
        planner = AutopilotPlanner(settings())
        planner._working_radius(world, 10)
        score = planner._fast_chest_margin
        self.assertLess(score(world, (2400, 2400), (3000, 3000), 4, 10), 0)
        self.assertGreater(score(world, (3800, 3800), (3000, 3000), 4, 10), 0)
        self.assertGreater(score(world, (2400, 2400), (3000, 3000), 4, 0), 0)

    def test_clear_wave_does_not_send_ship_to_opposite_corner(self):
        world = self.world()
        world.chests[11] = (4500, 4500, 0.0)
        planner = AutopilotPlanner(settings(), random.Random(12))
        first = planner.decide(world, 0.0)
        self.assertTrue(any(row.kind == 'attack' for row in first))
        self.assertFalse(any(row.reason == 'chest' for row in first))
        world.npcs.clear()
        second = planner.decide(world, .1)
        self.assertFalse(any(row.reason == 'chest' for row in second))

    def test_new_wave_returns_via_loot_instead_of_extending_corner_route(self):
        for seed in range(24):
            world = self.world()
            world.wave = 5
            world.npcs.clear()
            world.position_value = (2652, 3534)
            planner = AutopilotPlanner(settings(), random.Random(seed))
            planner.decide(world, 0)
            planner.pending_move = None
            planner.move_goal = (3515, 4022)
            planner.move_reason, planner.move_target = 'chest', 11
            world.move = ([(2652, 3534), planner.move_goal], .1, 3000)
            world.chests.update({11: (3334, 3907, 0), 12: (3400, 3980, 0),
                                 13: (2600, 3200, 0), 14: (2550, 3100, 0)})
            world.wave = 6
            move, = planner.decide(world, .1)
            self.assertIn(move.target, (13, 14))
            goal = struct.unpack('>hh', move.messages[0][1])
            self.assertLess(math.dist(goal, (2400, 2400)), 1162)

    def test_off_center_nearby_enemy_can_be_attacked_while_returning(self):
        world = self.world()
        world.position_value = (1769, 681)
        world.npcs.clear()
        for uid in range(10, 17):
            world.apply(1012, object_body(uid, x=1519-uid, y=552), 0)
        world.chests[100] = (973, 322, 0)
        planner = AutopilotPlanner(settings(), random.Random(1))
        commands = planner.decide(world, 0)
        self.assertTrue(any(c.kind == 'attack' for c in commands))
        move = next(c for c in commands if c.kind == 'move')
        self.assertLess(math.dist(struct.unpack('>hh', move.messages[0][1]),
                                  (2400, 2400)), 1831)

    def test_disappearing_loot_cannot_send_twice_in_one_slot(self):
        world = self.world()
        world.npcs.clear()
        world.chests[1] = (2600, 2400, 0)
        planner = AutopilotPlanner(settings(), random.Random(6))
        first, = planner.decide(world, 0.)
        planner.mark_dispatched(first, .02)
        world.chests.clear()
        self.assertFalse(planner.decide(world, .04))
        self.assertTrue(planner.decide(world, .27))

    def test_optional_click_rate_and_phase_spread_for_old_profiles(self):
        for mode in ('fast_center', 'loot_map'):
            for rtt in (.003, .010, .025, .060):
                world = self.world()
                world.npcs.clear()
                world.chests[11] = (2800, 2400, 0)
                planner = AutopilotPlanner(settings(
                    bonus_strategy=mode), random.Random(42))
                sends, pending = [], None
                for tick in range(1200):
                    now = tick / 100
                    if pending and pending[0] <= now:
                        confirm_move(world, pending[1], pending[0], 100000)
                        pending = None
                    for cmd in planner.decide(world, now):
                        self.assertIsNone(pending)
                        planner.mark_dispatched(cmd, now)
                        sends.append(now)
                        turn = math.ceil((now + rtt/2 - .117) * 4) / 4 + .117
                        pending = (turn + rtt/2, cmd)
                self.assertLessEqual(1.7, len(sends) / 12)
                self.assertLessEqual(len(sends) / 12, 2.5)
                self.assertTrue(all(b-a >= .21 - 1e-6 for a,b in zip(sends,sends[1:])))
                self.assertGreaterEqual(len({int(t % .25 / .05) for t in sends}), 4)

    def test_phase_refresh_uses_send_time_even_if_ack_is_late(self):
        world = self.world()
        world.npcs.clear()
        world.chests[11] = (2800, 2400, 0)
        planner = AutopilotPlanner(settings(), random.Random(6))
        move, = planner.decide(world, 0)
        planner.mark_dispatched(move, 0)
        confirm_move(world, move, .09)
        planner.decide(world, .09)
        self.assertFalse(planner.decide(world, .18))
        self.assertFalse(planner.decide(world, .25))
        self.assertTrue(planner.decide(world, planner.refresh_at + .01))

    def test_recorded_eastern_cluster_is_reachable_late_not_a_fixed_circle(self):
        points = [(3904,2063),(3938,2474),(3921,2330),(3978,2402),
                  (3941,2185),(4073,2146),(4028,2265),(4285,2336)]
        for wave in range(1,10):
            world = self.world()
            world.npcs.clear()
            world.wave = wave
            world.position_value = (3042,2206)
            world.chests = {j:(x,y,0) for j,(x,y) in enumerate(points,20)}
            planner = AutopilotPlanner(settings(), random.Random(12))
            move, = planner.decide(world, 0)
            if wave == 1:
                self.assertEqual(move.reason, 'patrol')
            elif wave >= 8:
                self.assertEqual(move.reason, 'chest')
                self.assertGreater(planner.route_goal[0],3800)

    def test_pickup_turn_preempts_random_click_and_charges_the_budget(self):
        world = self.world()
        world.npcs.clear()
        world.chests[10] = (2600,2400,0.)
        planner = AutopilotPlanner(settings(), random.Random(13))
        first, = planner.decide(world,0)
        planner.mark_dispatched(first,0)
        confirm_move(world, first, .04)
        planner.decide(world,.04)
        self.assertGreater(planner.refresh_at,.25)
        world.chests = {11:(2580,2700,.24)}
        turn, = planner.decide(world,.25)
        self.assertEqual((turn.reason,turn.target),('chest',11))
        planner.mark_dispatched(turn,.25)
        self.assertGreater(planner.refresh_at,.75)

    def test_predicted_turn_uses_next_tick_not_next_click_deadline(self):
        world = self.world()
        planner = AutopilotPlanner(settings())
        world.move_phase_samples.extend([.100]*8)
        planner.move_response_ms.extend([10.]*4)
        self.assertAlmostEqual(planner._turn_at(world,1.05),1.10)
        self.assertAlmostEqual(planner._turn_at(world,1.099),1.35)
        self.assertTrue(planner._movement_phase_ready(world,1.18))

    def test_incoming_ship_can_close_but_last_targets_never_wait(self):
        world = self.world()
        for uid in range(8,12):
            world.apply(1012, object_body(uid,x=4500,y=4500),0)
        world.apply(1015,move_body(7,[(3110,2400),(2400,2400)],3000),10)
        planner = AutopilotPlanner(settings(), random.Random(1))
        self.assertFalse(any(c.kind == 'attack' for c in planner.decide(world,10)))
        world.npcs = {7:world.npcs[7]}
        self.assertTrue(any(c.kind == 'attack' for c in planner.decide(world,10.05)))

    def test_fast_chest_utility_expands_smoothly_with_progress(self):
        world = self.world()
        planner = AutopilotPlanner(settings(), random.Random(40))
        planner.wave_peak_alive = 10
        point = (4200, 4200)
        world.wave = 1
        early = planner._fast_chest_margin(world, (2400, 2400), point, 0, 10)
        end_of_wave = planner._fast_chest_margin(world, (2400, 2400), point, 0, 0)
        world.wave = 8
        late = planner._fast_chest_margin(world, (2400, 2400), point, 0, 10)
        self.assertLess(early, end_of_wave)
        self.assertLess(early, late)

    def test_final_wave_takes_a_ready_shot_before_chasing_more_hp(self):
        world = self.world()
        world.wave = 9
        world.npcs.clear()
        npc_type = __import__('server_autopilot').Npc
        world.npcs[7] = npc_type(7, 100, 100, 2450, 2400, False, 0.0)
        world.npcs[8] = npc_type(8, 5000, 5000, 3600, 2400, False, 0.0)
        planner = AutopilotPlanner(settings(), random.Random(13))
        commands = planner.decide(world, 0.0)
        self.assertEqual([cmd.target for cmd in commands if cmd.kind == 'attack'], [7])
        self.assertFalse(any(cmd.reason == 'attack_range' for cmd in commands))

    def test_final_wave_keeps_high_hp_preference_if_both_unreachable(self):
        world = self.world()
        world.wave = 9
        world.npcs[7].x = 3300
        world.apply(1012, object_body(8, hp=5000, maximum=5000, x=3600), 0)
        planner = AutopilotPlanner(settings(), random.Random(13))
        commands = planner.decide(world, 0.0)
        approach = next(row for row in commands
                        if row.kind == 'move' and row.reason == 'attack_range')
        self.assertEqual(approach.target, 8)
        goal = struct.unpack('>hh', approach.messages[0][1])
        self.assertLess(math.dist(goal, (3600, 2400)), 900)
        self.assertGreater(math.dist(goal, (3600, 2400)), 600)

    def test_early_ships_do_not_interrupt_pickup_and_last_three_prompt_approach(self):
        world = self.world()
        world.position_value = (3350, 2400)
        world.chests[100] = (2900, 2400, 0)
        for uid in range(7, 11):
            world.apply(1012, object_body(uid, x=2350, y=2400+uid*10), 0)
        planner = AutopilotPlanner(settings(), random.Random(12))
        first, = planner.decide(world, 0)
        self.assertEqual(first.reason,'chest')
        confirm_move(world, first, .04)
        planner.decide(world, .04)
        world.chests.clear()
        world.npcs.pop(7)
        second, = planner.decide(world, .25)
        self.assertEqual(second.reason,'attack_range')

    def test_stalled_enemy_watch_resets_after_motion_disappearance_or_wave(self):
        world = self.world()
        for uid in range(7, 11):
            world.apply(1012, object_body(uid,x=3430,y=2250+100*(uid-7)),0)
        planner = AutopilotPlanner(settings(),random.Random(1))
        planner.decide(world,0)
        self.assertFalse(planner.watch.update(world.npcs,8.99))
        world.npcs[7].x -= 50
        world.npcs.pop(8)
        self.assertEqual(planner.watch.update(world.npcs,9.1),{9,10})
        world.apply(1012, object_body(8,x=3430,y=2350),9.2)
        self.assertEqual(planner.watch.update(world.npcs,9.2),{9,10})
        world.wave += 1
        planner.decide(world,10)
        self.assertFalse(planner.watch.update(world.npcs,10))

    def test_intercept_allows_inbound_pickup_but_rejects_outbound_detour(self):
        from ballad_tactics import pickup_before_intercept
        world = self.world()
        n = world.npcs[7]
        n.move = ([(3600,2400),(3000,2400)],0,1500)
        args = ((2400,2400),(2750,2700),n,0,720,550,1,381)
        self.assertTrue(pickup_before_intercept(*args))
        n.move = ([(3600,2400),(4100,2400)],0,1500)
        self.assertFalse(pickup_before_intercept(*args))

    def test_discovery_only_breaks_ties_for_real_pickups_and_resets(self):
        from ballad_tactics import EdgeCoverage
        coverage = EdgeCoverage()
        size = (4800,4800)
        coverage.observe(size, (2400,2400), 0)
        edge = coverage.points[0]
        self.assertGreater(coverage.discovery(edge, 0), 0)
        coverage.observe(size, edge, 1)
        self.assertEqual(coverage.discovery(edge, 1), 0)
        self.assertGreater(coverage.discovery(edge, 61), 0)
        world = self.world()
        world.npcs.clear()
        world.wave = 9
        planner = AutopilotPlanner(settings(), random.Random(12))
        move, = planner.decide(world, 0)
        self.assertEqual(move.reason, 'patrol')
        self.assertFalse(world.chests)
        planner.coverage.observe(size, edge, 1)
        planner.reset()
        self.assertFalse(planner.coverage.observed)

    def test_two_similar_visible_groups_prefer_fresh_side_on_late_wave(self):
        world = self.world()
        world.wave = 9
        world.npcs.clear()
        world.chests = {10:(2150,1020,0.),11:(2650,3780,0.)}
        planner = AutopilotPlanner(settings(), random.Random(10))
        planner.reset()
        planner.generation = world.generation
        planner.coverage.observe(world.map_size,(2100,700),10)
        choice, = planner.decide(world,11)
        self.assertEqual((choice.reason,choice.target), ('chest',11))

    def test_four_stationary_targets_trigger_recovery_while_patrol_is_active(self):
        world = self.world()
        for uid in range(7,11):
            world.apply(1012, object_body(uid,x=3430,y=2250+100*(uid-7)),0)
        planner = AutopilotPlanner(settings(),random.Random(1))
        first, = planner.decide(world,0)
        self.assertEqual(first.reason,'patrol')
        confirm_move(world, first, .05)
        planner.decide(world, .05)
        move, = planner.decide(world, 9.1)
        self.assertEqual(move.reason,'attack_range')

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
        self.assertEqual(planner.route_target, old_route.target)
        self.assertLessEqual(planner._segment_distance(
            (2600, 2400), world.position(.45), new_goal), 36)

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

    def test_long_solo_pass_keeps_lateral_margin_after_rounding(self):
        world = self.world()
        world.wave = 9
        world.npcs.clear()
        world.chests = {10: (2400, 3700, 0.)}
        sides = set()
        for seed in range(100):
            planner = AutopilotPlanner(settings(chest_pass_distance=[1, 360]),
                                       random.Random(seed))
            move, = planner.decide(world, 0.)
            self.assertEqual((move.reason, move.target), ('chest', 10))
            end = struct.unpack('>hh', move.messages[0][1])
            sides.add(end[0] > 2400)
            gap = planner._segment_distance((2400, 3700), (2400, 2400), end)
            self.assertGreater(gap, 0)
            self.assertLessEqual(gap, 13)
        self.assertEqual(sides, {True, False})

    def test_intermediate_approach_preserves_firing_point_and_pickups(self):
        pos, goal = (2400, 2400), (2400, 3950)
        for seed in range(50):
            planner = AutopilotPlanner(settings(), random.Random(seed))
            def marker(point, pickups=()):
                return planner._steering_waypoint(pos, point, pos, (4800, 4800),
                    'attack_range', allow_edges=True, pickups=pickups)
            self.assertEqual(marker((2400, 2700)), (2400, 2700))
            end = marker(goal)
            self.assertTrue(0 < abs(end[0]-2400) <= 12)
            self.assertLess(math.dist(pos, end)+math.dist(end, goal), 1551)
            disks = [(2364, 2700), (2436, 2700)]
            self.assertEqual(marker(goal, disks)[0], 2400)

    def test_confirmed_chest_pass_varies_marker_without_losing_pickup(self):
        world = self.world()
        world.wave = 9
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
        self.assertGreater(math.dist(refreshed_goal, goal), 45)
        self.assertLessEqual(planner._segment_distance(
            (3600, 2400), world.position(.25), refreshed_goal), 36)
        self.assertEqual(planner.route_target, 9)

    def test_variation_preserves_every_pickup_on_multi_chest_line(self):
        for strategy in ('loot_map', 'fast_center'):
            world = self.world()
            world.npcs.clear()
            world.chests = {10: (2520, 2400, 0.), 11: (2750, 2400, 0.)}
            markers = []
            for seed in range(80):
                planner = AutopilotPlanner(settings(
                    bonus_strategy=strategy), random.Random(seed))
                move, = planner.decide(world, 0)
                goal = struct.unpack('>hh', move.messages[0][1])
                markers.append(goal[0])
                for x, y, _ in world.chests.values():
                    self.assertLessEqual(planner._segment_distance(
                        (x, y), world.position(0), goal), 36)
            self.assertGreater(max(markers) - min(markers), 100)

    def test_off_axis_cluster_uses_shared_pickup_corridor(self):
        for mode in ('fast_center', 'loot_map'):
            world = self.world()
            world.npcs.clear()
            world.chests = {10: (2650, 2374, 0), 11: (2750, 2426, 0),
                            12: (2850, 2375, 0)}
            for seed in range(10):
                planner = AutopilotPlanner(settings(
                    bonus_strategy=mode), random.Random(seed))
                move, = planner.decide(world, 0)
                goal = struct.unpack('>hh', move.messages[0][1])
                for x, y, _ in world.chests.values():
                    self.assertLessEqual(planner._segment_distance(
                        (x, y), world.position(0), goal), 36)

    def test_new_pickup_bends_accepted_line_without_losing_anchor(self):
        for mode in ('fast_center', 'loot_map'):
            world = self.world()
            world.npcs.clear()
            world.chests[10] = (2900, 2400, 0)
            planner = AutopilotPlanner(settings(
                bonus_strategy=mode), random.Random(7))
            first, = planner.decide(world, 0)
            confirm_move(world, first, .04, 2500)
            planner.decide(world, .04)
            world.chests[11] = (2800, 2445, .15)
            refreshed, = planner.decide(world, .25)
            self.assertEqual(refreshed.target, 10)
            goal = struct.unpack('>hh', refreshed.messages[0][1])
            for x, y, _ in world.chests.values():
                self.assertLessEqual(planner._segment_distance(
                    (x, y), world.position(.25), goal), 36)

    def test_center_rechecks_a_known_group_after_the_next_wave_thins(self):
        world = self.world()
        world.wave = 3
        world.position_value = (2250, 2400)
        planner = AutopilotPlanner(settings(), random.Random(1))
        for uid in range(10, 14):
            world.chests[uid] = (3330, 2400 + 5 * uid, 0)
            world.apply(1067, struct.pack('>I', uid), .1)
        self.assertEqual(len(world.unseen_loot), 4)
        self.assertFalse(world.chests)
        world.npcs.clear()
        world.wave = 4
        self.assertFalse(any(c.reason == 'search' for c in planner.decide(world, 1)))
        world.apply(1012, object_body(7, x=2300, y=2500), 2)
        planner.decide(world, 2)
        world.npcs.clear()
        search, = planner.decide(world, 3)
        self.assertEqual(search.reason, 'search')
        self.assertLess(math.dist(world.position(3), planner.route_goal), 450)
        world.apply(1066, struct.pack('>IBhh', 10, 1, 3330, 2450), 3.1)
        self.assertNotIn(10, world.unseen_loot)
        self.assertIn(10, world.chests)
        world.reset(13, (4800,4800), 1)
        self.assertFalse(world.unseen_loot)

    def test_memory_never_treats_near_pickups_as_unseen_or_delays_last_enemy(self):
        world = self.world()
        world.chests[5] = (2401, 2410, 0)
        world.apply(1067, struct.pack('>I', 5), .1)
        self.assertFalse(world.unseen_loot)
        world.unseen_loot = {i: ((3400, 2410+i), 0, 1) for i in range(5)}
        planner = AutopilotPlanner(settings(bonus_strategy='loot_map'), random.Random(2))
        first = planner.decide(world, 1)
        self.assertTrue(any(c.kind == 'attack' for c in first))
        confirm_move(world, next(c for c in first if c.kind == 'move'), 1.05)
        planner.decide(world, 1.05)
        world.npcs.clear()
        self.assertTrue(any(c.reason == 'search' for c in planner.decide(world, 1.25)))
        self.assertIsNone(planner._search_loot(world, (2400,2400), 271))
        self.assertFalse(world.unseen_loot)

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
    def test_entire_grid_survives_atlas_save_and_legacy_window(self):
        import base64
        import tempfile
        from pathlib import Path
        from ballad_chart import BalladChart, load_chart, write_chart
        chart = BalladChart()
        for x in range(200):
            for y in range(200):
                chart.water((24*x + 12, 24*y + 12))
        self.assertEqual(len(chart.green), 40000)
        self.assertEqual(base64.b64decode(chart.history()), bytes([255]) * 5000)
        self.assertEqual(len(base64.b64decode(chart.display()[1])), 8192)
        chart.rejected((12, 12))
        self.assertFalse(chart.red)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'chart.json'
            write_chart(path, chart.snapshot())
            restored = load_chart(path)
            self.assertEqual(restored.green, chart.green)
            self.assertEqual(restored.history(), chart.history())

    async def test_chart_survives_reopen_and_never_overwrites_a_broken_file(self):
        import tempfile
        from pathlib import Path
        from ballad_chart import maintain_chart, load_chart
        errors = []
        def report(name, **kwargs):
            errors.append(name)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'chart.json'
            world = AutopilotWorld(5)
            world.chart.water((100, 160))
            world.chart.rejected((1280, 1700))
            stopped = asyncio.Event()
            stopped.set()
            await maintain_chart(world, path, stopped, report)
            self.assertEqual(errors, [])
            self.assertTrue(load_chart(path).risky((1280, 1700)))
            second = AutopilotWorld(5)
            second.chart.water((1280, 1700))
            await maintain_chart(second, path, stopped, report)
            self.assertFalse(load_chart(path).risky((1280, 1700)))
            self.assertEqual(len(load_chart(path).green), 2)
            path.write_bytes(b'{')
            await maintain_chart(second, path, stopped, report)
            self.assertEqual(errors, ['ballad_chart_load_failed'])
            self.assertEqual(path.read_bytes(), b'{')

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
