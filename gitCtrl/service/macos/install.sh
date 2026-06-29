#!/bin/sh
# Install the gitCtrl LaunchAgent so the daemon starts at login and restarts on
# crash. Run this yourself (it is not run automatically):
#
#   sh service/macos/install.sh
#
# Uninstall with:  sh service/macos/install.sh uninstall
set -e

DIR="$(cd "$(dirname "$0")/../.." && pwd)"
LABEL="com.eugenebright.gitctrl"
AGENTS="$HOME/Library/LaunchAgents"
PLIST="$AGENTS/$LABEL.plist"
UID_NUM="$(id -u)"

if [ "$1" = "uninstall" ]; then
    launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "uninstalled $LABEL"
    exit 0
fi

# Ensure the venv exists.
if [ ! -x "$DIR/.venv/bin/python" ]; then
    echo "Creating virtualenv…"
    python3 -m venv "$DIR/.venv"
    "$DIR/.venv/bin/pip" install -r "$DIR/requirements.txt"
fi

mkdir -p "$AGENTS" "$HOME/Library/Logs/gitCtrl"

# Render the plist template with absolute paths.
sed -e "s|__PROJECT_DIR__|$DIR|g" -e "s|__HOME__|$HOME|g" \
    "$DIR/service/macos/$LABEL.plist" > "$PLIST"

# (Re)load it.
launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$UID_NUM" "$PLIST"
launchctl enable "gui/$UID_NUM/$LABEL"

echo "installed $LABEL"
echo "gitCtrl is now running at http://127.0.0.1:8180"
echo "logs: $HOME/Library/Logs/gitCtrl/"
