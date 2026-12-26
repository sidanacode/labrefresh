#!/bin/bash
# labrefresh setup. One command per machine: virtualenv, Chromium, and a
# launch agent that refreshes the lab before it expires.
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$(pwd)"
NAME="labrefresh"
HOURS="${REFRESH_HOURS:-3}"
INTERVAL="$((HOURS * 3600))"
LABEL="com.labrefresh"
OLD_LABEL="com.refresh-lab"
PLIST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
UID_NUM="$(id -u)"

uninstall() {
  launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
  launchctl bootout "gui/${UID_NUM}/${OLD_LABEL}" 2>/dev/null || true
  rm -f "${PLIST}" "${HOME}/Library/LaunchAgents/${OLD_LABEL}.plist"
  echo "Removed the ${NAME} schedule. The folder and your sign-in are still here."
}

if [[ "${1:-}" == "--uninstall" ]]; then
  uninstall
  exit 0
fi

python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
.venv/bin/python -m playwright install chromium
chmod +x labrefresh setup.sh

if [[ ! -f config.json ]]; then
  cp config.example.json config.json
  cat <<EOF

Created config.json.
Sign in once: ./labrefresh --login
An enrolled course with a lab is chosen automatically.

EOF
fi

mkdir -p "${HOME}/Library/LaunchAgents" "${ROOT}/debug"
cat > "${PLIST}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>WorkingDirectory</key>
  <string>${ROOT}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${ROOT}/.venv/bin/python</string>
    <string>${ROOT}/refresh_lab.py</string>
    <string>--if-older-than</string>
    <string>${HOURS}</string>
  </array>
  <key>StartInterval</key>
  <integer>${INTERVAL}</integer>
  <key>StandardOutPath</key>
  <string>${ROOT}/debug/refresh.log</string>
  <key>StandardErrorPath</key>
  <string>${ROOT}/debug/refresh.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/${UID_NUM}/${OLD_LABEL}" 2>/dev/null || true
rm -f "${HOME}/Library/LaunchAgents/${OLD_LABEL}.plist"
launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "${PLIST}"

cat <<EOF
${NAME} is installed.
Schedule: every ${HOURS}h (change with REFRESH_HOURS=2 ./setup.sh)
Log: ${ROOT}/debug/refresh.log
Sign in, if you have not yet: ./labrefresh --login
Refresh by hand: ./labrefresh
Remove the schedule: ./setup.sh --uninstall
EOF
