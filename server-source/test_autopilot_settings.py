import random
import unittest

from autopilot_settings import (DEFAULT_AUTOPILOT_SETTINGS,
                                default_autopilot_settings,
                                normalize_autopilot_settings, patrol_distance, random_value)


class AutopilotSettingsTests(unittest.TestCase):
    def test_missing_fields_migrate_to_documented_defaults(self):
        self.assertEqual(normalize_autopilot_settings({}),
                         DEFAULT_AUTOPILOT_SETTINGS)
        self.assertEqual(normalize_autopilot_settings({'map_ready_ms': [5, 6]})[
            'reentry_delay_ms'], [7000, 9000])
        custom = normalize_autopilot_settings({'reentry_delay_ms': [7400, 7600]})
        self.assertEqual(normalize_autopilot_settings(custom)['reentry_delay_ms'],
                         [7400, 7600])

    def test_snowy_defaults_apply_only_to_missing_ranges(self):
        previous = dict(target_acquire_ms=[400, 700], target_switch_ms=[400, 700],
                        attack_retry_ms=[100, 200], chest_pass_distance=[240, 360])
        current = dict(target_acquire_ms=[500, 700], target_switch_ms=[500, 700],
                       attack_retry_ms=[100, 300], chest_pass_distance=[1, 360])
        for field in current:
            with self.subTest(field=field):
                partial = previous.copy()
                del partial[field]
                restored = normalize_autopilot_settings(partial)
                self.assertEqual(restored[field], current[field])
                self.assertEqual({k: restored[k] for k in partial}, partial)
                self.assertEqual(normalize_autopilot_settings(restored), restored)

    def test_idle_default_varies_without_shrinking_the_route(self):
        rng = random.Random(39)
        value = normalize_autopilot_settings({'patrol_radius': [420, 1050]})
        self.assertEqual(value, default_autopilot_settings())
        self.assertEqual(value['route_radius'], 1050)
        distances = [patrol_distance(value, rng) for _ in range(100)]
        self.assertTrue(all(150 <= d <= 300 for d in distances))
        self.assertGreater(max(distances), 270)
        fighting = [patrol_distance(value, rng, combat_active=True) for _ in range(100)]
        self.assertTrue(all(150 <= d <= 240 for d in fighting))
        self.assertGreater(len(set(fighting)), 90)
        self.assertGreater(len(set(distances)), 90)
        value['patrol_radius'] = [80, 140]
        self.assertEqual(normalize_autopilot_settings(value), value)

    def test_legacy_patrol_keeps_its_effective_bounds_and_route(self):
        source = {'patrol_radius': [180, 400]}
        value = normalize_autopilot_settings(source)
        self.assertEqual(source['patrol_radius'], [180, 400])
        self.assertEqual(value['patrol_radius'], [180, 240])
        self.assertEqual(value['route_radius'], 400)
        self.assertEqual(normalize_autopilot_settings(value), value)

    def test_explicit_values_matching_previous_defaults_survive_reload(self):
        explicit = normalize_autopilot_settings({
            'target_acquire_ms': [600, 1000],
            'target_switch_ms': [600, 1000],
            'idle_chance_percent': 10,
        })
        self.assertEqual(explicit['target_acquire_ms'], [600, 1000])
        self.assertEqual(explicit['target_switch_ms'], [600, 1000])
        self.assertEqual(explicit['idle_chance_percent'], 10)
        self.assertEqual(normalize_autopilot_settings(explicit), explicit)
        custom = normalize_autopilot_settings({
            'target_acquire_ms': [250, 900],
            'target_switch_ms': [300, 850],
            'idle_chance_percent': 7,
        })
        self.assertEqual(custom['target_acquire_ms'], [250, 900])
        self.assertEqual(custom['target_switch_ms'], [300, 850])
        self.assertEqual(custom['idle_chance_percent'], 7)

    def test_every_integer_percentage_survives_partial_config(self):
        for chance in range(101):
            settings = normalize_autopilot_settings({'idle_chance_percent': chance})
            self.assertEqual(settings['idle_chance_percent'], chance)
            self.assertEqual(settings['target_acquire_ms'], [500, 700])
            self.assertEqual(settings['target_switch_ms'], [500, 700])

    def test_zero_target_delay_means_immediate(self):
        value = default_autopilot_settings()
        value['target_switch_ms'] = [0, 0]
        normalized = normalize_autopilot_settings(value)
        self.assertEqual(random_value(normalized, 'target_switch_ms',
                                      random.Random(4)), 0)

    def test_reversed_and_non_integer_ranges_are_rejected(self):
        for value in ([100, 0], [0, True], '0,100'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_autopilot_settings({'target_switch_ms': value})

    def test_route_limits_are_bounded(self):
        with self.assertRaises(ValueError):
            normalize_autopilot_settings({'center_radius': 2500})
        with self.assertRaises(ValueError):
            normalize_autopilot_settings({'global_loot_wave': 0})
        with self.assertRaises(ValueError):
            normalize_autopilot_settings({'chest_pass_distance': [0, 1201]})
        with self.assertRaises(ValueError):
            normalize_autopilot_settings({'bonus_strategy': 'unknown'})

    def test_old_bonus_strategies_migrate_to_one_policy(self):
        self.assertEqual(
            normalize_autopilot_settings(
                {'bonus_strategy': 'fast_center'})['bonus_strategy'],
            'fast_center')
        self.assertEqual(
            normalize_autopilot_settings(
                {'bonus_strategy': 'loot_map'})['bonus_strategy'],
            'fast_center')

    def test_default_factory_does_not_share_mutable_ranges(self):
        value = default_autopilot_settings()
        value['target_switch_ms'][0] = 0
        self.assertEqual(DEFAULT_AUTOPILOT_SETTINGS['target_switch_ms'][0], 500)


if __name__ == '__main__':
    unittest.main()
