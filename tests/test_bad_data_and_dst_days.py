"""
Robustness tests: late, missing, duplicated and revised data, and 23/25-hour days.

Run:  python -m pytest -q
Every test builds PJM Data Miner 2 CSVs (tests/pjm_export_fixtures.py) from the real Wilkinson / Western Hub
exports in tests/data, re-dated onto the days the test needs, and pushes them through the same
functions the daily command uses.
"""
from __future__ import annotations

import contextlib
import io
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import pjm_morning_congestion_brief as cb  # noqa: E402
import pjm_export_fixtures as fx  # noqa: E402

P, H = fx.PLANT, fx.HUB
FALL_BACK = date(2026, 11, 1)      # clocks go back: 25 hours, 01:00 happens twice
SPRING_FWD = date(2026, 3, 8)      # clocks go forward: 23 hours, no 02:00


def ept(df):
    return pd.to_datetime(df["datetime_beginning_ept"], format="%m/%d/%Y %I:%M:%S %p")


def load(frames, tmp_path):
    cb.reset_qa()
    with contextlib.redirect_stdout(io.StringIO()):
        raw = cb.load_manual_csvs(fx.write(frames, tmp_path / "csv"))
    return raw, cb.build_hourly(raw, P, H)


def brief(frames, tmp_path, op_day, weight=0.6):
    raw, hourly = load(frames, tmp_path)
    qa = cb.quality_check(raw, hourly, op_day, 30, P, H)
    m = cb.compute(hourly, op_day, 30, weight)
    return raw, hourly, qa, m


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path, monkeypatch):
    """Never let a test write to the real data/ folder (ledger, model, cache)."""
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setattr(cb, "DATA_DIR", d)
    monkeypatch.setattr(cb, "MODEL_FILE", d / "model.json")
    monkeypatch.setattr(cb, "LEDGER_FILE", d / "predictions_ledger.csv")
    monkeypatch.setattr(cb, "NODE_CACHE", d / "nodes.json")


@pytest.fixture(scope="module")
def autumn():
    """3 Oct - 12 Nov 2026: 30+ days of history either side of the 1 Nov fall-back."""
    return fx.build_period(date(2026, 10, 3), date(2026, 11, 12))


# ---------------------------------------------------------------- 25-hour day: 1 Nov 2026
def test_fixture_really_has_25_hours_on_1_nov(autumn):
    d = autumn["da"]
    day = d[(d.pnode_id == P) & (ept(d).dt.date == FALL_BACK)]
    assert len(day) == 25
    assert (day["datetime_beginning_ept"] == "11/1/2026 1:00:00 AM").sum() == 2       # same local time twice...
    assert day.loc[day["datetime_beginning_ept"] == "11/1/2026 1:00:00 AM", "datetime_beginning_utc"].nunique() == 2  # ...different UTC


def test_fall_back_day_keeps_all_25_hours(autumn, tmp_path):
    raw, hourly = load(autumn, tmp_path)
    day = hourly[(hourly["date"] == FALL_BACK) & (hourly["market"] == "DA")]
    assert len(day) == 25                                  # nothing merged, nothing dropped
    assert (day["he"] == 2).sum() == 2                     # HE2 occurs twice
    assert day["repeat_hour"].sum() == 1
    assert day["ts"].is_unique                             # the two 1 am hours stay distinct (EDT vs EST)


def test_fall_back_in_history_window(autumn, tmp_path):
    _, hourly, qa, m = brief(autumn, tmp_path, date(2026, 11, 5))
    assert np.isfinite(m["da30"]["solar"])
    assert any("25-hour day" in n for n in qa["notes"])
    assert not any("missing" in n for n in qa["notes"])  # a 25-hour day is not a data gap


def test_fall_back_as_operating_day_with_posted_da(autumn, tmp_path):
    _, hourly, qa, m = brief(autumn, tmp_path, FALL_BACK)
    assert m["tomorrow_source"].startswith("posted")
    day = hourly[(hourly["date"] == FALL_BACK) & (hourly["market"] == "DA")]
    he2 = day.loc[day["he"] == 2, "basis"].mean()
    assert m["profile"].loc[2, "tomorrow"] == pytest.approx(he2)   # both 1 am hours averaged into the HE2 slot
    assert m["profile"]["tomorrow"].notna().sum() == 24


