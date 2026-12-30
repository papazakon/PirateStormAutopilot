import asyncio
import threading
import time
import struct
from server_events import update_world
import unittest
from types import SimpleNamespace

from server import GameSession, Rule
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
