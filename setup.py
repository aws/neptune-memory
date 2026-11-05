# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""NeptuneMemory setuptools packaging shim.

Package metadata lives in pyproject.toml; package-build/test options live in
setup.cfg.

Edition stamping (R22b): when NEPTUNE_MEMORY_BUILD_EDITION is set at build
time, build_py rewrites the EDITION constant in the built copy of
neptune_memory/edition.py. The source tree keeps EDITION = "oss".

An editable install (pip install -e, uv sync) imports edition.py straight
from the source tree, so it cannot carry a non-oss edition. Such a build
exits non-zero rather than silently installing the public edition.

Code identity: build_py also writes neptune_memory/_build_stamp.json
into the built copy (commit, tree, build time) when the build runs from a git
checkout, so an installed wheel can report the commit it was built from
through ServerVersion. A build from a tree with no .git writes no stamp.
"""

import importlib.util
import os
import sys


def _edition_stamp():
    """Load neptune_memory/edition_stamp.py by path: the one stamp helper
    that bin/setup and the Fargate bootstrap also use (T111). It is
    stdlib-only, so this works before any dependency is installed, and by
    path so it never imports the neptune_memory package."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "neptune_memory", "edition_stamp.py")
    spec = importlib.util.spec_from_file_location("_nm_edition_stamp", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def requested_edition():
    """Return NEPTUNE_MEMORY_BUILD_EDITION, or None when it is unset.

    Exits non-zero on a value that is not a known edition.
    """
    stamp = _edition_stamp()
    try:
        return stamp.requested_edition()
    except stamp.EditionStampError as exc:
        sys.exit(str(exc))


def rewrite_edition(path):
    """Rewrite EDITION in ``path`` from NEPTUNE_MEMORY_BUILD_EDITION.

    No-op when the variable is unset. Exits non-zero on an unknown value or
    when the file does not hold exactly one EDITION assignment. The helper
    writes a new file and renames it over the old one, so a build_lib that
    links back to the source tree never stamps the checked-in edition.py.
    """
    value = requested_edition()
    if value is None:
        return
    stamp = _edition_stamp()
    try:
        stamp.rewrite_edition(path, value)
    except stamp.EditionStampError as exc:
        sys.exit(str(exc))


def _load_identity():
    """Load neptune_memory/_identity.py from this source tree by path.

    setup.py runs before the package is installed, and importing the
    package itself would pull in its dependencies; _identity uses the
    standard library only.
    """
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location(
        "_nm_identity", os.path.join(here, "neptune_memory", "_identity.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def stamp_build(build_lib, source_root):
    """Write the code-identity build stamp into ``build_lib``/neptune_memory.

    No-op (returns None) when ``source_root`` is not a git checkout, for
    example a build from an sdist or a git archive export: there is no
    commit to name, and the identity then reports unknown, never a guess.
    """
    identity = _load_identity()
    pkg_dir = os.path.join(build_lib, "neptune_memory")
    try:
        return identity.write_build_stamp(
            pkg_dir, source_root, edition=requested_edition() or "oss")
    except ValueError:
        return None


def _main():
    # setuptools is imported here, not at module level, so rewrite_edition can
    # be imported and tested without setuptools installed.
    from setuptools import setup
    from setuptools.command.build_py import build_py as _build_py

    class build_py(_build_py):
        """build_py that stamps the build edition into the built package."""

        def run(self):
            value = requested_edition()
            # Editable installs run build_py with editable_mode set and then
            # import from the source tree, whose EDITION is always "oss".
            if value not in (None, "oss") and getattr(
                    self, "editable_mode", False):
                sys.exit(
                    f"NEPTUNE_MEMORY_BUILD_EDITION={value} cannot be applied "
                    "to an editable install (pip install -e, uv sync): it "
                    "imports neptune_memory/edition.py from the source tree, "
                    "which is always \"oss\". Build a wheel instead "
                    "(pip wheel . / python -m build).")
            super().run()
            if not getattr(self, "editable_mode", False):
                # An editable install reads git live from the source tree.
                stamp_build(self.build_lib,
                            os.path.dirname(os.path.abspath(__file__)))
            if value is None:
                return
            target = os.path.join(self.build_lib, "neptune_memory",
                                  "edition.py")
            if not os.path.exists(target):
                sys.exit(f"NEPTUNE_MEMORY_BUILD_EDITION={value}: build_py "
                         f"produced no {target} to stamp")
            rewrite_edition(target)

    setup(cmdclass={"build_py": build_py})


if __name__ == "__main__":
    _main()
