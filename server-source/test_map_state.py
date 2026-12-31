import struct
import unittest
from types import SimpleNamespace

from map_state import apply_map_record, bonus_wave_snapshot, map_snapshot


class Relay:
    def __init__(self):
        self.events = []

    def event(self, name, **values):
        self.events.append((name, values))


class MapStateTests(unittest.TestCase):
    def test_map_header_is_validated(self):
        body = struct.pack('>hBhhH', 13, 1, 4800, 4800, 0)
        self.assertEqual(map_snapshot(1010, body), (13, 4800, 4800))
        self.assertIsNone(map_snapshot(1011, body))
        self.assertIsNone(map_snapshot(1010, body[:8]))
        self.assertIsNone(map_snapshot(
            1010, struct.pack('>hBhhH', 13, 1, 200, 4800, 0)))

    def test_bonus_wave_is_validated(self):
        body = struct.pack('>BH', 8, 2) + b'\x04\x08\x00\x01' * 2
        self.assertEqual(bonus_wave_snapshot(1197, body), 8)
        self.assertIsNone(bonus_wave_snapshot(1198, body))
        self.assertIsNone(bonus_wave_snapshot(1197, body[:-1]))

    def test_apply_updates_only_map_state_and_emits_events(self):
        relay = Relay()
        session = SimpleNamespace(
            id='fixture', uid=42, relay=relay,
            map_id=None, map_size=None, bonus_wave=9)
        map_body = struct.pack('>hBhhH', 13, 1, 4800, 4800, 0)
        self.assertTrue(apply_map_record(session, 1010, map_body))
        self.assertEqual((session.map_id, session.map_size, session.bonus_wave),
                         (13, (4800, 4800), 0))
        wave_body = struct.pack('>BH', 8, 1) + b'\x04\x08\x00\x01'
        self.assertTrue(apply_map_record(session, 1197, wave_body))
        self.assertEqual(session.bonus_wave, 8)
        self.assertEqual([name for name, _ in relay.events],
                         ['map_state', 'bonus_wave_state'])

    def test_wave_is_ignored_outside_bonus_map(self):
        relay = Relay()
        session = SimpleNamespace(
            id='fixture', uid=42, relay=relay,
            map_id=31, map_size=(4800, 4800), bonus_wave=0)
        body = struct.pack('>BH', 8, 1) + b'\x04\x08\x00\x01'
        self.assertFalse(apply_map_record(session, 1197, body))
        self.assertEqual(session.bonus_wave, 0)
        self.assertEqual(relay.events, [])


if __name__ == '__main__':
    unittest.main()
