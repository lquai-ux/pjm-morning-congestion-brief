"""
PJM Morning Congestion Brief  -  Wilkinson Solar LLC (Beaufort County, NC)
===========================================================================
Pulls hourly Day-Ahead and Real-Time LMPs (with the congestion and loss
components) for the plant's PJM node and for a reference hub, then writes a
one-page Morning Congestion Brief (.docx) for the next operating day.

One command, every morning, no code edits:

    python pjm_morning_congestion_brief.py

Options:
    python pjm_morning_congestion_brief.py --date 2026-12-15     # brief for a specific operating day
    python pjm_morning_congestion_brief.py --days 45             # longer look-back (default 30)
    python pjm_morning_congestion_brief.py --csv-dir data/manual # use CSVs exported by hand from Data Miner 2
    python pjm_morning_congestion_brief.py --sample              # bundled real data, no key needed
    python pjm_morning_congestion_brief.py --demo                # synthetic data, to test the layout offline

Data access: prices come from the GridStatus API (https://www.gridstatus.io).
Put your key in the .env file next to this script as GRIDSTATUS_API_KEY=...
(open .env in VS Code, paste, save). See README.md.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import requests

# ============================================================
#  CONFIG  (change here, or override with environment variables)
# ============================================================
HERE = Path(__file__).resolve().parent

PLANT_LABEL       = "Wilkinson Solar"
PLANT_DESCRIPTION = "Wilkinson Solar LLC · Pantego, Beaufort Co., NC · EIA plant 58468 · DOM zone"
# Wilkinson's node, found in PJM's pnode list on 13 Dec 2026:
#   2156111889  "TERRA   34.5 KV WILKSNSP"  BUS / GEN / DOM, active since 19 May 2021
#   (it replaced 2156109185 "TERRA 13.8 KV WILKSNSP", retired the same day)
PLANT_PNODE_ID    = os.getenv("PLANT_PNODE_ID", "2156111889")     # empty it in .env to search by name instead
PLANT_NAME_SEARCH = os.getenv("PLANT_NAME_SEARCH", "WILKSNSP")    # PJM abbreviates Wilkinson Solar as WILKSNSP
PLANT_ZONE        = os.getenv("PLANT_ZONE", "DOM")                # Beaufort Co. NC sits in Dominion's zone

HUB_LABEL    = "Western Hub"
HUB_PNODE_ID = int(os.getenv("HUB_PNODE_ID", "51288"))            # PJM WESTERN HUB

PROXY_LABEL    = "Dominion Hub"                                   # used only if the plant node cannot be found
PROXY_NAME     = "DOMINION HUB"                                  # pnode 35010337

LOOKBACK_DAYS = 30
SOLAR_HE      = list(range(9, 18))    # hour-ending 9..17 EPT: the hours a December solar plant actually produces
ONPEAK_HE     = list(range(8, 24))    # PJM on-peak: HE8..HE23, weekdays
CONGESTED_THRESHOLD = 5.0             # $/MWh gap in congestion component that we call "congested"

OUT_DIR   = HERE / "output"
DATA_DIR  = Path(os.getenv("BRIEF_DATA_DIR", HERE / "data"))   # tests point this at a temp folder
NODE_CACHE = DATA_DIR / "nodes.json"

NAVY = "00214F"
GOLD = "BD8D40"
FONT = "Times New Roman"

# ============================================================
#  CONSTANTS  (GridStatus API: https://docs.gridstatus.io)
# ============================================================
API_BASE  = os.getenv("GRIDSTATUS_API_BASE", "https://api.gridstatus.io/v1")
FEED_DA   = "pjm_lmp_day_ahead_hourly"   # PJM day-ahead hourly LMPs
FEED_RT   = "pjm_lmp_real_time_hourly"   # PJM real-time hourly LMPs (settlement-verified, lags a few days)
FEED_RT5  = "pjm_lmp_real_time_5_min"    # PJM real-time 5-minute LMPs: fills the last few days
# GridStatus Basic plan: 1 request/second, 30/minute. 2.1 s between calls stays under both.
MIN_SECONDS_BETWEEN_CALLS = float(os.getenv("GRIDSTATUS_MIN_INTERVAL", "2.1"))
ROWS_PER_PAGE = 50000
GS_COLUMNS = "interval_start_utc,location_id,location,lmp,energy,congestion,loss"

_last_call = [0.0]

# Data-quality ledger: filled while loading, printed to the console and summarised on the brief.
QA: dict = {}


def reset_qa() -> None:
    QA.clear()
    QA.update({"superseded_rows": 0, "duplicate_rows": 0, "notes": [], "rt_trimmed": []})


reset_qa()


# ============================================================
#  AUTH  (GridStatus: one API key, sent as the x-api-key header)
# ============================================================
PLACEHOLDER_KEYS = {"", "your_gridstatus_api_key", "paste_your_key_here"}


def load_dotenv(path: Path = HERE / ".env") -> None:
    """Tiny .env reader so you don't need python-dotenv."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def save_key_to_env(key: str, path: Path = HERE / ".env") -> None:
    """Write GRIDSTATUS_API_KEY into .env next to this script, replacing any old value."""
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    lines = [l for l in lines if not l.strip().startswith("GRIDSTATUS_API_KEY=")]
    lines.append(f"GRIDSTATUS_API_KEY={key}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)   # readable only by you
    except OSError:
        pass


def get_api_key() -> str:
    key = os.getenv("GRIDSTATUS_API_KEY", "").strip()
    if key in PLACEHOLDER_KEYS and sys.stdin.isatty():
        # First run: ask once, then remember it in .env so later runs (and the scheduler) just work.
        print("\nNo GridStatus API key saved yet. Find it at https://www.gridstatus.io (Settings > API).")
        key = input("Paste your GridStatus API key and press Enter: ").strip().strip('"').strip("'")
        if key and key not in PLACEHOLDER_KEYS:
            save_key_to_env(key)
            os.environ["GRIDSTATUS_API_KEY"] = key
            print(f"Saved. You won't be asked again (key stored in {HERE / '.env'}).\n")
    if key in PLACEHOLDER_KEYS:
        sys.exit(
            "\nERROR: no GridStatus API key found.\n"
            "  1. Sign in at https://www.gridstatus.io and copy your API key (Settings > API).\n"
            "  2. In VS Code, open the file .env in this folder and paste it after GRIDSTATUS_API_KEY=\n"
            "     (no .env yet? copy .env.example to .env first). Save the file and run again.\n"
            "  Or, without a key: python pjm_morning_congestion_brief.py --sample\n"
        )
    return key


# ============================================================
#  DOWNLOAD
# ============================================================
class ApiError(Exception):
    pass


def gs_get(dataset: str, params: dict, key: str) -> list[dict]:
    """Query a GridStatus dataset, following cursor pages, retrying, and respecting the rate limit."""
    rows: list[dict] = []
    cursor = ""
    while True:
        p = dict(params, page_size=ROWS_PER_PAGE, cursor=cursor, return_format="json", json_schema="array-of-objects")
        for attempt in range(5):
            wait = MIN_SECONDS_BETWEEN_CALLS - (time.time() - _last_call[0])
            if wait > 0:
                time.sleep(wait)
            try:
                resp = requests.get(f"{API_BASE}/datasets/{dataset}/query", params=p, timeout=120,
                                    headers={"x-api-key": key, "Accept": "application/json"})
            except (requests.ConnectionError, requests.Timeout):
                _last_call[0] = time.time()
                if attempt == 4:
                    raise
                time.sleep(5 * (attempt + 1))
                continue
            _last_call[0] = time.time()
            if (resp.status_code == 429 or resp.status_code >= 500) and attempt < 4:
                time.sleep(5 * (attempt + 1))   # rate-limited or server-side error: back off and retry
                continue
            break
        if resp.status_code in (401, 403):
            raise ApiError(f"HTTP {resp.status_code}: GridStatus rejected the API key (wrong, expired, or this dataset "
                           f"is not on your plan). Check GRIDSTATUS_API_KEY in .env")
        if resp.status_code == 429:
            raise ApiError("HTTP 429: GridStatus rate limit or monthly row quota reached")
        resp.raise_for_status()
        body = resp.json()
        data = body.get("data", [])
        if data and isinstance(data[0], list):           # array-of-arrays fallback
            cols = [c["name"] if isinstance(c, dict) else c for c in body.get("meta", {}).get("columns", [])] or GS_COLUMNS.split(",")
            data = [dict(zip(cols, r)) for r in data]
        rows.extend(data)
        meta = body.get("meta") or {}
        cursor = meta.get("cursor")
        if not data or not meta.get("hasNextPage") or not cursor:
            return rows


def utc_range(d0: date, d1: date) -> tuple[str, str]:
    """Eastern operating days d0..d1 (inclusive) as a UTC [start, end) pair. Correct on 23- and 25-hour days."""
    a = pd.Timestamp(d0, tz="America/New_York").tz_convert("UTC")
    b = pd.Timestamp(d1 + timedelta(days=1), tz="America/New_York").tz_convert("UTC")
    return a.isoformat(), b.isoformat()


def _to_dataminer(rows: list[dict], market: str) -> list[dict]:
    """GridStatus column names -> the Data Miner names the rest of the pipeline (and the CSV exports) use."""
    sfx = "da" if market == "DA" else "rt"
    return [{
        "datetime_beginning_utc": r.get("interval_start_utc"),
        "pnode_id": r.get("location_id"),
        "pnode_name": r.get("location"),
        f"total_lmp_{sfx}": r.get("lmp"),
        f"system_energy_price_{sfx}": r.get("energy"),
        f"congestion_price_{sfx}": r.get("congestion"),
        f"marginal_loss_price_{sfx}": r.get("loss"),
    } for r in rows if r.get("location_id") is not None]


def gs_lmps(dataset: str, node_ids: list[int], d0: date, d1: date, key: str, market: str) -> list[dict]:
    start, end = utc_range(d0, d1)
    params = {"start_time": start, "end_time": end, "columns": GS_COLUMNS,
              "filter_column": "location_id", "filter_operator": "in",
              "filter_value": ",".join(str(int(n)) for n in node_ids)}
    return _to_dataminer(gs_get(dataset, params, key), market)


def resolve_plant_node(key: str, force_search: bool = False) -> dict:
    """Use the configured pnode id, or find it by name once and cache it in data/nodes.json."""
    if PLANT_PNODE_ID and not force_search:
        name = "TERRA 34.5 KV WILKSNSP" if str(PLANT_PNODE_ID) == "2156111889" else f"pnode {PLANT_PNODE_ID}"
        return {"pnode_id": int(PLANT_PNODE_ID), "pnode_name": name, "proxy": False}
    if NODE_CACHE.exists() and not force_search:
        cached = json.loads(NODE_CACHE.read_text())
        if cached.get("search") == PLANT_NAME_SEARCH:
            return cached["plant"]

    # GridStatus has no node-list endpoint for PJM, so read every node's price for one recent day-ahead hour
    # (about 12,000 rows, only on this rare path) and search the names.
    print(f"  Searching PJM node names for '{PLANT_NAME_SEARCH}' ...")
    probe = date.today() - timedelta(days=1)
    a = pd.Timestamp(probe, tz="America/New_York").tz_convert("UTC") + pd.Timedelta(hours=12)
    nodes = pd.DataFrame(gs_get(FEED_DA, {"start_time": a.isoformat(), "end_time": (a + pd.Timedelta(hours=1)).isoformat(),
                                          "columns": "location_id,location,location_short_name,location_type"}, key))
    if nodes.empty:
        sys.exit("Could not read the PJM node list from GridStatus. Set PLANT_PNODE_ID in .env.")
    nodes = nodes.drop_duplicates("location_id")
    names = (nodes["location"].astype(str) + " " + nodes.get("location_short_name", pd.Series("", index=nodes.index)).astype(str)).str.upper()
    hits = nodes[names.str.contains(PLANT_NAME_SEARCH.upper(), regex=False)]

    if len(hits):
        if len(hits) > 1:
            print("  More than one match; using the first. Set PLANT_PNODE_ID in .env to choose:")
            print(hits.to_string(index=False))
        row = hits.iloc[0]
        plant = {"pnode_id": int(row["location_id"]), "pnode_name": str(row["location"]), "proxy": False}
    else:
        proxy = nodes[nodes["location"].astype(str).str.upper() == PROXY_NAME]
        if proxy.empty:
            sys.exit(f"Could not find '{PLANT_NAME_SEARCH}' or '{PROXY_NAME}' in the node list. Set PLANT_PNODE_ID in .env.")
        row = proxy.iloc[0]
        print(f"  WARNING: no node matches '{PLANT_NAME_SEARCH}'. Using {PROXY_NAME} as a proxy for the plant.")
        plant = {"pnode_id": int(row["location_id"]), "pnode_name": str(row["location"]), "proxy": True}

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    NODE_CACHE.write_text(json.dumps({"search": PLANT_NAME_SEARCH, "plant": plant}, indent=2))
    return plant


def _tidy(rows: list[dict], market: str) -> pd.DataFrame:
    """Price rows -> one tidy frame: ts (hour beginning, EPT), pnode_id, market, lmp, energy, cong, loss."""
    if not rows:
        return pd.DataFrame(columns=["ts", "pnode_id", "market", "lmp", "energy", "cong", "loss"])
    df = pd.DataFrame(rows)
    sfx = "da" if market == "DA" else "rt"
    n_in = len(df)
    if "row_is_current" in df:
        df = df[df["row_is_current"].astype(str).str.lower().isin(["true", "1"])]
    QA["superseded_rows"] += n_in - len(df)
    # Always key on UTC. Eastern local time repeats 01:00 on the fall-back day, so it cannot be a key.
    utc = pd.to_datetime(df["datetime_beginning_utc"], utc=True, format="mixed")
    df = df.assign(_utc=utc)
    # Duplicates: same node, same UTC instant. Keep the highest version (PJM's revisions), then the last row read.
    if "version_nbr" in df:
        df = df.assign(_v=pd.to_numeric(df["version_nbr"], errors="coerce").fillna(0)).sort_values("_v", kind="stable")
    before = len(df)
    df = df.drop_duplicates(["_utc", "pnode_id"], keep="last")
    QA["duplicate_rows"] += before - len(df)
    out = pd.DataFrame({
        "ts": df["_utc"].dt.floor("h"),   # 5-minute rows -> hour, floored in UTC (safe on DST days)
        "pnode_id": df["pnode_id"].astype(int),
        "market": market,
        "lmp": pd.to_numeric(df[f"total_lmp_{sfx}"], errors="coerce"),
        "energy": pd.to_numeric(df.get(f"system_energy_price_{sfx}"), errors="coerce"),
        "cong": pd.to_numeric(df[f"congestion_price_{sfx}"], errors="coerce"),
        "loss": pd.to_numeric(df[f"marginal_loss_price_{sfx}"], errors="coerce"),
    })
    out = out.groupby(["ts", "pnode_id", "market"], as_index=False).mean(numeric_only=True)
    out["ts"] = out["ts"].dt.tz_convert("America/New_York")   # convert only after the UTC hour is fixed
    return out


def today_ept() -> date:
    """Today on PJM's clock (Eastern), whatever time zone this computer is in."""
    return pd.Timestamp.now(tz="America/New_York").date()


def trim_incomplete_rt(df: pd.DataFrame, node_ids: list[int]) -> tuple[pd.DataFrame, list[date]]:
    """Drop trailing RT days that are not complete for every node, so RT always ends on a full day."""
    dropped: list[date] = []
    rt = df["market"] == "RT"
    while rt.any():
        days = df.loc[rt, "ts"].dt.date
        last = days.max()
        on_last = df[rt & (df["ts"].dt.date == last)]
        full = all(int((on_last["pnode_id"] == n).sum()) >= expected_hours(last) for n in node_ids)
        if full:
            break
        dropped.append(last)
        df = df[~(rt & (df["ts"].dt.date == last))]
        rt = df["market"] == "RT"
    return df, dropped


def fetch_lmps(key: str, node_ids: list[int], d0: date, d1: date) -> pd.DataFrame:
    """DA and RT hourly LMPs for the given nodes from GridStatus.

    RT stops at the last full day: never today (only a few hours have happened), and not yesterday either
    if its last hours have not been published yet. The last days of verified RT are filled from 5-minute data.
    """
    frames = []
    ids = ", ".join(map(str, node_ids))
    print(f"  DA hourly LMPs  pnodes {ids} ...")
    frames.append(_tidy(gs_lmps(FEED_DA, node_ids, d0, d1, key, "DA"), "DA"))
    rt_end = min(d1, today_ept() - timedelta(days=1))        # yesterday at the latest
    print(f"  RT hourly LMPs  pnodes {ids}  through {rt_end} ...")
    rt = _tidy(gs_lmps(FEED_RT, node_ids, d0, rt_end, key, "RT"), "RT")
    frames.append(rt)
    # Verified RT hourly lags by a few days; fill the gap with 5-minute data, averaged to the hour.
    last_rt = rt["ts"].max().date() if len(rt) else d0 - timedelta(days=1)
    gap_start = last_rt + timedelta(days=1)
    if gap_start <= rt_end:
        print(f"  RT 5-min  pnodes {ids}  {gap_start}..{rt_end} ...")
        try:
            rows = gs_lmps(FEED_RT5, node_ids, gap_start, rt_end, key, "RT")
            frames.append(_tidy(rows, "RT").assign(unverified=True))
        except requests.HTTPError as e:
            print(f"    (skipped: {e})")
    df = pd.concat(frames, ignore_index=True)
    df["unverified"] = df["unverified"].eq(True) if "unverified" in df else False
    df, dropped = trim_incomplete_rt(df, node_ids)
    if dropped:
        QA["rt_trimmed"] = sorted(dropped)
        print(f"  RT for {', '.join(f'{d:%d %b}' for d in sorted(dropped))} not complete yet; left out (RT ends on the last full day)")
    return df


def load_manual_csvs(folder: Path) -> pd.DataFrame:
    """Read CSVs exported by hand from dataminer2.pjm.com (da_hrl_lmps / rt_hrl_lmps)."""
    by_market: dict[str, list] = {"DA": [], "RT": []}
    for f in sorted(folder.glob("*.csv")):
        raw = pd.read_csv(f)
        market = "DA" if "total_lmp_da" in raw.columns else "RT" if "total_lmp_rt" in raw.columns else None
        if market is None:
            print(f"  skipping {f.name}: no total_lmp_da / total_lmp_rt column")
            continue
        print(f"  {f.name}: {len(raw)} rows ({market})")
        by_market[market].append(raw)
    # Merge all files of one market first, so a file exported twice is caught as a duplicate.
    frames = [_tidy(pd.concat(v, ignore_index=True).to_dict("records"), mk) for mk, v in by_market.items() if v]
    if not frames:
        sys.exit(f"No usable CSVs in {folder}")
    df = pd.concat(frames, ignore_index=True)
    df["unverified"] = False
    return df


def make_demo_data(plant_id: int, hub_id: int, d0: date, d1: date) -> pd.DataFrame:
    """Synthetic prices with a realistic shape. Only for testing the layout. NOT market data."""
    rng = np.random.default_rng(7)
    hours = pd.date_range(pd.Timestamp(d0, tz="America/New_York"), pd.Timestamp(d1 + timedelta(days=1), tz="America/New_York"), freq="h", inclusive="left")
    rows = []
    for ts in hours:
        he = ts.hour + 1
        day_shape = 38 + 14 * np.exp(-((he - 8) ** 2) / 6) + 18 * np.exp(-((he - 19) ** 2) / 5)
        energy = day_shape + rng.normal(0, 3)
        solar = he in SOLAR_HE
        event = rng.random() < (0.30 if solar else 0.08)
        hub_cong = rng.normal(1.5, 1.5)
        plant_cong = rng.normal(-1.0, 1.5) - (rng.uniform(4, 18) if event else 0)
        for market, noise in (("DA", 0.0), ("RT", 1.0)):
            rt_extra = rng.normal(-2.5 if (solar and market == "RT") else 0, 4 * noise)
            for nid, cong, loss in ((hub_id, hub_cong, 0.6), (plant_id, plant_cong + rt_extra, -1.4)):
                e = energy + (rng.normal(0, 4) if market == "RT" else 0)
                rows.append({"ts": ts, "pnode_id": nid, "market": market, "energy": e, "cong": cong, "loss": loss, "lmp": e + cong + loss})
    df = pd.DataFrame(rows)
    df = df[~((df["market"] == "RT") & (df["ts"].dt.date > date.today() - timedelta(days=1)))]
    df["unverified"] = False
    return df


# ============================================================
#  COMPUTE
# ============================================================
def build_hourly(df: pd.DataFrame, plant_id: int, hub_id: int) -> pd.DataFrame:
    """One row per hour and market, with plant, hub and their spreads side by side."""
    p = df[df["pnode_id"] == plant_id].set_index(["ts", "market"])
    h = df[df["pnode_id"] == hub_id].set_index(["ts", "market"])
    j = p[["lmp", "energy", "cong", "loss", "unverified"]].merge(h[["lmp", "cong", "loss"]], left_index=True, right_index=True,
                                                                   suffixes=("_plant", "_hub"), how="inner").reset_index()
    j["basis"] = j["lmp_plant"] - j["lmp_hub"]           # what the plant earns vs the hub
    j["cong_spread"] = j["cong_plant"] - j["cong_hub"]   # the part of the basis that is congestion
    j["loss_spread"] = j["loss_plant"] - j["loss_hub"]   # the part that is losses
    j["date"] = j["ts"].dt.date
    j["he"] = j["ts"].dt.hour + 1   # hour ending, local clock. On the fall-back day HE2 occurs twice; on spring-forward HE3 never occurs.
    j["repeat_hour"] = j.groupby(["date", "market", "he"]).cumcount() > 0
    j["weekday"] = j["ts"].dt.day_of_week < 5
    j["solar"] = j["he"].isin(SOLAR_HE)
    j["onpeak"] = j["weekday"] & j["he"].isin(ONPEAK_HE)
    return j


def block_stats(x: pd.DataFrame, col: str) -> dict:
    return {
        "all": x[col].mean(),
        "solar": x.loc[x["solar"], col].mean(),
        "onpeak": x.loc[x["onpeak"], col].mean(),
    }


class InsufficientData(Exception):
    pass


def expected_hours(d: date) -> int:
    """Hours in a local Eastern day: 24, or 23 on spring-forward, or 25 on fall-back."""
    a = pd.Timestamp(d, tz="America/New_York")
    return int((pd.Timestamp(d + timedelta(days=1), tz="America/New_York") - a) / pd.Timedelta(hours=1))


def quality_check(raw: pd.DataFrame, hourly: pd.DataFrame, op_day: date, lookback: int,
                  plant_id: int, hub_id: int) -> dict:
    """Count what is late, missing, duplicated or DST-shaped in the data behind this brief."""
    notes, warn = [], False
    if QA.get("rt_trimmed"):
        notes.append(f"RT for {', '.join(f'{d:%d %b}' for d in QA['rt_trimmed'])} was not complete at download time and is left out")
    first = op_day - timedelta(days=lookback)
    win = raw[(raw["ts"].dt.date >= first) & (raw["ts"].dt.date < op_day)].copy()
    win["date"] = win["ts"].dt.date
    days = pd.date_range(first, op_day - timedelta(days=1), freq="D").date
    gaps = {}
    for (label, nid) in (("plant", plant_id), ("hub", hub_id)):
        for mk in ("DA", "RT"):
            sub = win[(win["pnode_id"] == nid) & (win["market"] == mk)]
            if sub.empty:
                gaps[(label, mk)] = None
                continue
            last = sub["date"].max()
            have = sub.groupby("date").size()
            short = {d: expected_hours(d) - int(have.get(d, 0)) for d in days if d <= last}
            short = {d: n for d, n in short.items() if n > 0}
            gaps[(label, mk)] = short
            if short:
                whole = [d for d, n in short.items() if n >= expected_hours(d)]
                part = {d: n for d, n in short.items() if d not in whole}
                if whole:
                    notes.append(f"{label} {mk}: {len(whole)} day(s) missing ({', '.join(f'{d:%d %b}' for d in whole[:4])}{'…' if len(whole) > 4 else ''})")
                if part:
                    notes.append(f"{label} {mk}: {sum(part.values())} hour(s) missing over {len(part)} day(s)"
                                 + (" (days under 20 hours are left out)" if any(expected_hours(d) - n < 20 for d, n in part.items()) else ""))
    for (label, mk), v in gaps.items():
        if v is None:
            notes.append(f"no {mk} data for the {label}" + ("; RT figures are blank" if mk == "RT" else ""))
            warn = warn or mk == "DA"
    plant_da = gaps.get(("plant", "DA"))
    if plant_da:
        missing_hours = sum(plant_da.values())
        if missing_hours > 0.2 * 24 * lookback:
            warn = True
            notes.append(f"plant DA is missing {missing_hours} of ~{24 * lookback} hours: treat every number with caution")
    dst = [d for d in days if expected_hours(d) != 24] + ([op_day] if expected_hours(op_day) != 24 else [])
    for d in dst:
        n = expected_hours(d)
        notes.append(f"{d:%d %b} is a {n}-hour day (clocks {'back' if n == 25 else 'forward'}); "
                     + ("its two 1 am hours are both kept, and averaged as HE2 on the chart" if n == 25 else "there is no HE3"))
    if QA["duplicate_rows"]:
        notes.append(f"{QA['duplicate_rows']} duplicate row(s) removed (same node and hour; highest PJM version kept)")
    if QA["superseded_rows"]:
        notes.append(f"{QA['superseded_rows']} superseded row(s) ignored (row_is_current = False)")
    pair = win[win["pnode_id"].isin([plant_id, hub_id])].groupby(["ts", "market"])["pnode_id"].nunique()
    unmatched = int((pair == 1).sum())
    if unmatched > 0:
        notes.append(f"~{unmatched} hour(s) had a price for only one of the two nodes and were left out")
    da_days = win.loc[(win["pnode_id"] == plant_id) & (win["market"] == "DA"), "date"]
    if len(da_days):
        stale = (op_day - da_days.max()).days - 1
        if stale >= 2:
            notes.append(f"latest prices are {stale} days old")
    summary = "clean: no gaps, duplicates or revisions" if not notes else "; ".join(notes[:3]) + (f"; +{len(notes) - 3} more (see console)" if len(notes) > 3 else "")
    QA["notes"] = notes
    return {"notes": notes, "summary": summary, "warn": warn}


def compute(hourly: pd.DataFrame, op_day: date, lookback: int, weight_7d: float = 0.6) -> dict:
    hist = hourly[hourly["date"] < op_day]
    # Drop partial days (e.g. an export that runs one hour into the next day) so they don't count as a full day.
    hours_per_day = hist.groupby(["date", "market"])["he"].transform("count")
    hist = hist[hours_per_day >= 20]
    da = hist[hist["market"] == "DA"]
    rt = hist[hist["market"] == "RT"]
    if da.empty or da["date"].nunique() < 7:
        raise InsufficientData(f"only {da['date'].nunique()} complete day-ahead days before {op_day}; at least 7 are needed")
    last_da_day = da["date"].max()
    last_rt_day = rt["date"].max() if len(rt) else None

    d30 = da[da["date"] > last_da_day - timedelta(days=lookback)]
    d7 = da[da["date"] > last_da_day - timedelta(days=7)]
    r30 = rt[rt["date"] > (last_rt_day or last_da_day) - timedelta(days=lookback)]
    r7 = rt[rt["date"] > (last_rt_day or last_da_day) - timedelta(days=7)]

    # RT minus DA at the plant node, same hours: did the day-ahead market price the congestion right?
    both = da.merge(rt, on=["ts", "he", "solar", "onpeak", "date"], suffixes=("_da", "_rt"))
    both["rt_minus_da_cong"] = both["cong_plant_rt"] - both["cong_plant_da"]
    both["rt_minus_da_basis"] = both["basis_rt"] - both["basis_da"]
    b7 = both[both["date"] > (last_rt_day or last_da_day) - timedelta(days=7)]
    b30 = both[both["date"] > (last_rt_day or last_da_day) - timedelta(days=lookback)]

    # Hour-of-day profiles
    prof = pd.DataFrame({
        "da30": d30.groupby("he")["basis"].mean(),
        "da7": d7.groupby("he")["basis"].mean(),
        "rt30": r30.groupby("he")["basis"].mean(),
        "p20": d30.groupby("he")["basis"].quantile(0.2),
        "p80": d30.groupby("he")["basis"].quantile(0.8),
    }).reindex(range(1, 25))

    # Tomorrow: real DA results if PJM has posted them (after ~1:30 pm EPT), otherwise an expectation
    tom = hourly[(hourly["date"] == op_day) & (hourly["market"] == "DA")]
    if len(tom) >= 20:
        # 25-hour day: the two HE2 hours are averaged into one slot. 23-hour day: HE3 stays empty.
        prof["tomorrow"] = tom.groupby("he")["basis"].mean().reindex(range(1, 25))
        tomorrow_source = "posted DA results"
    else:
        prof["tomorrow"] = (weight_7d * prof["da7"] + (1 - weight_7d) * prof["da30"])
        tomorrow_source = f"expectation ({weight_7d:.0%} last 7 days, {1 - weight_7d:.0%} last 30 days, by hour)"
    is_weekday = op_day.weekday() < 5
    tom_frame = pd.DataFrame({"he": range(1, 25), "basis": prof["tomorrow"].values})
    tom_frame["solar"] = tom_frame["he"].isin(SOLAR_HE)
    tom_frame["onpeak"] = is_weekday & tom_frame["he"].isin(ONPEAK_HE)

    congested = lambda x: (x["cong_spread"].abs() > CONGESTED_THRESHOLD).mean() if len(x) else np.nan
    days_neg_solar = (d30[d30["solar"]].groupby("date")["basis"].mean() < 0)

    worst = d30.nsmallest(1, "cong_spread")

    return {
        "op_day": op_day,
        "first_day": d30["date"].min(), "last_da_day": last_da_day, "last_rt_day": last_rt_day,
        "rt_unverified_from": rt.loc[rt["unverified"].astype(bool), "date"].min() if rt["unverified"].any() else None,
        "tomorrow_source": tomorrow_source,
        "tom": block_stats(tom_frame, "basis"),
        "da7": block_stats(d7, "basis"), "da30": block_stats(d30, "basis"),
        "rt7": block_stats(r7, "basis"), "rt30": block_stats(r30, "basis"),
        "cong7": block_stats(d7, "cong_spread"), "cong30": block_stats(d30, "cong_spread"),
        "loss30": d30["loss_spread"].mean(),
        "rtda7": block_stats(b7, "rt_minus_da_cong") if len(b7) else {"all": np.nan, "solar": np.nan, "onpeak": np.nan},
        "rtda30": block_stats(b30, "rt_minus_da_cong") if len(b30) else {"all": np.nan, "solar": np.nan, "onpeak": np.nan},
        "pct_cong7": congested(d7), "pct_cong30": congested(d30),
        "std_solar30": d30.loc[d30["solar"], "basis"].std(),
        "neg_solar_days": int(days_neg_solar.sum()), "n_days": int(days_neg_solar.size),
        "worst": worst.iloc[0].to_dict() if len(worst) else None,
        "profile": prof,
        "is_weekday": is_weekday,
    }


# ============================================================
#  SCORE  (grade past calls against what happened, and retune)
# ============================================================
WEIGHT_GRID = [round(x * 0.1, 1) for x in range(11)]   # share of the last 7 days in the blend
DEFAULT_WEIGHT = 0.6
TUNE_WINDOW = 20      # retune on the most recent 20 scored days
TUNE_MIN_DAYS = 10    # below this, keep the default
RT_FLAG = -3.0        # $/MWh: the brief warns "RT harsher than DA" when last week's RT-DA congestion is below this
MODEL_FILE = DATA_DIR / "model.json"
LEDGER_FILE = DATA_DIR / "predictions_ledger.csv"


def _complete(x: pd.DataFrame) -> pd.DataFrame:
    n = x.groupby("date")["he"].transform("count")
    return x[n >= 20]


def backtest(hourly: pd.DataFrame, before: date, min_hist: int = 7) -> pd.DataFrame:
    """Replay the brief for every past operating day D, using only what a trader knew on the morning of D-1.

    Known that morning: DA prices up to and including D-1 (posted the afternoon of D-2), RT prices up to D-2.
    Scored against: the DA and RT basis that actually settled on D.
    """
    da = _complete(hourly[(hourly["market"] == "DA") & (hourly["date"] < before)])
    rt = _complete(hourly[(hourly["market"] == "RT") & (hourly["date"] < before)])
    if da.empty:
        return pd.DataFrame()
    prof = da.groupby(["date", "he"])["basis"].mean().unstack()               # date x HE (fall-back HE2 averaged)
    da_solar = da[da["solar"]].groupby("date")["basis"].mean()
    rt_solar = rt[rt["solar"]].groupby("date")["basis"].mean() if len(rt) else pd.Series(dtype=float)
    both = da.merge(rt, on=["ts", "date", "he", "solar"], suffixes=("_da", "_rt"))
    gap = (both[both["solar"]].assign(g=lambda x: x["cong_plant_rt"] - x["cong_plant_da"]).groupby("date")["g"].mean()
           if len(both) else pd.Series(dtype=float))
    solar_cols = [h for h in SOLAR_HE if h in prof.columns]
    days = sorted(prof.index)
    rows = []
    for i, d in enumerate(days):
        prior = [x for x in days[:i] if x < d]
        if len(prior) < min_hist:
            continue
        p7 = prof.loc[prior[-7:], solar_cols].mean()
        p30 = prof.loc[prior[-30:], solar_cols].mean()
        row = {"op_day": d, "actual_da": da_solar.get(d, np.nan), "actual_rt": rt_solar.get(d, np.nan),
               "naive_yesterday": da_solar.get(prior[-1], np.nan), "naive_30d": p30.mean()}
        for w in WEIGHT_GRID:
            row[f"pred_w{w}"] = (w * p7 + (1 - w) * p30).mean()
        band = da_solar.reindex(prior[-30:]).dropna()
        row["band_lo"], row["band_hi"] = band.quantile(0.2), band.quantile(0.8)
        known_rt = [x for x in gap.index if x < d - timedelta(days=1)][-7:]
        row["rt_flag"] = bool(len(known_rt) and gap.loc[known_rt].mean() <= RT_FLAG)
        row["rt_gap_actual"] = gap.get(d, np.nan)
        rows.append(row)
    return pd.DataFrame(rows)


def score(bt: pd.DataFrame, weight: float) -> dict:
    """How the brief's morning expectation, at this weight, did over the last TUNE_WINDOW scored days."""
    scored = bt.dropna(subset=["actual_da"]).tail(TUNE_WINDOW) if len(bt) else bt
    if len(scored) == 0:
        return {"n_days": 0}
    mae = {w: float((scored[f"pred_w{w}"] - scored["actual_da"]).abs().mean()) for w in WEIGHT_GRID}
    err = scored[f"pred_w{weight}"] - scored["actual_da"]
    inside = ((scored["actual_da"] >= scored["band_lo"]) & (scored["actual_da"] <= scored["band_hi"])).mean()
    flagged = scored[scored["rt_flag"] & scored["rt_gap_actual"].notna()]
    return {
        "n_days": int(len(scored)), "from": str(scored["op_day"].min()), "to": str(scored["op_day"].max()),
        "mae": float(err.abs().mean()), "bias": float(err.mean()),
        "best_weight_in_hindsight": min(mae, key=mae.get), "mae_by_weight": {str(k): round(v, 3) for k, v in mae.items()},
        "mae_naive_yesterday": float((scored["naive_yesterday"] - scored["actual_da"]).abs().mean()),
        "mae_naive_30d": float((scored["naive_30d"] - scored["actual_da"]).abs().mean()),
        "mae_vs_rt": float((scored[f"pred_w{weight}"] - scored["actual_rt"]).abs().mean()) if scored["actual_rt"].notna().any() else None,
        "band_hit_rate": float(inside),
        "rt_flag_days": int(len(flagged)), "rt_flag_hits": int((flagged["rt_gap_actual"] < 0).sum()),
        "rt_worse_base_rate": float((scored["rt_gap_actual"].dropna() < 0).mean()) if scored["rt_gap_actual"].notna().any() else None,
    }


def walk_forward(bt: pd.DataFrame) -> dict:
    """Out-of-sample test of the challenger: each day, move the weight at most 0.1 toward the best weight
    of the previous TUNE_WINDOW days (using only those days), then predict the next day."""
    bt = bt.dropna(subset=["actual_da"]).reset_index(drop=True)
    w, adaptive, fixed = DEFAULT_WEIGHT, [], []
    for i in range(len(bt)):
        past = bt.iloc[max(0, i - TUNE_WINDOW):i]
        if len(past) >= TUNE_MIN_DAYS:
            adaptive.append(abs(bt.loc[i, f"pred_w{w}"] - bt.loc[i, "actual_da"]))
            fixed.append(abs(bt.loc[i, f"pred_w{DEFAULT_WEIGHT}"] - bt.loc[i, "actual_da"]))
        upto = bt.iloc[max(0, i + 1 - TUNE_WINDOW):i + 1]
        if len(upto) >= TUNE_MIN_DAYS:
            best = score(upto, w)["best_weight_in_hindsight"]
            w = round(float(w + np.clip(best - w, -0.1, 0.1)), 1)
    return {"n_days": len(adaptive), "mae_challenger": float(np.mean(adaptive)) if adaptive else None,
            "mae_champion": float(np.mean(fixed)) if fixed else None, "challenger_weight": w}


PROMOTE_MIN_DAYS = 20     # out-of-sample days the challenger needs before it can take over
PROMOTE_MARGIN = 0.97     # and it must beat the champion by at least 3%


def choose_weight(bt: pd.DataFrame) -> dict:
    """Champion/challenger: keep the fixed blend unless the self-tuning version has proved itself out of sample."""
    wf = walk_forward(bt) if len(bt) else {"n_days": 0}
    promote = (wf["n_days"] >= PROMOTE_MIN_DAYS and wf["mae_challenger"] is not None
               and wf["mae_challenger"] < PROMOTE_MARGIN * wf["mae_champion"])
    weight = wf["challenger_weight"] if promote else DEFAULT_WEIGHT
    if wf["n_days"] < PROMOTE_MIN_DAYS:
        reason = f"challenger has {wf['n_days']} of {PROMOTE_MIN_DAYS} out-of-sample days needed; fixed blend kept"
    elif promote:
        reason = f"challenger beat the fixed blend out of sample (${wf['mae_challenger']:.2f} vs ${wf['mae_champion']:.2f}); promoted"
    else:
        reason = f"challenger did not beat the fixed blend out of sample (${wf['mae_challenger']:.2f} vs ${wf['mae_champion']:.2f}); fixed blend kept"
    model = {"weight_7d": weight, "promoted": bool(promote), "reason": reason, "walk_forward": wf,
             "score": score(bt, weight) if len(bt) else {"n_days": 0}, "updated": datetime.now().isoformat(timespec="seconds")}
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MODEL_FILE.write_text(json.dumps(model, indent=2, default=str))
    return model


def log_prediction(m: dict, weight: float, source: str) -> None:
    """Append today's call to the ledger, so tomorrow's run can grade it against what really settled."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    row = pd.DataFrame([{"run_at": datetime.now().isoformat(timespec="seconds"), "op_day": str(m["op_day"]),
                         "kind": "posted" if m["tomorrow_source"].startswith("posted") else "expected",
                         "weight_7d": weight, "pred_solar": m["tom"]["solar"], "pred_all": m["tom"]["all"], "source": source}])
    old = pd.read_csv(LEDGER_FILE) if LEDGER_FILE.exists() else pd.DataFrame()
    pd.concat([old, row], ignore_index=True).to_csv(LEDGER_FILE, index=False)


def grade_ledger(hourly: pd.DataFrame) -> pd.DataFrame:
    """Live track record: every logged 'expected' call whose operating day has since settled."""
    if not LEDGER_FILE.exists():
        return pd.DataFrame()
    led = pd.read_csv(LEDGER_FILE)
    led = led[led["kind"] == "expected"].drop_duplicates("op_day", keep="last")
    da = _complete(hourly[hourly["market"] == "DA"])
    actual = da[da["solar"]].groupby("date")["basis"].mean()
    actual.index = actual.index.map(str)
    led["actual_da"] = led["op_day"].map(actual)
    led = led.dropna(subset=["actual_da"])
    led["miss"] = led["pred_solar"] - led["actual_da"]
    return led


# ============================================================
#  WRITE  (plain-language text, chart, one-page .docx)
# ============================================================
def money(v: float) -> str:
    if v is None or pd.isna(v):
        return "n/a"
    return f"{'-' if v < 0 else '+'}${abs(v):,.2f}"


def rel(v: float, ref: str = "the hub") -> str:
    if v is None or pd.isna(v):
        return "n/a"
    if abs(v) < 0.25:
        return f"roughly level with {ref}"
    return f"${abs(v):,.2f} {'below' if v < 0 else 'above'} {ref}"


def write_text(m: dict, plant_label: str) -> dict:
    t, d7, d30 = m["tom"], m["da7"], m["da30"]
    trend = d7["solar"] - d30["solar"]
    if abs(trend) < 1:
        trend_txt = "in line with the month"
    elif trend < 0:
        trend_txt = f"${abs(trend):.2f} wider than the 30-day average, so the discount is growing"
    else:
        trend_txt = f"${trend:.2f} narrower than the 30-day average, so the discount is easing"

    cong_share = (m["cong30"]["solar"] / d30["solar"]) if d30["solar"] and not pd.isna(d30["solar"]) else np.nan
    driver = ("congestion, not losses, is doing most of the work" if not pd.isna(cong_share) and abs(cong_share) >= 0.5
              else "losses, more than congestion, explain most of the gap")

    word = "posted" if m["tomorrow_source"].startswith("posted") else "expected"
    call = (
        f"Tomorrow {plant_label} is {word} to settle {rel(t['solar'])} in the solar hours "
        f"(HE{SOLAR_HE[0]}–HE{SOLAR_HE[-1]}), and {rel(t['all'])} across the whole day. "
        f"Over the last week the solar-hour basis has run {trend_txt}. "
        f"Hence the question for the desk is not whether the node prices below {HUB_LABEL}, "
        f"it has done so on {m['neg_solar_days']} of the last {m['n_days']} days, but by how much, and "
        f"{driver}."
    )
    jump = t["solar"] - d7["solar"]
    if word == "posted" and abs(jump) > 5:
        lead = (f"Tomorrow breaks the recent pattern: the posted day-ahead solar-hour basis is ${abs(jump):.2f} "
                f"{'wider' if jump < 0 else 'narrower'} than last week's average ({money(d7['solar'])}). ")
        first_end = call.index(". ") + 2
        call = call[:first_end] + lead + call[first_end:]
    rtda_call = m["rtda7"]["solar"]
    if not pd.isna(rtda_call) and rtda_call <= -3:
        call += (f" The larger risk sits in real time: over the last week the solar-hour basis in RT averaged "
                 f"{rel(m['rt7']['solar'])}, so megawatts left unsold day-ahead have been worth noticeably less.")
    elif not pd.isna(rtda_call) and rtda_call >= 3:
        call += (f" Real time has been the better market: over the last week the solar-hour basis in RT averaged "
                 f"{rel(m['rt7']['solar'])}, tighter than day-ahead.")

    rtda = m["rtda7"]["solar"]
    if pd.isna(rtda):
        rtda_txt = "Real-time data for the last week is not yet available, so the DA-versus-RT check is skipped."
    elif abs(rtda) < 1:
        rtda_txt = (f"Day-ahead has priced the node's congestion well: in the last 7 days real-time congestion in the solar hours "
                    f"came in within ${abs(rtda):.2f} of day-ahead on average.")
    elif rtda < 0:
        rtda_txt = (f"Real-time has been harsher than day-ahead: congestion at the node in the solar hours averaged "
                    f"${abs(rtda):.2f} more negative in RT than DA over the last 7 days. Energy left to sell in real time "
                    f"has been worth less than what cleared the day before.")
    else:
        rtda_txt = (f"Real-time has been kinder than day-ahead: congestion at the node in the solar hours averaged "
                    f"${rtda:.2f} better in RT than DA over the last 7 days, so DA has been over-pricing the constraint.")

    sc = m.get("model", {}).get("score", {})
    if sc.get("rt_flag_days") and not pd.isna(rtda) and rtda <= RT_FLAG:
        hit = sc["rt_flag_hits"] / sc["rt_flag_days"]
        base = sc.get("rt_worse_base_rate")
        rtda_txt += f" Track record of this warning: right on {sc['rt_flag_hits']} of the {sc['rt_flag_days']} days it was raised"
        if base is not None and hit <= base + 0.1:
            rtda_txt += (f", but RT came in worse than DA on {base:.0%} of all recent days anyway, so the warning adds little "
                         f"beyond that habit: RT weakness is the norm at this node, not the exception.")
        else:
            rtda_txt += f", against a {base:.0%} base rate." if base is not None else "."
    w = m["worst"]
    worst_txt = (f"Worst DA hour in the window: {pd.Timestamp(w['ts']):%a %d %b} HE{int(w['he'])}, when the congestion gap to the hub reached "
                 f"{money(w['cong_spread'])}/MWh. Spread volatility in solar hours is ${m['std_solar30']:.2f} (one standard deviation)."
                 if w else "")
    pct_txt = (f"The congestion gap exceeded ${CONGESTED_THRESHOLD:.0f}/MWh in {m['pct_cong7']:.0%} of DA hours this week, "
               f"against {m['pct_cong30']:.0%} over 30 days"
               + (", so the constraint is binding more often." if m["pct_cong7"] > m["pct_cong30"] + 0.05 else
                  ", so it is binding less often." if m["pct_cong7"] < m["pct_cong30"] - 0.05 else ", a steady pattern."))
    weekend = "" if m["is_weekday"] else " Tomorrow is a weekend day: there is no on-peak block, and lower load usually means fewer binding constraints."
    return {"call": call, "watch": [rtda_txt, pct_txt + weekend, worst_txt]}


def make_chart(m: dict, path: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"font.family": FONT, "font.size": 8.5})
    prof = m["profile"]
    x = prof.index.values
    fig, ax = plt.subplots(figsize=(7.1, 2.6), dpi=220)
    ax.axvspan(SOLAR_HE[0] - 0.5, SOLAR_HE[-1] + 0.5, color=f"#{GOLD}", alpha=0.08, lw=0)
    ax.fill_between(x, prof["p20"], prof["p80"], color=f"#{NAVY}", alpha=0.10, lw=0, label="DA, 30-day range (20th–80th pct)")
    ax.axhline(0, color="#000000", lw=0.6)
    ax.plot(x, prof["da30"], color=f"#{NAVY}", lw=1.6, label="DA basis, 30-day avg")
    ax.plot(x, prof["rt30"], color=f"#{NAVY}", lw=1.1, ls=(0, (3, 2)), label="RT basis, 30-day avg")
    ax.plot(x, prof["da7"], color=f"#{GOLD}", lw=1.6, label="DA basis, last 7 days")
    ax.plot(x, prof["tomorrow"], color="#000000", lw=0, marker="o", ms=2.8, label="Tomorrow (" + ("posted DA" if m["tomorrow_source"].startswith("posted") else "expected") + ")")
    ax.set_xlim(0.5, 24.5)
    ax.set_xticks(range(1, 25))
    ax.set_xlabel("Hour ending (EPT)   ·   shaded gold = solar hours")
    ax.set_ylabel("$/MWh vs hub")
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    ax.grid(axis="y", color="#000000", alpha=0.08, lw=0.5)
    ax.legend(loc="lower left", ncol=3, fontsize=7, frameon=False, bbox_to_anchor=(0, 1.0))
    fig.tight_layout(pad=0.3)
    fig.savefig(path)
    plt.close(fig)


def brief_content(m: dict, text: dict, plant: dict, demo: bool) -> dict:
    """Everything the brief says, built once, so the PDF, HTML and Word versions can never disagree."""
    plant_name = f"{PROXY_LABEL} (proxy: plant node not found)" if plant.get("proxy") else f"{plant['pnode_name']} (pnode {plant['pnode_id']})"
    notes = list(m.get("banners", []))
    stale_days = (m["op_day"] - m["last_da_day"]).days - 1
    if stale_days >= 2:
        notes.append(f"The latest prices in this brief are from {m['last_da_day']:%a %d %b}, {stale_days} days before the operating day. "
                     f"Read the numbers as a recent pattern, not as yesterday's market.")
    if demo:
        notes.append("DEMO RUN ON SYNTHETIC DATA. THESE ARE NOT MARKET PRICES.")
    raw_rows = [
        ("Day-ahead basis, solar hours", m["tom"]["solar"], m["da7"]["solar"], m["da30"]["solar"]),
        ("Day-ahead basis, all hours", m["tom"]["all"], m["da7"]["all"], m["da30"]["all"]),
        ("Day-ahead basis, on-peak", m["tom"]["onpeak"] if m["is_weekday"] else np.nan, m["da7"]["onpeak"], m["da30"]["onpeak"]),
        ("…of which congestion (solar hours)", np.nan, m["cong7"]["solar"], m["cong30"]["solar"]),
        ("Real-time basis, solar hours", np.nan, m["rt7"]["solar"], m["rt30"]["solar"]),
        ("RT minus DA congestion at node, solar", np.nan, m["rtda7"]["solar"], m["rtda30"]["solar"]),
    ]
    rows = [[lab, money(a) if not pd.isna(a) else "–", money(b), money(c)] for lab, a, b, c in raw_rows]
    tom_head = "Tomorrow (posted)" if m["tomorrow_source"].startswith("posted") else "Tomorrow (expected)"
    sc = m.get("model", {}).get("score", {})
    track = None
    if sc.get("n_days"):
        live = m.get("live")
        live_txt = (f" Live log: {len(live)} call(s) graded, average miss ${live['miss'].abs().mean():.2f}."
                    if live is not None and len(live) else "")
        track = (f"Replayed over the last {sc['n_days']} days, this morning estimate missed the day-ahead solar basis by "
                 f"${sc['mae']:.2f}/MWh on average (yesterday's basis alone: ${sc['mae_naive_yesterday']:.2f}; 30-day average alone: "
                 f"${sc['mae_naive_30d']:.2f}). The actual day landed inside the 20–80% range on {sc['band_hit_rate']:.0%} of days "
                 f"(a well-sized range would be ~60%). Blend {m['model']['weight_7d']:.0%}/{1 - m['model']['weight_7d']:.0%}: "
                 f"{m['model']['reason']}.{live_txt}")
    cov = (f"Window: DA {m['first_day']:%d %b} – {m['last_da_day']:%d %b %Y}; RT through "
           f"{m['last_rt_day']:%d %b %Y}" if m["last_rt_day"] else "RT not available")
    cov += (f" (unverified 5-minute data from {m['rt_unverified_from']:%d %b})." if m["rt_unverified_from"] else ".")
    footer = (f"How to read this: LMP = energy + congestion + losses. Energy is the same everywhere in PJM, so the gap between the node "
              f"and {HUB_LABEL} is only congestion and losses. Tomorrow's column is the {m['tomorrow_source']}. "
              f"Solar hours HE{SOLAR_HE[0]}–HE{SOLAR_HE[-1]}; on-peak HE8–HE23 weekdays; times EPT. {cov} "
              f"Source: {m.get('source', 'PJM')}, public data. Data check: {m['qa']['summary'] if m.get('qa') else 'n/a'}. "
              f"Generated by {Path(__file__).name} on {datetime.now():%d %b %Y %H:%M}.")
    return {
        "title": "MORNING CONGESTION BRIEF", "date": f"{m['op_day']:%A %d %B %Y}",
        "subtitle": f"{PLANT_LABEL} vs PJM {HUB_LABEL}  ·  node: {plant_name}",
        "notes": notes, "call": text["call"],
        "table_title": "Basis in numbers  ($/MWh, node minus hub; negative = the plant earns less than the hub)",
        "table_head": ["", tom_head, "Last 7 days", "Last 30 days"], "table_rows": rows,
        "track": track, "chart_title": "Hour by hour: where in the day the discount lives",
        "watch": [w for w in text["watch"] if w], "footer": footer,
    }


def _times_fonts() -> tuple[str, str, str]:
    """Register Times New Roman for the PDF if the machine has it; otherwise use the PDF's built-in Times."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.lib.fonts import addMapping
    candidates = [
        ("/System/Library/Fonts/Supplemental/Times New Roman.ttf", "/System/Library/Fonts/Supplemental/Times New Roman Bold.ttf",
         "/System/Library/Fonts/Supplemental/Times New Roman Italic.ttf", "/System/Library/Fonts/Supplemental/Times New Roman Bold Italic.ttf"),
        ("C:/Windows/Fonts/times.ttf", "C:/Windows/Fonts/timesbd.ttf", "C:/Windows/Fonts/timesi.ttf", "C:/Windows/Fonts/timesbi.ttf"),
        ("/usr/share/fonts/truetype/msttcorefonts/Times_New_Roman.ttf", "/usr/share/fonts/truetype/msttcorefonts/Times_New_Roman_Bold.ttf",
         "/usr/share/fonts/truetype/msttcorefonts/Times_New_Roman_Italic.ttf", "/usr/share/fonts/truetype/msttcorefonts/Times_New_Roman_Bold_Italic.ttf"),
    ]
    for reg, bold, ital, bi in candidates:
        if all(Path(p).exists() for p in (reg, bold, ital, bi)):
            try:
                for name, p in (("TNR", reg), ("TNR-B", bold), ("TNR-I", ital), ("TNR-BI", bi)):
                    pdfmetrics.registerFont(TTFont(name, p))
                addMapping("TNR", 0, 0, "TNR"); addMapping("TNR", 1, 0, "TNR-B")
                addMapping("TNR", 0, 1, "TNR-I"); addMapping("TNR", 1, 1, "TNR-BI")
                return "TNR", "TNR-B", "TNR-I"
            except Exception:
                pass
    return "Times-Roman", "Times-Bold", "Times-Italic"


def write_pdf(c: dict, chart: Path, path: Path) -> int:
    """One-page PDF, built directly by the tool (reportlab). Returns the page count (always 1)."""
    from html import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import (Image, KeepInFrame, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle)
    from reportlab.platypus.flowables import HRFlowable

    reg, bold, ital = _times_fonts()
    navy, gold, shade = colors.HexColor(f"#{NAVY}"), colors.HexColor(f"#{GOLD}"), colors.HexColor("#F4EEE3")
    S = lambda name, **kw: ParagraphStyle(name, fontName=kw.pop("font", reg), **kw)
    body = S("b", fontSize=10.2, leading=12.4)
    small = S("s", fontSize=8.6, leading=10.4)
    foot = S("f", font=ital, fontSize=7.4, leading=9, textColor=navy)
    head = S("h", font=bold, fontSize=9.6, leading=11, textColor=navy, spaceBefore=5)
    note = S("n", font=bold, fontSize=9, leading=11, textColor=gold, spaceBefore=2)
    cell = S("c", fontSize=9.4, leading=11)
    cellc = S("cc", fontSize=9.4, leading=11, alignment=1)
    hcell = S("hc", font=bold, fontSize=9, leading=11, textColor=colors.white, alignment=1)
    e = lambda t: escape(t, quote=False)

    width = letter[0] - 1.2 * inch
    story = [
        Paragraph(f'<font name="{bold}" size="17" color="#{NAVY}">{e(c["title"])}</font>'
                  f'<font size="12" color="#{GOLD}">&nbsp;&nbsp;&nbsp;{e(c["date"])}</font>', S("t", leading=20)),
        Paragraph(f'<font name="{ital}">{e(c["subtitle"])}</font>', S("st", fontSize=9.5, leading=12)),
        HRFlowable(width="100%", thickness=1.4, color=navy, spaceBefore=1, spaceAfter=2),
    ]
    story += [Paragraph("Note: " + e(n), note) for n in c["notes"]]

    def heading(t):
        story.extend([Paragraph(e(t.upper()), head), HRFlowable(width="100%", thickness=0.7, color=gold, spaceBefore=1, spaceAfter=3)])

    heading("The call")
    story.append(Paragraph(e(c["call"]), S("call", fontSize=10.5, leading=13)))
    heading(c["table_title"])
    data = [[Paragraph(e(h), hcell) for h in c["table_head"]]]
    for r in c["table_rows"]:
        data.append([Paragraph(e(r[0]), cell)] + [Paragraph((f"<b>{e(v)}</b>" if i == 0 and v != "–" else e(v)), cellc)
                                                    for i, v in enumerate(r[1:])])
    t = Table(data, colWidths=[3.3 * inch, 1.3 * inch, 1.3 * inch, 1.3 * inch], hAlign="LEFT")
    style = [("BACKGROUND", (0, 0), (-1, 0), navy), ("LINEBELOW", (0, -1), (-1, -1), 0.9, gold),
             ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5)]
    style += [("BACKGROUND", (0, i), (-1, i), shade) for i in range(2, len(data), 2)]
    t.setStyle(TableStyle(style))
    story.append(t)
    if c["track"]:
        story.append(Spacer(1, 3))
        story.append(Paragraph(f'<font name="{bold}" color="#{NAVY}">Track record.</font> <font name="{ital}">{e(c["track"])}</font>', small))
    heading(c["chart_title"])
    img = Image(str(chart)); ratio = img.imageHeight / img.imageWidth
    img.drawWidth, img.drawHeight = 7.25 * inch, 7.25 * inch * ratio
    story.append(img)
    heading("What to watch")
    for w in c["watch"]:
        story.append(Paragraph(e(w), S("w", fontSize=10, leading=12.2, leftIndent=11, bulletIndent=0, spaceAfter=1.5),
                               bulletText="•", ))
        story[-1].bulletFontName, story[-1].style.bulletColor = reg, gold
    story.append(HRFlowable(width="100%", thickness=0.6, color=navy, spaceBefore=5, spaceAfter=2))
    story.append(Paragraph(e(c["footer"]), foot))

    path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(str(path), pagesize=letter, leftMargin=0.6 * inch, rightMargin=0.6 * inch,
                            topMargin=0.45 * inch, bottomMargin=0.4 * inch, title=f"Morning Congestion Brief {c['date']}",
                            author=Path(__file__).name)
    frame_h = letter[1] - 0.85 * inch
    pages = []
    doc.build([KeepInFrame(width, frame_h, story, mode="shrink")],     # shrink-to-fit: always exactly one page
              onFirstPage=lambda cv, d: pages.append(1), onLaterPages=lambda cv, d: pages.append(1))
    return len(pages)


