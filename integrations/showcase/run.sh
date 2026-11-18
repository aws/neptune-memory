#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Launch the NeptuneMemory showcase locally.
#
#   bash integrations/showcase/run.sh
#
# Graph target: NEPTUNE_GRAPH_ID env, or the gitignored integrations/showcase/.graph file
# (line 1: graph id, line 2: region). Coordinates are never in the repo.
# Requires valid AWS credentials for the target graph (read-only is enough to
# view; rating and wiki edits write to the graph).
#
# The server has no authentication and can write to the graph, so it only
# binds to loopback. To reach it from another machine, use an SSH tunnel:
#   ssh -L 8900:127.0.0.1:8900 <this host>
set -eu
cd "$(dirname "$0")/../.."  # the repo root
export PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}$(pwd)"

HOST="${SHOWCASE_HOST:-127.0.0.1}"
PORT="${SHOWCASE_PORT:-8900}"

case "$HOST" in
  127.0.0.1|localhost|::1) ;;
  *)
    echo "showcase: refusing SHOWCASE_HOST=$HOST: the server has no authentication," >&2
    echo "  so it binds only to loopback (127.0.0.1, localhost, ::1)." >&2
    echo "  From another machine, use: ssh -L ${PORT}:127.0.0.1:${PORT} <this host>" >&2
    exit 2
    ;;
esac

PYTHON="${PYTHON:-python3}"
echo "NeptuneMemory showcase → http://${HOST}:${PORT}"
echo "Graph: ${NEPTUNE_GRAPH_ID:-from integrations/showcase/.graph}"
exec "$PYTHON" -m uvicorn integrations.showcase.app:app --host "$HOST" --port "$PORT"
