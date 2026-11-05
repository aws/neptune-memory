# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Public contract conformance suite for the EditionContext seam (R22, R23).

A companion author runs this suite to check an EditionContext implementation
matches the core contract: every method present, same signature, same return
type. There is no snapshot file and no version gate; the suite reads the ABC
itself, so a method added to the ABC is checked as soon as it exists.
"""
