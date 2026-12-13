"""
Test fixtures in the exact column layout of a PJM Data Miner 2 CSV export.

Prices come from the real exports in data/manual (Wilkinson 2156111889 and Western Hub 51288,
6 Nov - 10 Dec 2026), re-dated onto the days a test needs. Timestamps are generated in
America/New_York local time, so a re-dated 1 Nov 2026 has 25 hours (01:00 happens twice)
and 8 Mar 2026 has 23 hours (02:00 never happens), exactly as PJM publishes them.
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
MANUAL = HERE / "data"   # real PJM exports, 6 Nov - 10 Dec 2026
PLANT, HUB = 2156111889, 51288
NAMES = {PLANT: "TERRA", HUB: "WESTERN HUB"}
TZ = "America/New_York"


def _fmt(ts: pd.Series) -> pd.Series:
    """Data Miner style: 11/1/2026 5:00:00 AM (no leading zeros)."""
    return ts.apply(lambda t: f"{t.month}/{t.day}/{t.year} {(t.hour % 12) or 12}:{t.minute:02d}:{t.second:02d} {'AM' if t.hour < 12 else 'PM'}")


def real_profiles() -> dict:
    """Real hourly rows keyed by (market, pnode, date) -> 24-row frame indexed by hour-ending."""
    out = {}
    for f in MANUAL.glob("*.csv"):
        raw = pd.read_csv(f)
        mk = "da" if "total_lmp_da" in raw else "rt"
        ept = pd.to_datetime(raw["datetime_beginning_ept"], format="%m/%d/%Y %I:%M:%S %p")
        raw["d"], raw["he"] = ept.dt.date, ept.dt.hour + 1
        for (nid, d), g in raw.groupby(["pnode_id", "d"]):
            if len(g) == 24:
                out[(mk, int(nid), d)] = g.set_index("he")
    return out


def day_rows(target: date, market: str, pnode: int, src: pd.DataFrame, version: int = 1) -> pd.DataFrame:
    """Rows for one local day. A 25-hour day repeats hour-ending 2; a 23-hour day skips it."""
    local = pd.date_range(pd.Timestamp(target, tz=TZ), pd.Timestamp(target + timedelta(days=1), tz=TZ), freq="h", inclusive="left")
    utc = local.tz_convert("UTC")
    he = local.hour + 1
    s = src.reindex(he)
    sfx = market
    df = pd.DataFrame({
        "datetime_beginning_utc": _fmt(pd.Series(utc.tz_localize(None))),
        "datetime_beginning_ept": _fmt(pd.Series(local.tz_localize(None))),
        "pnode_id": pnode, "pnode_name": NAMES[pnode], "voltage": "", "equipment": "",
        "type": "HUB" if pnode == HUB else "GEN", "zone": "",
        f"system_energy_price_{sfx}": s[f"system_energy_price_{sfx}"].values,
        f"total_lmp_{sfx}": s[f"total_lmp_{sfx}"].values,
        f"congestion_price_{sfx}": s[f"congestion_price_{sfx}"].values,
        f"marginal_loss_price_{sfx}": s[f"marginal_loss_price_{sfx}"].values,
        "row_is_current": True, "version_nbr": version,
    })
    return df


def build_period(first: date, last: date, src_first: date = date(2026, 11, 6)) -> dict[str, pd.DataFrame]:
    """Re-date real days (cycling through 6 Nov - 10 Dec) onto first..last. Returns {'da': df, 'rt': df}."""
    prof = real_profiles()
    src_days = sorted({k[2] for k in prof if k[0] == "da" and k[1] == PLANT})
    out = {"da": [], "rt": []}
    d, i = first, 0
    while d <= last:
        sd = src_days[i % len(src_days)]
        for mk in ("da", "rt"):
            for nid in (PLANT, HUB):
                if (mk, nid, sd) in prof:
                    out[mk].append(day_rows(d, mk, nid, prof[(mk, nid, sd)]))
        d += timedelta(days=1); i += 1
    return {k: pd.concat(v, ignore_index=True) for k, v in out.items()}


def write(frames: dict[str, pd.DataFrame], folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for mk, df in frames.items():
        df.to_csv(folder / f"{mk}_hrl_lmps.csv", index=False)
    return folder
