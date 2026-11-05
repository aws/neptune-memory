# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-graph-guard.sh — sourced by run-tests-safe.sh and the tmux test-*.sh files.
# tmux tests may reach only the LOCAL Neptune test container.
# Each test file checks this itself, not only the runner.

# True iff NEPTUNE_GRAPH_ID=local and the endpoint is http://localhost:PORT or
# http://127.0.0.1:PORT exactly (no userinfo, no other host, no path).
nm_local_test_graph() {
  [ "${NEPTUNE_GRAPH_ID:-}" = "local" ] || return 1
  [[ "${NEPTUNE_ANALYTICS_ENDPOINT_URL:-}" =~ ^http://(localhost|127\.0\.0\.1):[0-9]+/?$ ]]
}

# Exit unless the graph env is unset or is the local test container.
nm_refuse_hosted_graph() {
  if [ -n "${NEPTUNE_GRAPH_ID:-}" ] && ! nm_local_test_graph; then
    echo "FATAL: refusing to test with NEPTUNE_GRAPH_ID=$NEPTUNE_GRAPH_ID endpoint=${NEPTUNE_ANALYTICS_ENDPOINT_URL:-} — only the local test container is allowed" >&2
    exit 1
  fi
}
