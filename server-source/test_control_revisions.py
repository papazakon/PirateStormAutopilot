"""Offline control revisions with mock handlers and temporary state files."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from server import GameSession, Relay, SettingsUnavailable


class RevisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'state.json'
        self.restart()

    def restart(self):
        self.relay = Relay('x' * 40, 'fixture', 0, 0, 0, 'fixture', 0, None, self.path)
        self.session = s = GameSession(self.relay, 'fixture', None, None)
        s.uid = 42
        s.arm = AsyncMock(return_value='waiting_for_selection')
        s.cancel = AsyncMock()
        s.automation = SimpleNamespace(
            configure=AsyncMock(), set_autopilot=Mock(), status=lambda: {})
        self.relay.sessions[s.id] = s

    async def post(self, path, **fields):
        body = json.dumps({'uid': 42, 'session': self.session.id, **fields}).encode()
        status, reply = await self.relay._request('POST', path, body)
        self.assertEqual(status, 200, reply)
        return reply

    async def groups(self, name, **fields):
        return await self.post('/v1/groups/config', groups=[{'name': name}], **fields)

    async def status(self):
        code, reply = await self.relay._request('GET', '/v1/status', b'')
        self.assertEqual(code, 200)
        return reply['sessions'][0]

    async def test_completion_orders_snapshots_without_another_key_press(self):
        state = {'armed': [0]}
        self.session.automation.status = lambda: dict(state)
        first = (await self.status())['automation']
        state['armed'] = []
        second = (await self.status())['automation']
        self.assertEqual(second['state_revision'], first['state_revision'])
        self.assertGreater(second['group_snapshot_no'], first['group_snapshot_no'])
        self.assertEqual(second['group_snapshot_no'],
                         (await self.status())['automation']['group_snapshot_no'])

    async def test_lost_stop_retried_after_a_newer_press(self):
        a = self.session.automation
        a.set_group_state = Mock(return_value=True)
        a.stop_all = Mock()
        await self.post('/v1/groups/config', groups=[{'name':'A'}, {'name':'B'}], revision=5)
        for index, rev in [(0, 7), (1, 9)]:
            await self.post('/v1/groups/state', expected_groups_revision=5,
                            index=index, revision=rev, active=True)
        for _ in range(2):
            result = await self.post('/v1/groups/stop', revision=8)
            self.assertEqual(self.relay.profile_for(42)['armed'], {1})
            self.assertEqual(result['automation']['group_switch_floor'], 8)
            self.assertEqual(result['automation']['group_switch_revisions'], {'1':9})
        a.stop_all.assert_not_called()
        a.set_group_state.assert_called_with(0, False)
        self.assertEqual(a.set_group_state.call_count, 3)

    async def test_independent_switches_and_stop_fence_in_reversed_delivery(self):
        a = self.session.automation
        a.set_group_state = Mock(return_value=True)
        a.stop_all = Mock()
        await self.post('/v1/groups/config', groups=[{'name':'A'}, {'name':'B'}], revision=5)

        async def change(index, revision, enabled):
            return await self.post('/v1/groups/state', expected_groups_revision=5,
                                   index=index, revision=revision, active=enabled)

        await change(1, 13, True)
        result = await change(0, 11, True)
        self.assertEqual(self.relay.profile_for(42)['armed'], {0, 1})
        self.assertEqual(result['automation']['group_switch_revisions'], {'0':11, '1':13})
        self.assertEqual(result['switch_revision'], 11)
        await change(0, 12, False)
        self.assertTrue((await change(0, 11, True))['stale'])
        self.assertEqual(self.relay.profile_for(42)['armed'], {1})
        await change(1, 13, True)
        self.assertEqual(a.set_group_state.call_count, 3)
        await self.post('/v1/groups/stop', revision=16)
        self.assertTrue((await change(1, 15, True))['stale'])
        self.assertFalse(self.relay.profile_for(42)['armed'])
        self.assertEqual(a.set_group_state.call_count, 3)
        await change(0, 17, True)
        self.assertEqual(self.relay.profile_for(42)['armed'], {0})
        await self.groups('moved', revision=6)
        data = dict(uid=42, session='fixture', index=0, revision=18, active=True,
                    expected_groups_revision=5)
        code, reply = await self.relay._request('POST','/v1/groups/state',json.dumps(data).encode())
        self.assertEqual((code,reply['error']), (409,'group configuration changed'))
        self.assertEqual(a.set_group_state.call_count, 4)

    async def test_bound_writes_never_follow_uid_to_another_session(self):
        a = self.session.automation
        a.set_repair, a.set_group_state, a.stop_all = Mock(), Mock(), Mock()
        for path in ('groups/state', 'groups/config', 'groups/stop', 'repair/config',
                     'arena/config', 'arm', 'cancel', 'autopilot/config'):
            data = dict(uid=42, session='previous', revision=19, active=True,
                        enabled=True, index=0, threshold=500, delay_ms=0, settings={})
            code, _ = await self.relay._request('POST','/v1/'+path,json.dumps(data).encode())
            self.assertEqual(code,409,path)
        for fn in (a.set_repair, a.set_group_state, a.stop_all, a.configure,
                   a.set_autopilot, self.session.arm, self.session.cancel):
            fn.assert_not_called()

    async def test_group_revision_is_persistent_and_independent_of_activation(self):
        self.relay.profile_for(42)['state_revision'] = 99
        first = await self.groups('first', revision=5)
        self.assertEqual(first['automation']['groups_revision'], 5)
        original = self.path.read_bytes()
        self.assertEqual(await self.groups('duplicate', revision=5), first)
        old = await self.groups('old', revision=2)
        self.assertTrue(old['stale'])
        self.assertEqual(old['automation']['groups_revision'], 5)
        self.assertEqual(self.path.read_bytes(), original)
        await self.groups('first', revision=7)
        self.session.automation.configure.assert_awaited_once()
        self.restart()
        status = (await self.status())['automation']
        self.assertEqual(status['groups_revision'], 7)
        self.assertEqual(status['state_revision'], 99)
        self.assertTrue((await self.groups('late', revision=6))['stale'])
        self.session.automation.configure.assert_not_awaited()
        await self.groups('next', revision=8)
        self.assertEqual(self.relay.profile_for(42)['groups'][0]['name'], 'next')
        self.session.automation.configure.assert_awaited_once()

    async def test_autopilot_switches_are_revisioned_and_policy_is_server_owned(self):
        value = {'enabled': True, 'mode': 'bonus_fast',
                 'target_switch_ms': [0, 0]}
        first = await self.post('/v1/autopilot/config', revision=4,
                                settings=value)
        effective = first['automation']['autopilot']
        self.assertEqual(first['revision'], 4)
        self.assertEqual(first['session'], self.session.id)
        self.assertTrue(effective['enabled'])
        self.assertEqual(effective['target_switch_ms'], [500, 700])
        self.session.automation.set_autopilot.assert_called_once_with(effective)
        duplicate = await self.post('/v1/autopilot/config', revision=4,
                                    settings={'enabled': False})
        self.assertEqual(duplicate['automation']['autopilot_revision'], 4)
        self.session.automation.set_autopilot.assert_called_once()
        stale = await self.post('/v1/autopilot/config', revision=3,
                                settings={'enabled': False})
        self.assertTrue(stale['stale'])
        self.restart()
        status = (await self.status())['automation']
        self.assertEqual(status['autopilot_revision'], 0)
        self.assertFalse(status['autopilot']['enabled'])
        self.assertEqual(status['autopilot']['target_switch_ms'], [500, 700])

    async def test_legacy_timings_cannot_replace_server_defaults_even_after_restart(self):
        from autopilot_settings import DEFAULT_AUTOPILOT_SETTINGS
        config = dict(enabled=True, mode='bonus_fast', target_acquire_ms=[600, 1000],
                      target_switch_ms=[600, 1000], idle_chance_percent=10)
        with patch.dict(DEFAULT_AUTOPILOT_SETTINGS, reentry_delay_ms=[8100, 8400]):
            reply = await self.post('/v1/autopilot/config', revision=1, settings=config)
            applied = reply['automation']['autopilot']
            self.session.automation.set_autopilot.assert_called_once_with(applied)
            self.assertEqual(applied, dict(DEFAULT_AUTOPILOT_SETTINGS, enabled=True, mode='bonus_fast'))
        self.restart()
        restored = (await self.status())['automation']['autopilot']
        self.assertEqual(restored, dict(DEFAULT_AUTOPILOT_SETTINGS, enabled=False, mode='bonus_fast'))

    async def test_new_computer_never_inherits_autopilot_or_revision(self):
        path = '/v1/autopilot/config'
        await self.post(path, revision=999, settings=dict(enabled=True, idle_chance_percent=7))
        await self.groups('A', revision=1)
        self.assertTrue(self.session.automation.configure.await_args.args[0]['autopilot']['enabled'])
        self.session.closed = True
        b = self.session = GameSession(self.relay, 'other', None, None)
        b.uid = 42
        b.automation = SimpleNamespace(configure=AsyncMock(),set_autopilot=Mock(),
                                      status=lambda:{},closed=False)
        self.relay.sessions[b.id] = b
        await b._configure_automation()
        self.assertFalse(b.automation.configure.await_args.args[0]['autopilot']['enabled'])
        self.assertFalse((await self.status())['automation']['autopilot_enabled'])
        result = await self.post(path, revision=1, settings=dict(enabled=False,idle_chance_percent=8))
        self.assertFalse(result['automation']['autopilot_enabled'])
        self.assertEqual(result['automation']['autopilot_settings']['idle_chance_percent'],5)
        for previous in ('fixture', None):
            data=dict(uid=42,revision=1000,settings=dict(enabled=True))
            if previous:
                data['session']=previous
            code,_ = await self.relay._request('POST',path,json.dumps(data).encode())
            self.assertEqual(code,409)
        await self.groups('B', revision=2)
        self.assertFalse(b.automation.configure.await_args.args[0]['autopilot']['enabled'])
        self.assertFalse((await self.status())['automation']['autopilot_enabled'])

    async def test_autopilot_disable_and_session_conflict_report_ownership(self):
        enabled = {'enabled': True, 'mode': 'bonus_fast'}
        started = await self.post('/v1/autopilot/config', revision=1,
                                  settings=enabled)
        self.assertEqual((started['session'], started['revision']),
                         (self.session.id, 1))
        stopped = await self.post('/v1/autopilot/config', revision=2,
                                  settings={'enabled': False,
                                            'mode': 'bonus_fast'})
        self.assertEqual(stopped['revision'], 2)
        self.assertFalse(stopped['automation']['autopilot_enabled'])
        self.assertFalse(stopped['automation']['autopilot_active'])
        self.assertEqual(self.session.automation.set_autopilot.call_count, 2)

        body = json.dumps({
            'uid': 42, 'session': 'replaced-session', 'revision': 3,
            'settings': enabled,
        }).encode()
        code, conflict = await self.relay._request(
            'POST', '/v1/autopilot/config', body)
        self.assertEqual(code, 409)
        self.assertEqual(conflict['session'], self.session.id)
        self.assertEqual(conflict['revision'], 2)
        self.assertEqual(conflict['automation']['autopilot_revision'], 2)

    async def test_failed_configuration_does_not_consume_a_revision(self):
        await self.groups('first', revision=5)
        configure = self.session.automation.configure
        configure.side_effect = [ValueError('bad config'), None, None]
        with self.assertRaisesRegex(ValueError, 'bad config'):
            await self.groups('next', revision=6)
        self.assertEqual(self.relay.profile_for(42)['groups_revision'], 5)
        self.assertEqual((await self.groups('next', revision=6))['automation']['groups_revision'], 6)

    async def test_failed_save_can_be_retried_without_reconfiguring(self):
        with patch.object(self.relay._profile_store, 'save', side_effect=OSError('busy')):
            with self.assertRaises(SettingsUnavailable):
                await self.groups('first', revision=4)
        self.assertTrue(self.relay.state_dirty)
        await self.groups('first', revision=4)
        self.session.automation.configure.assert_awaited_once()
        self.assertFalse(self.relay.state_dirty)
        self.restart()
        self.assertEqual(self.relay.profile_for(42)['groups_revision'], 4)

    async def test_arm_and_cancel_share_one_revision_without_altering_fire_count(self):
        self.session.finisher_fire_revision = 27
        first = await self.post('/v1/arm', threshold=900, revision=11)
        self.assertEqual(first['finisher_revision'], 11)
        self.assertEqual(await self.post('/v1/arm', threshold=700, revision=11), first)
        self.assertTrue((await self.post('/v1/cancel', revision=10))['stale'])
        self.session.cancel.assert_not_awaited()
        stop = await self.post('/v1/cancel', revision=12)
        self.assertEqual(await self.post('/v1/cancel', revision=12), stop)
        late = await self.post('/v1/arm', threshold=300, revision=11)
        self.assertTrue(late['stale'])
        self.assertEqual(late['finisher_revision'], 12)
        self.session.arm.assert_awaited_once()
        self.session.cancel.assert_awaited_once()
        row = await self.status()
        self.assertEqual(row['finisher_revision'], 12)
        self.assertEqual(row['finisher_fire_revision'], 27)
        self.restart()
        self.assertEqual((await self.status())['finisher_revision'], 0)

    async def test_concurrent_duplicate_returns_original_result_once(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def handler(*args):
            entered.set()
            await release.wait()
            self.session.finisher_fire_revision += 1
            return 'armed'

        self.session.arm.side_effect = handler
        first = asyncio.create_task(self.post('/v1/arm', threshold=200, revision=8))
        await asyncio.wait_for(entered.wait(), 1)
        second = asyncio.create_task(self.post('/v1/arm', threshold=200, revision=8))
        await asyncio.sleep(0)
        release.set()
        result, duplicate = await asyncio.wait_for(asyncio.gather(first, second), 1)
        self.session.arm.assert_awaited_once()
        self.assertTrue(result['completed'])
        self.assertEqual(duplicate, result)

    async def test_failed_handler_leaves_revision_available_to_retry(self):
        self.session.cancel.side_effect = [OSError('failed'), None]
        with self.assertRaises(OSError):
            await self.post('/v1/cancel', revision=5)
        self.assertEqual(self.session.finisher_revision, 0)
        reply = await self.post('/v1/cancel', revision=5)
        self.assertEqual(reply['finisher_revision'], 5)

    async def test_delayed_edit_cannot_reach_a_replaced_session(self):
        body = json.dumps({'uid': 42, 'session': 'fixture', 'revision': 8}).encode()
        async with self.session.finisher_lock:
            waiting = asyncio.create_task(self.relay._request('POST', '/v1/cancel', body))
            await asyncio.sleep(0)
            self.relay.sessions['fixture'] = SimpleNamespace(uid=42, id='fixture', closed=False)
        code, reply = await asyncio.wait_for(waiting, 1)
        self.assertEqual((code, reply), (409, {'error': 'game session changed'}))
        self.session.cancel.assert_not_awaited()
        self.assertEqual(self.session.finisher_revision, 0)

    async def test_delayed_older_group_config_does_not_overwrite_newer_inflight(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def configure(profile):
            entered.set()
            await release.wait()

        self.session.automation.configure.side_effect = configure
        latest = asyncio.create_task(self.groups('latest', revision=20))
        await asyncio.wait_for(entered.wait(), 1)
        earlier = asyncio.create_task(self.groups('earlier', revision=19))
        await asyncio.sleep(0)
        release.set()
        _, stale = await asyncio.wait_for(asyncio.gather(latest, earlier), 1)
        self.assertTrue(stale['stale'])
        self.session.automation.configure.assert_awaited_once()
        self.restart()
        self.assertEqual(self.relay.profile_for(42)['groups_revision'], 20)
        self.assertEqual(self.relay.profile_for(42)['groups'][0]['name'], 'latest')

    async def test_legacy_requests_apply_without_reducing_revision_floor(self):
        await self.groups('first', revision=8)
        await self.groups('legacy')
        await self.groups('late', revision=7)
        await self.post('/v1/arm', threshold=900, revision=3)
        result = await self.post('/v1/cancel')
        self.assertEqual(result, {'state': 'cancelled', 'session': self.session.id})
        await self.post('/v1/arm', threshold=800, revision=2)
        self.session.arm.assert_awaited_once()
        self.session.cancel.assert_awaited_once()
        row = await self.status()
        self.assertEqual(row['automation']['groups_revision'], 8)
        self.assertEqual(row['finisher_revision'], 3)
        self.assertEqual(self.relay.profile_for(42)['groups'][0]['name'], 'legacy')

    async def test_malformed_revision_never_enters_legacy_path(self):
        for revision in (None, True, 0, -2, 1.5, '7'):
            for path in ('/v1/arm', '/v1/cancel', '/v1/groups/config'):
                with self.subTest(path=path, revision=revision):
                    with self.assertRaises(ValueError):
                        await self.post(path, threshold=500, revision=revision)
        self.session.arm.assert_not_awaited()
        self.session.cancel.assert_not_awaited()
        self.session.automation.configure.assert_not_awaited()
        self.assertFalse(self.path.exists())


if __name__ == '__main__':
    unittest.main()