def test_fall_back_end_to_end_command(autumn, tmp_path):
    """The real one-command run, for operating day 2 Nov, with 1 Nov inside the window."""
    folder = fx.write(autumn, tmp_path / "csv")
    out = tmp_path / "out"
    r = subprocess.run([sys.executable, str(ROOT / "pjm_morning_congestion_brief.py"), "--csv-dir", str(folder),
                        "--date", "2026-11-02", "--out", str(out)],
                       capture_output=True, text=True, env={"BRIEF_DATA_DIR": str(tmp_path / "data2"), "PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert (out / "Morning_Congestion_Brief_2026-11-02.docx").exists()
    assert "25-hour day" in r.stdout


# ---------------------------------------------------------------- 23-hour day: 8 Mar 2026
def test_spring_forward_day(tmp_path):
    frames = fx.build_period(date(2026, 2, 6), date(2026, 3, 12))
    raw, hourly, qa, m = brief(frames, tmp_path, SPRING_FWD)
    day = hourly[(hourly["date"] == SPRING_FWD) & (hourly["market"] == "DA")]
    assert len(day) == 23 and 3 not in set(day["he"])
    assert np.isnan(m["profile"].loc[3, "tomorrow"])           # HE3 does not exist; left empty, not invented
    assert any("23-hour day" in n for n in qa["notes"])
    _, _, qa2, m2 = brief(frames, tmp_path, date(2026, 3, 11))  # and inside the history window
    assert not any("missing" in n for n in qa2["notes"])


# ---------------------------------------------------------------- duplicates and revisions
def test_file_exported_twice_changes_nothing(autumn, tmp_path):
    _, _, _, base = brief(autumn, tmp_path, date(2026, 11, 5))
    doubled = {k: pd.concat([v, v]) for k, v in autumn.items()}
    raw, _, qa, m = brief(doubled, tmp_path, date(2026, 11, 5))
    assert m["da30"]["solar"] == pytest.approx(base["da30"]["solar"])
    assert cb.QA["duplicate_rows"] == sum(len(v) for v in autumn.values())
    assert any("duplicate" in n for n in qa["notes"])


def test_revision_highest_version_wins(autumn, tmp_path):
    _, _, _, base = brief(autumn, tmp_path, date(2026, 11, 5))
    rev = {k: v.copy() for k, v in autumn.items()}
    day = rev["da"][(rev["da"].pnode_id == P) & (ept(rev["da"]).dt.date == date(2026, 11, 4))].copy()
    day["total_lmp_da"] -= 100
    day["version_nbr"] = 2
    rev["da"] = pd.concat([day, rev["da"]])          # v2 listed first: order must not matter
    _, _, _, m = brief(rev, tmp_path, date(2026, 11, 5))
    window_days = 30
    assert m["da30"]["solar"] == pytest.approx(base["da30"]["solar"] - 100 / window_days, abs=0.01)


def test_superseded_rows_are_ignored(autumn, tmp_path):
    _, _, _, base = brief(autumn, tmp_path, date(2026, 11, 5))
    old = autumn["da"][autumn["da"].pnode_id == P].head(48).copy()
    old["total_lmp_da"] = 9999
    old["row_is_current"] = False
    _, _, qa, m = brief({"da": pd.concat([autumn["da"], old]), "rt": autumn["rt"]}, tmp_path, date(2026, 11, 5))
    assert m["da30"]["solar"] == pytest.approx(base["da30"]["solar"])
    assert any("superseded" in n for n in qa["notes"])


# ---------------------------------------------------------------- missing data
def test_missing_hours_are_flagged(autumn, tmp_path):
    f = {k: v.copy() for k, v in autumn.items()}
    t = ept(f["da"])
    f["da"] = f["da"][~((f["da"].pnode_id == P) & (t.dt.date == date(2026, 11, 3)) & t.dt.hour.isin([10, 11, 12]))]
    _, _, qa, m = brief(f, tmp_path, date(2026, 11, 5))
    assert any("plant DA: 3 hour(s) missing" in n for n in qa["notes"])
    assert any("only one of the two nodes" in n for n in qa["notes"])
    assert np.isfinite(m["da30"]["solar"])


def test_day_under_20_hours_is_left_out(autumn, tmp_path):
    f = {k: v.copy() for k, v in autumn.items()}
    t = ept(f["da"])
    f["da"] = f["da"][~((t.dt.date == date(2026, 11, 3)) & (t.dt.hour < 6))]   # 18 hours left
    _, hourly, qa, m = brief(f, tmp_path, date(2026, 11, 5))
    assert date(2026, 11, 3) not in set(m["profile"].index)  # sanity: profile is by hour
    assert m["first_day"] <= date(2026, 11, 3) <= m["last_da_day"]
    assert any("days under 20 hours are left out" in n for n in qa["notes"])


def test_whole_day_missing(autumn, tmp_path):
    f = {k: v[ept(v).dt.date != date(2026, 11, 3)] for k, v in autumn.items()}
    _, _, qa, m = brief(f, tmp_path, date(2026, 11, 5))
    assert any("1 day(s) missing (03 Nov)" in n for n in qa["notes"])


def test_no_real_time_data(autumn, tmp_path):
    _, _, qa, m = brief({"da": autumn["da"]}, tmp_path, date(2026, 11, 5))
    assert np.isnan(m["rt30"]["solar"]) and np.isnan(m["rtda7"]["solar"])
    assert any("no RT data" in n for n in qa["notes"])


def test_plant_missing_almost_everything_raises_warning(autumn, tmp_path):
    f = {k: v.copy() for k, v in autumn.items()}
    keep = (f["da"].pnode_id != P) | (ept(f["da"]).dt.date >= date(2026, 10, 25))
    f["da"] = f["da"][keep]
    _, _, qa, _ = brief(f, tmp_path, date(2026, 11, 5))
    assert qa["warn"]


# ---------------------------------------------------------------- late data
def test_late_data_uses_expectation_and_says_stale(autumn, tmp_path):
    f = {k: v[ept(v).dt.date <= FALL_BACK] for k, v in autumn.items()}
    _, _, qa, m = brief(f, tmp_path, date(2026, 11, 5))
    assert m["tomorrow_source"].startswith("expectation")
    assert m["last_da_day"] == FALL_BACK
    assert any("3 days old" in n for n in qa["notes"])


def test_not_enough_history_stops_cleanly(autumn, tmp_path):
    raw, hourly = load(autumn, tmp_path)
    with pytest.raises(cb.InsufficientData):
        cb.compute(hourly, date(2026, 10, 6), 30)


# ---------------------------------------------------------------- self-scoring
def test_backtest_has_no_lookahead(autumn, tmp_path):
    """The call for day D must not change if prices on D or later change."""
    _, hourly = load(autumn, tmp_path)
    d = date(2026, 11, 2)
    bt1 = cb.backtest(hourly, date(2026, 11, 13)).set_index("op_day")
    future = hourly.copy()
    future.loc[future["date"] >= d, "basis"] += 500
    bt2 = cb.backtest(future, date(2026, 11, 13)).set_index("op_day")
    assert bt1.loc[d, "pred_w0.6"] == pytest.approx(bt2.loc[d, "pred_w0.6"])
    assert bt2.loc[d, "actual_da"] == pytest.approx(bt1.loc[d, "actual_da"] + 500)


def test_champion_kept_until_challenger_proves_itself(autumn, tmp_path):
    _, hourly = load(autumn, tmp_path)
    model = cb.choose_weight(cb.backtest(hourly, date(2026, 11, 13)))
    assert model["weight_7d"] == cb.DEFAULT_WEIGHT and not model["promoted"]
    assert cb.MODEL_FILE.exists()


def test_ledger_grades_past_calls(autumn, tmp_path):
    _, hourly = load(autumn, tmp_path)
    m = cb.compute(hourly, date(2026, 11, 5), 30)
    m["tomorrow_source"] = "expectation"
    cb.log_prediction(m, 0.6, "test")
    graded = cb.grade_ledger(hourly)
    assert len(graded) == 1 and np.isfinite(graded["miss"].iloc[0])


# ---------------------------------------------------------------- production safeguards
def test_api_failure_falls_back_to_cache(autumn, tmp_path, monkeypatch):
    raw, _ = load(autumn, tmp_path)
    raw.to_csv(cb.DATA_DIR / "lmps_pjm_2026-11-05.csv", index=False)
    monkeypatch.setattr(cb, "get_api_key", lambda: "k")
    def boom(*a, **k):
        raise cb.ApiError("HTTP 401: key rejected")
    monkeypatch.setattr(cb, "resolve_plant_node", boom)
    banners = []
    plant, cached = cb.fetch_with_safeguards(date(2026, 11, 6), date(2026, 10, 1), banners)
    assert plant["pnode_id"] == P and len(cached) == len(raw)
    assert banners and "last saved download" in banners[0] and "12 Nov 2026" in banners[0]


def test_retired_node_is_found_by_name(autumn, tmp_path, monkeypatch):
    raw, _ = load(autumn, tmp_path)
    new_id = 999
    monkeypatch.setattr(cb, "get_api_key", lambda: "k")
    monkeypatch.setattr(cb, "resolve_plant_node",
                        lambda key, force_search=False: ({"pnode_id": new_id, "pnode_name": "TERRA NEW WILKSNSP", "proxy": False}
                                                         if force_search else {"pnode_id": P, "pnode_name": "old", "proxy": False}))
    def fetch(key, ids, d0, d1):
        if ids == [new_id]:
            return raw[raw.pnode_id == P].assign(pnode_id=new_id)
        return raw[raw.pnode_id == H]          # the old plant node returns nothing
    monkeypatch.setattr(cb, "fetch_lmps", fetch)
    banners = []
    plant, out = cb.fetch_with_safeguards(date(2026, 11, 6), date(2026, 10, 1), banners)
    assert plant["pnode_id"] == new_id and (out.pnode_id == new_id).sum() > 0
    assert "switched to" in banners[0]


# ---------------------------------------------------------------- the real 1 Nov 2026 export from PJM
def test_real_pjm_export_of_1_nov(tmp_path):
    """PJM's own Data Miner export (tests/data/*_oct.csv): 25 rows, 1:00 AM EPT twice, told apart only by UTC."""
    cb.reset_qa()
    with contextlib.redirect_stdout(io.StringIO()):
        raw = cb.load_manual_csvs(ROOT / "tests" / "data")
    hourly = cb.build_hourly(raw, P, H)
    for mk in ("DA", "RT"):
        day = hourly[(hourly["date"] == FALL_BACK) & (hourly["market"] == mk)]
        assert len(day) == 25 and (day["he"] == 2).sum() == 2
    rt_he2 = hourly[(hourly["date"] == FALL_BACK) & (hourly["market"] == "RT") & (hourly["he"] == 2)]["basis"].round(2).tolist()
    assert rt_he2 == [-55.79, 0.06]          # two very different hours: merging them by local time would be wrong


def test_real_brief_for_2_nov(tmp_path):
    out = tmp_path / "out"
    r = subprocess.run([sys.executable, str(ROOT / "pjm_morning_congestion_brief.py"), "--csv-dir", str(ROOT / "tests" / "data"),
                        "--date", "2026-11-02", "--out", str(out)],
                       capture_output=True, text=True, env={"BRIEF_DATA_DIR": str(tmp_path / "d"), "PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "01 Nov is a 25-hour day" in r.stdout
    assert (out / "Morning_Congestion_Brief_2026-11-02.docx").exists()


# ---------------------------------------------------------------- deliverables: the --sample run and its outputs
def test_sample_run_makes_one_page_pdf_html_and_docx(tmp_path):
    """The reviewer's command: no key, bundled real data, one-page PDF + HTML + Word."""
    out = tmp_path / "out"
    r = subprocess.run([sys.executable, str(ROOT / "pjm_morning_congestion_brief.py"), "--sample", "--out", str(out)],
                       capture_output=True, text=True, env={"BRIEF_DATA_DIR": str(tmp_path / "d"), "PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stdout + r.stderr
    pdf = out / "Morning_Congestion_Brief_2026-12-11.pdf"
    assert pdf.exists() and (out / "Morning_Congestion_Brief_2026-12-11.html").exists()
    assert (out / "Morning_Congestion_Brief_2026-12-11.docx").exists()
    assert "(1 page)" in r.stdout
    assert b"/Count 1" in pdf.read_bytes()                                    # the PDF page tree holds exactly one page


def test_morning_replay_hides_what_0630_could_not_know(tmp_path):
    """--morning must hide the operating day's DA and the previous day's RT."""
    out = tmp_path / "out"
    r = subprocess.run([sys.executable, str(ROOT / "pjm_morning_congestion_brief.py"), "--csv-dir", str(ROOT / "tests" / "data"),
                        "--date", "2026-12-09", "--morning", "--format", "html", "--out", str(out)],
                       capture_output=True, text=True, env={"BRIEF_DATA_DIR": str(tmp_path / "d"), "PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stdout + r.stderr
    html = (out / "Morning_Congestion_Brief_2026-12-09.html").read_text()
    assert "Tomorrow (expected)" in html and "Tomorrow (posted)" not in html   # 9 Dec DA exists in the data but is hidden
    assert "RT through 07 Dec 2026" in html                                   # 8 Dec RT hidden at 06:30 on 8 Dec


# ---------------------------------------------------------------- GridStatus API layer (fake server, no key or network)
class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body
    def json(self):
        return self._body
    def raise_for_status(self):
        if self.status_code >= 400:
            raise cb.requests.HTTPError(f"HTTP {self.status_code}")


def test_gridstatus_pages_are_followed_and_mapped(monkeypatch):
    """Two cursor pages come back as one list, in the Data Miner column names the pipeline uses; key sent as x-api-key."""
    pages = [
        {"data": [{"interval_start_utc": "2026-12-01T05:00:00+00:00", "location_id": 51288, "location": "WESTERN HUB",
                   "lmp": 40.0, "energy": 38.0, "congestion": 1.5, "loss": 0.5}],
         "meta": {"hasNextPage": True, "cursor": "abc"}},
        {"data": [{"interval_start_utc": "2026-12-01T06:00:00+00:00", "location_id": 51288, "location": "WESTERN HUB",
                   "lmp": 41.0, "energy": 39.0, "congestion": 1.5, "loss": 0.5}],
         "meta": {"hasNextPage": False, "cursor": None}},
    ]
    seen = []
    def fake_get(url, params=None, timeout=None, headers=None):
        seen.append((url, dict(params), headers))
        return _Resp(200, pages[len(seen) - 1])
    monkeypatch.setattr(cb.requests, "get", fake_get)
    monkeypatch.setattr(cb, "MIN_SECONDS_BETWEEN_CALLS", 0)
    rows = cb.gs_lmps(cb.FEED_DA, [51288], date(2026, 12, 1), date(2026, 12, 1), "test-key", "DA")
    assert len(rows) == 2 and len(seen) == 2
    assert seen[0][2]["x-api-key"] == "test-key"
    assert seen[0][0].endswith(f"/datasets/{cb.FEED_DA}/query")
    assert seen[1][1]["cursor"] == "abc"                       # second call asks for the next page
    assert rows[0]["total_lmp_da"] == 40.0 and rows[0]["congestion_price_da"] == 1.5 and rows[0]["pnode_id"] == 51288


def test_gridstatus_rejected_key_raises_api_error(monkeypatch):
    """A 401/403 must raise ApiError, which is what triggers the saved-data fallback."""
    monkeypatch.setattr(cb.requests, "get", lambda *a, **k: _Resp(401, {}))
    monkeypatch.setattr(cb, "MIN_SECONDS_BETWEEN_CALLS", 0)
    with pytest.raises(cb.ApiError):
        cb.gs_get(cb.FEED_DA, {}, "bad-key")


def test_utc_range_covers_25_and_23_hour_days():
    """Eastern operating days become exact UTC windows, including the clock-change days."""
    a, b = cb.utc_range(date(2026, 11, 1), date(2026, 11, 1))
    assert (pd.Timestamp(b) - pd.Timestamp(a)) == pd.Timedelta(hours=25)
    a, b = cb.utc_range(date(2026, 3, 8), date(2026, 3, 8))
    assert (pd.Timestamp(b) - pd.Timestamp(a)) == pd.Timedelta(hours=23)


def test_incomplete_last_rt_day_is_left_out():
    """If yesterday's RT is only partly published, RT ends on the last full day instead."""
    ts = list(pd.date_range("2026-12-14", periods=48, freq="h", tz="America/New_York")) + \
         list(pd.date_range("2026-12-16", periods=10, freq="h", tz="America/New_York"))
    df = pd.concat([pd.DataFrame({"ts": ts, "pnode_id": n, "market": "RT"}) for n in (1, 2)], ignore_index=True)
    out, dropped = cb.trim_incomplete_rt(df, [1, 2])
    assert dropped == [date(2026, 12, 16)]
    assert out["ts"].dt.date.max() == date(2026, 12, 15)
