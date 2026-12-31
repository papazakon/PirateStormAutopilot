import asyncio
import threading
import time
import struct
from server_events import update_world
import unittest
from types import SimpleNamespace

from server import GameSession, Rule, take_frame
from server_runtime import ServerAutomation


class FakeWriter:
    def __init__(self):
        self.blocks = []

    def write(self, block):
        self.blocks.append(bytes(block))

    async def drain(self):
        pass


class FakeRelay:
    def __init__(self):
        self.events = []
        self.repair_completions = []

    def event(self, kind, **fields):
        self.events.append((kind, fields))

    def runtime_repair_one_shot_completed(self, uid):
        self.repair_completions.append(uid)


class OneShotFinisherTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconfigure_keeps_current_target_already_fired(self):
        relay = FakeRelay()
        session = GameSession(relay, 'test', None, None)
        session.uid = 7
        session.in_harbor = False
        session.selected = 42
        session.last_hp[42] = 500
        session.up_writer = FakeWriter()
        session.last_forwarded_seq = 10

        await session.arm(None, 1000, 0, rocket_id=59)
        self.assertEqual(len(session.up_writer.blocks), 1)
        await session.arm(None, 1200, 0, rocket_id=59)
        self.assertEqual(len(session.up_writer.blocks), 1)
        self.assertEqual(session.rule.fired_target, 42)
        await session.cancel()

    async def test_first_confirmed_attack_clears_rule_without_pulse(self):
        relay = FakeRelay()
        session = GameSession(relay, 'test', None, None)
        session.uid = 7
        session.in_harbor = False
        session.selected = 42
        session.last_hp[42] = 500
        session.hp_seen[42] = time.monotonic()
        session.up_writer = FakeWriter()
        session.last_forwarded_seq = 10
        session.rule = Rule(42, 1000, None, one_shot=True)

        await session._maybe_fire_locked(42, 500)

        self.assertIsNotNone(session.rule)
        self.assertEqual(session.finisher_fire_revision, 0)
        pending = bytearray(session.up_writer.blocks[0])
        message_ids = []
        while frame := take_frame(pending):
            message_ids.append(int.from_bytes(frame[13:15], 'big'))
        self.assertEqual(message_ids, [1023])
        await session._maybe_fire_locked(42, 500)
        session.confirm_attack(43, time.monotonic())
        self.assertEqual(session.finisher_fire_revision, 0)
        hit = struct.pack('>IIBhBiB', 7, 42, 1, 0, 0, 200, 0)
        update_world(session, [(1025, hit)], time.monotonic())
        self.assertIsNone(session.rule)
        self.assertIsNone(session.attack_pulse_task)
        self.assertEqual(session.finisher_fire_revision, 1)
        self.assertEqual(len(session.up_writer.blocks), 1)
        self.assertIn('finisher_one_shot_completed',
                      [kind for kind, _fields in relay.events])

    async def test_finisher_sends_attack_before_selected_rocket(self):
        relay = FakeRelay()
        session = GameSession(relay, 'test', None, None)
        session.uid = 7
        session.in_harbor = False
        session.selected = 42
        session.last_hp[42] = 500
        session.up_writer = FakeWriter()
        session.last_forwarded_seq = 10
        session.rule = Rule(42, 1000, None, rocket_id=59, one_shot=True)

        await session._maybe_fire_locked(42, 500)

        pending = bytearray(session.up_writer.blocks[0])
        message_ids = []
        while frame := take_frame(pending):
            message_ids.append(int.from_bytes(frame[13:15], 'big'))
        self.assertEqual(message_ids, [1023, 1130])

    async def test_selection_change_drops_stale_pending_and_fires_new_target(self):
        relay = FakeRelay()
        session = GameSession(relay, 'test', None, None)
        session.uid = 7
        session.in_harbor = False
        session.selected = 42
        session.last_hp.update({42: 500, 43: 400})
        session.up_writer = FakeWriter()
        session.last_forwarded_seq = 10
        session.rule = Rule(42, 1000, None, one_shot=True)

        await session._maybe_fire_locked(42, 500)
        self.assertEqual(session.rule.pending_target, 42)

        session.selected = 43
        session._retarget_finisher_locked(43)
        await session._maybe_fire_locked(43, 400)

        self.assertEqual(session.rule.target, 43)
        self.assertEqual(session.rule.pending_target, 43)
        self.assertEqual(len(session.up_writer.blocks), 2)
        session.confirm_attack(42, time.monotonic())
        self.assertIsNotNone(session.rule)
        session.confirm_attack(43, time.monotonic())
        self.assertIsNone(session.rule)

    async def test_late_authoritative_confirmation_completes_current_target(self):
        relay = FakeRelay()
        session = GameSession(relay, 'test', None, None)
        session.uid = 7
        session.in_harbor = False
        session.selected = 42
        session.last_hp[42] = 500
        session.up_writer = FakeWriter()
        session.last_forwarded_seq = 10
        session.rule = Rule(42, 1000, None, one_shot=True)

        await session._maybe_fire_locked(42, 500)
        session.rule.pending_since -= 30
        session.confirm_attack(42, time.monotonic())

        self.assertIsNone(session.rule)
        self.assertEqual(session.finisher_fire_revision, 1)


class FakeRepair:
    active = False
    pending = False

    def observe(self, _event):
        self.active = True


class FakeGroups:
    selected = None
    target_valid = False
    def apply(self, _event):
        pass


class OneShotRepairTests(unittest.TestCase):
    def test_confirmed_repair_disables_server_mode(self):
        relay = FakeRelay()
        automation = ServerAutomation.__new__(ServerAutomation)
        automation.session = SimpleNamespace(
            uid=9, selected=None, last_hp={}, relay=relay)
        automation.keeper = SimpleNamespace(lock=threading.RLock())
        automation.groups = FakeGroups()
        automation.repair_changed = asyncio.Event()
        automation.repair = FakeRepair()
        automation.repair_enabled = True
        automation.repair_one_shot = True

        automation.observe('in', 1072)

        self.assertFalse(automation.repair_enabled)
        self.assertFalse(automation.repair_one_shot)
        self.assertEqual(relay.repair_completions, [9])


if __name__ == '__main__':
    unittest.main()
