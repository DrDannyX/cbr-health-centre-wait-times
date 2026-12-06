#!/bin/sh
# Start the watcher and open the dashboard. Leave this running to keep collecting history.
cd "$(dirname "$0")"
(sleep 2 && open "http://localhost:8050") &
exec python3 server.py "$@"
