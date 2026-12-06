#!/usr/bin/env bash
# Build a NeptuneMemory image with agent identity / AgentRun support.
#   build_agent_identity_image.sh <path-to-neptune-memory-branch-checkout> [tag]
# Base: the kit's current image (wheel + local-embedding patches). The branch's changes
# versus its merge base with main are patched onto the kit's neptune_memory files.
# Does not touch deployment.json; use it with: run_mcp.py --image <tag>.
set -euo pipefail
REPO=${1:?path to the neptune-memory checkout on the feature branch}
TAG=${2:-neptune-memory-codex:agent-identity-dev}
KIT=$(cd "$(dirname "$0")/.." && pwd)
BASE_IMAGE=$(python3 -c "import json;print(json.load(open('$KIT/codex-local/deployment.json'))['image'])")
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
mkdir -p "$W/ovl" "$W/wheel"
unzip -q "$KIT"/codex-local/wheels/neptune_memory-*.whl -d "$W/wheel"
cp -R "$W/wheel/neptune_memory" "$W/ovl/neptune_memory"
cp "$KIT"/neptune_memory/*.py "$W/ovl/neptune_memory/"
git -C "$REPO" diff "$(git -C "$REPO" merge-base main HEAD)" -- neptune_memory > "$W/branch.diff"
(cd "$W/ovl" && patch -p1 --ignore-whitespace -l --no-backup-if-mismatch < ../branch.diff >/dev/null)
printf 'FROM %s\nCOPY ovl/neptune_memory/ /usr/local/lib/python3.12/site-packages/neptune_memory/\nLABEL neptune-memory.agent-identity="1"\n' "$BASE_IMAGE" > "$W/Dockerfile"
docker build -q -f "$W/Dockerfile" -t "$TAG" "$W"
docker run --rm --entrypoint python "$TAG" -c "import neptune_memory.server as s; assert all(hasattr(s,n) for n in ('AgentAssume','AgentRelease','SetModel')); print('ok', '$TAG')"
