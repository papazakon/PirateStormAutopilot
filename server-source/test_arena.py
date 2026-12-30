import asyncio
import struct
import time
import unittest
from types import SimpleNamespace

from arena import Arena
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
        for now in (1, 3, 7, 12):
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

    def test_bad_action(self):
        with self.assertRaises(ValueError):
            self.a.configure(dict(enabled=True,revision=1,kind='item',id=2))
        self.assertFalse(self.a.enabled)
