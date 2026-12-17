# PJM Morning Congestion Brief: Wilkinson Solar

A Python tool that pulls hourly **Day-Ahead (DA)** and **Real-Time (RT)** LMPs from PJM, including the **congestion** and **loss** components. It covers two locations:

- **Wilkinson Solar**, a solar plant near Pantego, Beaufort County, NC (EIA plant 58468) (PJM node `TERRA 34.5 KV WILKSNSP`, pnode `2156111889`, Dominion zone)
- **PJM Western Hub** (pnode `51288`), the reference hub

From these it writes a **one-page Morning Congestion Brief** (PDF, HTML and Word) for the next operating day. A trader can read it in two minutes.

Live prices come from the [GridStatus API](https://www.gridstatus.io), which serves PJM's own published LMPs with an instant self-serve key. CSVs exported by hand from PJM Data Miner 2 also work, and a bundled sample runs with no key at all.

---

## Quick start (about 3 minutes, no API key needed)

You need Python 3.10 or newer. The repo bundles real PJM data for 6 Oct to 10 Dec 2026, so the first run needs no key.

```bash
git clone https://github.com/lquai-ux/pjm-morning-congestion-brief.git
cd pjm-morning-congestion-brief
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python pjm_morning_congestion_brief.py --sample
```

Then open **`output/Morning_Congestion_Brief_2026-12-11.pdf`**.

`--sample` replays the brief as it would have looked at **06:30 on Thursday 10 Dec** for operating day **Friday 11 Dec**. It uses only what a trader had at that moment: day-ahead prices up to 10 Dec and real-time prices up to 9 Dec. The same command also writes `.html` and `.docx` versions and prints a data check and track record in the terminal.

To run the 29 tests (about 12 seconds, no key or network needed):

```bash
python -m pytest -q
```

---

## Running it on live data (the daily command)

1. Get a GridStatus API key: sign in at <https://www.gridstatus.io> and copy the key from **Settings > API**. This is the only key the tool uses.
2. Run:
   ```bash
   python pjm_morning_congestion_brief.py
   ```
   The first time, it asks you to paste the key and saves it to `.env` next to the script (readable only by you; git never tracks `.env`). To set it by hand instead: `cp .env.example .env` and fill in `GRIDSTATUS_API_KEY=...`.

Every run after that builds tomorrow's brief from the last 30 days with no code edits. A full run takes about a minute and a half: the tool waits 2.1 seconds between calls to stay under GridStatus's Basic-plan limits (1 request per second, 30 per minute).

| Option | What it does |
|---|---|
| *(none)* | Live brief for tomorrow, from the GridStatus API |
| `--date 2026-11-02` | Brief for a specific operating day |
| `--days 45` | Longer look-back window (default 30) |
| `--morning` | Replay a past day as the 06:30 brief: hide that day's posted DA and the previous day's RT |
| `--sample` | Bundled real data, replayed with `--morning` (no key) |
| `--csv-dir data/manual` | Use CSVs exported by hand from <https://dataminer2.pjm.com> (no key) |
| `--format pdf` | Choose outputs: `pdf`, `html`, `docx` (default all three) |
| `--demo` | Synthetic prices, to test the layout only |

Outputs go to `output/`. The raw hourly data, scorecard, prediction log and model choice go to `data/`.

### Where the data comes from

| Route | Key | Feeds |
|---|---|---|
| Live (default) | `GRIDSTATUS_API_KEY` | `pjm_lmp_day_ahead_hourly`, `pjm_lmp_real_time_hourly`, and `pjm_lmp_real_time_5_min` for the last day or two before verified RT is posted |
| `--csv-dir` | none | `da_hrl_lmps`, `rt_hrl_lmps` exported by hand from PJM Data Miner 2 |
| `--sample` | none | the same PJM exports, bundled in `tests/data` |

GridStatus rows are converted to PJM's Data Miner column names on arrival, so every route runs through the same checks, scoring and layout. Real-time prices always end on the last full day: today is never included, and yesterday is left out if its last hours are not published yet.

---

## What the brief says, and how

**Basis** = plant LMP − hub LMP. PJM's LMP is *energy + congestion + losses*, and the energy part is the same at every node. So the basis is only congestion and losses. The brief splits it into those two parts.

- **The call.** How far below (or above) the hub the plant should settle tomorrow, in its solar hours (HE9–HE17 in December) and across the whole day, and whether that discount is wider or narrower than usual.
- **Basis in numbers.** Day-ahead basis for tomorrow, the last 7 days and the last 30 days. It also shows how much of the gap is congestion, the real-time basis, and how far RT congestion differed from DA.
- **Track record.** How the morning estimate has done against what actually settled (see *Self-scoring*).
- **Hour by hour.** A chart of the basis by hour of day: the 30-day DA average and its normal range, the last 7 days, RT, and tomorrow.
- **What to watch.** Whether DA is under-pricing the constraint, how often it binds, and the worst hour in the window.

**Tomorrow's column.** If PJM has already posted day-ahead results (around 1:30 pm EPT), the brief shows them, labelled *posted*. Otherwise it shows an *expectation*: 60% the last 7 days plus 40% the last 30 days, hour by hour.

## Data checks (late, missing, duplicated, clock changes)

Every run checks the data behind the brief and prints the result in the brief's footer.

- **Clock changes.** Rows are keyed on PJM's UTC timestamp, never on Eastern local time.
  - On 1 Nov 2026 the clocks go back, so the day has 25 hours. Both 1 am hours are kept and labelled HE2. PJM's own export of that day is in `tests/data`.
  - On 8 Mar 2026 the clocks go forward, so the day has 23 hours. There is no HE3, and the chart leaves that slot blank.
- **Duplicates and revisions.** Rows for the same node and hour are de-duplicated across files and API pages. In Data Miner exports the highest PJM `version_nbr` wins, and rows with `row_is_current = False` are ignored.
- **Missing data.** Missing hours and days are listed. Days with fewer than 20 hours, and hours priced at only one node, are left out.
- **Late data.** If the newest prices are 2 or more days old, a gold note appears under the title.

## Self-scoring

Every run replays the brief for each past day, using only what was known at 06:30 the day before. It grades each estimate against what actually settled, and also scores two simpler rules: yesterday's basis alone, and the 30-day average alone.

The fixed 60/40 blend is the default. A self-tuning version is scored alongside it every day, and takes over only after beating the fixed blend by 3% over at least 20 days it wasn't tuned on. The gate works both ways: on the sample data (to 10 Dec) the challenger lost over 45 days ($8.86 against $8.34) and the fixed blend stayed; on live data to 16 Dec it won ($7.82 against $8.35) and was promoted.

Results are saved as `data/scorecard_<date>.csv` and `data/model.json`. Live calls are also logged to `data/predictions_ledger.csv` and graded once each day settles.

## Production safeguards and exit codes

- **API failure.** Network errors, timeouts, rate limits and server errors are retried with growing waits. If the API still fails or rejects the key, the brief is built from the last saved download, with a banner saying so.
- **Retired or renamed node.** If the plant's node returns no prices, the tool searches PJM's node names for `WILKSNSP` (GridStatus has no node-list endpoint, so it reads the names from one recent day-ahead hour), switches to the match, and asks you to confirm it.
- **Rejected key or quota.** A 401/403 (wrong key, or dataset not on your plan) or a 429 (rate limit or monthly row quota) falls back to the last saved download, with a banner giving the date of its prices.
- **Exit codes:**
  - `0`: clean brief
  - `2`: brief written but degraded (built from saved data, node switched, or data check failed)
  - `1`: no brief

## Scheduling (optional, macOS)

```bash
bash scheduling/install_schedule.sh          # runs daily at 06:30 and 14:00 via launchd
bash scheduling/install_schedule.sh remove   # uninstall
```

- Until `GRIDSTATUS_API_KEY` is in `.env`, each run just logs that it skipped.
- Each run writes to `output/run.log` and shows a macOS notification.
- If the Mac is asleep at a run time, the job runs when it wakes.
- On Linux, use a cron entry instead. On Windows, use Task Scheduler pointed at `python pjm_morning_congestion_brief.py`.

## Settings

All settings are in the `CONFIG` block at the top of `pjm_morning_congestion_brief.py`. Most can also be overridden in `.env`.

| Setting | Default | Meaning |
|---|---|---|
| `PLANT_PNODE_ID` | `2156111889` | Plant node (empty it to search by name) |
| `HUB_PNODE_ID` | `51288` | Reference hub (Western Hub) |
| `SOLAR_HE` | HE9–HE17 | Hours the plant produces in winter |
| `ONPEAK_HE` | HE8–HE23 | PJM on-peak block, weekdays |
| `CONGESTED_THRESHOLD` | $5/MWh | Congestion gap that counts as "binding" |

## Repository layout

```
pjm_morning_congestion_brief.py       # the whole pipeline: config, download, check, score, compute, write (PDF/HTML/Word)
tests/test_bad_data_and_dst_days.py   # 29 tests: late, missing, duplicated data, 23/25-hour days, API layer, safeguards, outputs
tests/pjm_export_fixtures.py          # builds PJM-format test files from the real exports
tests/data/                           # real Wilkinson + Western Hub exports, 6 Oct - 10 Dec 2026 (used by --sample)
scheduling/install_schedule.sh        # installs the 06:30 / 14:00 launchd job (macOS)
scheduling/run_brief.sh               # what the job runs: key check, log, notification
requirements.txt
.env.example                          # copy to .env and add your key
```

## Limits

- The *expected* column is a statistical baseline. It knows nothing about weather, outages or load forecasts.
- PJM holidays are not removed from the on-peak block.
- Verified RT hourly prices lag by a few days. Live runs fill the gap with 5-minute prices averaged to the hour, and say so in the footer.
- GridStatus plans carry a monthly row quota. One daily run reads a few thousand rows (two nodes, about 37 days, DA and RT).
- The PDF uses Times New Roman where the machine has it. Otherwise it falls back to the PDF's built-in Times.
