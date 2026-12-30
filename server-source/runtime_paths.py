"""Read-only bundled assets and persistent per-user application data."""

import os
import sys
from pathlib import Path


SOURCE_ROOT = Path(__file__).resolve().parent
BUNDLE_ROOT = Path(getattr(sys, '_MEIPASS', SOURCE_ROOT))
DATA_ROOT = (Path(sys.executable).resolve().parent / 'config'
             if getattr(sys, 'frozen', False) else SOURCE_ROOT)
DATA_ROOT.mkdir(parents=True, exist_ok=True)
(DATA_ROOT / 'logs').mkdir(exist_ok=True)


def asset(*parts):
    return BUNDLE_ROOT.joinpath(*parts)


def data(*parts):
    return DATA_ROOT.joinpath(*parts)
