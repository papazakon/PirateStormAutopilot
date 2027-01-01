"""Online terrain evidence for the 4800 x 4800 Ballad map.

Samples describe destinations, never a ban on approaching a chest. Unknown
water is usable. Interpolate only inside a short neighbourhood with support.
"""
import asyncio
import base64
import json
import math
import os
import tempfile
from pathlib import Path


class BalladChart:
    CELL = 24
    # The whole grid is finite. Keep the legacy status window for .43.
    SIDE = 4800 // CELL
    LIMITS = (SIDE * SIDE, 512)
    WINDOW = 4096

    def __init__(self):
        self.green = {}
        self.red = {}
        self._mask = bytearray(self.SIDE * self.SIDE // 8)
        self._history = None
        self.version = 0
        self._display = None

    @staticmethod
    def valid(p):
        return (isinstance(p, (list, tuple)) and len(p) == 2 and
                all(type(c) is int and 0 <= c < 4800 for c in p))

    def _cell(self, p):
        return p[0] // self.CELL, p[1] // self.CELL

    def _add(self, samples, p, limit):
        key = self._cell(p)
        if samples.get(key) == p:
            return
        if samples is self.green and key not in samples:
            index = key[1] * self.SIDE + key[0]
            self._mask[index // 8] |= 1 << (index % 8)
            self._history = None
        samples.pop(key, None)
        samples[key] = p
        if len(samples) > limit:
            samples.pop(next(iter(samples)))
        self.version += 1
        self._display = None

    def water(self, p):
        if not self.valid(p):
            return
        p = tuple(p)
        if self.red:
            for key, q in list(self.red.items()):
                if math.dist(p, q) <= 38:
                    del self.red[key]
                    self.version += 1
                    self._display = None
        self._add(self.green, p, self.LIMITS[0])

    def rejected(self, p):
        if not self.valid(p):
            return
        x, y = self._cell(p)
        for i in range(x-2, x+3):
            for j in range(y-2, y+3):
                g = self.green.get((i, j))
                if g and math.dist(g, p) <= 38:
                    return
        self._add(self.red, tuple(p), self.LIMITS[1])

    def risky(self, p):
        if not self.red:
            return False
        # A vote fades with distance. One failed point only affects its
        # immediate vicinity. A chain needs support from both sides.
        near = [(math.dist(p, q), q) for q in self.red.values()
                if abs(q[0] - p[0]) <= 145 and abs(q[1] - p[1]) <= 145]
        if not near:
            return False
        near.sort()
        d, q = near[0]
        if d > 145:
            return False
        score = sum(1 / (1 + (gap / 56) ** 2) for gap, _ in near[:5])
        between = any(gap < 145 and math.dist(q, other) < 210 and
                      (q[0]-p[0])*(other[0]-p[0]) + (q[1]-p[1])*(other[1]-p[1]) < 0
                      for gap, other in near[1:5])
        if d > 38 and not (score >= 1.5 or (between and score >= .44)):
            return False
        # Neighbouring green observations override isolated failures and
        # split a previously inferred connection between two red samples.
        x, y = self._cell(p)
        support = 0.
        for i in range(x-5, x+6):
            for j in range(y-5, y+6):
                g = self.green.get((i, j))
                if g:
                    distance = math.dist(p, g)
                    if distance <= max(36, d):
                        return False
                    support += 1 / (1 + (distance / 48) ** 2)
        return d <= 38 or score > .7 * support

    def display(self):
        # Compact two-byte cells on the normal status channel. The planner
        # always uses original coordinates. Green overrides red in the UI.
        if self._display is None:
            def encode(samples):
                return base64.b64encode(bytes(c for cell in samples for c in cell)).decode('ascii')
            from itertools import islice
            recent = islice(reversed(self.green), self.WINDOW)
            self._display = (self.version, encode(recent), encode(self.red))
        return self._display

    def history(self):
        # One bit per cell, never a growing list in the status response.
        if len(self.green) <= self.WINDOW:
            return None
        if self._history is None:
            self._history = base64.b64encode(self._mask).decode('ascii')
        return self._history

    def snapshot(self):
        return dict(version=1, green=list(self.green.values()), red=list(self.red.values()))

    def restore(self, data):
        if not isinstance(data, dict) or data.get('version') != 1:
            raise ValueError('unknown chart')
        for name, limit in zip(('green', 'red'), self.LIMITS):
            rows = data.get(name)
            if not isinstance(rows, list) or len(rows) > limit or not all(map(self.valid, rows)):
                raise ValueError('invalid chart samples')
        for point in data['green']:
            self.water(point)
        for point in data['red']:
            self.rejected(point)


def read_chart(path):
    if not path.exists():
        return None
    if path.stat().st_size > 650000:
        raise ValueError('oversized chart')
    return json.loads(path.read_text(encoding='utf-8'))


def write_chart(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
    try:
        temp.write_text(json.dumps(data, separators=(',', ':')), encoding='utf-8')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def load_chart(path):
    data = read_chart(path)
    chart = BalladChart()
    if data is not None:
        chart.restore(data)
    return chart


async def maintain_chart(world, path, closing, report):
    """Single writer per owner. No disk access on the movement loop."""
    try:
        stored = await asyncio.to_thread(load_chart, path)
    except (OSError, ValueError, RecursionError) as error:
        # Keep collecting in memory. Do not overwrite an unreadable file.
        report('ballad_chart_load_failed', error=type(error).__name__)
        return
    saved = stored.version
    current = world.chart
    if current.version:
        stored.restore(current.snapshot())
    world.chart = stored
    while True:
        if not closing.is_set():
            try:
                await asyncio.wait_for(closing.wait(), 20.)
            except asyncio.TimeoutError:
                pass
        final = closing.is_set()
        version = stored.version
        if version != saved:
            try:
                await asyncio.to_thread(write_chart, path, stored.snapshot())
            except OSError as error:
                report('ballad_chart_save_failed', error=type(error).__name__)
            else:
                saved = version
        if final:
            break
