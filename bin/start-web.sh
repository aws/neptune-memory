#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# Start the NeptuneMemory linked data web service in the background.
# Usage: NEPTUNE_GRAPH_ID=g-xxx bash start-web.sh
set -eu
cd "$(dirname "$0")/.."
export PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}$(pwd)"
_host="${NEPTUNE_MEMORY_WEB_HOST:-127.0.0.1}"
if [[ "$_host" != "127.0.0.1" && "$_host" != "::1" && "$_host" != "localhost" ]]; then
    echo "WARNING: Binding to $_host exposes the graph browser to the network." >&2
    echo "  There is NO authentication. All graph data will be accessible." >&2
fi
_logfile=$(mktemp /tmp/neptune_web_XXXXXX)
trap '' HUP
python3 -c "
import os, signal, uvicorn
signal.signal(signal.SIGHUP, signal.SIG_IGN)
from neptune_memory.web import app
uvicorn.run(app,
    host=os.environ.get('NEPTUNE_MEMORY_WEB_HOST', '127.0.0.1'),
    port=int(os.environ.get('NEPTUNE_MEMORY_WEB_PORT', '8787')))
" </dev/null >"$_logfile" 2>&1 &
PID=$!
disown $PID
sleep 1
if kill -0 $PID 2>/dev/null; then
    echo "neptune_memory.web started — PID $PID, port ${NEPTUNE_MEMORY_WEB_PORT:-8787}"
    echo "Log: $_logfile"
    echo "Stop: kill $PID"
else
    echo "FATAL: server failed to start. Check $_logfile" >&2
    exit 1
fi
