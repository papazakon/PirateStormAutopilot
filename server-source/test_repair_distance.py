import struct
import time
import unittest
from types import SimpleNamespace

from auto_repair import AutoRepair
from repair_distance import RepairDistance
from server_events import update_world
from server_runtime import ServerAutomation


def move(uid, *points, duration=0):
    return (struct.pack('>IH', uid, len(points)) +
            b''.join(struct.pack('>Hhh', 1016, *p) for p in points) +
            struct.pack('>I', duration))


class DistanceTests(unittest.TestCase):
    def setUp(self):
        self.a = AutoRepair()
        self.a.set_manual_quiet_delay(0)
        self.p = self.a.distance_policy = RepairDistance()
        self.p.movement(7, 1015, move(7, (0, 0)), 10)
        self.a.record_health(100, 10)
        self.a.record_health(90, 10, 8)

    def send(self, t):
        return self.a.next_message({'player': {'hp': self.a.last_hp, 'max_hp': 100}},
                                   True, True, True, now=t)

    def test_overlap_and_repeated_combat(self):
        a = self.a
        a.distance_policy = None
        a.retry_interval_ms = 253
        a.shot_delay = 0
        a.set_manual_quiet_delay(1.300)
        a.observe(dict(dir='out', id=1023), now=10.5)
        self.assertAlmostEqual(a.next_deadline(90, 100), 11.300)
        a.record_health(80, 11.2)
        self.assertAlmostEqual(a.next_deadline(80, 100), 12.5)
        a.shot_delay = .300
        a.observe(dict(dir='out', id=1023), now=12.4)
        a.observe(dict(dir='out', id=1023), now=12.6)
        self.assertIsNone(self.send(12.899))
        self.assertEqual(self.send(12.901), 1070)
        a.observe(dict(dir='in', id=1073, detail='05'), now=13)
        a.record_health(70, 13.1)
        a.observe(dict(dir='out', id=1023), now=13.2)
        self.assertAlmostEqual(a.next_deadline(70, 100), 12.901 + 6 * .253)
        self.assertIsNone(self.send(14.418))
        self.assertEqual(self.send(14.420), 1070)

    def test_fixed_slots(self):
        for reply, slot in ((50, 253), (300, 506), (600, 759), (1550, 1771)):
            self.a.reset()
            self.a.distance_policy = None
            self.a.retry_interval_ms = 253
            self.a.set_network_rtt(.020)
            self.a.set_manual_quiet_delay(1.050)
            self.a.record_health(100, 9)
            self.a.record_health(90, 10)
            self.assertIsNone(self.send(11.049))
            self.assertEqual(self.send(11.050), 1070)
            t = 11.055
            self.a.observe(dict(dir='out', id=1070), now=t)
            self.assertAlmostEqual(
                self.a.next_deadline(90, 100),
                t + self.a.response_timeout)
            self.assertIsNone(self.send(t + reply/1000))
            self.a.observe(dict(dir='in', id=1073, detail='05'), now=t + reply/1000)
            self.assertAlmostEqual(self.a.next_deadline(90, 100), t + slot/1000)
            self.assertIsNone(self.send(t + slot/1000 - .001))
            self.assertEqual(self.send(t + slot/1000), 1070)
            self.a.observe(dict(dir='in', id=1072), now=t + slot/1000 + .01)
            self.assertEqual(self.send(t + 10), 1071)

    def test_fixed_silence_and_hp(self):
        self.a.distance_policy = None
        self.a.retry_interval_ms = 253
        self.assertEqual(self.send(10), 1070)
        for t in (10.253, 10.506, 20):
            self.assertIsNone(self.send(t))
        self.a.record_health(95, 21)
        self.assertEqual(self.send(30), 1070)
        self.a.observe(dict(dir='in', id=1072), now=30.01)
        self.a.record_health(96, 30.1)
        self.assertTrue(self.a.active)

    def test_rejection_timer_from_send(self):
        self.p.settings = (1300, 1300, 800)
        self.p.retry_interval_ms = 253
        self.assertEqual(self.send(11.300), 1070)
        self.a.observe(dict(dir='out', id=1070), now=11.305)
        self.a.observe(dict(dir='in', id=1073, detail='05'), now=11.390)
        self.assertIsNone(self.send(11.557))
        self.assertEqual(self.send(11.5581), 1070)
        self.assertIsNone(self.send(11.82))
        self.a.observe(dict(dir='in', id=1073, detail='05'), now=11.87)
        self.assertEqual(self.send(11.87), 1070)
        self.a.observe(dict(dir='in', id=1072), now=11.9)
        self.assertIsNone(self.send(12.3))

    def test_damage_resets_send_interval(self):
        self.p.settings = (1300, 1300, 800)
        self.p.retry_interval_ms = 253
        self.assertEqual(self.send(11.300), 1070)
        self.a.observe(dict(dir='in', id=1073, detail='05'), now=11.39)
        self.a.record_health(80, 11.5, 8)
        self.assertIsNone(self.send(11.56))
        self.assertEqual(self.send(12.801), 1070)

    def test_rejection_timer_from_reply(self):
        self.p.settings = (1330, 1330, 800)
        self.p.retry_after_reject_ms = 250
        self.assertEqual(self.send(11.330), 1070)
        self.a.observe(dict(dir='in', id=1073, detail='05'), now=11.50)
        self.assertIsNone(self.send(11.749))
        self.assertEqual(self.send(11.75), 1070)
        self.a.observe(dict(dir='in', id=1072), now=11.80)
        self.assertIsNone(self.send(12.1))

    def test_new_damage_overrides_retry(self):
        self.p.settings = (1330, 1330, 800)
        self.p.retry_after_reject_ms = 250
        self.assertEqual(self.send(11.331), 1070)
        self.a.observe(dict(dir='in', id=1073, detail='05'), now=11.50)
        self.a.record_health(80, 11.6, 8)
        self.assertIsNone(self.send(11.75))
        self.assertEqual(self.send(12.931), 1070)

    def test_exact_boundary_and_missing(self):
        self.assertIsNone(self.send(11.65))
        self.assertEqual(self.p.last_delay_ms, 2000)
        self.assertEqual(self.send(12), 1070)
        self.p.damage(8, 10)
        self.p.movement(7, 1015, move(8, (480, 640)), 10)
        self.assertEqual(self.p.deadline(11.65), 12)

    def test_turn_and_new_hit(self):
        self.p.movement(7, 1015, move(8, (0, 0), (600, 0), (600, 900), duration=2000), 10)
        self.assertIsNone(self.send(11.649))
        self.assertEqual(self.p.deadline(11.65), 11.65)
        self.a.record_health(80, 11.651, 9)
        self.assertIsNone(self.send(12))
        self.assertIsNone(self.send(13.31))
        self.assertEqual(self.send(13.652), 1070)

    def test_multiple_attackers_and_removal(self):
        self.p.movement(7, 1015, move(8, (801, 0)), 10)
        self.p.movement(7, 1015, move(9, (300, 0)), 10)
        self.p.damage(9, 10.1)
        self.assertIsNone(self.send(11.76))
        self.assertEqual(self.p.last_distance, 300)
        self.p.movement(7, 1014, struct.pack('>I', 8), 11.8)
        self.p.damage(8, 11.8)
        self.assertEqual(self.p.deadline(13.5), 13.8)

    def test_far_manual_and_harbor(self):
        self.p.movement(7, 1015, move(8, (801, 0)), 10)
        self.assertEqual(self.send(11.65), 1070)
        self.p.movement(7, 1107, b'', 11.8)
        self.assertFalse(self.p.hits)
        self.assertFalse(self.p.routes)
        self.a.distance_policy = None
        self.a.pending = False
        self.a.retry_after = 0
        self.a.record_health(70, 12)
        self.assertEqual(self.send(12), 1070)

    def test_stale_and_invalid(self):
        for data in (b'', move(8, (999, 0))[:-1], move(8, (-1, 0))):
            self.p.movement(7, 1015, data, 10)
            self.assertNotIn(8, self.p.routes)
        self.p.movement(7, 1015, move(8, (999, 0)), 1)
        self.assertIsNone(self.send(11.65))


