#!/bin/bash
# Runs the Morning Congestion Brief for launchd (or by hand) and logs the result.
# Waits quietly until a real GRIDSTATUS_API_KEY is in .env, so it can be installed before the key arrives.
# Any extra arguments are passed to pjm_morning_congestion_brief.py (e.g. --demo for a test run).

REPO="$(cd "$(dirname "$0")/.." && pwd)"
LOG="$REPO/output/run.log"
mkdir -p "$REPO/output"
cd "$REPO" || exit 1

# Python: the project's .venv if there is one, else the interpreter saved at install time, else python3.
if [ -x "$REPO/.venv/bin/python" ]; then PY="$REPO/.venv/bin/python"
elif [ -f "$REPO/scheduling/.python_path" ]; then PY="$(cat "$REPO/scheduling/.python_path")"
else PY="$(command -v python3)"; fi

stamp() { date "+%Y-%m-%d %H:%M:%S"; }
notify() { /usr/bin/osascript -e "display notification \"$2\" with title \"Congestion Brief\" subtitle \"$1\"" >/dev/null 2>&1; }

if [ $# -eq 0 ]; then
  KEY="$(grep -E '^GRIDSTATUS_API_KEY=' .env 2>/dev/null | head -1 | cut -d= -f2- | tr -d '"'"'"' ')"
  if [ -z "$KEY" ] || [ "$KEY" = "your_gridstatus_api_key" ]; then
    echo "$(stamp)  skipped: no GRIDSTATUS_API_KEY in .env yet" >> "$LOG"
    exit 0
  fi
fi

echo "$(stamp)  start ($PY pjm_morning_congestion_brief.py $*)" >> "$LOG"
"$PY" pjm_morning_congestion_brief.py "$@" >> "$LOG" 2>&1
CODE=$?
echo "$(stamp)  exit $CODE" >> "$LOG"

case $CODE in
  0) notify "Brief ready" "Saved in output/. Data check clean." ;;
  2) notify "Brief ready, needs a look" "Degraded run (cache, node switch or data check). See the note on the brief." ;;
  *) notify "No brief this run" "Exit code $CODE. See output/run.log." ;;
esac
exit $CODE