def write_html(c: dict, chart: Path, path: Path) -> None:
    """Self-contained one-page HTML (chart embedded), printable on one Letter page."""
    import base64
    from html import escape as e
    img = base64.b64encode(chart.read_bytes()).decode()
    rows = "".join(
        f"<tr><td class='l'>{e(r[0])}</td>" + "".join(f"<td>{'<b>' + e(v) + '</b>' if i == 0 and v != '–' else e(v)}</td>"
                                                      for i, v in enumerate(r[1:])) + "</tr>" for r in c["table_rows"])
    head = "".join(f"<th>{e(h)}</th>" for h in c["table_head"])
    notes = "".join(f"<p class='note'>Note: {e(n)}</p>" for n in c["notes"])
    watch = "".join(f"<li>{e(w)}</li>" for w in c["watch"])
    track = f"<p class='track'><b>Track record.</b> <i>{e(c['track'])}</i></p>" if c["track"] else ""
    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Morning Congestion Brief · {e(c['date'])}</title>
<style>
  @page {{ size: Letter; margin: 0.45in 0.6in 0.4in 0.6in; }}
  body {{ font-family: "Times New Roman", Times, serif; color: #000; max-width: 7.3in; margin: 0.4in auto; font-size: 10.2pt; line-height: 1.22; }}
  h1 {{ font-size: 17pt; color: #{NAVY}; margin: 0; }} h1 span {{ font-size: 12pt; color: #{GOLD}; font-weight: normal; margin-left: 0.6em; }}
  .sub {{ font-style: italic; font-size: 9.5pt; border-bottom: 1.6px solid #{NAVY}; padding-bottom: 2px; margin: 0 0 3px; }}
  h2 {{ font-size: 9.6pt; color: #{NAVY}; text-transform: uppercase; border-bottom: 1px solid #{GOLD}; margin: 7px 0 3px; padding-bottom: 1px; }}
  .note {{ color: #{GOLD}; font-weight: bold; font-size: 9pt; margin: 2px 0; }}
  .call {{ font-size: 10.5pt; margin: 0; }}
  table {{ border-collapse: collapse; width: 7.2in; font-size: 9.4pt; border-bottom: 1.2px solid #{GOLD}; }}
  th {{ background: #{NAVY}; color: #fff; padding: 2px 4px; }} td {{ text-align: center; padding: 1.5px 4px; }}
  td.l {{ text-align: left; width: 3.3in; }} tr:nth-child(odd) td {{ background: #F4EEE3; }}
  .track {{ font-size: 8.6pt; margin: 4px 0 0; }} .track b {{ color: #{NAVY}; }}
  img {{ width: 7.25in; display: block; }}
  ul {{ margin: 0; padding-left: 1.1em; }} li {{ margin-bottom: 2px; }} li::marker {{ color: #{GOLD}; }}
  .foot {{ font-style: italic; font-size: 7.4pt; color: #{NAVY}; border-top: 1px solid #{NAVY}; margin-top: 6px; padding-top: 2px; }}
</style></head><body>
<h1>{e(c['title'])}<span>{e(c['date'])}</span></h1>
<p class="sub">{e(c['subtitle'])}</p>
{notes}
<h2>The call</h2><p class="call">{e(c['call'])}</p>
<h2>{e(c['table_title'])}</h2>
<table><tr>{head}</tr>{rows}</table>
{track}
<h2>{e(c['chart_title'])}</h2><img alt="Basis by hour of day" src="data:image/png;base64,{img}">
<h2>What to watch</h2><ul>{watch}</ul>
<p class="foot">{e(c['footer'])}</p>
</body></html>"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")


def write_docx(c: dict, chart: Path, path: Path) -> None:
    """Editable Word version of the same one-page brief."""
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor

    navy, gold, black = RGBColor.from_string(NAVY), RGBColor.from_string(GOLD), RGBColor(0, 0, 0)
    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Inches(8.5), Inches(11)
    sec.left_margin = sec.right_margin = Inches(0.6)
    sec.top_margin, sec.bottom_margin = Inches(0.45), Inches(0.4)
    st = doc.styles["Normal"]
    st.font.name, st.font.size, st.font.color.rgb = FONT, Pt(10), black
    st.element.rPr.rFonts.set(qn("w:eastAsia"), FONT)
    st.paragraph_format.space_after = Pt(0)
    st.paragraph_format.line_spacing = 1.0

    def rule(p, color=GOLD, sz=12):
        bdr = OxmlElement("w:pBdr"); b = OxmlElement("w:bottom")
        b.set(qn("w:val"), "single"); b.set(qn("w:sz"), str(sz)); b.set(qn("w:space"), "1"); b.set(qn("w:color"), color)
        bdr.append(b); p._p.get_or_add_pPr().append(bdr)

    def para(txt="", size=10, bold=False, italic=False, color=black, after=0, before=0):
        p = doc.add_paragraph()
        p.paragraph_format.space_after, p.paragraph_format.space_before = Pt(after), Pt(before)
        if txt:
            r = p.add_run(txt); r.font.size, r.bold, r.italic, r.font.color.rgb = Pt(size), bold, italic, color
        return p

    def heading(txt):
        rule(para(txt.upper(), size=9.5, bold=True, color=navy, before=5, after=2), GOLD, 6)

    def shade(cell, fill):
        x = OxmlElement("w:shd"); x.set(qn("w:val"), "clear"); x.set(qn("w:fill"), fill); cell._tc.get_or_add_tcPr().append(x)

    p = para()
    r = p.add_run(c["title"]); r.bold, r.font.size, r.font.color.rgb = True, Pt(17), navy
    r = p.add_run(f"   {c['date']}"); r.font.size, r.font.color.rgb = Pt(12), gold
    rule(para(c["subtitle"], size=9.5, italic=True, after=1), NAVY, 14)
    for n in c["notes"]:
        para("Note: " + n, size=9, bold=True, color=gold, before=3)
    heading("The call")
    para(c["call"], size=10.5, after=1)
    heading(c["table_title"])
    tbl = doc.add_table(rows=1 + len(c["table_rows"]), cols=4)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    for i, h in enumerate(c["table_head"]):
        cell = tbl.rows[0].cells[i]; shade(cell, NAVY)
        cp = cell.paragraphs[0]; cp.alignment = WD_ALIGN_PARAGRAPH.CENTER if i else WD_ALIGN_PARAGRAPH.LEFT
        rr = cp.add_run(h); rr.bold, rr.font.size, rr.font.color.rgb = True, Pt(9), RGBColor(255, 255, 255)
    for ri, vals in enumerate(c["table_rows"], start=1):
        for ci, v in enumerate(vals):
            cell = tbl.rows[ri].cells[ci]
            cp = cell.paragraphs[0]; cp.alignment = WD_ALIGN_PARAGRAPH.CENTER if ci else WD_ALIGN_PARAGRAPH.LEFT
            rr = cp.add_run(v); rr.font.size = Pt(9.5); rr.bold = (ci == 1 and v != "–")
            if ri % 2 == 0:
                shade(cell, "F4EEE3")
    tbl.autofit = False
    for i, w in enumerate([3.3, 1.3, 1.3, 1.3]):
        tbl.columns[i].width = Inches(w)
        for row in tbl.rows:
            row.cells[i].width = Inches(w)
    borders = OxmlElement("w:tblBorders"); e = OxmlElement("w:bottom")
    e.set(qn("w:val"), "single"); e.set(qn("w:sz"), "8"); e.set(qn("w:color"), GOLD)
    borders.append(e); tbl._tbl.tblPr.append(borders)
    if c["track"]:
        p = para(size=8.5, before=2)
        r = p.add_run("Track record. "); r.bold, r.font.color.rgb, r.font.size = True, navy, Pt(8.5)
        r = p.add_run(c["track"]); r.italic, r.font.size = True, Pt(8.5)
    heading(c["chart_title"])
    doc.add_picture(str(chart), width=Inches(7.25))
    doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
    heading("What to watch")
    for line in c["watch"]:
        p = para(after=1.5)
        p.paragraph_format.left_indent = Inches(0.16); p.paragraph_format.first_line_indent = Inches(-0.16)
        r = p.add_run("■  "); r.font.color.rgb, r.font.size = gold, Pt(7)
        r = p.add_run(line); r.font.size = Pt(10)
    rule(para(before=6, size=7.5), NAVY, 6)
    p = para(c["footer"], size=7.5, italic=True)
    p.runs[0].font.color.rgb = navy
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))


# ============================================================
#  MAIN
# ============================================================
def main() -> None:
    ap = argparse.ArgumentParser(description="PJM Morning Congestion Brief")
    ap.add_argument("--date", help="operating day YYYY-MM-DD (default: tomorrow)")
    ap.add_argument("--days", type=int, default=LOOKBACK_DAYS, help="look-back window in days (default 30)")
    ap.add_argument("--csv-dir", help="folder of CSVs exported by hand from dataminer2.pjm.com")
    ap.add_argument("--demo", action="store_true", help="synthetic data, for testing the layout offline")
    ap.add_argument("--sample", action="store_true",
                    help="no key needed: real PJM data bundled in tests/data (6 Oct - 10 Dec 2026), replayed as the 06:30 brief "
                         "for the day after the last sample day")
    ap.add_argument("--morning", action="store_true",
                    help="replay what the 06:30 brief would have known: hide the operating day's DA and the previous day's RT")
    ap.add_argument("--format", default="pdf,html,docx", help="output formats, comma-separated: pdf,html,docx (default all three)")
    ap.add_argument("--out", help="output folder (default ./output)")
    args = ap.parse_args()

    load_dotenv()
    if args.sample:
        args.csv_dir, args.morning = str(HERE / "tests" / "data"), True
    op_day = date.fromisoformat(args.date) if args.date else date.today() + timedelta(days=1)
    d0 = op_day - timedelta(days=args.days + 7)   # extra days so the window is full even with RT lag
    out_dir = Path(args.out) if args.out else OUT_DIR

    banners: list[str] = []      # shown in gold under the title; any banner makes the run "degraded" (exit code 2)
    reset_qa()
    if args.demo:
        plant = {"pnode_id": 1, "pnode_name": "DEMO NODE", "proxy": False}
        raw = make_demo_data(1, HUB_PNODE_ID, d0, op_day - timedelta(days=1))
    elif args.csv_dir:
        plant_id = int(PLANT_PNODE_ID) if PLANT_PNODE_ID else None
        if plant_id is None:
            sys.exit("With --csv-dir, PLANT_PNODE_ID must be set (default 2156111889).")
        plant = {"pnode_id": plant_id, "pnode_name": "TERRA 34.5 KV WILKSNSP" if plant_id == 2156111889 else f"pnode {plant_id}", "proxy": False}
        print(f"Reading {'bundled sample' if args.sample else 'manual'} exports from {args.csv_dir} ...")
        raw = load_manual_csvs(Path(args.csv_dir))
        if args.sample and not args.date:
            per_day = raw[(raw["market"] == "DA") & (raw["pnode_id"] == plant_id)].groupby(raw["ts"].dt.date).size()
            op_day = max(d for d, n in per_day.items() if n >= 23) + timedelta(days=1)
    else:
        plant, raw = fetch_with_safeguards(op_day, d0, banners)

    print(f"\nPJM Morning Congestion Brief  |  operating day {op_day}  |  look-back {args.days} days"
          + ("  |  06:30 replay" if args.morning else "") + "\n")
    if args.morning:
        # What a trader actually had at 06:30 on the day before: DA up to op_day-1, RT up to op_day-2.
        d = raw["ts"].dt.date
        raw = raw[~(((raw["market"] == "DA") & (d >= op_day)) | ((raw["market"] == "RT") & (d >= op_day - timedelta(days=1))))]
    if raw.empty or plant["pnode_id"] not in set(raw["pnode_id"]) or HUB_PNODE_ID not in set(raw["pnode_id"]):
        sys.exit("ERROR: no data for the plant node or the hub. Check the node ids and the date range.")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tag = "demo" if args.demo else "pjm"
    if not any("last saved download" in b for b in banners):
        raw.sort_values(["pnode_id", "market", "ts"]).to_csv(DATA_DIR / f"lmps_{tag}_{op_day}.csv", index=False)

    print("Checking data ...")
    hourly = build_hourly(raw, plant["pnode_id"], HUB_PNODE_ID)
    qa = quality_check(raw, hourly, op_day, args.days, plant["pnode_id"], HUB_PNODE_ID)
    for n in qa["notes"] or ["clean: no gaps, duplicates or revisions"]:
        print(f"  - {n}")
    if qa["warn"]:
        banners.append("Data check failed: " + "; ".join(n for n in qa["notes"] if "caution" in n or n.startswith("no DA")))

    print("Scoring past calls ...")
    bt = backtest(hourly, op_day)
    model = choose_weight(bt) if not args.demo else {"weight_7d": DEFAULT_WEIGHT, "score": {"n_days": 0}, "reason": "demo"}
    sc = model["score"]
    if sc.get("n_days"):
        print(f"  last {sc['n_days']} days: average miss ${sc['mae']:.2f}/MWh (yesterday-only ${sc['mae_naive_yesterday']:.2f}, "
              f"30-day-only ${sc['mae_naive_30d']:.2f}); range hit rate {sc['band_hit_rate']:.0%}")
    print(f"  weight: {model['weight_7d']:.0%} last 7 days. {model['reason']}")
    live = grade_ledger(hourly) if not args.demo else pd.DataFrame()
    if len(live):
        print(f"  live record: {len(live)} logged call(s) graded, average miss ${live['miss'].abs().mean():.2f}")
    if len(bt) and not args.demo:
        bt.to_csv(DATA_DIR / f"scorecard_{op_day}.csv", index=False)

    print("Computing ...")
    try:
        m = compute(hourly, op_day, args.days, model["weight_7d"])
    except InsufficientData as e:
        sys.exit(f"ERROR: not enough history to write a brief: {e}.")
    m["source"] = ("synthetic demo data" if args.demo else
                   "bundled sample of PJM Data Miner 2 exports (da_hrl_lmps, rt_hrl_lmps)" if args.sample else
                   "PJM Data Miner 2 CSV exports (da_hrl_lmps, rt_hrl_lmps)" if args.csv_dir else
                   f"PJM prices via the GridStatus API ({FEED_DA}, {FEED_RT}, {FEED_RT5})")
    if args.morning:
        m["source"] += f", replayed as known at 06:30 EPT on {op_day - timedelta(days=1):%a %d %b %Y}"
    m["qa"], m["model"], m["banners"], m["live"] = qa, model, banners, live
    text = write_text(m, PLANT_LABEL)
    if not args.demo and not args.sample:
        log_prediction(m, model["weight_7d"], m["source"])

    out_dir.mkdir(parents=True, exist_ok=True)
    chart = out_dir / f"chart_{op_day}.png"
    make_chart(m, chart)
    content = brief_content(m, text, plant, args.demo)
    stem = out_dir / f"Morning_Congestion_Brief_{op_day}{'_DEMO' if args.demo else ''}"
    formats = [f.strip().lower() for f in args.format.split(",") if f.strip()]
    written = []
    if "pdf" in formats:
        pages = write_pdf(content, chart, stem.with_suffix(".pdf"))
        written.append(f"{stem.with_suffix('.pdf')}  ({pages} page)")
    if "html" in formats:
        write_html(content, chart, stem.with_suffix(".html")); written.append(str(stem.with_suffix(".html")))
    if "docx" in formats:
        write_docx(content, chart, stem.with_suffix(".docx")); written.append(str(stem.with_suffix(".docx")))
    print("\nDone.\n  " + "\n  ".join(written))
    if banners:
        print("DEGRADED RUN (exit code 2): " + " | ".join(banners))
        sys.exit(2)


def fetch_with_safeguards(op_day: date, d0: date, banners: list) -> tuple[dict, pd.DataFrame]:
    """API pull with two safety nets: a renamed or retired plant node, and an API that is down or rejects the key."""
    try:
        key = get_api_key()
        print("Resolving nodes ...")
        plant = resolve_plant_node(key)
        print(f"  plant: {plant['pnode_name']} ({plant['pnode_id']})   hub: {HUB_LABEL} ({HUB_PNODE_ID})")
        print("Downloading LMPs ...")
        raw = fetch_lmps(key, [plant["pnode_id"], HUB_PNODE_ID], d0, op_day)
        plant_rows = int((raw["pnode_id"] == plant["pnode_id"]).sum()) if len(raw) else 0
        if plant_rows < 24:
            # Safety net 1: PJM retired or renamed the node (it already happened once, in May 2021).
            print(f"  WARNING: pnode {plant['pnode_id']} returned {plant_rows} rows. Searching the pnode list by name ...")
            found = resolve_plant_node(key, force_search=True)
            if found["pnode_id"] != plant["pnode_id"]:
                more = fetch_lmps(key, [found["pnode_id"]], d0, op_day)
                raw = pd.concat([raw[raw["pnode_id"] != plant["pnode_id"]], more], ignore_index=True)
                banners.append(f"Plant node {plant['pnode_id']} returned no data; switched to {found['pnode_name']} "
                               f"({found['pnode_id']}) found by name. Confirm and set PLANT_PNODE_ID.")
                plant = found
        return plant, raw
    except (requests.RequestException, ApiError) as e:
        # Safety net 2: API down, rate-limited or key rejected. Fall back to the newest cached pull.
        cached = sorted(DATA_DIR.glob("lmps_pjm_*.csv"))
        if not cached:
            sys.exit(f"ERROR: GridStatus API failed ({e}) and there is no cached data to fall back on.")
        f = cached[-1]
        print(f"  WARNING: GridStatus API failed ({e}). Using cached data {f.name}.")
        raw = pd.read_csv(f)
        raw["ts"] = pd.to_datetime(raw["ts"], utc=True).dt.tz_convert("America/New_York")
        raw["unverified"] = raw.get("unverified", False)
        pid = int(PLANT_PNODE_ID) if PLANT_PNODE_ID else int(raw.loc[raw["pnode_id"] != HUB_PNODE_ID, "pnode_id"].iloc[0])
        banners.append(f"GridStatus API unavailable ({e}); this brief uses the last saved download, with prices through {raw['ts'].max():%d %b %Y}.")
        return {"pnode_id": pid, "pnode_name": "TERRA 34.5 KV WILKSNSP" if pid == 2156111889 else f"pnode {pid}", "proxy": False}, raw


if __name__ == "__main__":
    main()
