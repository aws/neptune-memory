# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Verify every public tool in server.py is registered in bin/setup TOOLS list."""
import ast, os, sys

import pytest

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def _server_tools():
    """Extract public tool function names (def [A-Z]...) from server.py via AST."""
    with open(os.path.join(PROJECT, "neptune_memory", "server.py")) as f:
        tree = ast.parse(f.read())
    return {n.name for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name[0].isupper()}

def _setup_tools():
    """Extract TOOLS list from bin/setup via AST."""
    with open(os.path.join(PROJECT, "bin", "setup")) as f:
        tree = ast.parse(f.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "TOOLS":
                    return {elt.value for elt in node.value.elts
                            if isinstance(elt, ast.Constant)}
    raise RuntimeError("TOOLS list not found in bin/setup")

def test_tool_coverage():
    server = _server_tools()
    setup = _setup_tools()
    missing = server - setup
    extra = setup - server
    ok = True
    if missing:
        print(f"FAIL: tools in server.py but not in bin/setup TOOLS: {sorted(missing)}")
        ok = False
    if extra:
        print(f"FAIL: tools in bin/setup TOOLS but not in server.py: {sorted(extra)}")
        ok = False
    if ok:
        print(f"PASS: {len(server)} tools in server.py, all registered in bin/setup")
    assert not missing, f"tools in server.py but not in bin/setup TOOLS: {sorted(missing)}"
    assert not extra, f"tools in bin/setup TOOLS but not in server.py: {sorted(extra)}"

if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
