import random
import unittest

from autopilot_settings import (DEFAULT_AUTOPILOT_SETTINGS,
                                default_autopilot_settings,
                                normalize_autopilot_settings, random_value)


class AutopilotSettingsTests(unittest.TestCase):
    def test_missing_fields_migrate_to_documented_defaults(self):
        self.assertEqual(normalize_autopilot_settings({}),
                         DEFAULT_AUTOPILOT_SETTINGS)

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

    def test_both_bonus_strategies_are_valid(self):
        self.assertEqual(
            normalize_autopilot_settings(
                {'bonus_strategy': 'fast_center'})['bonus_strategy'],
            'fast_center')
        self.assertEqual(
            normalize_autopilot_settings(
                {'bonus_strategy': 'loot_map'})['bonus_strategy'],
            'loot_map')

    def test_default_factory_does_not_share_mutable_ranges(self):
        value = default_autopilot_settings()
        value['target_switch_ms'][0] = 0
        self.assertEqual(DEFAULT_AUTOPILOT_SETTINGS['target_switch_ms'][0], 400)


if __name__ == '__main__':
    unittest.main()
