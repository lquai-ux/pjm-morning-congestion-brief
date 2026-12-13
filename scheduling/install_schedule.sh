#!/bin/bash
# Installs a launchd job that runs the brief at 06:30 (morning, before DA posts)
# and 14:00 (after PJM posts day-ahead results). If the Mac is asleep at those times,
# launchd runs the job once when it wakes.
#   bash scheduling/install_schedule.sh          install or update
#   bash scheduling/install_schedule.sh remove   uninstall

LABEL="com.wilkinson.congestionbrief"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
REPO="$(cd "$(dirname "$0")/.." && pwd)"

if [ "$1" = "remove" ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null
  rm -f "$PLIST" && echo "Removed $LABEL"
  exit 0
fi

# Save the Python that can import the libraries (launchd does not see your shell's PATH).
PY="${PYTHON:-$(command -v python3)}"
[ -x "$REPO/.venv/bin/python" ] && PY="$REPO/.venv/bin/python"
"$PY" -c "import pandas, numpy, requests, matplotlib, docx" || { echo "ERROR: $PY is missing libraries. Run: $PY -m pip install -r requirements.txt"; exit 1; }
echo "$PY" > "$REPO/scheduling/.python_path"
chmod +x "$REPO/scheduling/run_brief.sh"

mkdir -p "$HOME/Library/LaunchAgents" "$REPO/output"
cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>$REPO/scheduling/run_brief.sh</string>
  </array>
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Hour</key><integer>6</integer><key>Minute</key><integer>30</integer></dict>
    <dict><key>Hour</key><integer>14</integer><key>Minute</key><integer>0</integer></dict>
  </array>
  <key>StandardOutPath</key><string>$REPO/output/launchd.out.log</string>
  <key>StandardErrorPath</key><string>$REPO/output/launchd.err.log</string>
  <key>RunAtLoad</key><false/>
</dict>
</plist>
PLISTEOF

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null
launchctl bootstrap "gui/$(id -u)" "$PLIST" && echo "Installed $LABEL: runs at 06:30 and 14:00 daily."
echo "Python: $PY"
echo "Log:    $REPO/output/run.log"
