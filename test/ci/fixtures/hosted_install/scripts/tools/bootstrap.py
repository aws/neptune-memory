# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""T139 hosted-install fixture: a Python script called from a run: step."""
import subprocess
import sys

subprocess.check_call([sys.executable, "-m", "pip", "install", "requests"])
