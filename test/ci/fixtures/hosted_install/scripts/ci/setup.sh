#!/bin/bash
# T139 hosted-install fixture: a shell script called from a run: step. It
# calls a second script, which is scanned too.
set -eu
uv sync --frozen
./ci/more.sh
