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
    def test_inventory_readiness_requires_completed_configuration(self):
        state=SimpleNamespace(automation=None,automation_configured=False)
        self.assertFalse(Relay._automation_status(state,{})['catalog_ready'])
        state.automation=SimpleNamespace(status=lambda: {'catalog_revision': 10})
        self.assertFalse(Relay._automation_status(state,{})['catalog_ready'])
        state.automation_configured=True
        self.assertTrue(Relay._automation_status(state,{})['catalog_ready'])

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

    def test_group_edit_preserves_explicit_active_indices(self):
        with tempfile.TemporaryDirectory() as folder:
            relay = self.relay(Path(folder) / 'state.json')

            class Automation:
                def __init__(self):
                    self.profiles = []

                async def configure(self, profile):
                    self.profiles.append(profile)

                def status(self):
                    return {'armed': [0], 'catalog_revision': 1}

            automation = Automation()
            session = SimpleNamespace(
                uid=42, id='fixture', automation=automation,
                automation_configured=True, closed=False)
            relay.sessions['fixture'] = session
            body = json.dumps({
                'uid': 42,
                'groups': [{'name': 'Постоянные эффекты', 'actions': []}],
                'armed': [0],
            }).encode()
            status, _payload = asyncio.run(
                relay._request('POST', '/v1/groups/config', body))
            self.assertEqual(status, 200)
            self.assertEqual(relay.profile_for(42)['armed'], {0})
            self.assertEqual(automation.profiles[-1]['armed'], {0})

    def test_desktop_health_heartbeat_fills_missing_maximum(self):
        with tempfile.TemporaryDirectory() as folder:
            relay = self.relay(Path(folder) / 'state.json')

            class Automation:
                def __init__(self):
                    self.changed = 0

                def health_changed(self, _now):
                    self.changed += 1

                def status(self):
                    return {'repair_enabled': True, 'catalog_revision': 1}

            automation = Automation()
            session = SimpleNamespace(
                uid=42, id='fixture', closed=False,
                upstream_lock=asyncio.Lock(), automation=automation,
                automation_configured=True, player_hp=700,
                player_max_hp=None, player_hp_seen_at=0.0)
            relay.sessions['fixture'] = session
            body = json.dumps({
                'uid': 42, 'session': 'fixture',
                'hp': 700, 'max_hp': 1000,
            }).encode()
            status, payload = asyncio.run(
                relay._request('POST', '/v1/repair/health', body))
            self.assertEqual(status, 200)
            self.assertEqual((session.player_hp, session.player_max_hp),
                             (700, 1000))
            self.assertEqual(automation.changed, 1)
            self.assertEqual(payload['session'], 'fixture')

    def test_desktop_health_heartbeat_never_overwrites_known_game_hp(self):
        with tempfile.TemporaryDirectory() as folder:
            relay = self.relay(Path(folder) / 'state.json')

            class Automation:
                def __init__(self):
                    self.changed = 0

                def health_changed(self, _now):
                    self.changed += 1

                def status(self):
                    return {'repair_enabled': True, 'catalog_revision': 1}

            automation = Automation()
            session = SimpleNamespace(
                uid=42, id='fixture', closed=False,
                upstream_lock=asyncio.Lock(), automation=automation,
                automation_configured=True, player_hp=29465,
                player_max_hp=40735, player_hp_seen_at=0.0)
            relay.sessions['fixture'] = session
            body = json.dumps({
                'uid': 42, 'session': 'fixture',
                'hp': 40735, 'max_hp': 40735,
            }).encode()
            status, payload = asyncio.run(
                relay._request('POST', '/v1/repair/health', body))
            self.assertEqual(status, 200)
            self.assertEqual((session.player_hp, session.player_max_hp),
                             (29465, 40735))
            self.assertEqual(automation.changed, 1)
            self.assertEqual(payload['session'], 'fixture')
            self.assertEqual(relay.events[-1]['kind'],
                             'repair_health_mismatch')
            self.assertEqual(relay.events[-1]['server_hp'], 29465)
            self.assertEqual(relay.events[-1]['client_hp'], 40735)
            session.game_health = (session.id, session.uid, 29465, 40735, 7.)
            session.player_hp = session.player_max_hp = None
            body = json.dumps(dict(uid=42, session='fixture', hp=None,
                                   max_hp=40735)).encode()
            status, _ = asyncio.run(relay._request('POST', '/v1/repair/health', body))
            self.assertEqual(status, 200)
            self.assertEqual((session.player_hp, session.player_max_hp), (29465, 40735))
            self.assertEqual(session.health_sync_issue, 'mismatch')
            self.assertEqual(relay.events[-1]['kind'], 'repair_health_restored')

    def test_desktop_health_heartbeat_does_not_invent_missing_current_hp(self):
        with tempfile.TemporaryDirectory() as folder:
            relay = self.relay(Path(folder) / 'state.json')

            class Automation:
                def health_changed(self, _now):
                    pass

                def status(self):
                    return {'repair_enabled': True, 'catalog_revision': 1}

            session = SimpleNamespace(
                uid=42, id='fixture', closed=False,
                upstream_lock=asyncio.Lock(), automation=Automation(),
                automation_configured=True, player_hp=None,
                player_max_hp=None, player_hp_seen_at=0.0)
            relay.sessions['fixture'] = session
            body = json.dumps({
                'uid': 42, 'session': 'fixture',
                'hp': 40735, 'max_hp': 40735,
            }).encode()
            status, _payload = asyncio.run(
                relay._request('POST', '/v1/repair/health', body))
            self.assertEqual(status, 200)
            self.assertEqual(session.player_hp, None)
            self.assertEqual(session.player_max_hp, 40735)


class ConfigurationGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_session_writes_are_rejected_without_side_effects(self):
        with tempfile.TemporaryDirectory() as folder:
            relay = Relay('x' * 64, '127.0.0.1', 722, 843, 18724,
                          '127.0.0.1', 722, '127.0.0.1',
                          Path(folder) / 'state.json')

            class Automation:
                async def configure(self, _profile):
                    raise AssertionError('stale config applied')

                def set_group_state(self, *_args):
                    raise AssertionError('stale group state applied')

                def stop_all(self):
                    raise AssertionError('stale stop applied')

                def set_repair(self, *_args):
                    raise AssertionError('stale repair applied')

            session = SimpleNamespace(
                uid=42, id='current', closed=False, automation=Automation(),
                automation_configured=True)
            relay.sessions['current'] = session
            profile = relay.profile_for(42)
            profile.update(groups=[{'name': 'old', 'actions': []}],
                           group_hash='old', armed=set(),
                           state_revision=4, repair_revision=6)
            requests = (
                ('/v1/arm', {'uid': 42, 'session': 'old',
                             'threshold': 6000}),
                ('/v1/cancel', {'uid': 42, 'session': 'old'}),
                ('/v1/groups/config', {'uid': 42, 'session': 'old',
                                      'groups': [], 'armed': []}),
                ('/v1/groups/state', {'uid': 42, 'session': 'old',
                                     'index': 0, 'active': True,
                                     'revision': 7}),
                ('/v1/groups/stop', {'uid': 42, 'session': 'old',
                                    'revision': 7}),
                ('/v1/repair/config', {'uid': 42, 'session': 'old',
                                      'enabled': True, 'delay_ms': 0,
                                      'revision': 7}),
            )
            before = relay.profile_snapshot(42)
            for path, data in requests:
                with self.subTest(path=path):
                    status, payload = await relay._request(
                        'POST', path, json.dumps(data).encode())
                    self.assertEqual(status, 409)
                    self.assertEqual(payload, {'error': 'game session changed'})
            self.assertEqual(relay.profile_for(42), before)

    async def test_group_configurations_for_one_uid_are_serialized(self):
        with tempfile.TemporaryDirectory() as folder:
            relay = Relay('x' * 64, '127.0.0.1', 722, 843, 18724,
                          '127.0.0.1', 722, '127.0.0.1',
                          Path(folder) / 'state.json')
            first_entered = asyncio.Event()
            release_first = asyncio.Event()

            class Automation:
                def __init__(self):
                    self.names = []

                async def configure(self, profile):
                    self.names.append(profile['groups'][0]['name'])
                    if len(self.names) == 1:
                        first_entered.set()
                        await release_first.wait()

                def status(self):
                    return {'armed': [], 'catalog_revision': 1}

            automation = Automation()
            session = SimpleNamespace(uid=42, id='fixture', closed=False,
                                      automation=automation,
                                      automation_configured=True)
            relay.sessions['fixture'] = session

            def body(name):
                return json.dumps({'uid': 42, 'groups': [
                    {'name': name, 'actions': []}], 'armed': []}).encode()

            first = asyncio.create_task(
                relay._request('POST', '/v1/groups/config', body('first')))
            await first_entered.wait()
            second = asyncio.create_task(
                relay._request('POST', '/v1/groups/config', body('second')))
            await asyncio.sleep(0)
            self.assertEqual(automation.names, ['first'])
            release_first.set()
            self.assertEqual((await first)[0], 200)
            self.assertEqual((await second)[0], 200)
            self.assertEqual(automation.names, ['first', 'second'])
            self.assertEqual(relay.profile_for(42)['groups'][0]['name'], 'second')

    async def test_failed_group_configuration_restores_previous_profile(self):
        with tempfile.TemporaryDirectory() as folder:
            relay = Relay('x' * 64, '127.0.0.1', 722, 843, 18724,
                          '127.0.0.1', 722, '127.0.0.1',
                          Path(folder) / 'state.json')
            previous = relay.profile_for(42)
            previous['groups'] = [{'name': 'old', 'actions': []}]
            previous['group_hash'] = 'old'

            class Automation:
                def __init__(self):
                    self.calls = []

                async def configure(self, profile):
                    self.calls.append(profile['groups'][0]['name'])
                    if len(self.calls) == 1:
                        raise RuntimeError('fixture')

            automation = Automation()
            relay.sessions['fixture'] = SimpleNamespace(
                uid=42, id='fixture', closed=False, automation=automation,
                automation_configured=True)
            body = json.dumps({'uid': 42, 'groups': [
                {'name': 'new', 'actions': []}], 'armed': []}).encode()
            with self.assertRaises(RuntimeError):
                await relay._request('POST', '/v1/groups/config', body)
            self.assertIs(relay.profile_for(42), previous)
            self.assertEqual(relay.profile_for(42)['groups'][0]['name'], 'old')
            self.assertEqual(automation.calls, ['new', 'old'])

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
