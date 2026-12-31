"""Offline persistence contracts. Every snapshot belongs to a temporary directory."""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from profile_store import ProfileStore, new_profile
from settings_store import SettingsConflict, SettingsStore


def canonical_groups(rows):
    # Like the application validator, return only fields this version understands.
    groups = [{k: row[k] for k in ('name', 'activation', 'auto_start') if k in row}
              for row in rows]
    return groups, json.dumps(groups, ensure_ascii=False, sort_keys=True)


def validate_timings(values):
    if type(values.get('near_ms', 0)) is not int:
        raise ValueError('bad timing')


class SnapshotCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'settings.json'

    def seed(self, value):
        self.path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8-sig')
        return self.path.read_bytes()

    def assert_only_snapshot(self, expected):
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


class SettingsStoreTests(SnapshotCase):
    def test_missing_requires_read_then_create_and_unchanged_save_is_a_noop(self):
        store = SettingsStore(self.path)
        with self.assertRaises(SettingsConflict):
            store.write({})
        self.assertEqual(store.read(), {})
        self.assertTrue(store.missing)
        self.assertFalse(self.path.exists())
        data = {'name': 'Проверка', 'nested': [True, None, 2.5]}
        self.assertTrue(store.write(data, pretty=True))
        self.assertFalse(store.missing)
        with patch.object(os, 'replace', side_effect=AssertionError('unexpected replace')):
            self.assertFalse(store.write(data, pretty=True))
        self.assertEqual(SettingsStore(self.path).read(), data)

    def test_failed_reload_disables_old_snapshot_and_preserves_every_byte(self):
        store = SettingsStore(self.path)
        valid = self.seed({'original': 3})
        for bad in (b'', b'{', b'[]', b'null', b'{"a":"\xff"}',
                    b'{"a":{"x":1,"x":2}}', b'{"x":NaN}', b'{"x":1e999}'):
            with self.subTest(bad=bad):
                self.path.write_bytes(valid)
                self.assertEqual(store.read(), {'original': 3})
                self.assertTrue(store.has_bom)
                self.path.write_bytes(bad)
                with self.assertRaises(ValueError):
                    store.read()
                self.assertFalse(store.missing)
                self.assertFalse(store.has_bom)
                with self.assertRaises(SettingsConflict):
                    store.write({})
                self.assert_only_snapshot(bad)
                # Even restoring the old bytes cannot authorize a stale write.
                self.path.write_bytes(valid)
                with self.assertRaises(SettingsConflict):
                    store.write({})

    def test_invalid_outgoing_values_do_not_replace_a_good_file(self):
        original = self.seed({'original': 3})
        store = SettingsStore(self.path)
        store.read()
        for bad in ([], {'value': float('nan')}, {'nested': [float('inf')]},
                    {'value': object()}):
            with self.subTest(bad=bad), self.assertRaises((ValueError, TypeError)):
                store.write(bad)
            self.assert_only_snapshot(original)

    def test_numeric_and_text_keys_cannot_collapse_to_duplicate_json_keys(self):
        original = self.seed({'profiles': {'1': {'old': True}}})
        store = SettingsStore(self.path)
        store.read()
        with self.assertRaises((ValueError, TypeError)):
            store.write({'profiles': {'1': {}, 1: {'other': True}}})
        self.assert_only_snapshot(original)

    def test_second_writer_must_reload_after_creation_edit_or_deletion(self):
        first, second = SettingsStore(self.path), SettingsStore(self.path)
        for value in (1, 2):
            first.read()
            second.read()
            second.write({'new': value})
            with self.assertRaises(SettingsConflict):
                first.write({'stale': True})
            self.assertEqual(first.read(), {'new': value})
        self.path.unlink()
        with self.assertRaises(SettingsConflict):
            first.write({'stale': True})
        self.assertFalse(self.path.exists())

    def test_external_change_during_staging_is_preserved(self):
        self.seed({'old': 1})
        store = SettingsStore(self.path)
        store.read()
        other = b'{"other":2}'
        with patch.object(os, 'fsync', side_effect=lambda fd: self.path.write_bytes(other)):
            with self.assertRaises(SettingsConflict):
                store.write({'new': 1})
        self.assert_only_snapshot(other)

    def test_replace_failure_is_reported_stage_cleaned_and_retry_possible(self):
        original = self.seed({'old': 1})
        store = SettingsStore(self.path)
        store.read()
        with patch.object(os, 'replace', side_effect=PermissionError('file busy')):
            with self.assertRaisesRegex(PermissionError, 'file busy'):
                store.write({'new': 2})
        self.assert_only_snapshot(original)
        self.assertTrue(store.write({'new': 2}))
        self.assertEqual(store.read(), {'new': 2})


