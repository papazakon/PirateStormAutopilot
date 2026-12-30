import asyncio
import json
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from server import Relay, health_states, health_updates, make_game_frame
from server_runtime import ServerAutomation


class HealthStateTests(unittest.TestCase):
    def test_player_maximum_packet_is_preserved_without_fake_current_hp(self):
        frame = make_game_frame(1, 1154, struct.pack('>II', 2573996, 48235))
        self.assertEqual(health_states(1154, frame),
                         [(2573996, None, 48235)])
        self.assertEqual(health_updates(1154, frame), [])


class StatePersistenceTests(unittest.TestCase):
    def relay(self, path):
        return Relay('x' * 64, '127.0.0.1', 722, 843, 18724,
                     '127.0.0.1', 722, '127.0.0.1', path)

    def test_bad_profile_does_not_hide_valid_profiles(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            bad = {'repair_delay_ms': 'broken', 'future_field': 41}
            path.write_text(json.dumps({
                'version': 1,
                'profiles': {
                    '1': {'groups': [], 'repair_delay_ms': 1000},
                    '2': bad,
                    '3': {'groups': [], 'repair_delay_ms': 1500},
                },
                'upstream_backoff': {},
            }), encoding='utf-8')
            relay = self.relay(path)
            self.assertEqual(set(relay.group_profiles), {1, 3})
            self.assertEqual(relay.invalid_profiles, {'2': bad})
            self.assertTrue(relay._save_state())
            saved = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(saved['profiles']['2'], bad)

    def test_invalid_root_is_reported_without_crash(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            path.write_text('[]', encoding='utf-8')
            relay = self.relay(path)
            self.assertIn('root', relay.state_error)
            self.assertEqual(relay.group_profiles, {})

    def test_failed_write_stays_dirty_and_can_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            relay = self.relay(path)
            real_open = Path.open

            def failing_open(target, *args, **kwargs):
                if Path(target).suffix == '.tmp':
                    raise OSError('fixture write failure')
                return real_open(target, *args, **kwargs)

            with patch.object(Path, 'open', failing_open):
                self.assertFalse(relay._save_state())
            self.assertTrue(relay.state_dirty)
            self.assertIn('fixture write failure', relay.state_error)
            self.assertTrue(relay._save_state())
            self.assertFalse(relay.state_dirty)
            self.assertEqual(relay.state_error, '')

    def test_status_exposes_persistence_health(self):
        with tempfile.TemporaryDirectory() as folder:
            relay = self.relay(Path(folder) / 'state.json')
            status, payload = asyncio.run(relay._request('GET', '/v1/status', b''))
            self.assertEqual(status, 200)
            self.assertEqual(payload['persistence']['dirty'], False)
            self.assertEqual(payload['persistence']['invalid_profiles'], [])

    def test_one_shot_repair_state_survives_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            relay = self.relay(path)
            profile = relay.profile_for(42)
            profile.update(repair_enabled=True, repair_one_shot=True,
                           repair_revision=7)
            self.assertTrue(relay._save_state())
            restored = self.relay(path).profile_for(42)
            self.assertTrue(restored['repair_enabled'])
            self.assertTrue(restored['repair_one_shot'])
            self.assertEqual(restored['repair_revision'], 7)


class ConfigurationGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_runtime_state_is_not_saved_before_profile_loads(self):
        class FakeRelay:
            def __init__(self):
                self.loop = asyncio.get_running_loop()
                self.changes = []

            def event(self, *_args, **_kwargs):
                pass

            def runtime_armed_changed(self, uid, armed):
                self.changes.append((uid, set(armed)))

        relay = FakeRelay()

        async def send(*_args, **_kwargs):
            return {'ok': True}

        session = SimpleNamespace(
            relay=relay, id='fixture', uid=42, selected=None, last_hp={},
            closed=False, player_hp=None, player_max_hp=None,
            upstream_rtt_seconds=lambda: .01,
            send_automation_messages=send,
        )
        automation = ServerAutomation(session, None)
        try:
            await asyncio.sleep(.08)
            self.assertEqual(relay.changes, [])
            await automation.configure({
                'groups': [], 'armed': [], 'repair_enabled': False,
                'repair_delay_ms': 1000,
            })
            await asyncio.sleep(.08)
            self.assertEqual(relay.changes, [(42, set())])
        finally:
            automation.close()
            await asyncio.sleep(0)


if __name__ == '__main__':
    unittest.main()
