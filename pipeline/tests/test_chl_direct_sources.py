"""A recent real satellite look must beat gap-fill, or the app's observed-only
chl map (which hides gap-fill) goes blank while real pixels exist."""
from __future__ import annotations

import re
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import chl_blend as cb  # noqa: E402

END = date(2027, 1, 1)
NAN = np.nan


def _res(priority, *frames):
    """frames: (age_days, value of cell [0,0], value of every other cell)"""
    src = cb.ChlSource(id=f"p{priority}", label="x", priority=priority, max_back=7, fetcher=None)
    out = cb._SourceResult(source=src)
    for age, first, rest in frames:
        g = np.full((cb.OUT_H, cb.OUT_W), rest, dtype=np.float32)
        g[0, 0] = first
        out.frames.append(g)
        out.dates.append(END - timedelta(days=age))
    return out


def test_recent_direct_pixel_beats_fresher_gap_fill_in_either_order():
    gap, direct = _res(6, (1, .5, .5)), _res(7, (2, .2, NAN))
    for order in ([gap, direct], [direct, gap]):
        v, age, src, _ = cb._blend_freshest(order, END, 1)
        assert (src[0, 0], age[0, 0]) == (7, 2) and np.isclose(v[0, 0], .2)
        assert (src[1, 1], age[1, 1]) == (6, 1), "cloudy cells stay gap-fill, and say so"


def test_old_direct_pixel_does_not_beat_gap_fill():
    _, _, src, _ = cb._blend_freshest([_res(6, (1, .5, .5)), _res(7, (4, .2, .2))], END, 1)
    assert (src == 6).all()


def test_each_direct_day_fills_its_own_gaps_with_its_own_age():
    _, age, src, stats = cb._blend_freshest([_res(7, (2, .2, NAN), (3, .9, .3), (5, .9, .9))], END, 1)
    assert age[0, 0] == 2 and age[1, 1] == 3 and (src == 7).all()
    assert stats["p7"]["frames_used"] == 2 and stats["p7"]["age_days"] == 2


def test_gap_fill_codes_and_freshness_match_the_app():
    js = (ROOT.parent / "src/lib/loaders/scalarPng.js").read_text(encoding="utf-8")
    codes = re.search(r"GAP_FILL_SOURCE_CODES = new Set\(\[([\d, ]+)\]\)", js).group(1)
    assert {int(c) for c in codes.split(",")} == cb.GAP_FILL_PRIORITIES
    assert int(re.search(r"OBSERVED_FRESH_DAYS = \{ chl: (\d+) \}", js).group(1)) == cb.DIRECT_FRESH_DAYS
