"""Shared Copernicus Marine (CMEMS) daily-grid loader.

CMEMS is EU infrastructure, independent of every NOAA/NASA source, so it
keeps working through a US-federal outage. Auth comes from
COPERNICUSMARINE_SERVICE_USERNAME / _PASSWORD; without them (or without the
toolbox installed) the loader returns nothing and callers use their fallback.
"""
from __future__ import annotations

import os
import threading
import warnings
from datetime import date, timedelta

import numpy as np

_LOCK = threading.Lock()
_WINDOWS: dict[tuple, dict[date, np.ndarray]] = {}


def have_credentials() -> bool:
    return bool(os.environ.get("COPERNICUSMARINE_SERVICE_USERNAME")
                and os.environ.get("COPERNICUSMARINE_SERVICE_PASSWORD"))


def split_days(ds, variable: str) -> dict[date, np.ndarray]:
    """{day: 2-D array, rows south->north, cols west->east}. All-NaN days
    are dropped. Days come from the product's own time axis, never from the
    day that was asked for."""
    var = ds[variable]
    lat = next(c for c in ("latitude", "lat") if c in var.dims)
    lon = next(c for c in ("longitude", "lon") if c in var.dims)
    var = var.sortby(lat).sortby(lon).transpose("time", lat, lon).load()
    out: dict[date, np.ndarray] = {}
    for i, t in enumerate(var["time"].values):
        arr = np.asarray(var.values[i], dtype=np.float32)
        if np.isfinite(arr).any():
            out[date.fromisoformat(str(t)[:10])] = arr
    return out


def fetch_day(dataset_id: str, variable: str, bbox: dict, d: date,
              window_days: int = 14, today: date | None = None) -> np.ndarray | None:
    """One day's grid, or None. Recent days share a single windowed request,
    so a parallel day-walk opens the remote store once instead of per day."""
    if not have_credentials():
        return None
    today = today or date.today()
    start = today - timedelta(days=window_days)
    lo, hi = (start, today) if start <= d <= today else (d, d)
    key = (dataset_id, variable, lo, hi, tuple(sorted(bbox.items())))
    with _LOCK:
        if key not in _WINDOWS:
            _WINDOWS[key] = _load(dataset_id, variable, bbox, lo, hi)
        return _WINDOWS[key].get(d)


def _load(dataset_id, variable, bbox, lo, hi) -> dict[date, np.ndarray]:
    try:
        import copernicusmarine  # optional dependency
    except ImportError:
        print("  cmems: copernicusmarine not installed - skipping", flush=True)
        return {}
    for attempt in (1, 2):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                ds = copernicusmarine.open_dataset(
                    dataset_id=dataset_id,
                    variables=[variable],
                    minimum_longitude=bbox["lng_min"],
                    maximum_longitude=bbox["lng_max"],
                    minimum_latitude=bbox["lat_min"],
                    maximum_latitude=bbox["lat_max"],
                    start_datetime=f"{lo.isoformat()}T00:00:00",
                    end_datetime=f"{hi.isoformat()}T23:59:59",
                )
                days = split_days(ds, variable)
            print(f"  cmems {dataset_id}: {len(days)} day(s) {lo}..{hi}, "
                  f"newest {max(days) if days else 'none'}", flush=True)
            return days
        except Exception as exc:  # noqa: BLE001
            print(f"  cmems {dataset_id} attempt {attempt}: "
                  f"{exc.__class__.__name__}: {exc}", flush=True)
    return {}