class ProfileStoreTests(SnapshotCase):
    def load(self):
        self.store = ProfileStore(self.path)
        return self.store.load(canonical_groups, validate_timings)

    def test_empty_install_and_version_one_round_trip(self):
        profiles, backoff = self.load()
        self.assertEqual((profiles, backoff), ({}, (0, 0.0, 0.0)))
        self.assertFalse(self.path.exists())
        groups = [{'name': 'Первый', 'activation': 'toggle'}, {'activation': 'hold'},
                  {'activation': 'single'}, {'auto_start': True}]
        profiles[12] = dict(new_profile(), groups=groups, armed={0, 1, 2, 3},
                            repair_enabled=True, repair_one_shot=True,
                            repair_distance=True, repair_delay_ms=1050,
                            state_revision=12345678901234567, repair_revision=11)
        self.store.save(profiles, 2, 3.75, 1.5)
        self.assertEqual(json.loads(self.path.read_bytes())['version'], 1)
        restored, backoff = self.load()
        self.assertEqual(backoff, (2, 3.75, 1.5))
        digest = hashlib.sha256(canonical_groups(groups)[1].encode()).hexdigest()
        self.assertEqual(restored[12], dict(profiles[12], armed={0, 3},
                                            repair_timings={}, group_hash=digest))

    def test_partial_save_preserves_legacy_profiles_others_and_extensions(self):
        other = {'repair_delay_ms': 75, 'future_profile': ['x']}
        self.seed({'version': 1, 'future': {'n': 3},
                   'upstream_backoff': {'future_backoff': 8},
                   'profiles': {'9': {'future_profile': {'flag': None}}, '10': other}})
        profiles, backoff = self.load()
        self.assertEqual(profiles[9]['repair_delay_ms'], 1000)
        self.assertFalse(profiles[9]['repair_enabled'])
        profiles[9]['repair_delay_ms'] = 250
        self.store.save({9: profiles[9]}, *backoff)
        saved = json.loads(self.path.read_bytes())
        self.assertEqual(saved['future'], {'n': 3})
        self.assertEqual(saved['upstream_backoff']['future_backoff'], 8)
        self.assertEqual(saved['profiles']['10'], other)
        self.assertEqual(saved['profiles']['9']['future_profile'], {'flag': None})
        self.assertEqual(saved['profiles']['9']['repair_delay_ms'], 250)

    def test_legacy_flags_indices_and_revision_keep_their_meaning(self):
        record = {'groups': [{'activation': 'toggle'}], 'armed': ['0', '0', 8],
                  'repair_enabled': 1, 'repair_distance': 0, 'repair_one_shot': 1,
                  'repair_revision': '27', 'state_revision': '125'}
        self.seed({'version': 1, 'profiles': {'9': record}})
        profiles, backoff = self.load()
        self.assertEqual(profiles[9]['armed'], {0})
        self.assertIs(profiles[9]['repair_enabled'], True)
        self.assertIs(profiles[9]['repair_one_shot'], True)
        self.assertIs(profiles[9]['repair_distance'], False)
        self.assertEqual(profiles[9]['repair_revision'], 27)
        self.assertEqual(profiles[9]['state_revision'], 125)
        self.store.save(profiles, *backoff)
        self.assertEqual(self.load()[0], profiles)

    def test_timing_edit_does_not_drop_unknown_group_or_timing_fields(self):
        group = {'name': 'Сохраненная группа', 'activation': 'toggle',
                 'future': {'layout': 4}}
        self.seed({'version': 1, 'profiles': {'9': {
            'groups': [group], 'repair_timings': {'near_ms': 2000, 'radius': 800,
                                                  'future': [5]}}}})
        profiles, backoff = self.load()
        self.assertNotIn('future', profiles[9]['groups'][0])
        profiles[9]['repair_timings'] = {'near_ms': 2500}
        self.store.save(profiles, *backoff)
        saved = json.loads(self.path.read_bytes())['profiles']['9']
        self.assertEqual(saved['groups'], [group])
        self.assertEqual(saved['repair_timings'], {'near_ms': 2500, 'future': [5]})

    def test_invalid_runtime_profiles_keep_last_snapshot(self):
        for uid, edit in ((True, {}), (0, {}), ('1', {}), (1, {'armed': {True}}),
                          (1, {'groups': [{}] * 31}), (1, {'repair_enabled': 'false'}),
                          (1, {'state_revision': 'bad'}), (1, {'repair_delay_ms': None}),
                          (1, {'repair_timings': {'near_ms': None}})):
            with self.subTest(uid=uid, edit=edit):
                original = self.seed({'version': 1, 'profiles': {'1': {}}})
                profiles, backoff = self.load()
                with self.assertRaises((ValueError, TypeError)):
                    self.store.save({uid: dict(profiles[1], **edit)}, *backoff)
                self.assert_only_snapshot(original)

    def test_partial_save_never_commits_in_memory_edits_of_another_profile(self):
        for saved_once in (False, True):
            with self.subTest(saved_once=saved_once):
                other = {'groups': [{'name': 'original'}], 'repair_timings': {'near_ms': 2000}}
                self.seed({'version': 1, 'profiles': {'1': {}, '2': other}})
                profiles, backoff = self.load()
                if saved_once:
                    self.store.save(profiles, *backoff)
                before = json.loads(self.path.read_bytes())['profiles']['2']
                profiles[2]['groups'][0]['name'] = 'unsaved'
                profiles[2]['repair_timings']['near_ms'] = 2500
                self.store.save({1: profiles[1]}, *backoff)
                self.assertEqual(json.loads(self.path.read_bytes())['profiles']['2'], before)

    def test_invalid_records_are_isolated_and_not_replaced_by_defaults(self):
        bad = {'0': {}, '02': {}, 'other': {}, '3': None, '4': {'groups': [False]},
               '5': {'armed': {}}, '6': {'repair_enabled': 'false'},
               '7': {'groups': [{}] * 31}, '8': {'repair_timings': {'near_ms': None}}}
        self.seed({'version': 1, 'profiles': {**bad, '1': {}}})
        profiles, backoff = self.load()
        self.assertEqual(set(profiles), {1})
        self.assertEqual(self.store.invalid, bad)
        profiles[6] = new_profile()
        self.store.save(profiles, *backoff)
        saved = json.loads(self.path.read_bytes())['profiles']
        for key, original in bad.items():
            self.assertEqual(saved[key], original)

    def test_boolean_and_fractional_indices_cannot_arm_unrelated_groups(self):
        for index in (False, True, 0.2, 1.5):
            with self.subTest(index=index):
                record = {'groups': [{'activation': 'toggle'}] * 2, 'armed': [index]}
                self.seed({'version': 1, 'profiles': {'1': record}})
                profiles, backoff = self.load()
                self.assertEqual(profiles, {})
                self.assertEqual(self.store.invalid, {'1': record})
                self.store.save({1: new_profile()}, *backoff)
                self.assertEqual(json.loads(self.path.read_bytes())['profiles']['1'], record)

    def test_bad_structure_or_unknown_version_blocks_saves_even_after_valid_load(self):
        self.load()
        for bad in ({}, {'version': 2}, {'version': True}, {'version': '1'},
                    {'version': 1, 'profiles': []}, {'version': 1, 'upstream_backoff': []},
                    {'version': 1, 'upstream_backoff': {'block_until': 'inf'}}):
            with self.subTest(bad=bad):
                original = self.seed(bad)
                with self.assertRaises(ValueError):
                    self.store.load(canonical_groups, validate_timings)
                with self.assertRaises(ValueError):
                    self.store.save({}, 0, 0, 0)
                self.assert_only_snapshot(original)

    def test_conflict_after_successful_save_requires_explicit_reload(self):
        profiles, backoff = self.load()
        self.store.save(profiles, *backoff)
        other = self.seed({'version': 1, 'profiles': {'17': {'repair_revision': 8}}})
        with self.assertRaises(SettingsConflict):
            self.store.save({1: new_profile()}, *backoff)
        self.assert_only_snapshot(other)
        restored, _ = self.store.load(canonical_groups, validate_timings)
        self.assertEqual(restored[17]['repair_revision'], 8)


if __name__ == '__main__':
    unittest.main()
