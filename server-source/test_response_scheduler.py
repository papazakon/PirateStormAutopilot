import struct
import threading
import time
import unittest

from group_controller import GroupController, validate_group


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


class ResponseSchedulerTests(unittest.TestCase):
    def make_controller(self):
        keeper = Keeper()
        controller = GroupController(keeper)
        controller.orders = {
            5: {'unlocked': True, 'cooldown': 60000, 'cooldown_until': 0},
            6: {'unlocked': True, 'cooldown': 60000, 'cooldown_until': 0},
        }
        return keeper, controller

    def test_reload_boost_exclusive_lifetime_and_removal(self):
        for ident,other,duration,cooldown in [(62,52,30,900),(52,62,60,300)]:
            with self.subTest(item=ident):
                _,c = self.make_controller()
                group = {'skip_active':False}
                c.inventory = {52:{'qty':3},62:{'qty':3}}
                def packet(kind,body,now):
                    c.apply(dict(event('in',kind,body),time=now))
                def status(ident,now):
                    return c._availability({'type':'item','id':ident},group,now)
                packet(1080,struct.pack('>hhBBiHHBBh',138,138,5,1,30,1,1086,3,8,-37),90)
                self.assertEqual(status(other,91),'ready')
                packet(1080,struct.pack('>hhBBiHHBBh',128,128,1,1,duration,1,1086,3,8,-15),100)
                packet(1134,struct.pack('>hi',ident,cooldown*1000),100)
                self.assertTrue(status(other,100+duration-.01).startswith('skip'))
                self.assertEqual(status(other,100+duration),'ready')
                self.assertEqual(c._availability({'type':'order','id':6},group,105),'ready')
                packet(1084,struct.pack('>hiH',128,20,0),120)
                self.assertEqual(c.reload_remaining(other,125),15)
                packet(1085,struct.pack('>h',128),126)
                self.assertEqual(status(other,127),'ready')
                self.assertTrue(status(ident,127).startswith('skip'))
                packet(1134,struct.pack('>hi',ident,(cooldown-10)*1000),500)
                self.assertAlmostEqual(c.reload_remaining(other,500),duration-10)
                c.reset()
                self.assertEqual(c.reload_remaining(other,510),0)

    def test_rejection_retries_same_order_then_accepted_gap_is_801_ms(self):
        _keeper, controller = self.make_controller()
        group = validate_group({
            'name': 'test', 'activation': 'toggle', 'burst_center_ms': 801,
            'actions': [{'type': 'order', 'id': 5},
                        {'type': 'order', 'id': 6}],
        })
        sends = []
        replies = {5: [17, 0], 6: [0]}

        def send(_path, payload):
            ident = int.from_bytes(bytes.fromhex(payload['messages'][0]['hex']), 'big')
            sends.append((ident, time.monotonic()))
            controller.apply(event('out', 1579, struct.pack('>i', ident), 'group'))
            status = replies[ident].pop(0)
            controller.apply(event('in', 1580, struct.pack('>iB', ident, status)))
            return {'ok': True}

        controller._run_response_driven(group, send)
        self.assertEqual([ident for ident, _ in sends], [5, 5, 6])
        self.assertLess(sends[1][1] - sends[0][1], 0.05)
        accepted_gap = sends[2][1] - sends[1][1]
        self.assertGreaterEqual(accepted_gap, 0.800)
        self.assertLess(accepted_gap, 0.825)

    def test_personal_cooldown_skips_to_ready_order(self):
        _keeper, controller = self.make_controller()
        controller.orders[5]['cooldown_until'] = time.time() + 10
        group = validate_group({
            'name': 'test', 'activation': 'toggle', 'burst_center_ms': 801,
            'actions': [{'type': 'order', 'id': 5},
                        {'type': 'order', 'id': 6}],
        })
        sends = []

        def send(_path, payload):
            ident = int.from_bytes(bytes.fromhex(payload['messages'][0]['hex']), 'big')
            sends.append(ident)
            controller.apply(event('out', 1579, struct.pack('>i', ident), 'group'))
            controller.apply(event('in', 1580, struct.pack('>iB', ident, 0)))
            return {'ok': True}

        controller._run_response_driven(group, send)
        self.assertEqual(sends, [6])

    def test_personal_cooldown_has_one_millisecond_safety(self):
        _keeper, controller = self.make_controller()
        key = ('order', 5)
        controller.accepted_send_by_key[key] = time.monotonic()
        event_at = time.time()
        deadline = controller._send_based_cooldown(key, 60000, event_at)
        self.assertGreaterEqual(deadline - event_at, 60.000)
        self.assertLess(deadline - event_at, 60.003)

    def test_manual_accepted_order_starts_global_and_personal_deadlines(self):
        _keeper, controller = self.make_controller()
        manual_at = time.monotonic()
        controller.apply(event('out', 1579, struct.pack('>i', 5), 'client'))
        controller.apply(event('in', 1580, struct.pack('>iB', 5, 0)))
        self.assertIsNotNone(controller.accepted_global_send_mono)
        self.assertAlmostEqual(controller.accepted_global_send_mono,
                               manual_at, delta=0.02)
        self.assertGreater(controller.orders[5]['cooldown_until'],
                           time.time() + 59.9)

        group = validate_group({
            'name': 'test', 'activation': 'toggle', 'burst_center_ms': 801,
            'actions': [{'type': 'order', 'id': 6}],
        })
        sends = []

        def send(_path, payload):
            ident = int.from_bytes(bytes.fromhex(payload['messages'][0]['hex']), 'big')
            sends.append(time.monotonic())
            controller.apply(event('out', 1579, struct.pack('>i', ident), 'group'))
            controller.apply(event('in', 1580, struct.pack('>iB', ident, 0)))
            return {'ok': True}

        controller._run_response_driven(group, send)
        self.assertGreaterEqual(sends[0] - manual_at, 0.800)
        self.assertLess(sends[0] - manual_at, 0.825)

    def test_manual_same_order_during_automatic_attempt_counts_as_success(self):
        _keeper, controller = self.make_controller()
        group = validate_group({
            'name': 'test', 'activation': 'toggle', 'burst_center_ms': 801,
            'actions': [{'type': 'order', 'id': 5},
                        {'type': 'order', 'id': 6}],
        })
        sends = []
        manual_at = None

        def send(_path, payload):
            nonlocal manual_at
            ident = int.from_bytes(bytes.fromhex(payload['messages'][0]['hex']), 'big')
            sends.append((ident, time.monotonic()))
            controller.apply(event('out', 1579, struct.pack('>i', ident), 'group'))
            if ident == 5:
                manual_at = time.monotonic()
                controller.apply(event('out', 1579, struct.pack('>i', ident), 'client'))
            controller.apply(event('in', 1580, struct.pack('>iB', ident, 0)))
            return {'ok': True}

        controller._run_response_driven(group, send)
        self.assertEqual([ident for ident, _ in sends], [5, 6])
        self.assertIsNotNone(manual_at)
        self.assertAlmostEqual(controller.accepted_send_by_key[('order', 5)],
                               manual_at, delta=0.02)
        self.assertGreaterEqual(sends[1][1] - manual_at, 0.800)
        self.assertLess(sends[1][1] - manual_at, 0.825)


if __name__ == '__main__':
    unittest.main()