class Integration(unittest.IsolatedAsyncioTestCase):
    async def test_idle_without_notification(self):
        import asyncio
        sent = []
        async def inject(messages, source):
            sent.extend(messages)
            return {'ok': True}
        s = SimpleNamespace(uid=7, relay=SimpleNamespace(loop=asyncio.get_running_loop(),
            runtime_armed_changed=lambda *args: None), closed=False,
            upstream_lock=asyncio.Lock(), _inject_locked=inject, selected=None,
            last_hp={}, hp_seen={}, player_hp=100, player_max_hp=100)
        a = ServerAutomation(s, None)
        self.addCleanup(a.close)
        await a.configure(dict(repair_enabled=True, repair_delay_ms=0,
                               repair_timings={'retry_interval_ms': 253}))
        await asyncio.sleep(.05)
        self.assertEqual(sent, [])
        s.player_hp = 75
        await asyncio.sleep(.35)
        self.assertEqual([m[0] for m in sent], [1070])
        await asyncio.sleep(.55)
        self.assertEqual(len(sent), 1)

    async def test_real_clock(self):
        import asyncio
        sent = []
        async def inject(messages, source):
            sent.append((time.monotonic(), messages))
            return {'ok': True}
        s = SimpleNamespace(uid=7, relay=SimpleNamespace(loop=asyncio.get_running_loop(),
            runtime_armed_changed=lambda *args: None), closed=False,
            upstream_lock=asyncio.Lock(), _inject_locked=inject, selected=None,
            last_hp={}, hp_seen={}, player_hp=100, player_max_hp=100,
            upstream_rtt_seconds=lambda: .010, finisher_pending=False,
            finisher_unconfirmed=False)
        a = s.automation = ServerAutomation(s, None)
        self.addCleanup(a.close)
        await a.configure({'repair_distance':True,'repair_enabled':True,'repair_delay_ms':0})
        t = time.monotonic()
        update_world(s, [(1015, move(7, (100, 0), (1100, 0), duration=2000)),
                         (1015, move(8, (100, 0))),
                         (1153, struct.pack('>IIB',7,100,0)),
                         (1025, struct.pack('>IIBhBiB',8,7,0,1,2,70,8))], t)
        await asyncio.sleep(1.86)
        self.assertEqual(len(sent), 1)
        self.assertTrue(1.65 <= sent[0][0]-t < 1.85)
        self.assertEqual(sent[0][1][0][0], 1070)
        self.assertEqual(a.status()['repair_damage_delay_ms'], 1650)
        custom = dict(far_ms=1610, near_ms=2000, radius=800)
        policy = a.repair.distance_policy
        a.set_repair(True, 0, distance=True, settings=custom)
        self.assertIs(policy, a.repair.distance_policy)
        self.assertEqual(a.status()['repair_timings'], custom)
        a.set_repair(True, 0, distance=True, settings=dict(custom, retry_interval_ms=253))
        self.assertEqual(a.status()['repair_retry_interval_ms'], 253)
        self.assertIsNone(a.status()['repair_retry_after_reject_ms'])
        self.assertTrue(a.repair.pending)
        policy.damage(8, t+1)
        policy.movement(7, 1015, move(8, (2500, 0)), t+1)
        self.assertAlmostEqual(policy.deadline(t+2.611), t+2.610)
        policy.damage(8, t+2)
        policy.movement(7, 1015, move(8, (1600, 0)), t+2)
        self.assertAlmostEqual(policy.deadline(t+3.611), t+4)
        a.set_repair(False, 0)
        self.assertFalse(a.status()['repair_distance'])
        a.set_repair(True, 1050, settings={'retry_interval_ms': 253})
        self.assertIsNone(a.repair.distance_policy)
        self.assertEqual(a.status()['repair_retry_interval_ms'], 253)
        self.assertEqual(a.status()['repair_delay_ms'], 1050)
