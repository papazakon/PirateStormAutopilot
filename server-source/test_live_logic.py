"""Offline: no sockets, launchers, accounts or real game actions."""
import asyncio
import struct
import threading
import time
import unittest
from types import SimpleNamespace

from auto_repair import AutoRepair, repair_events
from server_events import (bonus_wave_snapshot, incoming_records, map_snapshot,
                           update_world)
from game_messages import split_messages
from server import GameSession, Rule, make_game_frame, health_states
from server_runtime import ServerAutomation, wire_event
from group_controller import validate_group


def batch(*records):
    return struct.pack('>H', len(records)) + b''.join(
        struct.pack('>H', kind) + data for kind, data in records)


class Sink:
    def __init__(self):
        self.sent = []
        self.ready = asyncio.Event()

    def write(self, packet):
        self.sent.append((time.monotonic(), packet))
        self.ready.set()

    async def drain(self):
        pass


class LiveLogic(unittest.IsolatedAsyncioTestCase):
    async def test_harbor_keeps_only_confirmed_ship_data_across_frames(self):
        s = self.s
        update_world(s, [(1154, struct.pack('>II', 7, 48235))], 10)
        update_world(s, [(1107, b'')], 12)
        self.assertEqual((s.player_hp, s.player_max_hp), (None, 48235))
        for hp in (48235, 31020, 0):
            update_world(s, [(1153, struct.pack('>IIB', 7, hp, 0))], 13)
            for k in (1107, 1271):
                update_world(s, [(k, b'')], 20)
                self.assertEqual((s.player_hp, s.player_max_hp, s.player_hp_seen_at),
                                 (hp, 48235, 13))
        update_world(s, [(1154, struct.pack('>II', 7, 51000)), (1107, b'')], 21)
        self.assertEqual((s.player_hp, s.player_max_hp), (0, 51000))
        s.uid = 8
        update_world(s, [(1107, b'')], 25)
        self.assertEqual((s.player_hp, s.player_max_hp), (None, None))
        self.assertFalse(s.up_writer.sent)

    async def test_health_clock_recovers_missing_fields_without_repair(self):
        s = self.s
        update_world(s, [(1154, struct.pack('>II', 7, 48235)),
                         (1153, struct.pack('>IIB', 7, 40123, 0))], 11)
        s.player_hp = s.player_max_hp = None
        await asyncio.sleep(1.15)
        self.assertEqual((s.player_hp, s.player_max_hp, s.player_hp_seen_at),
                         (40123, 48235, 11))
        self.assertFalse(s.up_writer.sent)

    async def asyncSetUp(self):
        noop = lambda *a, **k: None
        relay = SimpleNamespace(loop=asyncio.get_running_loop(), event=noop,
                                runtime_armed_changed=noop,
                                runtime_repair_one_shot_completed=noop)
        self.s = s = GameSession(relay, 'fixture', None, Sink())
        s.uid = 7
        s.up_writer = Sink()
        s.upstream_confirmed = True
        s.last_forwarded_seq = 0
        self.a = s.automation = ServerAutomation(s, None)
        self.addCleanup(self.a.close)
        self.addAsyncCleanup(s.cancel)
        await self.a.configure({'groups': []})

    def test_batch(self):
        records = [(1152, struct.pack('>IBII', 7, 1, 200, 300)),
                   (1153, struct.pack('>IIB', 7, 180, 1)),
                   (1154, struct.pack('>II', 7, 400))]
        raw = batch((0, batch(*records)), (1107, b''))
        self.assertEqual(split_messages(raw), records + [(1107, b'')])
        self.assertIsNone(split_messages(raw[:-1]))
        self.assertIsNone(split_messages(raw + b'x'))
        self.assertEqual(health_states(0, make_game_frame(1, 0, raw)),
                         [(7, 200, 300), (7, 180, None), (7, None, 400)])
        update_world(self.s, incoming_records(0, raw), time.monotonic())
        self.assertEqual((self.s.player_hp, self.s.player_max_hp), (180, 400))
        self.assertTrue(self.s.in_harbor)

    def test_map_and_bonus_wave_are_authoritative_server_state(self):
        map_data = struct.pack('>hBhhH', 13, 1, 4800, 4800, 0)
        wave_data = struct.pack('>BH', 7, 2) + b'\x04\x08\x00\x01' * 2
        self.assertEqual(map_snapshot(1010, map_data), (13, 4800, 4800))
        self.assertEqual(bonus_wave_snapshot(1197, wave_data), 7)
        update_world(self.s, [(1010, map_data), (1197, wave_data)],
                     time.monotonic())
        self.assertEqual(self.s.map_id, 13)
        self.assertEqual(self.s.map_size, (4800, 4800))
        self.assertEqual(self.s.bonus_wave, 7)

    def test_wave_before_map_header_is_adopted_only_on_fresh_entry(self):
        body = struct.pack('>hBhhH', 13, 1, 4800, 4800, 0)
        first = struct.pack('>BH', 1, 0)
        for delay, expected in ((0, 1), (.204, 1), (12, 0)):
            self.s.map_id = 31
            update_world(self.s, [(1197, first)], 10)
            update_world(self.s, [(1010, body)], 10 + delay)
            self.assertEqual(self.s.bonus_wave, expected)

    def test_enable_on_loaded_ballad_uses_position_without_manual_move(self):
        def incoming(kind, data, at):
            update_world(self.s, [(kind, data)], at)
            self.a.observe('in', kind, data, 'server')

        self.s.map_id = 31
        incoming(1197, struct.pack('>BH', 1, 0), 10)
        incoming(1010, struct.pack('>hBhhH', 13, 1, 4800, 4800, 0), 10.204)
        incoming(1077, struct.pack('>Ihh', self.s.uid, 469, 4149), 10.454)
        world = self.a.autopilot_world
        self.assertEqual((world.map_id, world.wave), (13, 1))
        self.assertFalse(self.a.status()['autopilot_active'])
        planner = self.a.autopilot
        planner.configure({'enabled': True, 'mode': 'bonus_fast',
                           'map_ready_ms': [1500, 1500], 'idle_chance_percent': 0})
        self.assertTrue(self.a.status()['autopilot_active'])
        self.assertEqual(planner.decide(world, 20), ())
        self.assertEqual(planner.decide(world, 21.49), ())
        self.assertEqual([cmd.kind for cmd in planner.decide(world, 21.5)], ['move'])
        incoming(1186, b'', 22)
        self.assertTrue(self.a.status()['autopilot_reward_available'])
        self.assertEqual(planner.decide(world, 22), ())
        self.assertEqual(self.s.up_writer.sent, [])

    def test_invalid_map_and_wave_are_ignored(self):
        self.assertIsNone(map_snapshot(
            1010, struct.pack('>hBhhH', 13, 1, 100, 4800, 0)))
        self.assertIsNone(bonus_wave_snapshot(
            1197, struct.pack('>BH', 7, 2) + b'bad'))

    async def test_no_hp_no_repair_then_unknown_max_still_repairs(self):
        self.a.set_repair(True, 0)
        self.assertEqual(self.a.status()['repair_delay_ms'], 0)
        update_world(self.s, [(1107, b'')], time.monotonic())
        await asyncio.sleep(.01)
        self.assertEqual(self.s.up_writer.sent, [])
        update_world(self.s, [(1153, struct.pack('>IIB', 7, 900, 0))],
                     time.monotonic())
        await asyncio.wait_for(self.s.up_writer.ready.wait(), .3)
        self.assertEqual(self.s.up_writer.sent[0][1][13:15], struct.pack('>H', 1070))
        self.a.observe('out', 1023)
        self.a.observe('in', 1072, struct.pack('>BH', 0, 1000))
        await asyncio.sleep(.03)
        self.assertEqual(len(self.s.up_writer.sent), 1)
        self.assertTrue(self.a.repair.active)

    async def test_repair_rechecks_damage_and_disable(self):
        self.a.set_repair(True, 120)
        update_world(self.s, [(1152, struct.pack('>IBII', 7, 1, 1000, 1000))], time.monotonic())
        for h in (900, 800):
            update_world(self.s, [(1153, struct.pack('>IIB', 7, h, 0))], time.monotonic())
            await asyncio.sleep(.07)
        self.assertFalse(self.s.up_writer.sent)
        self.a.set_repair(False, 0)
        await asyncio.sleep(.09)
        self.assertFalse(self.s.up_writer.sent)

    async def test_ship_change_clears_stale_repair_state(self):
        self.a.set_repair(True, 0, settings={'retry_interval_ms': 253})
        update_world(self.s, [(1152, struct.pack('>IBII', 7, 1, 800, 1000))],
                     time.monotonic())
        self.a.repair.active = True
        update_world(self.s, [(1152, struct.pack('>IBII', 7, 1, 900, 1200))],
                     time.monotonic())
        self.assertTrue(self.a.repair_enabled)
        self.assertFalse(self.a.repair.active)
        await asyncio.wait_for(self.s.up_writer.ready.wait(), .3)
        self.assertEqual(self.s.up_writer.sent[-1][1][13:15], struct.pack('>H', 1070))

    def test_unchanged_ship_does_not_clear_active_repair(self):
        self.s.player_max_hp = 1000
        self.a.repair.active = True
        update_world(self.s, [(1152, struct.pack('>IBII', 7, 1, 900, 1000))],
                     time.monotonic())
        self.assertTrue(self.a.repair.active)

    def test_harbor_transition_clears_stale_repair_state(self):
        self.a.set_repair(True, 0)
        self.s.player_hp = 700
        self.s.player_max_hp = 1000
        self.a.repair.active = True
        self.a.repair.pending = True
        update_world(self.s, [(1107, b'')], time.monotonic())
        self.assertTrue(self.a.repair_enabled)
        self.assertFalse(self.a.repair.active)
        self.assertFalse(self.a.repair.pending)
        self.assertIsNone(self.s.player_hp)
        self.assertIsNone(self.s.player_max_hp)

    async def test_finisher_fires_immediately_for_new_selected_target(self):
        s = self.s
        s.in_harbor = False
        s.selected = 41
        s.last_hp.update({41: 100, 42: 100})
        s.hp_seen.update({41: time.monotonic(), 42: time.monotonic()})
        await s.arm(None, 500, 0)
        self.assertEqual(len(s.up_writer.sent), 1)
        s.selected = 42
        s._retarget_finisher_locked(42)
        await s._maybe_fire_locked(42, s.last_hp[42])
        self.assertEqual(len(s.up_writer.sent), 2)

    def test_dead_or_inconsistent(self):
        for h,m in [(0, 100), (100, 90), (None, 100)]:
            self.assertIsNone(AutoRepair().next_message(
                {'player': {'hp': h, 'max_hp': m}}, True, True, True))
        self.assertEqual(repair_events(wire_event('in',1073,bytes([5]))), [(1073,5)])

    async def test_manual_forward_and_harbor_gate(self):
        s = self.s
        s.selected = 42
        s.rule = Rule(42, 500, None)
        s.up_reader = asyncio.StreamReader()
        frame = make_game_frame(1, 0, batch((1153, struct.pack('>IIB',42,100,1)), (1107,b'')))
        s.up_reader.feed_data(frame)
        s.up_reader.feed_eof()
        await s._game_to_client()
        self.assertEqual(s.writer.sent[0][1], frame)
        self.assertFalse(s.up_writer.sent)
        self.assertIsNone(s.selected)
        self.assertTrue(s.in_harbor)

    async def test_unknown_harbor_blocks_finisher_until_movement(self):
        s = self.s
        s.selected = 42
        s.last_hp[42] = 100
        s.hp_seen[42] = time.monotonic()
        self.assertIsNone(s.in_harbor)
        await s.arm(None, 500, 0)
        self.assertFalse(s.up_writer.sent)
        update_world(s, [(1015, struct.pack('>IHI', 7, 0, 0))], time.monotonic())
        await s._maybe_fire_locked(42, 100)
        self.assertEqual(len(s.up_writer.sent), 1)

    async def test_visible_target_hp_stays_valid_until_removal(self):
        s = self.s
        s.in_harbor = False
        s.selected = 42
        s.last_hp[42] = 100
        s.hp_seen[42] = time.monotonic() - 10
        await s.arm(None, 500, .03)
        self.assertEqual(len(s.up_writer.sent), 1)
        await asyncio.sleep(.18)
        self.assertIsNone(s.rule)
        self.assertEqual(len(s.up_writer.sent), 1)

    async def test_prearmed_selection_uses_cached_visible_mob_hp(self):
        s = self.s
        s.in_harbor = False
        s.last_hp[42] = 2206
        s.hp_seen[42] = time.monotonic() - 30
        await s.arm(None, 6000, 0, rocket_id=7)
        self.assertFalse(s.up_writer.sent)
        s.selected = 42
        s.rule.target = 42
        await s._maybe_fire_locked(42, s.last_hp[42])
        self.assertEqual(len(s.up_writer.sent), 1)
        payload = s.up_writer.sent[0][1]
        self.assertIn(struct.pack('>H', 1023), payload)
        self.assertIn(struct.pack('>Hh', 1130, 7), payload)

    async def test_queued_cancel(self):
        flag = threading.Event()
        async with self.s.upstream_lock:
            task = asyncio.create_task(self.s.send_automation_messages(
                [{'id':1579,'hex':'00000005'}], cancelled=flag))
            await asyncio.sleep(0)
            flag.set()
        self.assertFalse((await task)['ok'])
        self.assertFalse(self.s.up_writer.sent)

    def test_separate_domains_and_personal_deadline(self):
        g = self.a.groups
        order = {'type':'order','id':5}
        group = validate_group({'actions':[order]})
        self.assertEqual(group['burst_center_ms'], 801)
        self.a.observe('in', 1587, struct.pack('>h', 3000))
        self.assertLess(g._response_driven_deadline(order, group) - time.monotonic(), .01)
        self.a.observe('in', 1586, struct.pack('>h', 800))
        self.assertAlmostEqual(g._response_driven_deadline(order, group) - time.monotonic(), .8, delta=.02)
        self.a.observe('in', 1581, struct.pack('>ii', 5, 60000))
        self.assertFalse(g._availability(order, group, time.time()) == 'ready')
        self.assertEqual(g._availability(order, group, time.time()+61), 'ready')

    async def test_live_catalog(self):
        a = self.a
        item = lambda ident, qty: struct.pack('>HhBiib', 1132, ident, 1, qty, 3000, 0)
        prefix = struct.pack('>HHhiH', 1, 1059, 1, 10, 0)
        a.observe('in', 1061, prefix + b'\x00\x02' + item(2, 7) + item(49, 2))
        self.assertEqual(a.catalog()['items'], {2: 7, 49: 2})
        rev = a.catalog()['revision']
        self.assertEqual(a.status()['catalog_revision'], rev)
        a.observe('in', 1133, struct.pack('>hi', 2, 5))
        self.assertGreater(a.catalog()['revision'], rev)
        self.assertEqual(a.catalog()['items'][2], 5)
        a.observe('in', 1061, prefix + b'\x00\x01' + item(2, 8))
        self.assertEqual(a.catalog()['items'], {2: 8, 49: 0})
        order = lambda i, flag: struct.pack('>HiiBBiHiiiHB', 1576, i, 1, flag, 0, 0, 0, 0, 60000, 0, 0, 0)
        a.observe('in', 1575, b'\x00\x02' + order(5, 1) + order(6, 0))
        self.assertEqual(a.catalog()['orders'], {5: True, 6: False})
        self.assertFalse(self.s.up_writer.sent)

    async def test_release_after_write_before_reply_does_not_open_a_second_slot(self):
        a, sink = self.a, self.s.up_writer
        g = a.groups
        g.groups = [validate_group(dict(activation='hold',
                    actions=[dict(type='order', id=i)])) for i in (5, 6)]
        a.set_group_state(0, True)
        await asyncio.wait_for(sink.ready.wait(), 1)
        sink.ready.clear()
        a.set_group_state(0, False)
        a.set_group_state(1, True)
        await asyncio.sleep(.035)
        self.assertEqual(g.armed_indices, {1})
        self.assertEqual(len(sink.sent), 1)
        a.observe('in', 1580, struct.pack('>iB', 5, 0))
        await asyncio.wait_for(sink.ready.wait(), 1.1)
        self.assertEqual(len(sink.sent), 2)
        self.assertAlmostEqual(sink.sent[1][0]-sink.sent[0][0], .801, delta=.025)
        a.stop_all()

    async def test_strict_priority_preempts_then_restarts_single_without_old_cursor(self):
        a, sink = self.a, self.s.up_writer
        g = a.groups
        def group(mode, *ids):
            return validate_group(dict(activation=mode, actions=[
                dict(type='order', id=i) for i in ids]))
        g.groups = [group('hold', 5), group('single', 6, 8)]
        g.orders = {i: dict(unlocked=True, cooldown=60000) for i in (5, 6, 8)}
        async def take(ident):
            await asyncio.wait_for(sink.ready.wait(), 1.4)
            sink.ready.clear()
            self.assertEqual(struct.unpack_from('>Hi', sink.sent[-1][1], 13),
                             (1579, ident))
            a.observe('in', 1580, struct.pack('>iB', ident, 0))
        a.set_group_state(1, True)
        await take(6)
        await asyncio.sleep(.035)
        a.set_group_state(0, True)
        # The first order of the interrupted group becomes usable again.
        a.observe('in', 1581, struct.pack('>ii', 6, 0))
        await take(5)
        await take(6)
        await take(8)
        await asyncio.sleep(.04)
        self.assertEqual(g.armed_indices, {0})
        self.assertEqual(len(sink.sent), 4)
        gaps = [b[0]-x[0] for x,b in zip(sink.sent, sink.sent[1:])]
        self.assertTrue(all(.800 <= gap < .910 for gap in gaps), gaps)

    async def test_priority_at_final_dispatch_and_effect_threshold(self):
        g = self.a.groups
        g.groups = [validate_group(dict(activation='toggle',
                    actions=[dict(type='order', id=i)])) for i in (5, 6, 8)]
        with g.keeper.lock:
            g.active_group_index = 1
            g.armed_indices = {0, 1, 2}
            g.one_shot_indices = {2}
            g.cancel = threading.Event()  # trigger() creates a fresh event per run.
            guard = g.dispatch_guard()
            try:
                # Do not reserve a slot for a pending personal cooldown.
                g.orders[5] = dict(cooldown_until=time.time()+.5)
                self.assertEqual(g._pick_armed(), 1)
                self.assertFalse(guard.is_set())
                g.orders.clear()
                g.buffs[139] = dict(until=time.time()+25)
                self.assertFalse(guard.is_set())
                g.buffs[139]['until'] = time.time()+20
                self.assertTrue(guard.is_set())
                self.assertEqual(g._pick_armed(), 0)
                g.groups[0]['threshold'] = 3
                self.assertEqual(g._pick_armed(), 1)
                g.groups[0]['skip_active'] = False
                self.assertEqual(g._pick_armed(), 0)
            finally:
                g.armed_indices.clear()
                g.one_shot_indices.clear()
                g.active_group_index = None

    def test_group_item_and_order_share_accepted_window_in_both_directions(self):
        g = self.a.groups
        cfg = validate_group({})
        for before, after in [('item', 'order'), ('order', 'item')]:
            sent = time.monotonic() - .28
            g._record_accepted_send((before, 5), sent)
            due = g._response_driven_deadline(dict(type=after, id=6), cfg)
            self.assertAlmostEqual(due, sent + .801, places=5)

    async def test_group_cycle(self):
        s = self.s
        actions = [{'type':'order','id':i} for i in (5,6,8,9)]
        group = validate_group({'actions':actions,'activation':'toggle'})
        for row in actions:
            self.a.groups.orders[row['id']] = dict(unlocked=True,cooldown=60000)
        self.a.groups.groups = [group]
        self.a.set_group_state(0, True)
        for expected,code in [(5,17),(5,0),(6,0),(8,0),(9,0)]:
            await asyncio.wait_for(s.up_writer.ready.wait(), 2)
            s.up_writer.ready.clear()
            packet = s.up_writer.sent[-1][1]
            self.assertEqual(struct.unpack_from('>Hi',packet,13),(1579,expected))
            self.a.observe('in',1580,struct.pack('>iB',expected,code))
            if not code:
                self.a.observe('in',1581,struct.pack('>ii',expected,60000))
                self.a.observe('in',1586,struct.pack('>h',800))
        stamps = [t for t,_ in s.up_writer.sent]
        self.assertLess(stamps[1]-stamps[0],.1)
        self.assertTrue(all(.800 <= b-a < .90 for a,b in zip(stamps[1:], stamps[2:])))
        await asyncio.sleep(.08)
        self.assertEqual(len(s.up_writer.sent),5)
        self.a.observe('in',1581,struct.pack('>ii',5,0))
        await asyncio.wait_for(s.up_writer.ready.wait(), 1.1)
        self.assertEqual(struct.unpack_from('>Hi',s.up_writer.sent[-1][1],13),(1579,5))
        self.a.stop_all()
        print('order gaps (ms)', [round((b-a)*1000,2) for a,b in zip(stamps,stamps[1:])])
