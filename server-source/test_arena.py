import asyncio
import struct
import time
import unittest
from types import SimpleNamespace

from arena import Arena
from arena_series import new_arena_profile
from server import GameSession, make_game_frame, take_frame


class Sink:
    def __init__(self):
        self.sent = []

    def write(self, data):
        pending = bytearray(data)
        while frame := take_frame(pending):
            self.sent.append((int.from_bytes(frame[13:15], 'big'), bytes(frame[15:])))

    async def drain(self):
        await asyncio.sleep(0)


def hit(uid, target=7):
    return 1025, struct.pack('>IIBhBiB', uid, target, 0, 0, 2, 95, 0)


def effect_on(uid, effect):
    return 1081, struct.pack('>IIh', uid, effect, 0)


def effect_off(uid, effect):
    return 1082, struct.pack('>IB', uid, effect)


def entity(uid, human):
    return 1012, struct.pack('>IHHBiiHhBiibHhhh', uid, 0, 1, 0, 100, 100, 0, 0,
                             int(human), 0, 0, 0, 0, 1, 50, 50)


class TestArena(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.s = GameSession(SimpleNamespace(), 'demo', None, Sink())
        self.s.uid = 7
        self.s.player_hp = 100
        self.s.in_harbor = False
        self.s.last_forwarded_seq = 0
        self.s.up_writer = Sink()
        self.out = self.s.up_writer.sent
        self.a = self.s.arena

    async def test_only_first_player(self):
        data = dict(enabled=True, revision=1, kind='order', id=5)
        self.a.configure(data)
        await self.a.react_locked(self.s, [entity(22, False), hit(22), hit(7), hit(99), hit(8,9)], 1)
        self.assertFalse(self.out)
        await self.a.react_locked(self.s, [entity(42, True), hit(42), hit(42)], 2)
        self.assertFalse(self.a.configure(data)['enabled'])
        await self.a.react_locked(self.s, [hit(42)], 15)
        self.assertEqual(self.out, [(1579, struct.pack('>i', 5))])
        self.a.configure(dict(data, revision=2))
        await self.a.react_locked(self.s, [hit(42)], 16)
        self.assertEqual(len(self.out), 2)

    async def test_selection_and_repeat(self):
        self.s.selected = 55
        self.a.configure(dict(enabled=True, revision=1, kind='item', id=7,
                              single=False, players_only=False))
        base = time.monotonic()
        gateway_now = [base]
        self.s.command_gateway.monotonic_clock = lambda: gateway_now[0]
        for offset in (0, 2, 6, 11):
            now = gateway_now[0] = base + offset
            await self.a.react_locked(self.s, [hit(88), hit(99)], now)
        self.assertEqual(self.out, [(1019, struct.pack('>i',88)), (1130,b'\0\x07'),
                                    (1019,struct.pack('>i',55))]*2)
        self.assertEqual(self.s.selected, 55)

    async def test_batch_and_harbor(self):
        s = self.s
        s.up_reader = asyncio.StreamReader()
        s.upstream_confirmed = True
        self.a.configure(dict(enabled=True,revision=1,kind='order',id=3))
        for n,(k,b) in enumerate((entity(18,True),hit(18),hit(18))):
            s.up_reader.feed_data(make_game_frame(n, k, b))
        s.up_reader.feed_eof()
        await s._game_to_client()
        self.assertEqual(self.out, [(1019,struct.pack('>i',18)),(1579,struct.pack('>i',3)),
                                    (1019,struct.pack('>i',-1))])
        self.a.configure(dict(enabled=True,revision=2,kind='order',id=3))
        s.in_harbor = True
        await self.a.react_locked(s,[hit(18)],time.monotonic())
        self.assertEqual(len(self.out), 3)

    async def test_plain_item_no_selection_no_retry(self):
        self.s.selected = 55
        self.a.configure(dict(enabled=True, revision=1, kind='item', id=2,
                              single=False, players_only=False))
        now = time.monotonic()
        await self.a.react_locked(self.s, [hit(99)], now)
        await self.a.react_locked(self.s, [(1131, struct.pack('>hB', 2, 0))], now+.05)
        self.assertEqual(self.a.result, 'completed')
        await self.a.react_locked(self.s, [hit(99)], now+1)
        self.assertEqual(self.out, [(1130, b'\x00\x02')])
        await self.a.react_locked(self.s, [hit(99)], now+7)
        self.assertEqual(len(self.out), 2)

    async def test_counter_survives_skipped_only_step(self):
        self.s.selected = 55
        self.s.automation = SimpleNamespace(
            groups=SimpleNamespace(inventory={46: {'qty': 0}}, orders={}),
            observe=lambda *_args, **_kwargs: None)
        profile = new_arena_profile()
        profile.update(counter=True, steps=profile['steps'][:1])
        self.a.configure(dict(enabled=True, revision=1, kind='item', id=46,
                              players_only=False, series_profile=profile))
        await self.a.react_locked(self.s, [hit(99)], time.monotonic())
        self.assertEqual(self.out, [
            (1019, struct.pack('>i', 99)), (1023, b''),
            (1019, struct.pack('>i', 55))])

    def test_series_accepts_sixty_second_first_delay(self):
        profile = new_arena_profile()
        profile['steps'][0]['delay_ms'] = 60000
        state = self.a.configure(dict(
            enabled=True, revision=1, kind='item', id=46,
            series_profile=profile))
        self.assertTrue(state['enabled'])

    async def test_order_refusal_does_not_repeat(self):
        self.a.configure(dict(enabled=True,revision=1,kind='order',id=5,players_only=False))
        now = time.monotonic()
        await self.a.react_locked(self.s, [hit(99)], now)
        await self.a.react_locked(self.s, [(1580, struct.pack('>iB',5,17))],now+.05)
        await self.a.react_locked(self.s, [hit(99)],now+8)
        self.assertEqual(self.a.result, 'completed')
        self.assertFalse(self.a.enabled)
        self.assertEqual(len(self.out), 1)

    async def test_targeted_order_success_finishes_without_timeout_retry(self):
        profile = new_arena_profile()
        profile['steps'] = [dict(profile['steps'][0], kind='order', id=1)]
        self.a.configure(dict(enabled=True, revision=1, kind='order', id=1,
                              players_only=False, series_profile=profile))
        now = time.monotonic()
        await self.a.react_locked(self.s, [hit(99)], now)
        self.assertEqual(sum(kind == 1579 for kind, _body in self.out), 1)
        await self.a.react_locked(
            self.s, [(1580, struct.pack('>iB', 1, 0))], now + .01)
        self.assertEqual(self.a.result, 'completed')
        await self.a.react_locked(self.s, [], now + .6)
        self.assertEqual(sum(kind == 1579 for kind, _body in self.out), 1)

    async def test_actual_gateway_write_time_anchors_step_and_counter(self):
        profile = new_arena_profile()
        profile.update(counter=True, steps=profile['steps'][:1])
        now = time.monotonic()
        actual_write = now + .075
        self.s.command_gateway.monotonic_clock = lambda: actual_write
        self.a.configure(dict(enabled=True, revision=1, kind='item', id=46,
                              players_only=False, series_profile=profile))
        await self.a.react_locked(self.s, [hit(99)], now)
        self.assertAlmostEqual(self.a.runner.sent, actual_write * 1000)
        self.assertAlmostEqual(
            self.a.runner.deadline,
            actual_write * 1000 + profile['result_timeout_ms'])
        self.assertAlmostEqual(self.a.runner.shot['at'], actual_write * 1000)
        self.a.close()

    async def test_unknown_inventory_acceptance_does_not_repeat_item(self):
        groups = SimpleNamespace(inventory={}, orders={}, item_global_until=0,
                                 server_global_until=0)
        self.s.automation = SimpleNamespace(groups=groups,
                                            observe=lambda *args, **kwargs: None)
        profile = new_arena_profile()
        profile['steps'] = profile['steps'][:1]
        self.a.configure(dict(enabled=True, revision=1, kind='item', id=46,
                              players_only=False, series_profile=profile))
        now = time.monotonic()
        await self.a.react_locked(self.s, [hit(99)], now)
        await self.a.react_locked(
            self.s, [(1133, struct.pack('>hi', 46, 9))], now + .01)
        await self.a.react_locked(self.s, [], now + .6)
        self.assertEqual(self.a.result, 'completed')
        self.assertEqual(
            sum(row == (1130, struct.pack('>h', 46)) for row in self.out), 1)

    async def test_arena_position_keeps_endpoint_until_remove_or_map_reset(self):
        profile = new_arena_profile()
        profile['steps'] = [dict(profile['steps'][3], delay_ms=0)]
        now = time.monotonic()
        ended = now - 10
        self.a.routes = {
            7: (ended, 1, [(0, 0, 0), (100, 0, 100)]),
            42: (ended, 1, [(0, 50, 0), (100, 50, 100)]),
        }
        self.a.players.add(42)
        self.a.configure(dict(enabled=True, revision=1, kind='item', id=119,
                              players_only=False, series_profile=profile))
        await self.a.react_locked(self.s, [hit(42)], now)
        self.assertIn((1130, struct.pack('>h', 119)), self.out)
        self.a.close()

        self.a._movement(self.s, 1031, struct.pack('>I', 42), now)
        self.assertIsNone(self.a._distance(self.s, 42, now))
        self.a.routes[42] = (now, 0, [(100, 50, 0)])
        self.a._movement(self.s, 1010, b'', now)
        self.assertFalse(self.a.routes)

    async def test_shield_one_immediate_retry_only_on_refusal(self):
        self.s.automation = SimpleNamespace(groups=SimpleNamespace(inventory={46:{'qty':438}}),
                                            observe=lambda *args,**kw:None)
        data=dict(enabled=True,revision=1,kind='item',id=46,players_only=False,retries=1)
        self.a.configure(data)
        now=time.monotonic()
        refusal=(1131,struct.pack('>hB',46,0))
        success=(1133,struct.pack('>hi',46,437))
        await self.a.react_locked(self.s,[hit(99)],now)
        await self.a.react_locked(self.s,[hit(99),(1131,struct.pack('>hB',7,0))],now+.001)
        self.assertEqual(len(self.out),1)
        await self.a.react_locked(self.s,[refusal,refusal],now+.002)
        self.assertEqual(len(self.out),2)
        self.assertEqual(self.out[0],self.out[1])
        await self.a.react_locked(self.s,[refusal],now+.004)
        self.assertEqual((self.a.result,self.a.reason,self.a.enabled),('completed',0,False))
        self.assertEqual(len(self.out),2)
        self.a.configure(dict(data,revision=2))
        await self.a.react_locked(self.s,[hit(99)],now+.005)
        await self.a.react_locked(self.s,[success,refusal],now+.006)
        self.assertEqual(len(self.out),3)
        self.assertEqual((self.a.result,self.a.enabled),('completed',False))

    async def test_delay_cancel_harbor_and_silence(self):
        data=dict(enabled=True,revision=1,kind='order',id=5,players_only=False,retries=2,delay_ms=15)
        self.a.configure(data)
        await self.a.react_locked(self.s,[hit(99)],time.monotonic())
        self.assertEqual(self.a.result,'waiting')
        self.a.configure(dict(data,revision=2,enabled=False))
        await asyncio.sleep(.035)
        self.assertFalse(self.out)
        self.a.configure(dict(data,revision=3))
        await self.a.react_locked(self.s,[hit(99)],time.monotonic())
        await self.a.react_locked(self.s,[(1107,b'')],time.monotonic())
        await asyncio.sleep(.035)
        self.assertFalse(self.out)
        self.a.configure(dict(data,revision=4))
        await self.a.react_locked(self.s,[hit(99),hit(98)],time.monotonic())
        self.assertFalse(self.out)
        await asyncio.sleep(.045)
        self.assertEqual(len(self.out),1)
        future=time.monotonic()+4
        await self.a.react_locked(self.s,[],future)
        await self.a.react_locked(self.s,[],future+.5)
        await self.a.react_locked(self.s,[],future+1)
        self.assertEqual(self.a.result,'completed')
        self.assertFalse(self.a.enabled)
        self.assertEqual(len(self.out),3)

    async def test_order_retries_no_delay_and_no_retry_on_accept(self):
        self.a.configure(dict(enabled=True,revision=1,kind='order',id=5,players_only=False,retries=2))
        now=time.monotonic()
        await self.a.react_locked(self.s,[hit(99)],now)
        for i,reason in enumerate((17,17,0,17),1):
            await self.a.react_locked(self.s,[(1580,struct.pack('>iB',5,reason))],now+i*.001)
            self.assertEqual(len(self.out),min(i+1,3))
        self.assertEqual(self.a.result,'completed')
        self.assertFalse(self.a.enabled)

    async def test_parallel_use_still_retries_an_explicit_refusal(self):
        self.a.configure(dict(enabled=True,revision=1,kind='item',id=46,players_only=False,retries=1))
        now=time.monotonic()
        await self.a.react_locked(self.s,[hit(99)],now)
        await self.s._inject_locked([(1130,struct.pack('>h',46))],'group')
        await self.a.react_locked(self.s,[(1131,struct.pack('>hB',46,0))],now+.001)
        self.assertEqual(len(self.out),3)
        self.assertEqual(self.a.result,'series_sent')

    def test_bad_action(self):
        with self.assertRaises(ValueError):
            self.a.configure(dict(enabled=True,revision=1,kind='item',id=99999))
        self.assertFalse(self.a.enabled)

    def series_config(self, **changes):
        profile = new_arena_profile()
        profile.update(changes)
        return dict(enabled=True, revision=1, kind='item', id=46,
                    players_only=False, series_profile=profile)

    def stun_case(self, **changes):
        self.addCleanup(self.a.close)
        self.s.selected = 42
        self.a.configure(self.series_config(**changes))
        base = time.monotonic()
        clock = [base]
        self.s.command_gateway.monotonic_clock = lambda: clock[0]

        async def batch(ms, *records):
            clock[0] = base + ms / 1000
            await self.a.react_locked(self.s, records, clock[0])

        return batch

    async def test_stun_before_enable_gates_unguarded_shield_and_counter(self):
        self.a.observe([effect_on(7, 7)], self.s, time.monotonic())
        batch = self.stun_case(counter=True, reserve=True)
        await batch(0, hit(42), effect_on(42, 1))
        await batch(10, effect_on(7, 53), effect_off(7, 7))
        await batch(5000, effect_off(42, 53), hit(88))
        self.assertTrue(self.a.status()['waiting_stun'])
        self.assertFalse(self.a.status()['waiting_protection'])
        self.assertIsNone(self.a.timer)
        self.assertFalse(self.a.reserved())
        self.assertEqual(self.a.runner.tries, 0)
        self.assertFalse(self.out)
        await batch(5001, effect_off(7, 53))
        self.assertEqual(self.out, [(1130, struct.pack('>h', 46)), (1023, b'')])
        self.assertEqual(self.a.runner.target, 42)
        self.assertFalse(self.a.status()['waiting_stun'])

    async def test_own_stun_and_guarded_target_release_in_either_order(self):
        rocket = dict(new_arena_profile()['steps'][1], delay_ms=0)
        for order in ((7, 42), (42, 7)):
            with self.subTest(order=order):
                self.out.clear()
                self.a = self.s.arena = Arena()
                batch = self.stun_case(steps=[rocket])
                await batch(0, hit(42), effect_on(42, 1), effect_on(7, 7))
                self.assertTrue(self.a.status()['waiting_protection'])
                self.assertTrue(self.a.status()['waiting_stun'])
                await batch(500, effect_off(order[0], 7 if order[0] == 7 else 1))
                self.assertFalse(self.out)
                self.assertIsNone(self.a.timer)
                await batch(800, effect_off(order[1], 7 if order[1] == 7 else 1))
                await batch(801, effect_off(7, 7))
                self.assertEqual(self.out, [(1130, struct.pack('>h', 59))])
                self.a.close()

    async def test_disabled_target_guard_never_disables_own_stun(self):
        rocket = dict(new_arena_profile()['steps'][1], delay_ms=0, guard=False)
        batch = self.stun_case(steps=[rocket])
        await batch(0, hit(42), effect_on(42, 1), effect_on(7, 53))
        self.assertFalse(self.out)
        await batch(1, effect_off(7, 53), effect_on(42, 7), effect_on(7, 1))
        self.assertEqual(self.out, [(1130, struct.pack('>h', 59))])

    async def test_stun_refusal_before_effect_holds_rocket_and_preserves_retry_limit(self):
        rocket = dict(new_arena_profile()['steps'][1], delay_ms=0)
        batch = self.stun_case(steps=[rocket], step_retries=1)
        refused = (1131, struct.pack('>hB', 59, 15))
        await batch(0, hit(42))
        await batch(12, refused)
        self.assertTrue(self.a.runner.stunned)
        self.assertIsNotNone(self.a.timer)
        await batch(14, effect_on(7, 7))
        await batch(1200, effect_on(42, 6))
        await batch(1500, effect_off(7, 7))
        self.assertEqual(self.a.runner.tries, 1)
        self.assertEqual(len(self.out), 1)
        await batch(1501, effect_off(42, 6))
        self.assertEqual(self.out, [(1130, struct.pack('>h', 59))] * 2)
        await batch(1510, refused)
        await batch(2000, effect_off(7, 7))
        self.assertEqual(len(self.out), 2)
        self.assertIsNone(self.a.runner.target)

    async def test_stun_refusal_alone_has_bounded_wait(self):
        batch = self.stun_case(step_retries=1)
        await batch(0, hit(42))
        await batch(5, (1131, struct.pack('>hB', 46, 15)))
        await batch(504)
        self.assertEqual(len(self.out), 1)
        await batch(506)
        self.assertEqual(len(self.out), 2)

    async def test_delayed_refusal_after_release_does_not_restore_stun(self):
        batch = self.stun_case(step_retries=1)
        await batch(0, hit(42))
        await batch(1, effect_on(7, 7))
        await batch(2, effect_off(7, 7))
        await batch(3, (1131, struct.pack('>hB', 46, 15)))
        self.assertEqual(len(self.out), 2)

    async def test_counter_refusal_in_same_batch_as_stun_does_not_send_early(self):
        batch = self.stun_case(counter=True, steps=new_arena_profile()['steps'][:1])
        await batch(0, hit(42))
        await batch(10, (1024, bytes([16])), (1024, bytes([16])),
                    (1133, struct.pack('>hi', 46, 8)), effect_on(7, 7))
        await batch(2500)
        self.assertEqual(len(self.out), 2)
        self.assertIsNone(self.a.runner.shot)
        self.assertIsNone(self.a.timer)
        await batch(2501, effect_off(7, 7))
        self.assertEqual(self.out[2:], [(1023, b'')])
        self.assertEqual(self.a.runner.shot['attempt'], 2)
        await batch(2502, hit(7, 42))
        self.assertIsNone(self.a.runner.target)

    async def test_late_success_after_stunned_timeout_prevents_duplicate(self):
        batch = self.stun_case(counter=True)
        await batch(0, hit(42))
        await batch(10, effect_on(7, 7))
        await batch(501)
        self.assertIsNotNone(self.a.last_timeout)
        self.assertIsNone(self.a.timer)
        await batch(600, hit(7, 42), (1133, struct.pack('>hi', 46, 8)))
        await batch(700, effect_off(7, 7))
        await batch(800)
        self.assertEqual(len(self.out), 2)
        await batch(802)
        self.assertEqual(self.out[2:], [(1130, struct.pack('>h', 59))])

    async def test_live_edit_does_not_cancel_or_repeat_sent_step(self):
        batch = self.stun_case()
        await batch(0, hit(42))
        old = self.a.timer
        data = dict(self.series_config(gap_ms=950), revision=2, single=False)
        self.a.configure(data, session=self.s)
        self.assertTrue(old.cancelled())
        self.assertIsNotNone(self.a.timer)
        await batch(20, (1133, struct.pack('>hi', 46, 9)))
        await batch(940)
        self.assertEqual(len(self.out), 1)
        await batch(951)
        self.assertEqual(self.out[-1], (1130, struct.pack('>h', 59)))
        self.assertEqual(len(self.out), 2)
        data = dict(data, revision=3, series_profile=new_arena_profile())
        data['series_profile']['steps'] = data['series_profile']['steps'][:1]
        self.assertTrue(self.a.configure(data, session=self.s)['next_sequence_pending'])
        self.assertEqual(self.a.runner.current[:2], ('item', 59))
        self.a._finish(self.s, 'cancelled')
        self.assertEqual(len(self.a.runner.rows), 1)

    async def test_unrelated_data_preserves_existing_deadline_timer(self):
        batch = self.stun_case()
        await batch(0, hit(42))
        timer = self.a.timer
        self.assertIsNotNone(timer)
        await batch(30, effect_on(89, 7))
        self.assertIs(self.a.timer, timer)
        self.assertFalse(timer.cancelled())

    async def test_order_timeout_during_stun_retries_on_release_only(self):
        order = dict(new_arena_profile()['steps'][0], kind='order', id=5)
        batch = self.stun_case(steps=[order], step_retries=1)
        await batch(0, hit(42))
        await batch(30, effect_on(7, 7))
        await batch(501)
        await batch(800)
        self.assertIsNone(self.a.timer)
        self.assertEqual(len(self.out), 1)
        await batch(900, effect_off(7, 7))
        self.assertEqual(self.out, [(1579, struct.pack('>i', 5))] * 2)

    async def test_both_timeouts_release_in_same_turn_without_repeated_timeouts(self):
        events = []
        self.s.relay = SimpleNamespace(event=lambda name, **fields: events.append(name))
        batch = self.stun_case(counter=True, step_retries=1)
        await batch(0, hit(42))
        await batch(1, effect_on(7, 53))
        for ms in (501, 1300, 1700):
            await batch(ms)
            self.assertIsNone(self.a.timer)
            self.assertEqual(len(self.out), 2)
        await batch(1701, effect_off(7, 53))
        self.assertEqual(events.count('arena_series_timeout'), 1)
        self.assertEqual(events.count('arena_series_counter_timeout'), 1)
        self.assertCountEqual(self.out[2:], self.out[:2])
        self.assertEqual(self.a.runner.tries, 2)
        self.assertEqual(self.a.runner.shot['attempt'], 2)

    async def test_own_stun_does_not_restart_the_shared_window(self):
        batch = self.stun_case()
        await batch(0, hit(42))
        await batch(25, (1133, struct.pack('>hi', 46, 8)), effect_on(7, 7))
        await batch(400, effect_off(7, 7))
        await batch(800)
        self.assertEqual(len(self.out), 1)
        self.assertAlmostEqual(self.a.runner.wake_at, self.a.runner.sent + 801)
        await batch(801.01)
        self.assertEqual(self.out[1:], [(1130, struct.pack('>h', 59))])

    async def test_refusal_during_stun_defers_next_step_after_retry_limit(self):
        batch = self.stun_case(step_retries=0)
        await batch(0, hit(42))
        await batch(10, (1131, struct.pack('>hB', 46, 0)), effect_on(7, 7))
        await batch(900)
        self.assertEqual(len(self.out), 1)
        self.assertIsNone(self.a.timer)
        await batch(901, effect_off(7, 7))
        self.assertEqual(self.out[1:], [(1130, struct.pack('>h', 59))])

    async def test_real_timer_resumes_when_only_refusal_is_observed(self):
        self.addCleanup(self.a.close)
        self.a.configure(self.series_config(result_timeout_ms=50, step_retries=1))
        await self.a.react_locked(self.s, [hit(42)], time.monotonic())
        await self.a.react_locked(self.s, [(1131, struct.pack('>hB', 46, 15))],
                                  time.monotonic())
        self.assertEqual(len(self.out), 1)
        async def resumed():
            while len(self.out) < 2:
                await asyncio.sleep(.005)
        await asyncio.wait_for(resumed(), 1)
        self.assertEqual(self.out, [(1130, struct.pack('>h', 46))] * 2)

    async def test_stun_wait_cancelled_on_departure(self):
        batch = self.stun_case(counter=True)
        await batch(0, hit(42), effect_on(7, 7))
        await batch(1, (1107, b''))
        await batch(2, effect_off(7, 7))
        self.assertFalse(self.out)
        self.assertFalse(self.a.status()['waiting_stun'])
        self.assertIsNone(self.a.timer)

    async def test_series_timeline_uses_confirmed_hits(self):
        groups = SimpleNamespace(inventory={46:{'qty':10},59:{'qty':20},82:{'qty':30}},
                                 item_global_until=0,server_global_until=0)
        self.s.automation = SimpleNamespace(groups=groups,observe=lambda *a,**k:None)
        self.a.configure(self.series_config())
        t=time.monotonic()
        gateway_now = [t]
        self.s.command_gateway.monotonic_clock = lambda: gateway_now[0]
        await self.a.react_locked(self.s,[hit(42)],t)
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',46)))
        await self.a.react_locked(self.s,[(1133,struct.pack('>hi',46,9))],t+.01)
        await self.a.react_locked(self.s,[],t+.799)
        self.assertEqual(len(self.out),1)
        gateway_now[0] = t+.802
        await self.a.react_locked(self.s,[],t+.802)
        self.assertIn((1130,struct.pack('>h',59)),self.out)
        groups.inventory[59]['qty']=19
        await self.a.react_locked(self.s,[(1133,struct.pack('>hi',59,19))],t+.805)
        outgoing=(1025,struct.pack('>IIBhBiB',7,42,0,59,2,100,0))
        await self.a.react_locked(self.s,[outgoing],t+.81)
        before=sum(1 for row in self.out if row==(1130,struct.pack('>h',82)))
        await self.a.react_locked(self.s,[],t+3.799)
        self.assertEqual(sum(1 for row in self.out if row==(1130,struct.pack('>h',82))),before)
        gateway_now[0] = t+3.804
        await self.a.react_locked(self.s,[],t+3.804)
        self.assertIn((1130,struct.pack('>h',82)),self.out)

    async def test_series_skips_opening_at_existing_global_gate(self):
        t=time.monotonic()
        groups = SimpleNamespace(
            inventory={46:{'qty':10},59:{'qty':20}},
            item_global_until=0, server_global_until=0,
            item_accepted_mono=t-.7, accepted_global_send_mono=None)
        self.s.automation = SimpleNamespace(groups=groups,observe=lambda *a,**k:None)
        self.a.configure(self.series_config())
        await self.a.react_locked(self.s,[hit(42)],t)
        self.assertNotIn((1130,struct.pack('>h',46)),self.out)
        await self.a.react_locked(self.s,[],t+.099)
        self.assertFalse(self.out)
        # Derive the exact boundary from the recorded send. At some system
        # uptimes t + .101 is one float step earlier than (t - .7) + .801.
        await self.a.react_locked(self.s,[],groups.item_accepted_mono + .801)
        self.assertIn((1130,struct.pack('>h',59)),self.out)

    async def test_series_missing_opening_adds_no_new_gate(self):
        groups = SimpleNamespace(
            inventory={46:{'qty':0},59:{'qty':20}},
            item_global_until=0, server_global_until=0,
            item_accepted_mono=None, accepted_global_send_mono=None)
        self.s.automation = SimpleNamespace(groups=groups,observe=lambda *a,**k:None)
        self.a.configure(self.series_config())
        t=time.monotonic()
        await self.a.react_locked(self.s,[hit(42)],t)
        self.assertIn((1130,struct.pack('>h',59)),self.out)

    async def test_series_missing_opening_uses_remaining_global_gate(self):
        t=time.monotonic()
        groups = SimpleNamespace(
            inventory={46:{'qty':0},59:{'qty':20}},
            item_global_until=0, server_global_until=0,
            item_accepted_mono=t-.4, accepted_global_send_mono=None)
        self.s.automation = SimpleNamespace(groups=groups,observe=lambda *a,**k:None)
        self.a.configure(self.series_config())
        await self.a.react_locked(self.s,[hit(42)],t)
        self.assertFalse(self.out)
        await self.a.react_locked(self.s,[],t+.399)
        self.assertFalse(self.out)
        await self.a.react_locked(self.s,[],groups.item_accepted_mono + .801)
        self.assertIn((1130,struct.pack('>h',59)),self.out)

    async def test_series_refusal_retries_same_step_immediately(self):
        groups = SimpleNamespace(inventory={46:{'qty':10},59:{'qty':20}},
                                 item_global_until=0,server_global_until=0)
        self.s.automation = SimpleNamespace(groups=groups,observe=lambda *a,**k:None)
        self.a.configure(self.series_config())
        t=time.monotonic()
        await self.a.react_locked(self.s,[hit(42)],t)
        await self.a.react_locked(self.s,[(1133,struct.pack('>hi',46,9))],t+.01)
        await self.a.react_locked(self.s,[],t+.802)
        await self.a.react_locked(self.s,[(1131,struct.pack('>hB',59,0))],t+.81)
        self.assertEqual(sum(1 for row in self.out if row==(1130,struct.pack('>h',59))),2)
        miss=(1025,struct.pack('>IIBhBiB',7,42,0,59,2,100,2))
        await self.a.react_locked(self.s,[miss],t+.82)
        self.assertEqual(self.a.runner.current[:2],('item',82))

    async def test_series_waits_for_both_target_protections(self):
        groups = SimpleNamespace(inventory={46:{'qty':10},59:{'qty':20}},
                                 item_global_until=0,server_global_until=0)
        self.s.automation = SimpleNamespace(groups=groups,observe=lambda *a,**k:None)
        self.a.configure(self.series_config())
        t=time.monotonic()
        await self.a.react_locked(self.s,[hit(42)],t)
        await self.a.react_locked(self.s,[(1133,struct.pack('>hi',46,9)),
                                          (1081,struct.pack('>IIh',42,1,0)),
                                          (1081,struct.pack('>IIh',42,6,0))],t+.01)
        await self.a.react_locked(self.s,[],t+.8)
        self.assertEqual(len(self.out),1)
        await self.a.react_locked(self.s,[(1082,struct.pack('>IB',42,1))],t+1.2)
        self.assertEqual(len(self.out),1)
        await self.a.react_locked(self.s,[(1082,struct.pack('>IB',42,6))],t+1.3)
        self.assertIn((1130,struct.pack('>h',59)),self.out)

    async def test_series_reservation_blocks_other_automation(self):
        groups = SimpleNamespace(inventory={46:{'qty':10}},
                                 item_global_until=0,server_global_until=0)
        self.s.automation = SimpleNamespace(groups=groups,observe=lambda *a,**k:None)
        relay = SimpleNamespace(event=lambda *a,**k:None)
        self.s.relay = relay
        self.a.configure(self.series_config(reserve=True))
        t=time.monotonic()
        await self.a.react_locked(self.s,[hit(42)],t)
        await self.a.react_locked(self.s,[(1133,struct.pack('>hi',46,9))],t+.01)
        result=await self.s._inject_locked([(1130,struct.pack('>h',2))],'group')
        self.assertFalse(result['ok'])
        self.assertEqual(len(self.out),1)
