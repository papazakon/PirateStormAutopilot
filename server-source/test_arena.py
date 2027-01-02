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


def priority_step(first, *rest, delay=0):
    return dict(first, delay_ms=delay, alternatives=[
        {key: row[key] for key in ('kind','id','guard','radius')} for row in rest])


def hit(uid, target=7):
    return 1025, struct.pack('>IIBhBiB', uid, target, 0, 0, 2, 95, 0)


def effect_on(uid, effect):
    return 1081, struct.pack('>IIh', uid, effect, 0)


def effect_off(uid, effect):
    return 1082, struct.pack('>IB', uid, effect)


def guild_ship(uid, tag):
    name = 'Корабль'.encode()
    return 1012, (struct.pack('>IHHBiiH',uid,0,1,0,100,100,len(name))+name+
                  struct.pack('>hBiibH',0,1,0,0,0,len(tag))+tag+struct.pack('>hhh',0,50,50))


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

    def dual(self, incoming, outgoing, **fields):
        data = self.series_config(steps=incoming)
        data.update(single=False, trigger_incoming=True, trigger_outgoing=True,
                    outgoing_profile=dict(new_arena_profile(), steps=outgoing, counter=True))
        data.update(fields)
        self.addCleanup(self.a.close)
        self.s.selected = 42
        self.a.configure(data)
        base = time.monotonic()
        clock = [base]
        self.s.command_gateway.monotonic_clock = lambda:clock[0]
        async def batch(ms, *records):
            clock[0] = base + ms / 1000
            await self.a.react_locked(self.s, records, clock[0])
        return data, batch

    async def test_guild_read_while_disabled_and_reset_on_exit(self):
        own = (1004,struct.pack('>BIH',1,656,3)+b'TRV'+bytes(4))
        await self.a.react_locked(self.s,[own,guild_ship(42,b'EFR')],1)
        self.assertEqual(self.a.status()['own_guild'],'TRV')
        self.assertEqual(self.a.ship_guilds[42],'EFR')
        self.a.observe([(1014,struct.pack('>I',42))],self.s,2)
        self.assertNotIn(42,self.a.ship_guilds)
        self.a.observe([guild_ship(43,b'WCB'),(1107,b'')],self.s,3)
        self.assertEqual(self.a.ship_guilds,{})
        self.assertEqual(self.a.own_guild,'TRV')
        self.a.observe([(1004,bytes(11))],self.s,4)
        self.assertEqual(self.a.own_guild,'')

    async def test_excluded_shots_do_not_consume_first_shot_single_or_counter(self):
        shield,eagle,_,_=new_arena_profile()['steps']
        data,batch=self.dual([dict(eagle,delay_ms=0)],[shield],single=True,
                             excluded_guilds=[' [eFr] ','EFR','trv'])
        data['series_profile']['counter']=True
        self.a.configure(dict(data,revision=2))
        await batch(0,guild_ship(42,b'EFR'),guild_ship(40,b'TRV'),hit(42),hit(7,40))
        self.assertEqual(self.out,[])
        self.assertTrue(self.a.enabled)
        self.assertIsNone(self.a.last_hit)
        await batch(1,guild_ship(43,b''),hit(7,43))
        self.assertEqual(self.a.direction,'outgoing')
        self.assertEqual(self.out,[(1130,struct.pack('>h',46))])

    async def test_guild_filter_unknown_and_bad_tag_then_other_player_same_batch(self):
        shield = new_arena_profile()['steps'][0]
        _,batch=self.dual([shield],[shield],excluded_guilds=['TRV'])
        await batch(0,hit(42),guild_ship(42,bytes([255])),hit(42))
        self.assertEqual(self.out,[])
        await batch(1,guild_ship(42,b'TRV'),hit(42),guild_ship(43,b'TRV2'),hit(43))
        self.assertEqual(self.a.source,43)
        self.assertEqual(len(self.out),1)

    async def test_exclude_mid_wait_cancels_both_lists_without_disarming(self):
        shield,eagle,_,_=new_arena_profile()['steps']
        data,batch=self.dual([dict(eagle,delay_ms=0)],[shield],single=True,
                             trigger_waiting=True,
                             waiting_profile=dict(new_arena_profile(),steps=[dict(shield,delay_ms=400)]))
        await batch(0,guild_ship(42,b'TRV'),effect_on(42,1),hit(42))
        self.assertIsNotNone(self.a._wait_run)
        self.a.configure(dict(data,revision=2,excluded_guilds=['[trv]']),session=self.s)
        self.assertIsNone(self.a.timer)
        self.assertIsNone(self.a._wait_run)
        self.assertTrue(self.a.enabled)
        await batch(500,effect_off(42,1),hit(42))
        self.assertFalse(self.out)
        await batch(502,guild_ship(45,b'ABC'),hit(7,45))
        self.assertEqual(self.out,[(1130,struct.pack('>h',46))])

    async def test_tag_changes_while_running_no_stale_retry_or_history(self):
        shield = new_arena_profile()['steps'][0]
        data,batch=self.dual([shield],[shield],excluded_guilds=['TRV'])
        await batch(0,guild_ship(42,b'ABC'),hit(42))
        await batch(25,guild_ship(42,b'TRV'))
        await batch(600)
        self.assertEqual(len(self.out),1)
        self.assertIsNone(self.a.source)
        with self.assertRaises(ValueError):
            self.a.configure(dict(data,revision=2,excluded_guilds=['[]']),session=self.s)
        self.assertEqual(self.a.revision,1)
        await batch(700,hit(42))
        self.assertEqual(len(self.out),1)
        self.a.configure(dict(data,revision=2,excluded_guilds=[]),session=self.s)
        await batch(800,hit(42))
        self.assertEqual(len(self.out),2)

    def emergency_case(self, main=None, emergency=None, **extra):
        shield = new_arena_profile()['steps'][0]
        if main is None:
            main = [shield,dict(shield,id=25,delay_ms=801)]
        if emergency is None:
            emergency = [dict(shield,id=24,opening='wait')]
        return self.dual(main,main,trigger_emergency=True,emergency_hp=50,
                         emergency_profile=dict(new_arena_profile(),steps=emergency),**extra)

    @staticmethod
    def used(n):
        return (1133,struct.pack('>hi',n,8))

    def items_sent(self):
        return [int.from_bytes(b,'big') for k,b in self.out if k==1130]

    async def test_emergency_restart_original_first_step_after_shared_gap(self):
        data,batch = self.emergency_case()
        await batch(0,hit(42))
        await batch(24,self.used(46))
        self.s.player_hp = 50
        await batch(120)
        await batch(800)
        self.assertEqual(self.items_sent(),[46])
        await batch(802)
        self.assertEqual(self.items_sent(),[46,24])
        await batch(830,self.used(24))
        self.assertEqual(self.a.runner.index,0)
        await batch(1602)
        self.assertEqual(self.items_sent(),[46,24])
        await batch(1604)
        self.assertEqual(self.items_sent(),[46,24,46])
        self.assertEqual(self.a.direction,'incoming')
        await batch(1610,self.used(46))
        await batch(2406)
        self.assertEqual(self.items_sent(),[46,24,46,25])

    async def test_emergency_stun_then_heal_recross_while_primary_disabled(self):
        data,batch = self.emergency_case(trigger_incoming=False,trigger_outgoing=False)
        self.s.player_hp = 50
        await batch(0,effect_on(7,7))
        await batch(1800)
        self.assertFalse(self.out)
        await batch(2000,effect_off(7,7))
        self.assertEqual(self.items_sent(),[24])
        await batch(2020,self.used(24))
        self.a.configure(dict(data,revision=2),session=self.s)
        self.s.player_hp = 20
        await batch(3090)
        self.assertEqual(self.items_sent(),[24])
        self.s.player_hp = 51
        await batch(3100)
        self.s.player_hp = 48
        await batch(3110)
        self.assertEqual(self.items_sent(),[24,24])
        self.s.player_hp = 0
        await batch(3200)
        self.assertIsNone(self.a._urgent)

    async def test_emergency_preserves_pending_primary_reply_and_stun(self):
        _,batch = self.emergency_case()
        await batch(0,hit(7,42))
        self.s.player_hp = 30
        await batch(10,effect_on(7,53))
        await batch(40,self.used(46))
        await batch(1800)
        self.assertEqual(self.items_sent(),[46])
        await batch(2500,effect_off(7,53))
        self.assertEqual(self.items_sent(),[46,24])
        await batch(2520,self.used(24))
        await batch(3302)
        self.assertEqual(self.a.direction,'outgoing')
        self.assertEqual(self.items_sent(),[46,24,46])

    async def test_emergency_during_moon_release_or_extension(self):
        shield,eagle,_,_=new_arena_profile()['steps']
        waiting=dict(new_arena_profile(),steps=[
            dict(shield,id=28),dict(shield,id=64,delay_ms=801)])
        for expired in (False,True):
            with self.subTest(expired=expired):
                self.setUp()
                _,batch = self.emergency_case(
                    main=[dict(eagle,delay_ms=0),shield],
                    emergency=[dict(shield,id=22),dict(shield,id=111,delay_ms=801)],
                    trigger_waiting=True,waiting_profile=waiting)
                await batch(0,hit(42),effect_on(42,1))
                self.assertEqual(self.items_sent(),[28])
                self.s.player_hp=40
                await batch(15)
                await batch(30,self.used(28))
                await batch(802)
                await batch(828,self.used(22))
                await batch(910,effect_off(42,1) if expired else effect_on(42,1))
                await batch(1604)
                await batch(1650,self.used(111))
                await batch(2404)
                self.assertEqual(self.items_sent(),[28,22,111])
                await batch(2406)
                self.assertEqual(self.items_sent(),[28,22,111,59 if expired else 64])
                if not expired:
                    await batch(2430,self.used(64))
                    await batch(3300,effect_off(42,1))
                    self.assertEqual(self.items_sent(),[28,22,111,64,59])
                self.a.close()

    async def test_emergency_never_targets_self_and_respects_alternatives(self):
        shield,_,_,_=new_arena_profile()['steps']
        _,batch=self.emergency_case(emergency=[priority_step(dict(shield,id=7),shield)])
        self.s.player_hp=25
        await batch(0)
        self.assertEqual(self.items_sent(),[46])

    async def test_approach_rocket_before_marker_and_manual_override(self):
        _,eagle,shock,mine=new_arena_profile()['steps']
        _,batch = self.dual([priority_step(mine,eagle,shock)],[eagle],approach=True)
        self.a.players.add(42)
        self.a.routes={7:(0,0,[(100,100,0)]),42:(0,0,[(430,200,0)])}
        await batch(0,hit(42))
        self.assertEqual([k for k,b in self.out],[1130,1017])
        self.assertEqual(self.items_sent(),[59])
        x,y=struct.unpack('>hh',self.out[1][1])
        self.assertTrue(0<(x-430)**2+(y-200)**2<=30**2)
        await batch(25,effect_on(42,7))
        await batch(420)
        self.assertEqual(len(self.out),2)
        self.a.routes[42]=(0,0,[(600,400,0)])
        await batch(450)
        self.assertEqual(self.out[-1][0],1017)
        self.assertEqual(len(self.out),3)
        self.a.other_send(self.s,1017,b'')
        self.a.routes[42]=(0,0,[(800,400,0)])
        await batch(850,hit(42))
        self.assertEqual(sum(k==1017 for k,b in self.out),2)

    async def test_follow_independent_of_primary_respects_guild_stun_and_removal(self):
        _,batch=self.dual([],[],trigger_incoming=False,trigger_outgoing=False,
                          approach=True,excluded_guilds=['TRV'])
        self.a.routes={7:(0,0,[(700,300,0)])}
        await batch(0,guild_ship(43,b'TRV'),hit(43))
        self.assertFalse(self.out)
        await batch(10,guild_ship(42,b'ABC'),effect_on(7,7),hit(7,42))
        self.assertFalse(self.out)
        await batch(1120,effect_off(7,7))
        self.assertEqual([k for k,b in self.out],[1017])
        await batch(1500,(1014,struct.pack('>I',42)))
        self.assertIsNone(self.a._follow_target)
        self.assertFalse(self.a.source)

    async def test_terminal_events_disarm_single_during_emergency_and_discard_late_results(self):
        for end in ('target_lost','target_sunk','own_sunk','own_hp','target_hp','target_zero_hit'):
            with self.subTest(end=end):
                self.setUp()
                _,batch=self.emergency_case(single=True,approach=True)
                self.a.players.add(42)
                self.a.routes={7:(0,0,[(100,100,0)]),42:(0,0,[(300,300,0)])}
                await batch(0,hit(42))
                await batch(25,self.used(46))
                self.s.player_hp=40
                await batch(802)
                self.assertEqual(self.items_sent(),[46,24])
                records=[]
                if end=='own_hp':
                    self.s.player_hp=0
                elif end=='target_hp':
                    self.s.last_hp[42]=0
                elif end=='target_zero_hit':
                    records=[(1025,struct.pack('>IIBhBiB',7,42,0,0,2,0,4))]
                else:
                    records=[(1014 if end=='target_lost' else 1031,
                              struct.pack('>I',7 if end=='own_sunk' else 42))]
                await batch(811,*records)
                self.assertFalse(self.a.enabled)
                self.assertIsNone(self.a.timer)
                self.assertIsNone(self.a._urgent)
                self.assertIsNone(self.a._follow_target)
                self.assertIsNone(self.a.source)
                self.assertEqual(self.a.result,'cancelled')
                sent=len(self.out)
                self.s.player_hp=40
                await batch(1800,entity(42,True),self.used(24),hit(42))
                self.assertEqual(len(self.out),sent)

    async def test_unrelated_departure_keeps_wait_and_low_hp_trigger_intact(self):
        _,batch=self.emergency_case()
        await batch(0,hit(42),effect_on(7,7))
        self.s.player_hp=40
        await batch(15,(1014,struct.pack('>I',43)))
        self.assertEqual(self.a.source,42)
        await batch(900,effect_off(7,7))
        self.assertEqual(self.items_sent(),[24])
        await batch(920,(1014,struct.pack('>I',42)))
        self.assertTrue(self.a.enabled)
        await batch(1800,entity(42,True),self.used(24))
        self.assertEqual(self.items_sent(),[24])
        await batch(1820,hit(42))
        self.assertEqual(self.items_sent(),[24,46])

    async def test_active_reload_goes_straight_to_lunar_accuracy(self):
        from test_response_scheduler import ResponseSchedulerTests,event
        _,groups=ResponseSchedulerTests().make_controller()
        groups.inventory={52:{'qty':3},62:{'qty':3},25:{'qty':7}}
        groups.apply(event('in',1080,struct.pack('>hhBBiHHBBh',128,128,1,1,30,1,1086,3,8,-15)))
        self.s.automation=SimpleNamespace(groups=groups,observe=lambda *args,**kw:None)
        shield=new_arena_profile()['steps'][0]
        slot=priority_step(*(dict(shield,id=i) for i in [62,52,25]))
        _,batch=self.dual([slot],[shield])
        await batch(0,hit(42))
        self.assertEqual(self.items_sent(),[25])

    async def test_emergency_refusal_does_not_consume_shared_window(self):
        shield=new_arena_profile()['steps'][0]
        _,batch=self.emergency_case(emergency=[priority_step(dict(shield,id=24),dict(shield,id=113))])
        self.a._emergency_profile['step_retries']=0
        self.s.player_hp=30
        await batch(0,hit(42))
        await batch(15,(1131,struct.pack('>hB',24,8)))
        self.assertEqual(self.items_sent(),[24,113])

    async def test_next_shot_repeats_same_list_until_target_leaves(self):
        shield = new_arena_profile()['steps'][0]
        _, batch = self.dual([shield], [dict(shield, id=25)])
        await batch(0, hit(7,42), hit(42))
        await batch(30, hit(42))
        await batch(50, (1133, struct.pack('>hi',25,8)))
        await batch(900)
        self.assertEqual(self.a.episode, 1)
        await batch(950, hit(42), hit(7,42))
        self.assertEqual(self.out, [(1130,struct.pack('>h',25))]*2)
        self.assertEqual(self.a.direction, 'outgoing')
        await batch(997, (1133, struct.pack('>hi',25,7)))
        await batch(6300, (1014,struct.pack('>I',42)))
        await batch(6301, hit(42), hit(7,42))
        self.assertEqual(self.a.direction, 'incoming')
        self.assertEqual(self.out[-1], (1130,struct.pack('>h',46)))
        self.assertEqual(self.a.episode, 3)

    async def test_counter_last_closes_without_triggering_outgoing(self):
        shield = new_arena_profile()['steps'][0]
        data,batch = self.dual([shield],[dict(shield,id=25)])
        data['series_profile']['counter'] = True
        self.a.configure(dict(data,revision=2))
        await batch(0,hit(42))
        await batch(40,(1133,struct.pack('>hi',46,8)))
        self.assertIsNotNone(self.a.runner.shot)
        await batch(50,hit(7,42))
        self.assertIsNone(self.a.source)
        self.assertIsNone(self.a.timer)
        self.assertEqual(self.a.episode,1)
        await batch(1000,hit(7,42))
        self.assertEqual(self.a.episode,2)
        self.assertEqual(self.a.direction,'incoming')
        self.assertEqual(self.out[2:],[(1130,struct.pack('>h',46))])
        await batch(1040,(1133,struct.pack('>hi',46,7)))
        await batch(2010,hit(42))
        self.assertEqual(self.a.episode,3)
        self.assertIsNotNone(self.a.runner.shot)

    async def test_counter_final_refusal_allows_next_incoming_without_quiet(self):
        shield = new_arena_profile()['steps'][0]
        data,batch = self.dual([shield],[],trigger_outgoing=False)
        data['series_profile'].update(counter=True,step_retries=0)
        self.a.configure(dict(data,revision=2))
        await batch(0,hit(42))
        await batch(40,(1133,struct.pack('>hi',46,8)))
        await batch(50,(1024,bytes([16])))
        self.assertIsNone(self.a.source)
        await batch(900,hit(7,42))
        self.assertEqual(self.a.episode,1)
        await batch(1000,hit(42))
        self.assertEqual(self.a.episode,2)

    async def test_single_does_not_repeat_after_completion(self):
        shield = new_arena_profile()['steps'][0]
        _,batch = self.dual([shield],[shield],single=True)
        await batch(0,hit(42))
        await batch(30,(1133,struct.pack('>hi',46,8)))
        await batch(6100,hit(42),hit(7,42))
        self.assertFalse(self.a.enabled)
        self.assertEqual(self.a.episode,1)

    async def test_excluded_shots_never_replay_or_steal_another_target(self):
        shield = new_arena_profile()['steps'][0]
        _,batch = self.dual([shield],[dict(shield,id=25)],excluded_guilds=['TRV'])
        await batch(0,guild_ship(42,b'ABC'),guild_ship(43,b'TRV'),hit(42))
        await batch(30,(1133,struct.pack('>hi',46,8)))
        await batch(900,hit(43),hit(7,43))
        self.assertEqual(self.a.episode,1)
        await batch(1000,hit(43),guild_ship(44,b'XYZ'),hit(7,44))
        self.assertEqual(self.a.source,44)
        self.assertEqual(self.a.direction,'outgoing')
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',25)))

    async def test_reappearance_requires_fresh_shot_and_starts_at_first_step(self):
        shield = new_arena_profile()['steps'][0]
        _,batch = self.dual([shield,dict(shield,id=25,delay_ms=801)],[shield])
        await batch(0,entity(42,True),hit(42))
        await batch(30,(1133,struct.pack('>hi',46,7)))
        await batch(120,(1014,struct.pack('>I',42)))
        await batch(900,entity(42,True))
        self.assertEqual(len(self.out),1)
        await batch(950,hit(42))
        self.assertEqual(self.out,[(1130,struct.pack('>h',46))]*2)

    async def test_extended_moon_does_not_replay_exhausted_wait_profile(self):
        shield = new_arena_profile()['steps'][0]
        batch = self.wait_case(shield)
        await batch(0,effect_on(42,1),hit(42))
        await batch(40,(1133,struct.pack('>hi',46,8)))
        await batch(4050,effect_on(42,1))
        await batch(15001,hit(42))
        self.assertEqual(len(self.out),1)
        await batch(16000,effect_off(42,1))
        self.assertEqual(self.out,[(1130,struct.pack('>h',i)) for i in [46,59]])

    async def test_second_rocket_miss_while_first_still_active_is_not_success(self):
        shield,eagle,shock,_ = new_arena_profile()['steps']
        batch = self.stun_case(steps=[dict(eagle,delay_ms=0),
                                      priority_step(shock,eagle,delay=801),shield])
        await batch(0,hit(42))
        await batch(60,effect_on(42,7))
        await batch(802)
        await batch(850,effect_on(42,7))
        self.assertIsNotNone(self.a.runner.pending)
        await batch(901,(1025,struct.pack('>IIBhBiB',7,42,3,82,2,100,2)))
        await batch(1604)
        self.assertEqual(self.out,[(1130,struct.pack('>h',i)) for i in (59,82,59)])

    async def test_own_trigger_ignores_rocket_and_dead_target_and_can_run_alone(self):
        shield = new_arena_profile()['steps'][0]
        _, batch = self.dual([], [dict(shield,id=25)], trigger_incoming=False)
        await batch(0, hit(42), (1025,struct.pack('>IIBhBiB',7,42,3,0,1,100,0)))
        await batch(5, (1025,struct.pack('>IIBhBiB',7,42,0,3,2,0,4)))
        self.assertFalse(self.out)
        await batch(6,hit(7,42))
        self.assertEqual(self.out, [(1130,struct.pack('>h',25))])

    async def test_active_outgoing_profile_survives_incoming_edit(self):
        shield, eagle, shock, _ = new_arena_profile()['steps']
        data, batch = self.dual([shield], [priority_step(eagle, shock), shield])
        await batch(0, hit(7,42))
        original = self.a.runner.pending
        data['series_profile']['steps'] = [dict(shield,id=25)]
        self.a.configure(dict(data,revision=2),session=self.s)
        self.assertEqual(original,self.a.runner.pending)
        await batch(50, effect_on(42,7))
        await batch(802, hit(42))
        self.assertEqual(self.out, [(1130,struct.pack('>h',i)) for i in (59,46)])

    async def test_counter_breaks_shield_before_control_and_uses_actual_release(self):
        _, eagle, shock, mine = new_arena_profile()['steps']
        self.a.players.add(42)
        self.a.routes = {7:(0,0,[(0,0,0)]),42:(0,0,[(123,0,0)])}
        batch = self.stun_case(counter=True,steps=[priority_step(mine,eagle,shock,delay=1)])
        await batch(0, effect_on(42,6), hit(42))
        self.assertEqual(self.out, [(1023,b'')])
        await batch(6, hit(7,42))
        await batch(73)
        self.assertEqual(self.out, [(1023,b'')])
        await batch(74,effect_off(42,6))
        self.assertEqual(self.out, [(1023,b''),(1130,struct.pack('>h',59))])
        await batch(81,(1025,struct.pack('>IIBhBiB',7,42,3,0,0,100,2)))
        await batch(220,(1133,struct.pack('>hi',59,3)))
        self.a.routes[42]=(0,0,[(98,0,0)])
        await batch(874)
        self.assertEqual(len(self.out),2)
        await batch(876)
        self.assertEqual(self.out[-1], (1130,struct.pack('>h',119)))
        await batch(880, effect_on(42,7))
        self.assertIsNotNone(self.a.runner.pending)
        await batch(890, effect_on(42,53))
        self.assertEqual(self.a.result,'completed')

    async def test_guard_does_not_apply_to_targeted_order_or_plain_rocket(self):
        _, eagle, _, _ = new_arena_profile()['steps']
        batch = self.stun_case(steps=[dict(eagle,kind='order',id=4,delay_ms=0),dict(eagle,id=7)])
        await batch(0, hit(42), effect_on(42,1), effect_on(7,53))
        self.assertFalse(self.out)
        await batch(100, effect_off(7,53))
        self.assertEqual(self.out[-1], (1579,struct.pack('>i',4)))
        await batch(120,(1580,struct.pack('>iB',4,0)))
        await batch(902)
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',7)))

    def wait_case(self, *steps):
        shield, eagle, _, _ = new_arena_profile()['steps']
        _, batch = self.dual([dict(eagle,delay_ms=0)], [shield], trigger_waiting=True,
                             waiting_profile=dict(new_arena_profile(),steps=list(steps)))
        return batch

    async def test_unavailable_controls_do_not_divert_to_wait_series(self):
        shield, eagle, shock, mine = new_arena_profile()['steps']
        self.a.players.add(42)
        self.a.routes = {7:(0,0,[(0,0,0)]),42:(0,0,[(123,0,0)])}
        self.s.automation = SimpleNamespace(groups=SimpleNamespace(inventory={
            59:{'cooldown_until':time.time()+60},82:{'qty':0}}),observe=lambda *a,**k:None)
        _, batch = self.dual([priority_step(mine, eagle, shock),dict(shield,id=62)],
                              [shield], trigger_waiting=True,
                              waiting_profile=dict(new_arena_profile(),steps=[dict(shield,id=24)]))
        await batch(0, effect_on(42,1),hit(42))
        self.assertEqual(self.out,[(1130,struct.pack('>h',62))])
        self.assertIsNone(self.a._wait_run)

    async def test_moon_during_regular_buff_waits_for_first_guarded_control(self):
        shield, eagle, shock, mine = new_arena_profile()['steps']
        main = [dict(shield,id=62),dict(shield,id=25),priority_step(mine,eagle,shock,delay=801)]
        _, batch = self.dual(main, [shield], trigger_waiting=True,
                             waiting_profile=dict(new_arena_profile(),steps=[dict(shield,id=24)]))
        await batch(0, effect_on(42,1),hit(42))
        await batch(30,(1133,struct.pack('>hi',62,9)))
        await batch(802)
        await batch(850,(1133,struct.pack('>hi',25,9)))
        await batch(1604)
        self.assertEqual(self.out,[(1130,struct.pack('>h',i)) for i in (62,25,24)])
        await batch(1610,(1133,struct.pack('>hi',24,9)))
        await batch(3000,effect_off(42,1))
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',59)))

    async def test_wait_series_uses_spare_time_only_and_releases_on_actual_event(self):
        shield = new_arena_profile()['steps'][0]
        batch = self.wait_case(priority_step(dict(shield,id=24),dict(shield,id=113)),shield)
        self.s.automation = SimpleNamespace(groups=SimpleNamespace(
            inventory={24:{'cooldown_until':time.time()+60}}), observe=lambda *a,**k:None)
        await batch(0, effect_on(42,1), effect_on(7,7), hit(42))
        self.assertFalse(self.out)
        await batch(9100, effect_off(7,7), effect_on(7,1))
        self.assertEqual(self.out,[(1130,struct.pack('>h',113))])
        await batch(9150, (1133,struct.pack('>hi',113,9)))
        self.assertTrue(self.a.reserved(self.a.hit_at+9.3))
        await batch(9902)
        await batch(10010)
        self.assertEqual(len(self.out),1)
        await batch(10249,effect_off(42,1))
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',59)))

    async def test_moon_overrun_resumes_next_optional_action_not_control(self):
        shield = new_arena_profile()['steps'][0]
        batch = self.wait_case(shield,dict(shield,id=25,delay_ms=9500))
        await batch(0,effect_on(42,1),hit(42))
        await batch(20,(1133,struct.pack('>hi',46,8)))
        await batch(10299)
        self.assertTrue(self.a.reserved(self.a.hit_at+10.299))
        self.assertEqual(len(self.out),1)
        self.assertAlmostEqual(self.a._wake_key[2],self.a.hit_at*1000+10300)
        await batch(10301)
        self.assertFalse(self.a.reserved(self.a.hit_at+10.301))
        self.assertEqual(self.out,[(1130,struct.pack('>h',n)) for n in (46,25)])
        self.assertIn(1,self.a.effects[42])
        await batch(10321,(1133,struct.pack('>hi',25,8)))
        await batch(12000)
        self.assertEqual(len(self.out),2)
        await batch(12001,effect_off(42,1))
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',59)))

    async def test_moon_reserve_releases_without_traffic_but_shield_still_blocks(self):
        self.a.observe([effect_on(42,1)],self.s,time.monotonic()-10.2)
        batch = self.wait_case(new_arena_profile()['steps'][0])
        await batch(0,effect_on(42,6),hit(42))
        self.assertFalse(self.out)
        for _ in range(100):
            if self.out:
                break
            await asyncio.sleep(.005)
        self.assertEqual(self.out,[(1130,struct.pack('>h',46))])
        await batch(1400,effect_off(42,1))
        self.assertEqual(len(self.out),1)
        await batch(1500,effect_off(42,6))
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',59)))

    async def test_no_wait_cast_at_exact_reserved_boundary(self):
        batch = self.wait_case(new_arena_profile()['steps'][0])
        await batch(0, effect_on(42,1),effect_on(7,53),hit(42))
        await batch(9199,effect_off(7,53))
        self.assertFalse(self.out)
        await batch(10000,effect_off(42,1))
        self.assertEqual(self.out,[(1130,struct.pack('>h',59))])

    async def test_early_release_abandons_wait_list_but_honors_shared_gap(self):
        shield = new_arena_profile()['steps'][0]
        batch = self.wait_case(shield,dict(shield,id=25))
        await batch(0, effect_on(42,1),hit(42))
        await batch(80,effect_off(42,1))
        self.assertIsNotNone(self.a.timer)
        await batch(90,(1133,struct.pack('>hi',46,8)))
        await batch(800)
        self.assertEqual(self.out,[(1130,struct.pack('>h',46))])
        await batch(802)
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',59)))

    async def test_only_unknown_moon_starts_wait_until_actual_removal(self):
        batch = self.wait_case(new_arena_profile()['steps'][0])
        await batch(0, effect_on(42,6), hit(42))
        self.assertFalse(self.out)
        await batch(300, entity(42,True),effect_on(42,1),effect_off(42,6))
        self.assertIsNone(self.a._moon_ends[42])
        self.assertEqual(self.out,[(1130,struct.pack('>h',46))])
        await batch(500,(1133,struct.pack('>hi',46,9)))
        await batch(1100,effect_off(42,1))
        self.assertEqual(len(self.out),1)
        await batch(1102)
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',59)))

    async def test_refresh_extends_known_window_without_restarting_wait_list(self):
        shield = new_arena_profile()['steps'][0]
        batch = self.wait_case(shield,dict(shield,id=25,delay_ms=9500))
        await batch(0,effect_on(42,1),hit(42))
        await batch(50,(1133,struct.pack('>hi',46,9)))
        await batch(9300)
        await batch(9400,effect_on(42,1))
        await batch(9501)
        await batch(10002)
        self.assertEqual(self.out,[(1130,struct.pack('>h',i)) for i in (46,25)])
        await batch(10100,(1133,struct.pack('>hi',25,8)))
        await batch(10500,effect_off(42,1))
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',59)))

    async def test_unknown_moon_resumes_after_own_stun_and_stops_on_release(self):
        shield = new_arena_profile()['steps'][0]
        batch = self.wait_case(shield,dict(shield,id=25),dict(shield,id=62))
        await batch(0,entity(42,True),effect_on(42,1),effect_on(7,53),hit(42))
        self.assertFalse(self.out)
        await batch(9400,effect_off(7,53))
        await batch(9450,(1133,struct.pack('>hi',46,8)))
        await batch(10202)
        await batch(10250,effect_off(42,1))
        await batch(11004)
        self.assertEqual(self.out,[(1130,struct.pack('>h',i)) for i in (46,25,59)])

    async def test_preexisting_effects_keep_original_age_across_enable_and_repeats(self):
        t = time.monotonic()
        self.a.observe([effect_on(42,1),effect_on(44,7)],self.s,t-9.5)
        batch = self.wait_case(new_arena_profile()['steps'][0])
        await batch(0, entity(42,True),effect_on(42,1),hit(42))
        self.assertFalse(self.out)
        self.assertAlmostEqual(self.a.effect_seen_ms[42][1],(t-9.5)*1000)
        self.assertIn(7,self.a.effects[44])
        await batch(100,(1014,struct.pack('>I',44)))
        self.assertNotIn(44,self.a.effect_seen_ms)
        await batch(500,effect_off(42,1))
        self.assertEqual(self.out,[(1130,struct.pack('>h',59))])

    async def test_wait_stun_pauses_next_action_and_does_not_restart_the_list(self):
        shield = new_arena_profile()['steps'][0]
        batch = self.wait_case(shield,dict(shield,id=25))
        await batch(0,effect_on(42,1),hit(42))
        await batch(20,(1133,struct.pack('>hi',46,7)),effect_on(7,7))
        await batch(811)
        self.assertEqual(len(self.out),1)
        await batch(3000,effect_off(7,7))
        await batch(3060,(1133,struct.pack('>hi',25,5)))
        await batch(5600)
        self.assertEqual(self.out,[(1130,struct.pack('>h',i)) for i in (46,25)])
        await batch(6000,effect_off(42,1))
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',59)))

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

    async def test_miss_then_own_stun_releases_next_rocket_without_new_gap(self):
        shield,eagle,shock,_ = new_arena_profile()['steps']
        batch = self.stun_case(steps=[priority_step(eagle,shock),shield])
        inv={82:{'cooldown_until':time.time()+1}}
        self.s.automation=SimpleNamespace(groups=SimpleNamespace(inventory=inv),observe=lambda *args,**kwargs:None)
        await batch(0,hit(42))
        await batch(30,(1025,struct.pack('>IIBhBiB',7,42,3,59,2,100,2)),effect_on(7,7))
        await batch(805)
        self.assertEqual(self.out,[(1130,struct.pack('>h',59))])
        inv[82]['cooldown_until']=0
        await batch(3030,effect_off(7,7))
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',82)))
        await batch(3060,effect_on(42,7),effect_on(7,53))
        await batch(6060,effect_off(7,53))
        self.assertEqual(self.out,[(1130,struct.pack('>h',i)) for i in (59,82,46)])

    async def test_short_stun_does_not_cancel_unelapsed_shared_window(self):
        shield,eagle,shock,_ = new_arena_profile()['steps']
        batch = self.stun_case(steps=[priority_step(eagle,shock),shield])
        await batch(0,hit(42))
        await batch(30,(1025,struct.pack('>IIBhBiB',7,42,3,59,2,100,2)),effect_on(7,7))
        await batch(200,effect_off(7,7))
        await batch(800)
        self.assertEqual(len(self.out),1)
        await batch(802)
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',82)))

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

    async def test_stun_effect_before_quantity_confirms_eagle_and_skips_distant_mine(self):
        shield, eagle, shock, mine = new_arena_profile()['steps']
        self.a.players.add(42)
        self.a.routes = {7: (0, 0, [(0, 0, 0)]), 42: (0, 0, [(639, 0, 0)])}
        batch = self.stun_case(steps=[shield, priority_step(mine, eagle, shock, delay=801),
                                      dict(shield, id=62, delay_ms=801),
                                      dict(shield, id=25, delay_ms=801), eagle, shock])
        await batch(0, hit(42))
        await batch(221, (1133, struct.pack('>hi', 46, 8)), effect_on(42, 1))
        await batch(10222, effect_off(42, 1))
        self.assertEqual(self.out, [(1130, struct.pack('>h', n)) for n in (46, 59)])
        await batch(10229, (1025, struct.pack('>IIBhBiB', 7, 42, 3, 0, 1, 100, 0)))
        await batch(10421, effect_on(42, 7), (1133, struct.pack('>hi', 59, 8)))
        await batch(10723)
        self.assertIsNone(self.a.last_timeout)
        self.assertEqual(self.a.runner.current[:2], ('item', 62))
        await batch(11024)
        self.assertEqual(self.out[-1], (1130, struct.pack('>h', 62)))

    async def test_generic_miss_requires_correct_target_and_accepted_item(self):
        shield, eagle, shock, _ = new_arena_profile()['steps']
        batch = self.stun_case(steps=[priority_step(shock, eagle), shield, eagle], counter=True)
        await batch(0, hit(42))
        missile = (1025, struct.pack('>IIBhBiB', 7, 42, 3, 0, 0, 100, 2))
        await batch(7, missile)
        self.assertIsNotNone(self.a.runner.shot)
        self.assertIsNotNone(self.a.runner.pending)
        await batch(190, (1133, struct.pack('>hi', 82, 8)), hit(7, 42))
        self.assertEqual(self.a.runner.current[:2], ('item', 59))
        await batch(802)
        self.assertEqual(self.out[-1], (1130, struct.pack('>h', 59)))
        await batch(850, (1133, struct.pack('>hi', 59, 7)),
                    (1025, struct.pack('>IIBhBiB', 7, 43, 3, 0, 0, 100, 2)))
        self.assertIsNotNone(self.a.runner.pending)
        await batch(900, effect_on(42, 7))
        self.assertEqual(self.a.runner.current[:2], ('item', 46))
        self.assertIsNone(self.a.last_timeout)

    async def test_overlapping_stun_accepts_identified_hit_without_refresh(self):
        shield,eagle,shock,mine = new_arena_profile()['steps']
        batch = self.stun_case(steps=[dict(eagle,delay_ms=0),priority_step(shock,mine,delay=801),shield])
        await batch(0,hit(42))
        await batch(60,effect_on(42,7))
        await batch(802)
        await batch(901,(1025,struct.pack('>IIBhBiB',7,42,3,82,2,100,0)))
        await batch(1604)
        self.assertEqual(self.out,[(1130,struct.pack('>h',i)) for i in (59,82,46)])

    async def test_overlapping_stun_anonymous_hit_needs_own_item_confirmation(self):
        shield,eagle,shock,_ = new_arena_profile()['steps']
        batch = self.stun_case(steps=[priority_step(eagle,shock),shield])
        await batch(0,effect_on(42,7),hit(42))
        await batch(20,(1025,struct.pack('>IIBhBiB',7,42,3,0,2,100,0)))
        await batch(30,(1133,struct.pack('>hi',82,8)))
        self.assertIsNotNone(self.a.runner.pending)
        await batch(40,(1133,struct.pack('>hi',59,8)))
        await batch(802)
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',46)))

    async def test_overlapping_stun_explicit_miss_uses_fallback(self):
        shield,eagle,shock,_ = new_arena_profile()['steps']
        batch = self.stun_case(steps=[priority_step(eagle,shock),shield])
        await batch(0,effect_on(42,7),hit(42))
        await batch(30,(1133,struct.pack('>hi',59,8)))
        await batch(40,(1025,struct.pack('>IIBhBiB',7,42,3,0,2,100,2)))
        await batch(802)
        self.assertEqual(self.out[-1],(1130,struct.pack('>h',82)))

    async def test_impact_without_effect_does_not_count_as_stun(self):
        shield, eagle, shock, _ = new_arena_profile()['steps']
        batch = self.stun_case(steps=[priority_step(eagle, shock), shield, shock])
        await batch(0, hit(42))
        await batch(20, (1025, struct.pack('>IIBhBiB', 7, 42, 3, 59, 2, 100, 0)))
        await batch(501, effect_on(43, 7))
        await batch(802)
        self.assertEqual(self.out, [(1130, struct.pack('>h', n)) for n in (59, 82)])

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
        self.assertIsNotNone(self.a.runner.pending)
        await self.a.react_locked(self.s,[effect_on(42,7)],t+.82)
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
