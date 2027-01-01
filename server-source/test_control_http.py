"""Only in-memory streams, throwaway settings and mock handlers."""

import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import control_http
from server import Relay, SettingsUnavailable


def stream(data):
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


class HttpEnvelopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_control_log_contains_only_safe_revision_and_result(self):
        body = b'{"revision":27,"private":"never-log-this"}'
        for code, result, outcome in (
                (200, {'finisher_revision': 27}, 'confirmed'),
                (200, {'finisher_revision': 28}, 'stale'),
                (409, {'error': 'game session changed'}, 'session_changed')):
            adapter = Mock(_request=AsyncMock(return_value=(code, result)), token='fixture')
            writer = Mock(drain=AsyncMock())
            request = (b'POST /v1/arm?hidden HTTP/1.1\nAuthorization: Bearer fixture\n'
                       b'Content-Length: %d\n\n' % len(body)) + body
            with self.assertLogs('ps-game-relay', level='INFO') as logs:
                await Relay._accept_control(adapter, stream(request), writer)
            self.assertIn('outcome=' + outcome, logs.output[0])
            self.assertIn('requested=27', logs.output[0])
            self.assertNotRegex(str(logs.output), 'never-log-this|fixture|hidden')

    async def test_complete_headers_and_body(self):
        reader = stream(b'POST /mock HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}')
        method, path, headers = await control_http.read_headers(reader)
        self.assertEqual((method, path), ('POST', '/mock'))
        self.assertEqual(await control_http.read_body(reader, headers), b'{}')

    async def test_one_deadline_for_all_headers_and_separate_body_deadline(self):
        original = asyncio.wait_for
        with patch.object(asyncio, 'wait_for', wraps=original) as waited:
            reader = stream(b'POST /mock HTTP/1.1\n' + b'X: 1\n' * 39 +
                            b'Content-Length: 1\n\nX')
            _, _, headers = await control_http.read_headers(reader)
            await control_http.read_body(reader, headers)
            self.assertEqual([call.args[1] for call in waited.call_args_list], [3, 3])

    async def test_truncated_oversize_or_ambiguous_envelopes(self):
        for tail in (b'', b'X: 1\n', b'X: 0\n' * 41 + b'\n',
                     b'X:' + b'x' * 2048 + b'\n\n',
                     b'Content-Length: 3\nContent-Length: 3\n\n',
                     b'Transfer-Encoding: chunked\n\n'):
            with self.subTest(length=len(tail)), self.assertRaises(ValueError):
                await control_http.read_headers(stream(b'GET /mock HTTP/1.1\n' + tail))
        for value in ('-1', '1.2', '131073', '1_000'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                await control_http.read_body(stream(b''), {'content-length': value})
        with self.assertRaises(asyncio.IncompleteReadError):
            await control_http.read_body(stream(b''), {'content-length': '1'})

    async def test_cancelled_reader_closes_without_dispatch(self):
        reader = asyncio.StreamReader()
        writer = Mock()
        adapter = Mock(_request=AsyncMock())
        task = asyncio.create_task(Relay._accept_control(adapter, reader, writer))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        writer.close.assert_called_once()
        adapter._request.assert_not_called()

    async def test_header_body_and_write_stalls_bounded(self):
        reader = asyncio.StreamReader()
        with patch.object(control_http, 'HEADER_SECONDS', .01):
            with self.assertRaises(asyncio.TimeoutError):
                await control_http.read_headers(reader)
        with patch.object(control_http, 'BODY_SECONDS', .01):
            with self.assertRaises(asyncio.TimeoutError):
                await control_http.read_body(reader, {'content-length': '1'})
        writer = Mock()
        writer.drain = asyncio.Event().wait
        adapter = Mock(_request=AsyncMock(), token='fixture')
        with patch.object(control_http, 'WRITE_SECONDS', .01):
            await Relay._accept_control(adapter, stream(b'GET /mock HTTP/1.1\n\n'), writer)
        writer.transport.abort.assert_called_once()
        writer.close.assert_called_once()
        self.assertIn(b'403', writer.write.call_args.args[0])
        adapter._request.assert_not_called()

    async def test_storage_error_returns_no_private_details(self):
        adapter = Mock(_request=AsyncMock(side_effect=SettingsUnavailable('private')), token='test')
        writer = Mock(drain=AsyncMock())
        reader = stream(b'GET /mock HTTP/1.1\nAuthorization: Bearer test\n\n')
        await Relay._accept_control(adapter, reader, writer)
        data = writer.write.call_args.args[0]
        self.assertIn(b'503', data)
        self.assertNotIn(b'private', data)
        writer.close.assert_called_once()


class StorageHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'state.json'

    def instance(self, value):
        self.path.write_bytes(value)
        return Relay('x' * 64, '127.0.0.1', 722, 843, 18724,
                     '127.0.0.1', 722, '127.0.0.1', self.path)

    async def test_status_is_read_only_even_when_dirty(self):
        app = self.instance(b'{"version":1}')
        app.state_dirty = True
        with patch.object(app, '_save_state', side_effect=AssertionError):
            _, result = await app._request('GET', '/v1/status', b'')
        self.assertTrue(result['persistence']['dirty'])
        self.assertEqual(self.path.read_bytes(), b'{"version":1}')

    async def test_invalid_store_is_not_rewritten_and_local_stop_still_runs(self):
        for raw in (b'[]', b'{"version":3}', b'{"version":1,"profiles":{"1":false}}'):
            with self.subTest(raw=raw):
                app = self.instance(raw)
                session = Mock()
                app.find_uid = Mock(return_value=session)
                with self.assertRaises(SettingsUnavailable):
                    await app._request('POST', '/v1/groups/stop',
                                       json.dumps({'uid':1, 'revision':1}).encode())
                session.automation.stop_all.assert_called_once()
                self.assertEqual(self.path.read_bytes(), raw)

    async def test_status_omits_raw_storage_errors(self):
        app = self.instance(b'{"version":1}')
        app.state_error = 'private file name'
        _, data = await app._request('GET', '/v1/status', b'')
        self.assertEqual(data['persistence']['error'], 'save_failed')
        self.assertNotIn(app.state_error, json.dumps(data))

    async def test_closed_session_is_neither_reported_nor_selectable(self):
        app = self.instance(b'{"version":1}')
        app.sessions['old'] = SimpleNamespace(uid=42, closed=True)
        _, data = await app._request('GET', '/v1/status', b'')
        self.assertEqual(data['sessions'], [])
        with self.assertRaises(ValueError):
            app.find_uid(42)
