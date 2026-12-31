"""Offline tests of ownership, cancellation and shutdown. No live sockets."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from server import GameSession, Relay


class Writer:
    def __init__(self):
        self.close_calls = 0
        self.waited = False

    def get_extra_info(self, name):
        return None

    def close(self):
        self.close_calls += 1

    async def wait_closed(self):
        await asyncio.sleep(0)
        self.waited = True


class Listener:
    def __init__(self):
        self.sockets = [SimpleNamespace(getsockname=lambda: 'fixture')]
        self.started = asyncio.Event()
        self.closed = asyncio.Event()
        self.close_calls = 0
        self.waited = False

    def close(self):
        self.close_calls += 1
        self.closed.set()

    async def wait_closed(self):
        await self.closed.wait()
        self.waited = True

    async def serve_forever(self):
        self.started.set()
        try:
            await self.closed.wait()
        finally:
            # Some asyncio versions wait here for open streams on cancellation.
            await self.closed.wait()


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.relay = Relay('x' * 40, 'fixture', 0, 0, 0, 'fixture', 0, None)

    def session(self):
        session = GameSession(self.relay, 'demo', None, Writer())
        session.uid = 1
        return session

    async def test_ready_only_when_configuration_returns(self):
        session = self.session()
        entered, release = asyncio.Event(), asyncio.Event()

        async def configure(profile):
            entered.set()
            await release.wait()

        session.automation = SimpleNamespace(closed=False, configure=configure)
        task = asyncio.create_task(session._configure_automation())
        await asyncio.wait_for(entered.wait(), 1)
        self.assertFalse(session.automation_configured)
        release.set()
        await task
        self.assertTrue(session.automation_configured)

    async def test_failed_or_cancelled_configuration_is_not_ready(self):
        for error in (ValueError('bad profile'), asyncio.CancelledError()):
            with self.subTest(error=type(error)):
                session = self.session()
                session.automation = SimpleNamespace(
                    closed=False, configure=AsyncMock(side_effect=error))
                with self.assertRaises(type(error)):
                    await session._configure_automation()
                self.assertFalse(session.automation_configured)

    async def test_late_configuration_cannot_publish_for_a_different_owner(self):
        for change in ('replaced', 'runtime_closed', 'session_closed', 'uid_changed'):
            with self.subTest(change=change):
                session = self.session()

                async def configure(profile):
                    await asyncio.sleep(0)
                    if change == 'replaced':
                        session.automation = SimpleNamespace(closed=False)
                    elif change == 'runtime_closed':
                        session.automation.closed = True
                    elif change == 'session_closed':
                        session.close_streams()
                    else:
                        session.uid = 2

                session.automation = SimpleNamespace(closed=False, configure=configure)
                await session._configure_automation()
                self.assertFalse(session.automation_configured)

    async def test_eof_drains_other_direction_before_unregistering(self):
        session = self.session()
        session.up_writer = Writer()
        self.relay.sessions[session.id] = session
        started = asyncio.Event()
        drained = []

        async def blocked():
            started.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                drained.append(session.id in self.relay.sessions)

        session._client_to_game = started.wait
        session._game_to_client = blocked
        await asyncio.wait_for(session.run(), 1)
        self.assertEqual(drained, [True])
        self.assertTrue(session.closed)
        self.assertFalse(self.relay.sessions)
        for writer in (session.writer, session.up_writer):
            self.assertEqual(writer.close_calls, 1)
            self.assertTrue(writer.waited)

    async def test_cancel_before_second_stream_includes_slow_child_teardown(self):
        session = self.session()
        started, drained = asyncio.Event(), asyncio.Event()

        async def blocked():
            started.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                session.up_writer = Writer()
                drained.set()

        session._client_to_game = blocked
        task = asyncio.create_task(session.run())
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        self.assertTrue(drained.is_set())
        self.assertTrue(session.up_writer.waited)
        self.assertTrue(session.writer.waited)

    async def test_owned_background_tasks_have_finished_when_run_returns(self):
        session = self.session()
        drained = set()

        async def worker(name):
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                drained.add(name)

        pulse = asyncio.create_task(worker('pulse'))
        repair = asyncio.create_task(worker('repair'))
        session.attack_pulse_task = pulse
        session.automation = SimpleNamespace(repair_task=repair, close=repair.cancel)
        session.automation_configured = True
        session._client_to_game = AsyncMock(return_value=None)
        await asyncio.wait_for(session.run(), 1)
        self.assertEqual(drained, {'pulse', 'repair'})
        self.assertFalse(session.automation_configured)
        self.assertIsNone(session.automation)
        self.assertTrue(pulse.done() and repair.done())

    async def test_cleanup_in_progress_survives_relay_close_and_cancelled_waiter(self):
        relay = self.relay
        relay.servers = listeners = [Listener(), Listener()]
        entered, release = asyncio.Event(), asyncio.Event()
        writer = Writer()
        observed = []

        async def delayed_wait():
            entered.set()
            await release.wait()
            relay.state_dirty = True

        def persist():
            observed.append((bool(relay.sessions), bool(relay.session_tasks),
                             all(server.waited for server in listeners)))

        relay._save_state = persist
        writer.wait_closed = delayed_wait
        with patch.object(GameSession, '_client_to_game', new=AsyncMock(return_value=None)):
            session = asyncio.create_task(relay._accept_game(None, writer))
            await asyncio.wait_for(entered.wait(), 1)
            self.assertIn(session, relay.session_tasks)
            waiter = asyncio.create_task(relay.close())
            await asyncio.wait_for(listeners[0].closed.wait(), 1)
            self.assertEqual(observed, [])
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            release.set()
            await asyncio.wait_for(asyncio.gather(relay.close(), relay.close()), 1)
            await relay.close()
        self.assertEqual(observed, [(False, False, True)])
        self.assertTrue(session.done())
        self.assertEqual(writer.close_calls, 1)
        self.assertEqual([s.close_calls for s in listeners], [1, 1])
        late = Writer()
        await relay._accept_game(None, late)
        self.assertEqual(late.close_calls, 1)
        self.assertFalse(relay.sessions)

    async def test_shutdown_closes_listeners_and_both_streams_before_waiting(self):
        relay = self.relay
        relay.servers = listeners = [Listener(), Listener()]
        streams = (Writer(), Writer())
        active = asyncio.Event()
        observed = []

        async def blocked(session):
            session.up_writer = streams[1]
            active.set()
            try:
                await asyncio.Future()
            finally:
                observed.append(all(s.close_calls for s in listeners + list(streams)))

        relay.persistence_task = asyncio.create_task(relay._persistence_loop())
        with patch.object(GameSession, '_client_to_game', blocked), patch.object(
                GameSession, '_game_to_client', blocked):
            task = asyncio.create_task(relay._accept_game(None, streams[0]))
            await asyncio.wait_for(active.wait(), 1)
            await asyncio.wait_for(relay.close(), 1)
        self.assertTrue(task.done())
        self.assertTrue(relay.persistence_task.done())
        self.assertTrue(observed and all(observed))
        self.assertFalse(relay.session_tasks)
        self.assertFalse(relay.sessions)
        self.assertTrue(all(writer.waited for writer in streams))

    async def test_failed_start_closes_previously_opened_listener(self):
        first = Listener()
        with patch('asyncio.start_server', side_effect=[first, OSError('busy')]):
            with self.assertRaisesRegex(OSError, 'busy'):
                await self.relay.start()
        self.assertTrue(first.waited)
        self.assertIsNone(self.relay.persistence_task)
        await self.relay.close()
        self.assertEqual(first.close_calls, 1)

    async def test_service_cancellation_releases_all_listeners(self):
        listeners = [Listener() for _ in range(3)]
        with patch('asyncio.start_server', side_effect=listeners):
            task = asyncio.create_task(self.relay.serve())
            await asyncio.wait_for(listeners[-1].started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        self.assertTrue(all(s.waited and s.close_calls == 1 for s in listeners))
        self.assertTrue(self.relay.persistence_task.done())


if __name__ == '__main__':
    unittest.main()
