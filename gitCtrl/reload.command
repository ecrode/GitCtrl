#!/bin/sh
# Double-clickable: ask the running gitCtrl server to reload its source code.
# Any argument is treated as the port (default 8180).
cd "$(dirname "$0")" || exit 1
exec sh ./reload.sh "$@"
