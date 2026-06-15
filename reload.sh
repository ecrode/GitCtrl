#!/bin/sh
# Tell a running gitCtrl server to reload its source code (re-exec in place),
# so code edits take effect without a manual restart.
#
#   sh reload.sh            # default 127.0.0.1:8180
#   sh reload.sh 9000       # custom port
#
# Silent no-op if no server is running on that port.
PORT="${1:-8180}"
HOST=127.0.0.1
if curl -fsS -X POST "http://$HOST:$PORT/api/reload" >/dev/null 2>&1; then
    echo "gitCtrl: reload requested on $HOST:$PORT"
else
    echo "gitCtrl: no server responding on $HOST:$PORT (nothing to reload)"
fi
