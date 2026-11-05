# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""R12 fixture: a script that prints SKIP: for a missing precondition and
exits 0, in the shape test_kiro_live_dispatch.py uses.

The skip runs only under __main__, so pytest directory collection imports
this file without exiting.
"""
import sys


def main():
    print("SKIP: preconditions not met:")
    print("  - tmux not available")
    return 0


if __name__ == "__main__":
    sys.exit(main())
