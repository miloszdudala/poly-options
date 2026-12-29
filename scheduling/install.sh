#!/bin/bash
# Install (or refresh) the launchd schedule for the poly-options collector.
#
#   ./scheduling/install.sh            install / refresh
#   ./scheduling/install.sh --uninstall  remove
#
# Nothing here needs hand-editing: the repository path is detected, and the jobs
# decide from New York time whether to run, so a DST change or travel needs nothing.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AGENTS="$HOME/Library/LaunchAgents"
LABELS=(com.polyoptions.snapshot com.polyoptions.daily com.polyoptions.recordbets com.polyoptions.far)

uninstall() {
    for label in "${LABELS[@]}"; do
        if launchctl list | grep -q "$label"; then
            launchctl bootout "gui/$UID/$label" 2>/dev/null || launchctl unload "$AGENTS/$label.plist" 2>/dev/null || true
            echo "unloaded $label"
        fi
        rm -f "$AGENTS/$label.plist"
    done
    echo "uninstalled."
}

if [[ "${1:-}" == "--uninstall" ]]; then
    uninstall
    exit 0
fi

if [[ ! -x "$REPO/.venv/bin/python" ]]; then
    echo "error: $REPO/.venv/bin/python not found. Create the venv first:" >&2
    echo "  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
    exit 1
fi

echo "repo:        $REPO"
echo "daily job:   every hour (job itself runs once a session, from 17:30 New York)"
echo "snapshot:    every 5 min (job itself skips off-hour ticks and holidays)"
echo "far:         every hour, long-dated markets (collected only, no bets)"

mkdir -p "$AGENTS" "$REPO/data/logs"

for label in "${LABELS[@]}"; do
    src="$REPO/scheduling/$label.plist"
    dst="$AGENTS/$label.plist"
    sed "s|__REPO__|$REPO|g" "$src" > "$dst"
    plutil -lint "$dst" >/dev/null

    launchctl bootout "gui/$UID/$label" 2>/dev/null || true
    # launchd refuses the job until its old process has gone, a few seconds later.
    for try in {1..30}; do
        launchctl bootstrap "gui/$UID" "$dst" 2>/dev/null && break
        if [[ $try == 30 ]]; then
            echo "error: launchd did not take $label, so it is NOT running. Run this again." >&2
            exit 1
        fi
        sleep 1
    done
    echo "installed $label"
done

echo
echo "installed. check with:  launchctl list | grep polyoptions"
echo "logs:                   $REPO/data/logs/"
