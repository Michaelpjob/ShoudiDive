"""kd490 and precip must survive one upstream going quiet.

2026-11-05 NOAA's Kd490 product stopped (no fallback existed) and around
2026-12-24 PSL's rain mirror went down. Both layers froze on the live site.
No network here; live behaviour is checked by pipeline/check_feeds.py.
"""
from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pytest
import xarray as xr

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import fetch  # noqa: E402
import fetch_precip as fp  # noqa: E402
from lib import cmems  # noqa: E402

KD = fetch.LAYERS["kd490"]
BBOX = {"lat_min": 31.0, "lat_max": 33.0, "lng_min": -120.0, "lng_max": -117.0}


# ---- kd490 -------------------------------------------------------------

def test_kd490_copernicus_is_primary_and_oriented_north_up(monkeypatch):
    south_to_north = np.array([[1.0, 1.0], [2.0, 2.0]], dtype="float32")
    monkeypatch.setattr(fetch.cmems, "fetch_day", lambda *a, **k: south_to_north)
    d = date(2026, 12, 31)
    out = fetch.fetch_day("kd490", KD, d, 1)
    assert out[0, 0] == 2.0, "row 0 must be north"
    assert fetch._LAYER_SOURCE[("kd490", d)] == {"label": KD["source_label"], "fallback": False}


