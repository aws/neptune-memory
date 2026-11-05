#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# T139 hosted-install fixture: a shell script called from a run: step. It
# calls a second script, which is scanned too.
set -eu
uv sync --frozen
./ci/more.sh
