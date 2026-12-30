import socket
import struct
import threading
import time
import unittest

from client_control import RemoteRevisions, retry_control
from group_controller import GroupController, validate_group
from server import GameSession


class Keeper:
    def __init__(self):
        self.lock = threading.RLock()
        self.running = False
        self.connected = True
        self.seen_login = True
        self.ready = True
        self.enabled = True
        self.in_harbor = False
        self.response_driven = True
        self.precise_server_schedule = False
        self.last_send_at = 0.0
        self.notes = []

    def note(self, message):
        self.notes.append(message)


def event(direction, ident, payload, source=None):
    row = {'dir': direction, 'id': ident, 'detail': payload.hex(),
           'time': time.time()}
    if source:
        row['source'] = source
    return row


class ControlReliabilityTests(unittest.TestCase):
    def test_group_and_repair_revisions_are_independent(self):
        revisions = RemoteRevisions()
        group_revision = revisions.next('state')
        repair_revision = revisions.next('repair')
        self.assertGreater(repair_revision, group_revision)
        self.assertTrue(revisions.accept('state', group_revision))
        self.assertTrue(revisions.accept('repair', repair_revision))
        self.assertFalse(revisions.accept('state', group_revision - 1))

    def test_retry_reuses_one_idempotent_operation(self):
        calls = []

        def operation():
            calls.append(1)
            if len(calls) < 3:
                raise TimeoutError('temporary')
            return 'ok'

        self.assertEqual(retry_control(operation, delays=()), 'ok')
        self.assertEqual(len(calls), 3)

    def make_controller(self):
        keeper = Keeper()
        controller = GroupController(keeper)
        controller.RESPONSE_TIMEOUT_S = .005
        controller.MAX_RESPONSE_RETRIES = 3
        controller.RESPONSE_RETRY_WINDOW_S = 1
        controller.orders = {
            5: {'unlocked': True, 'cooldown': 60000, 'cooldown_until': 0},
        }
        group = validate_group({
            'name': 'test', 'activation': 'toggle', 'burst_center_ms': 801,
            'actions': [{'type': 'order', 'id': 5}],
        })
        return keeper, controller, group

    def test_missing_order_reply_is_bounded(self):
        keeper, controller, group = self.make_controller()
        sends = []

        def send(_path, payload):
            sends.append(payload)
            return {'ok': True}

        controller._run_response_driven(group, send)
        self.assertEqual(len(sends), 3)
        self.assertIn('нет подтверждения', keeper.notes[-1])

    def test_terminal_rejection_is_not_retried(self):
        keeper, controller, group = self.make_controller()
        sends = []

        def send(_path, payload):
            sends.append(payload)
            controller.apply(event(
                'in', 1580, struct.pack('>iB', 5, 9)))
            return {'ok': True}

        controller._run_response_driven(group, send)
        self.assertEqual(len(sends), 1)
        self.assertIn('код 9', keeper.notes[-1])

    def test_missing_reply_can_be_confirmed_by_cooldown(self):
        keeper, controller, group = self.make_controller()
        sends = []

        def send(_path, payload):
            sends.append(payload)
            controller.orders[5]['cooldown_until'] = time.time() + 60
            return {'ok': True}

        controller._run_response_driven(group, send)
        self.assertEqual(len(sends), 1)
        self.assertIn('подтвержден состоянием', keeper.notes[-1])

    def test_tcp_info_rtt_is_read_in_microseconds(self):
        class FakeSocket:
            def getsockopt(self, level, option, size):
                self.args = (level, option, size)
                raw = bytearray(104)
                struct.pack_into('=I', raw, 68, 12_345)
                return bytes(raw)

        fake_socket = FakeSocket()

        class Writer:
            def get_extra_info(self, name):
                return fake_socket if name == 'socket' else None

        session = GameSession.__new__(GameSession)
        session.up_writer = Writer()
        if hasattr(socket, 'TCP_INFO'):
            self.assertAlmostEqual(session.upstream_rtt_seconds(), .012345)
            self.assertEqual(fake_socket.args[2], 104)


if __name__ == '__main__':
    unittest.main()
