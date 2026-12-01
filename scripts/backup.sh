#!/usr/bin/env bash
# Back up the knowledge base with pg_dump (custom format) and keep the newest N dumps.
#   scripts/backup.sh [--dest DIR] [--keep N] [--register]
# Default destination: ~/Library/CloudStorage/OneDrive-* (first match) or ~/copilot-kb-backups.
# --register installs a daily launchd job on macOS (12:30), or prints a crontab line elsewhere.
# Restore: see README ("Backups").
set -euo pipefail

dest=""
keep=14
register=false
while [ $# -gt 0 ]; do
  case "$1" in
    --dest) dest="${2:?--dest needs a directory}"; shift ;;
    --keep) keep="${2:?--keep needs a number}"; shift ;;
    --register) register=true ;;
    -h | --help) sed -n '2,6p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

if [ -z "$dest" ]; then
  onedrive="$(ls -d "$HOME"/Library/CloudStorage/OneDrive-* 2>/dev/null | head -n 1 || true)"
  dest="${onedrive:-$HOME}/copilot-kb-backups"
fi
mkdir -p "$dest"
script="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"

if $register; then
  if [ "$(uname -s)" = "Darwin" ]; then
    agent="$HOME/Library/LaunchAgents/com.copilot-knowledge-base.backup.plist"
    docker_dir="$(dirname "$(command -v docker)")"
    cat >"$agent" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.copilot-knowledge-base.backup</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$script</string><string>--dest</string><string>$dest</string>
    <string>--keep</string><string>$keep</string></array>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>$docker_dir:/usr/bin:/bin</string></dict>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>12</integer><key>Minute</key><integer>30</integer></dict>
</dict>
</plist>
PLIST
    launchctl unload "$agent" 2>/dev/null || true
    launchctl load "$agent"
    echo "Registered daily launchd job -> $dest"
  else
    echo "Add this to 'crontab -e':"
    echo "30 12 * * * /bin/bash '$script' --dest '$dest' --keep $keep"
  fi
fi

file="$dest/copilot_kb-$(date +%Y%m%d-%H%M%S).dump"
docker exec copilot-kb-db pg_dump -U kb -d copilot_kb -Fc >"$file"
ls -1 "$dest"/copilot_kb-*.dump | sort -r | tail -n +"$((keep + 1))" | while read -r old; do rm -f "$old"; done
echo "Backup written: $file ($(du -k "$file" | cut -f1) KB)"
