"""Fetch 7-day cumulative precipitation over the bbox via OPeNDAP.

Source: NOAA CPC Global Unified Daily Precipitation V1.0. Replaces the
US-only `cpc_us_precip` product (2026-05-18) which returned ~0 mm for
any cell in baja / tropical bboxes, silently zeroing the runoff_idx
driver in viz_predict for those regions. The global version covers
everywhere at 0.5° (~50 km), updated daily, no auth needed.

2027-01-01: read from CPC itself first, with PSL's THREDDS mirror as the
backup. PSL went down around 2026-12-24 and froze this layer; the old code
also asked only for the current year's file, which breaks every January.

Earlier (2026-05-18) attempt to use NASA GPM IMERG V07B was reverted
because GES DISC's bearer-token auth requires an explicit GES DISC
application approval in the user's Earthdata Login profile (a manual
UI step we can't automate from CI). Global CPC is coarser but works
out of the box; we'll revisit IMERG once the EDL config is sorted.

Encoded output: public/data/precip_7d.png — 8-bit grayscale, 0=NaN,
1..255 maps to 0..200 mm linear. 200 mm = 7.9 inches.

Run:  python pipeline/fetch_precip.py
"""
from __future__ import annotations

import json
import sys
import warnings
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import xarray as xr
from PIL import Image

try:
    from pipeline.lib.http import http_get
    from pipeline.regions import active_region
except ModuleNotFoundError:
    from lib.http import http_get
    from regions import active_region

BBOX = active_region().bbox
GRID_W, GRID_H = 140, 110

PRECIP_RANGE_MM = (0.0, 200.0)

# CPC stores longitude in 0..360. Convert our bbox once.
CPC_LON_MIN = (BBOX["lng_min"] + 360.0) % 360.0
CPC_LON_MAX = (BBOX["lng_max"] + 360.0) % 360.0

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = active_region().data_output_dir(ROOT)


CPC_DIRECT = "https://ftp.cpc.ncep.noaa.gov/precip/CPC_UNI_PRCP/GAUGE_GLB/RT"
PSL_OPENDAP = "https://psl.noaa.gov/thredds/dodsC/Datasets/cpc_global_precip"
WINDOW_DAYS = 7
# CPC posts day D around 17:30 UTC on D+1, so the newest file is normally 1-2
# days back. Beyond this we would rather fail than publish an old week.
MAX_LAG_DAYS = 5
NLAT, NLON = 360, 720


def pdt(t):
    """numpy datetime64 → date."""
    return date(*[int(x) for x in str(t)[:10].split("-")])


def parse_cpc_grid(raw: bytes) -> np.ndarray:
    """One CPC daily file → rain in mm, (360, 720), lat -89.75 → 89.75,
    lon 0.25 → 359.75. Layout per the .ctl beside the files: little-endian
    float32, record 1 = rain in 0.1 mm/day, record 2 = gauge count,
    missing = -999."""
    want = NLAT * NLON * 4 * 2
    if len(raw) != want:
        raise ValueError(f"CPC file is {len(raw)} bytes, expected {want}")
    rain = np.frombuffer(raw, dtype="<f4", count=NLAT * NLON).reshape(NLAT, NLON)
    return np.where(rain < 0, np.nan, rain / 10.0).astype(np.float32)


def _get_cpc_day(d: date) -> np.ndarray | None:
    url = f"{CPC_DIRECT}/{d.year}/PRCP_CU_GAUGE_V1.0GLB_0.50deg.lnx.{d:%Y%m%d}.RT"
    r = http_get(url, timeout=30, retries=1)
    if r is None or r.status_code != 200:
        print(f"  CPC {d}: {'no response' if r is None else f'HTTP {r.status_code}'}")
        return None
    return parse_cpc_grid(r.content)


def fetch_cpc_direct(today: date):
    """Seven consecutive days from CPC, the producer of this dataset. A hole
    in the week raises: a 7-day total with a missing day reads as dry."""
    for lag in range(1, MAX_LAG_DAYS + 1):
        end = today - timedelta(days=lag)
        newest = _get_cpc_day(end)
        if newest is not None:
            break
    else:
        raise RuntimeError(f"no CPC file in the last {MAX_LAG_DAYS} days")
    days = [end - timedelta(days=i) for i in range(WINDOW_DAYS - 1, -1, -1)]
    grids = [_get_cpc_day(d) for d in days[:-1]] + [newest]
    missing = [str(d) for d, g in zip(days, grids) if g is None]
    if missing:
        raise RuntimeError(f"CPC week has gaps: {missing}")
    lats = -89.75 + 0.5 * np.arange(NLAT)
    lons = 0.25 + 0.5 * np.arange(NLON)
    return np.stack(grids), lats, lons, days


