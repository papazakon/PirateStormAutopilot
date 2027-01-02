"""Offline owner handover, background worker teardown and error handling."""

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock

from arena_series import new_arena_profile
from server import GameSession, Relay, ServerAutomation, make_game_frame


class RuntimeLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.relay = Relay('x' * 40, 'fixture', 0, 0, 0, 'fixture', 0, None)
        self.relay.loop = asyncio.get_running_loop()
        self.session = GameSession(self.relay, 'fixture', None, None)
        self.session.uid = 1
        self.relay.sessions['fixture'] = self.session
        self.addAsyncCleanup(self.session._retire_runtime)

    def runtime(self):
        self.session.automation = runtime = ServerAutomation(self.session, None)
        self.session.automation_configured = True
        return runtime

    async def handover(self, uid):
        async with self.session._login_lock(uid):
            self.assertTrue(self.session.upstream_lock.locked())
            self.assertTrue(self.session.finisher_lock.locked())

    async def test_same_uid_new_login_forgets_ship_observations(self):
        self.session.game_health = (self.session.id, 1, 200, 200, 1.)
        await self.handover(1)
        self.assertIsNone(self.session.game_health)

    def arena(self):
        arena = self.session.arena
        arena.configure(dict(enabled=True, revision=1, kind='order', id=5))
        arena.runner.begin(0, 7)
        return arena

    async def test_owner_hidden_until_worker_cleanup_including_same_uid(self):
        for uid in (1, 2):
            with self.subTest(uid=uid):
                old = self.runtime()
                old_arena = self.session.arena
                self.session.finisher_revision = 8
                entered, release = asyncio.Event(), asyncio.Event()
                original = old.wait_closed

                async def wait_closed():
                    entered.set()
                    await release.wait()
                    await original()

                old.wait_closed = wait_closed
                login = asyncio.create_task(self.handover(uid))
                try:
                    await asyncio.wait_for(entered.wait(), 1)
                    self.assertTrue(old.closed)
                    self.assertIsNone(self.session.uid)
                    self.assertIsNone(self.session.automation)
                    self.assertFalse(self.session.automation_configured)
                    self.assertFalse(login.done())
                finally:
                    release.set()
                    await asyncio.wait_for(login, 1)
                self.assertTrue(old.repair_task.done())
                self.assertTrue(all(not w.is_alive() for w in old.groups._workers))
                self.assertIsNot(old_arena, self.session.arena)
                self.assertEqual(self.session.uid, uid)
                self.assertEqual(self.session.finisher_revision, 8 if uid == 1 else 0)
                self.assertFalse(self.session.automation_configured)

    async def test_reconnect_does_not_inherit_holds_or_single_actions(self):
        runtime = self.runtime()
        self.session.automation_configured = False
        profile = self.relay.profile_for(1)
        profile.update(groups=[dict(activation=mode, actions=[dict(type='order', id=5)])
                               for mode in ('hold', 'single', 'toggle')],
                       armed={0, 1, 2})
        # Record the scheduler inputs without performing actions.
        runtime.set_group_state = Mock()
        await self.session._configure_automation()
        runtime.set_group_state.assert_called_once_with(2, True)
        runtime.set_group_state.reset_mock()
        await runtime.configure(dict(profile, armed={0, 2}))
        self.assertEqual([call.args for call in runtime.set_group_state.call_args_list],
                         [(0, True), (2, True)])

    async def test_same_account_new_runtime_starts_idle_even_with_legacy_enabled(self):
        profile=self.relay.profile_for(1)
        profile.update(autopilot={'enabled':True}, autopilot_revision=123)
        self.session.autopilot_override=(1,123,{'enabled':True})
        await self.handover(1)
        runtime=self.runtime()
        await self.session._configure_automation()
        self.assertFalse(runtime.status()['autopilot_enabled'])
        self.assertFalse(runtime.status()['autopilot_active'])
        self.assertEqual(self.relay._automation_status(self.session,profile)['autopilot_revision'],0)

    async def test_old_runtime_unavailable_during_delayed_drain(self):
        old = self.runtime()
        self.session.group_switch_floor = 41
        self.session.group_switch_revisions = {'0': 43}
        entered, release = asyncio.Event(), asyncio.Event()

        async def drain():
            entered.set()
            await release.wait()

        frame = make_game_frame(1, 1003, (2).to_bytes(4, 'big'))
        self.session.reader = Mock(read=AsyncMock(side_effect=[frame, b'']))
        self.session.up_writer = Mock(drain=drain)
        task = asyncio.create_task(self.session._client_to_game())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            self.assertTrue(old.closed and old.repair_task.done())
            self.assertTrue(self.session.upstream_lock.locked())
            self.assertEqual(self.session.uid, 2)
            self.assertNotIn('group_switch_floor', vars(self.session))
            self.assertNotIn('group_switch_revisions', vars(self.session))
            self.assertIsNone(self.session.automation)
            self.assertFalse(self.session.automation_configured)
        finally:
            release.set()
            await asyncio.wait_for(task, 1)
        self.assertIsNotNone(self.session.automation)
        self.assertIsNot(old, self.session.automation)
        self.assertFalse(self.session.automation_configured)

    async def test_idempotent_close_waits_for_worker_and_async_finalizer(self):
        runtime = self.runtime()
        running, stopping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def blocked(*args, **kwargs):
            running.set()
            try:
                await asyncio.Future()
            finally:
                stopping.set()
                await release.wait()

        self.session.send_automation_messages = blocked
        runtime.groups.groups = [dict(name='fixture', actions=[])]
        runtime.groups._run = lambda group, send, *_: send('', {})
        self.assertTrue(runtime.groups.trigger(0, runtime._send_from_group_thread))
        await asyncio.wait_for(running.wait(), 1)
        workers = tuple(runtime.groups._workers)
        self.assertEqual(len(workers), 2)
        runtime.close()
        runtime.close()
        drain = asyncio.create_task(runtime.wait_closed())
        try:
            await asyncio.wait_for(stopping.wait(), 1)
            self.assertFalse(drain.done())
        finally:
            release.set()
            await asyncio.wait_for(drain, 1)
        await asyncio.wait_for(runtime.wait_closed(), 1)
        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertFalse(runtime._group_tasks)
        self.assertFalse(runtime._group_futures)
        self.assertTrue(runtime.repair_task.done())
        await runtime.configure({})
        self.assertFalse(runtime.configured)

    async def test_repair_transport_error_records_failure_and_keeps_worker(self):
        runtime = self.runtime()
        self.session.player_hp = 50
        self.session.player_max_hp = 100
        self.session._inject_locked = AsyncMock(side_effect=BrokenPipeError('private'))
        reported = asyncio.Event()
        self.relay.warning = Mock(side_effect=lambda *a, **kw: reported.set())
        await runtime.configure(dict(repair_enabled=True, repair_delay_ms=0))
        await asyncio.wait_for(reported.wait(), 1)
        self.relay.warning.assert_called_once_with(
            'repair_send_failed', session='fixture', uid=1, error='BrokenPipeError')
        self.assertFalse(runtime.repair_task.done())
        self.assertTrue(runtime.repair_enabled)
        self.assertFalse(runtime.repair.pending or runtime.repair.active)
        self.assertEqual(runtime.repair.last_decision, 'send_failed')
        self.assertGreater(runtime.repair.retry_after, 0)

    async def test_shutdown_drains_arena_resume_even_when_cancelled(self):
        arena = self.arena()
        started, stopping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def drive(*args):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopping.set()
                await release.wait()

        arena._drive = drive
        arena._schedule(self.session)
        await asyncio.wait_for(started.wait(), 1)
        resume, = arena._resume_tasks
        drain = asyncio.create_task(self.session._retire_runtime())
        try:
            await asyncio.wait_for(stopping.wait(), 1)
            drain.cancel()
            await asyncio.sleep(0)
            self.assertFalse(drain.done())
        finally:
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(drain, 1)
        self.assertTrue(resume.cancelled())
        self.assertFalse(arena._resume_tasks)

    async def test_replacing_owner_cancels_resume_waiting_for_lock(self):
        arena = self.arena()
        arena._drive = AsyncMock()
        async with self.session.upstream_lock:
            login = asyncio.create_task(self.handover(2))
            await asyncio.sleep(0)
            arena._schedule(self.session)

            async def launched():
                while not arena._resume_tasks:
                    await asyncio.sleep(0)

            await asyncio.wait_for(launched(), 1)
            resume, = arena._resume_tasks
        await asyncio.wait_for(login, 1)
        self.assertTrue(resume.cancelled())
        self.assertFalse(arena._resume_tasks)
        arena._drive.assert_not_awaited()

    async def test_resuming_can_finish_without_cancelling_itself(self):
        arena = self.arena()
        finished = asyncio.Event()

        async def drive(*args):
            arena._finish(self.session, 'completed')
            await asyncio.sleep(0)
            finished.set()

        arena._drive = drive
        arena._schedule(self.session)
        await asyncio.wait_for(finished.wait(), 1)
        await arena.wait_closed()
        self.assertFalse(arena._resume_tasks)
        self.assertEqual(arena.result, 'completed')

    async def test_empty_sequence_can_stop_but_never_start_or_reset_newer_state(self):
        arena = self.arena()
        runner = arena.runner
        arena._schedule(self.session)
        handle = arena.timer
        runner.counter_retry = (True, 2)
        draft = dict(new_arena_profile(), steps=[])
        for profile in (draft, dict(steps=[])):
            with self.assertRaises(ValueError):
                arena.configure(dict(enabled=True, revision=2, kind='order',
                                     id=5, series_profile=profile))
        self.assertTrue(arena.legacy)
        self.assertIs(arena.runner, runner)
        self.assertFalse(handle.cancelled())
        self.assertTrue(arena.configure(dict(enabled=False, revision=1,
                                             series_profile=draft))['enabled'])
        result = arena.configure(dict(enabled=False, revision=2, series_profile=draft))
        self.assertEqual(result['revision'], 2)
        self.assertFalse(result['enabled'])
        self.assertEqual(result['result'], 'off')
        self.assertIsNone(runner.target)
        self.assertIsNone(arena.runner)
        self.assertTrue(handle.cancelled())
        self.assertIsNone(runner.counter_retry)
        self.assertFalse(arena.reserved())

    async def test_legacy_first_only_is_not_an_empty_sequence(self):
        arena = self.session.arena
        profile = dict(first=['order', 5], steps=[])
        state = arena.configure(dict(enabled=True, revision=1, kind='order',
                                     id=5, series_profile=profile))
        self.assertTrue(state['enabled'])
        self.assertEqual(len(arena.runner.rows), 1)
