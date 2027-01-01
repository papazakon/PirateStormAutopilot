import random
import unittest

from autopilot_settings import (DEFAULT_AUTOPILOT_SETTINGS,
                                default_autopilot_settings,
                                normalize_autopilot_settings, random_value)


class AutopilotSettingsTests(unittest.TestCase):
    def test_missing_fields_migrate_to_documented_defaults(self):
        self.assertEqual(normalize_autopilot_settings({}),
                         DEFAULT_AUTOPILOT_SETTINGS)

    def test_previous_defaults_migrate_but_custom_values_are_preserved(self):
        migrated = normalize_autopilot_settings({
            'target_acquire_ms': [600, 1000],
            'target_switch_ms': [600, 1000],
            'idle_chance_percent': 10,
        })
        self.assertEqual(migrated['target_acquire_ms'], [400, 700])
        self.assertEqual(migrated['target_switch_ms'], [400, 700])
        self.assertEqual(migrated['idle_chance_percent'], 5)
        custom = normalize_autopilot_settings({
            'target_acquire_ms': [250, 900],
            'target_switch_ms': [300, 850],
            'idle_chance_percent': 7,
        })
        self.assertEqual(custom['target_acquire_ms'], [250, 900])
        self.assertEqual(custom['target_switch_ms'], [300, 850])
        self.assertEqual(custom['idle_chance_percent'], 7)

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
        self.assertEqual(DEFAULT_AUTOPILOT_SETTINGS['target_switch_ms'][0], 400)


if __name__ == '__main__':
    unittest.main()