def fetch_psl(today: date):
    """Same dataset via PSL's yearly OPeNDAP files. In the first week of
    January the window spans two files, and the new one may not exist yet."""
    parts = []
    for year in sorted({today.year, (today - timedelta(days=WINDOW_DAYS + MAX_LAG_DAYS)).year}):
        url = f"{PSL_OPENDAP}/precip.{year}.nc"
        print(f"OPeNDAP {url}")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                with xr.open_dataset(url) as ds:
                    parts.append(ds[["precip"]].isel(time=slice(-WINDOW_DAYS, None)).load())
        except Exception as exc:  # noqa: BLE001
            print(f"  PSL {year}: {exc.__class__.__name__}")
    if not parts:
        raise RuntimeError("PSL served no yearly file")
    ds = xr.concat(parts, dim="time") if len(parts) > 1 else parts[0]
    # PSL stores lat descending; normalize both axes to ascending.
    ds = ds.sortby("time").isel(time=slice(-WINDOW_DAYS, None)).sortby("lat").sortby("lon")
    days = [pdt(t) for t in ds.time.values]
    if len(days) != WINDOW_DAYS or (days[-1] - days[0]).days != WINDOW_DAYS - 1:
        raise RuntimeError(f"PSL week has gaps: {days}")
    if (today - days[-1]).days > MAX_LAG_DAYS:
        raise RuntimeError(f"PSL newest day is {days[-1]}")
    return ds["precip"].values, ds.lat.values, ds.lon.values, days


def fetch_7day_sum(today: date | None = None):
    """Return (sum_mm[H, W] north→south, lats, lngs, day_list) over the bbox."""
    today = today or datetime.now(timezone.utc).date()
    try:
        arr, lats, lons, days = fetch_cpc_direct(today)
    except Exception as exc:  # noqa: BLE001
        print(f"  CPC direct failed ({exc}) - trying PSL")
        arr, lats, lons, days = fetch_psl(today)
    print(f"  using days: {days[0]} -> {days[-1]} ({len(days)} days)")

    yi = (lats >= BBOX["lat_min"] - 0.5) & (lats <= BBOX["lat_max"] + 0.5)
    xi = (lons >= CPC_LON_MIN - 0.5) & (lons <= CPC_LON_MAX + 0.5)
    sub = arr[:, yi][:, :, xi]
    summed = np.where(np.isfinite(sub), sub, 0.0).sum(axis=0)[::-1]
    lngs = ((lons[xi] + 180.0) % 360.0) - 180.0
    return summed.astype(np.float32), lats[yi][::-1], lngs, days


def regrid_to_bbox(src_arr, src_lats, src_lngs):
    lat_out = np.linspace(BBOX["lat_max"], BBOX["lat_min"], GRID_H)
    lng_out = np.linspace(BBOX["lng_min"], BBOX["lng_max"], GRID_W)
    grid_lng, grid_lat = np.meshgrid(lng_out, lat_out)

    src_lat_max = src_lats.max()
    src_lat_min = src_lats.min()
    src_lng_min = src_lngs.min()
    src_lng_max = src_lngs.max()
    nlat, nlng = src_arr.shape

    fy = (src_lat_max - grid_lat) / (src_lat_max - src_lat_min) * (nlat - 1)
    fx = (grid_lng - src_lng_min) / (src_lng_max - src_lng_min) * (nlng - 1)
    fy = np.clip(fy, 0, nlat - 1)
    fx = np.clip(fx, 0, nlng - 1)
    y0 = np.floor(fy).astype(int); y1 = np.minimum(y0 + 1, nlat - 1)
    x0 = np.floor(fx).astype(int); x1 = np.minimum(x0 + 1, nlng - 1)
    ty = fy - y0; tx = fx - x0
    v00 = src_arr[y0, x0]
    v10 = src_arr[y0, x1]
    v01 = src_arr[y1, x0]
    v11 = src_arr[y1, x1]
    return v00 * (1 - tx) * (1 - ty) + v10 * tx * (1 - ty) + v01 * (1 - tx) * ty + v11 * tx * ty


def encode_png(arr, lo, hi, out_path):
    valid = np.isfinite(arr) & (arr >= 0)
    scaled = (arr - lo) / (hi - lo)
    px = np.zeros(arr.shape, dtype=np.uint8)
    px[valid] = np.clip(np.round(scaled[valid] * 254 + 1), 1, 255).astype(np.uint8)
    Image.fromarray(px, mode="L").save(out_path, optimize=True)


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    summed, lats, lngs, days = fetch_7day_sum()
    grid = regrid_to_bbox(summed, lats, lngs)
    print(f"  precip 7-day: {np.nanmin(grid):.1f}-{np.nanmax(grid):.1f} mm, mean {np.nanmean(grid):.1f}")
    out_path = OUT_DIR / "precip_7d.png"
    encode_png(grid, *PRECIP_RANGE_MM, out_path)
    print(f"  wrote {out_path.name}")

    manifest_path = OUT_DIR / "manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
    else:
        manifest = {
            "bbox": [BBOX["lng_min"], BBOX["lat_min"], BBOX["lng_max"], BBOX["lat_max"]],
            "layers": {},
        }
    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    manifest.setdefault("layers", {})["precip"] = {
        "range_mm": list(PRECIP_RANGE_MM),
        "grid": {"width": GRID_W, "height": GRID_H},
        "source": "NOAA CPC Global Unified Daily Precip (7-day cumulative)",
        "generated_at": generated_at,
        "windows": {
            "now": {
                "url": "/data/precip_7d.png",
                "dates": [d.isoformat() for d in days],
            },
        },
    }
    manifest_path.write_text(json.dumps(manifest, indent=2))
    print("wrote manifest.json")


if __name__ == "__main__":
    main()
