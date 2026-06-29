#!/bin/sh
# Double-clickable launcher (macOS): opens Terminal and runs dev.sh, which
# checks dependencies, runs the unit tests, and starts the gitCtrl server
# (http://127.0.0.1:8180) in the foreground for testing before installing it as
# a service.
#
# Ctrl-C in the Terminal window to stop. Any arguments are passed through to
# dev.sh (e.g. when run from a shell: sh dev.command --port 9000).
cd "$(dirname "$0")" || exit 1
exec sh ./dev.sh "$@"
