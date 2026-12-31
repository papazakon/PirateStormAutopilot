"""Transport only. All readers and writers are in-memory fixtures."""

import asyncio
import unittest
from unittest.mock import Mock, patch

from server import GameSession, Relay, make_game_frame


class Reader:
    def __init__(self, data=None):
        self.data = data
        self.reading = asyncio.Event()

    async def read(self, size):
        self.reading.set()
        if self.data is not None:
            data, self.data = self.data, None
            return data
        await asyncio.Future()


class Writer:
    def __init__(self):
        self.transport = Mock()
        self.write = Mock()
        self.close = Mock()
        self.block_drain = self.block_close = False
        self.waited = False

    def get_extra_info(self, name):
        return None

    async def drain(self):
        if self.block_drain:
            await asyncio.Future()

    async def wait_closed(self):
        self.waited = True
        if self.block_close:
            await asyncio.Future()


class DeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.relay = Relay('x' * 40, 'fixture', 0, 0, 0, 'fixture', 0, None)
        self.session = GameSession(self.relay, 'stalled', Reader(), Writer())
        self.session.up_writer = Writer()
        self.session.up_reader = Reader()
        self.session.upstream_attempted = True
        self.session.DRAIN_TIMEOUT = self.session.CLOSE_TIMEOUT = .02
        self.other = GameSession(self.relay, 'other', Reader(), Writer())
        self.relay.sessions.update(stalled=self.session, other=self.other)

    def check_error(self, operation, endpoint):
        errors = [row for row in self.relay.events if row['kind'] == 'connection_error']
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]['operation'], operation)
        self.assertEqual(errors[0]['endpoint'], endpoint)
        self.assertEqual(errors[0]['error'], 'TimeoutError')
        self.assertEqual(errors[0]['session'], 'stalled')
        self.assertEqual(self.relay.sessions, {'other': self.other})
        self.other.writer.close.assert_not_called()
        self.assertFalse(self.other.closed)
        self.assertEqual(self.relay.upstream_failure_streak, 0)
        for writer in (self.session.writer, self.session.up_writer):
            writer.close.assert_called_once_with()
            self.assertTrue(writer.waited)

    async def test_stalled_upstream_drain_does_not_trigger_global_backoff(self):
        self.session.reader.data = make_game_frame(1, 2)
        self.session.up_writer.block_drain = True
        await asyncio.wait_for(self.session.run(), 1)
        self.check_error('drain', 'upstream')
        self.session.up_writer.write.assert_called_once()

    async def test_stalled_client_drain_releases_idle_upstream(self):
        self.session.up_reader.data = make_game_frame(1, 2)
        self.session.writer.block_drain = True
        await asyncio.wait_for(self.session.run(), 1)
        self.check_error('drain', 'client')
        self.session.writer.write.assert_called_once()

    async def test_background_timeout_ends_session_even_with_idle_readers(self):
        self.session.last_forwarded_seq = 0
        self.session.up_writer.block_drain = True
        running = asyncio.create_task(self.session.run())
        await asyncio.wait_for(self.session.up_reader.reading.wait(), 1)
        await asyncio.wait_for(self.session.reader.reading.wait(), 1)
        async with self.session.upstream_lock:
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(self.session._inject_locked([(2, b'')], 'fixture'), .5)
        await asyncio.wait_for(running, 1)
        self.check_error('drain', 'upstream')
        self.session.up_writer.write.assert_called_once()

    async def test_stalled_wait_closed_aborts_only_its_transport(self):
        self.session.upstream_confirmed = True
        self.session.reader.data = b''
        self.session.writer.block_close = True
        await asyncio.wait_for(self.session.run(), 1)
        self.check_error('wait_closed', 'client')
        self.session.writer.transport.abort.assert_called_once_with()
        self.session.up_writer.transport.abort.assert_not_called()

    async def test_normal_shutdown_has_no_transport_error_or_abort(self):
        self.session.upstream_confirmed = True
        self.session.reader.data = b''
        await asyncio.wait_for(self.session.run(), 1)
        self.assertFalse(any(row['kind'] == 'connection_error' for row in self.relay.events))
        for writer in (self.session.writer, self.session.up_writer):
            self.assertTrue(writer.waited)
            writer.transport.abort.assert_not_called()

    async def test_listener_timeout_still_saves_state_and_finishes_serve(self):
        entered = asyncio.Event()

        class Listener:
            sockets = [Mock()]

            def __init__(self):
                self.close = Mock()
                self.abort_clients = Mock()

            async def wait_closed(self):
                await asyncio.Future()

            async def serve_forever(self):
                entered.set()
                try:
                    await asyncio.Future()
                finally:
                    await self.wait_closed()

        listeners = [Listener() for _ in range(3)]
        del listeners[-1].abort_clients  # pre-3.13 asyncio
        self.relay.sessions.clear()
        self.relay._save_state = Mock()
        self.relay.state_dirty = True
        with patch.object(GameSession, 'CLOSE_TIMEOUT', .02), patch(
                'asyncio.start_server', side_effect=listeners):
            running = asyncio.create_task(self.relay.serve())
            await asyncio.wait_for(entered.wait(), 1)
            running.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(running, 1)
        for listener in listeners:
            listener.close.assert_called_once_with()
            if hasattr(listener, 'abort_clients'):
                listener.abort_clients.assert_called_once_with()
        self.relay._save_state.assert_called_once_with()
        self.assertTrue(any(row.get('operation') == 'wait_closed'
                            and row.get('endpoint') == 'listener'
                            for row in self.relay.events))
