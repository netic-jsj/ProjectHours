#!/bin/zsh
# Keeps server.py running in the background (started at login, restarted if it stops).
#   ./install.sh            install or update
#   ./install.sh uninstall  remove it again (your data in ~/.project-hours stays)
set -e
LABEL="local.project-hours.server"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DIR="${0:A:h}"
PY="$(command -v python3)"
mkdir -p "$HOME/.project-hours" "$HOME/Library/LaunchAgents"

launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true

if [[ "$1" == "uninstall" ]]; then
  rm -f "$PLIST"
  echo "Removed. Your data is still in ~/.project-hours."
  exit 0
fi

# launchd starts with a bare PATH; keep the one with python3, op and lpass.
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$PY</string><string>$DIR/server.py</string></array>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>$PATH</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$HOME/.project-hours/server.log</string>
  <key>StandardErrorPath</key><string>$HOME/.project-hours/server.log</string>
</dict>
</plist>
EOF

launchctl bootstrap "gui/$UID" "$PLIST"
echo "Project Hours is running at http://127.0.0.1:8765 and starts at login."
echo "Log: ~/.project-hours/server.log"