def test_kd490_falls_back_to_noaa_erddap(monkeypatch, tmp_path):
    urls = []
    monkeypatch.setattr(fetch, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(fetch.cmems, "fetch_day", lambda *a, **k: None)
    monkeypatch.setattr(fetch, "http_get", lambda url, **k: urls.append(url))
    assert fetch.fetch_day("kd490", KD, date(2026, 12, 31), 1) is None
    assert len(urls) == 1
    assert "coastwatch.noaa.gov" in urls[0] and "?kd_490[" in urls[0] and "[0]" in urls[0]


def _ds(days, lat):
    vals = np.stack([np.full((len(lat), 2), i + 1.0) for i in range(len(days))])
    return xr.Dataset({"KD490": (("time", "latitude", "longitude"), vals)},
                      coords={"time": np.array(days, "datetime64[ns]"),
                              "latitude": lat, "longitude": [-120.0, -119.0]})


def test_cmems_days_use_product_dates_and_drop_empty():
    ds = _ds(["2026-12-29", "2026-12-30"], [33.0, 31.0])
    ds["KD490"][1] = np.nan
    ds["KD490"][0, 0] = 9.0  # lat 33
    out = cmems.split_days(ds, "KD490")
    assert list(out) == [date(2026, 12, 29)]
    assert out[date(2026, 12, 29)][-1, 0] == 9.0, "rows must run south to north"


def test_cmems_opens_once_per_window_and_needs_login(monkeypatch):
    calls = []
    today = date(2027, 1, 1)
    monkeypatch.setattr(cmems, "_WINDOWS", {})
    monkeypatch.setattr(cmems, "_load", lambda *a: calls.append(a) or {today: np.ones((2, 2))})
    monkeypatch.delenv("COPERNICUSMARINE_SERVICE_USERNAME", raising=False)
    assert cmems.fetch_day("ds", "KD490", BBOX, today, today=today) is None and not calls
    monkeypatch.setenv("COPERNICUSMARINE_SERVICE_USERNAME", "u")
    monkeypatch.setenv("COPERNICUSMARINE_SERVICE_PASSWORD", "p")
    got = [cmems.fetch_day("ds", "KD490", BBOX, today - timedelta(days=i), today=today) for i in range(5)]
    assert len(calls) == 1
    assert got[0] is not None and got[1:] == [None] * 4, "a missing day must not borrow another day's grid"


# ---- precip ------------------------------------------------------------

def _raw(mm):
    rain = np.full((360, 720), mm * 10.0, dtype="<f4")
    rain[0, 0] = -999.0
    return rain.tobytes() + np.zeros((360, 720), dtype="<f4").tobytes()


def test_cpc_units_missing_and_truncation():
    g = fp.parse_cpc_grid(_raw(2.5))
    assert np.isnan(g[0, 0]) and g[1, 1] == pytest.approx(2.5)
    with pytest.raises(ValueError):
        fp.parse_cpc_grid(_raw(1)[:-4])


def test_cpc_week_spans_new_year(monkeypatch):
    monkeypatch.setattr(fp, "_get_cpc_day",
                        lambda d: fp.parse_cpc_grid(_raw(1)) if d <= date(2026, 12, 31) else None)
    summed, lats, lngs, days = fp.fetch_7day_sum(date(2027, 1, 2))
    assert days[0] == date(2026, 12, 25) and days[-1] == date(2026, 12, 31)
    assert lats[0] > lats[-1] and lngs[0] < lngs[-1] < 0
    assert summed == pytest.approx(7.0)


def test_cpc_gap_falls_through_to_psl(monkeypatch):
    monkeypatch.setattr(fp, "_get_cpc_day",
                        lambda d: None if d == date(2026, 12, 28) else fp.parse_cpc_grid(_raw(1)))
    with pytest.raises(RuntimeError, match="gaps"):
        fp.fetch_cpc_direct(date(2027, 1, 1))


def test_psl_joins_years_when_new_file_is_missing_or_short(monkeypatch):
    def year_ds(days):
        return xr.Dataset({"precip": (("time", "lat", "lon"), np.ones((len(days), 2, 2)))},
                          coords={"time": np.array(days, "datetime64[ns]"), "lat": [40.0, 30.0], "lon": [230.0, 240.0]})
    old = year_ds([f"2026-12-{d}" for d in range(20, 32)])
    new = year_ds(["2027-01-01", "2027-01-02"])

    monkeypatch.setattr(fp.xr, "open_dataset", lambda u: old if "2026" in u else new)
    assert fp.fetch_psl(date(2027, 1, 3))[3][-1] == date(2027, 1, 2)

    def only_old(u):
        if "2026" in u:
            return old
        raise OSError("404")
    monkeypatch.setattr(fp.xr, "open_dataset", only_old)
    arr, lats, _, days = fp.fetch_psl(date(2027, 1, 2))
    assert days[-1] == date(2026, 12, 31) and len(days) == 7 and lats[0] < lats[-1]


# ---- kd490 must not silently start driving viz --------------------------

def test_new_kd490_source_is_held_out_of_the_viz_blend():
    import fetch_visibility as fv
    def usable(src):
        return fv.kd490_usable_for_viz({"layers": {"kd490": {"source": src}}})
    assert not usable(KD["source_label"])
    assert usable(KD["fallbacks"][0]["source_label"])
    assert not usable("noaacwNPPN20S3AkdSCIDINEOFDaily"), "written upside down before 2027-01-01"
    assert not usable(None) and not fv.kd490_usable_for_viz({})


# ---- north is up whichever way the file stores latitude ------------------

@pytest.mark.parametrize("lats", [[31.8, 36.9, 42.0], [42.0, 36.9, 31.8]])
def test_erddap_grids_are_north_up_for_both_latitude_orders(tmp_path, monkeypatch, lats):
    import chl_blend as cb
    d = date(2026, 11, 5)
    vals = np.repeat(np.array(lats)[:, None], 3, axis=1)[None, None]
    def write(name, var):
        xr.Dataset({var: (("time", "altitude", "latitude", "longitude"), vals)},
                   coords={"time": np.array(["2026-11-05"], "datetime64[ns]"), "altitude": [0.0],
                           "latitude": lats, "longitude": [-128.5, -122.0, -116.8]}).to_netcdf(tmp_path / name)
    noaa = KD["fallbacks"][0]
    write(f"kd490_{noaa['dataset']}_{d}_s1.nc", "kd_490")
    write(f"chlblend_ds_{d}.nc", "chlor_a")
    monkeypatch.setattr(fetch, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cb, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(fetch.cmems, "fetch_day", lambda *a, **k: None)
    kd = fetch.fetch_day("kd490", KD, d, 1)
    chl = cb._make_noaa_erddap_fetcher("h", "ds")(d)
    assert kd[0, 0] == pytest.approx(42.0) and kd[-1, 0] == pytest.approx(31.8)
    assert chl[0, 0] > chl[-1, 0]
