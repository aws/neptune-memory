# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``neptune-memory uninstall`` — reverse everything the control center recorded.

Fan-out removal (the mcp-get / add-mcp model): every harness binding recorded
in control.json, the daemon unit, and the ``~/.local/bin/neptune-memory``
link when it points at THIS checkout. It never touches what it did not write:
other installers' entries, the shared ``neptune-memory-*`` launchers that
KiroCrew and KiRoom use, the checkout, the venv, captured data, or any graph.

@module neptune_memory.control.uninstall
"""

from __future__ import annotations

import os

from . import output, paths, registry

EX_OK, EX_FAIL = 0, 1


def _launcher_link() -> tuple[str, bool]:
    link = paths.local_bin() / "neptune-memory"
    mine = paths.launcher(paths.checkout_root())
    if not link.is_symlink() or mine is None:
        return str(link), False
    try:
        return str(link), os.path.realpath(link) == os.path.realpath(mine)
    except OSError:
        return str(link), False


def cmd_uninstall(args) -> int:
    from . import adapters
    from .adapters.base import AdapterError
    from .setup_cmd import adapter_opts

    try:
        data = registry.load()
    except registry.RegistryError as exc:
        output.error(str(exc))
        return EX_FAIL
    recorded = sorted(data.get("harnesses", {}))
    if args.all and args.harness:
        # --all means every recorded harness plus the daemon/link/auto-bind;
        # --harness means only those. Together they disagree, and honouring
        # either silently surprised someone.
        output.error("--all and --harness disagree", "pass --all for everything, or --harness NAME for one binding")
        return 2
    targets = list(args.harness or []) or (recorded if args.all else [])
    if not targets and not args.all and args.purge_registry:
        # --purge-registry is an ADDITION, never standalone.
        # Purging the registry while harnesses stay bound leaves them starting
        # an MCP server that has no graph.
        output.error("--purge-registry is an addition to --all or --harness NAME (naming every recorded "
                     "harness), not a selection "
                     "(clearing the registry under bound harnesses leaves them with no graph)",
                     "to forget only graphs or bindings, use `neptune-memory graph remove ALIAS` "
                     "or `neptune-memory scope unbind DIR`")
        return EX_FAIL
    staying = [h for h in recorded if h not in targets]
    if targets and not args.all and args.purge_registry and staying:
        # --harness A --purge-registry cleared every graph and
        # binding while B stayed bound, the same no-graph state as above.
        output.error("--purge-registry would leave " + ", ".join(staying) + " bound with no graph",
                     "pass --all, or --harness NAME for every recorded harness ("
                     + ", ".join(recorded) + "); to forget only graphs or bindings, use "
                     "`neptune-memory graph remove ALIAS` or `neptune-memory scope unbind DIR`")
        return EX_FAIL
    if not targets and not args.all:
        output.error("nothing selected", "pass --all, or --harness NAME (recorded: "
                     + (", ".join(recorded) or "none") + ")")
        return EX_FAIL
    link, link_is_ours = _launcher_link()
    left_link = ""  # our launcher link, when removing it failed
    print("Will remove:")
    for name in targets:
        print(f"  harness binding: {name}")
    if args.all and not args.keep_daemon:
        print("  background daemon unit (if installed)")
    if args.all:
        print("  auto-bind (turned off, so nothing is re-added)")
    if args.all and link_is_ours:
        print(f"  launcher link {link}")
    if args.purge_registry:
        print(f"  graph registry and {len(data.get('bindings', {}))} directory bindings ({paths.control_file()})")
    if not args.yes:
        import sys

        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            output.error("refusing to uninstall without confirmation", "re-run with --yes")
            return 2
        if input("Proceed? [y/N] ").strip().lower() not in ("y", "yes"):
            print("nothing changed")
            return 2  # a declined confirmation is a refusal, like the no-terminal one
    rc = EX_OK
    still_bound = []  # harnesses whose reversal stopped part-way or never ran
    for name in targets:
        try:
            result = adapters.get(name).uninstall(adapter_opts(yes=True, attended=output.attended()))
            n = len(result.get("changes") or [])
            if result.get("ok", True):
                print(f"  {output.glyph(output.OK)} {name}: removed {n} effect(s)")
            else:
                # Not (fully) unbound: never a check mark. What is left stays
                # recorded, so a re-run can finish it; the adapter's own error
                # says why when nothing could start.
                rc = EX_FAIL
                still_bound.append(name)
                skips = [sk for sk in (result.get("skipped") or []) if isinstance(sk, dict)]
                why = str(result.get("error") or "").strip()
                print(f"  {output.glyph(output.WARN)} {name}: removed {n} effect(s)"
                      + ("; the rest stays recorded" if skips else "") + (f" — {why}" if why else ""))
                for sk in skips:
                    print(f"      skip {sk.get('file', '')} — {sk.get('reason', '')}")
                for w in result.get("warnings") or []:
                    print(f"      {w}")
        except (AdapterError, KeyError, ImportError) as exc:
            print(f"  {output.glyph(output.ERROR)} {name}: {exc}")
            rc = EX_FAIL
            still_bound.append(name)
    if args.all and not args.keep_daemon:
        try:
            import argparse

            from . import daemon

            # A failed-but-orderly removal returns non-zero rather than
            # raising: the unit was left behind, so uninstall fails.
            if daemon.uninstall(argparse.Namespace(yes=True, json=False)) != EX_OK:
                rc = EX_FAIL
        except Exception as exc:  # noqa: BLE001 — report, keep going
            print(f"  {output.glyph(output.WARN)} daemon: {exc}")
    if args.all:
        from . import autobind

        autobind.set_auto(False)
        print(f"  {output.glyph(output.OK)} auto-bind turned off")
    if args.all and link_is_ours:
        try:
            os.unlink(link)
            print(f"  {output.glyph(output.OK)} removed {link}")
        except OSError as exc:
            # Our launcher left in place is not a clean uninstall:
            # report it and fail, so a re-run finishes.
            print(f"  {output.glyph(output.ERROR)} could not remove {link}: {exc.strerror or exc} — "
                  "remove it yourself, then re-run `neptune-memory uninstall --all`")
            left_link = str(link)
            rc = EX_FAIL
    if args.purge_registry and still_bound:
        # A harness left (partly) bound would start an MCP server with no
        # graph: the state the --purge-registry guards above refuse
        #. Keep the registry; a re-run finishes both.
        print(f"  {output.glyph(output.WARN)} registry kept: {', '.join(still_bound)} still bound, and "
              "clearing the registry would leave it with no graph; re-run the uninstall to finish")
    elif args.purge_registry:
        for directory in list(data.get("bindings", {})):
            registry.unbind(directory)
        registry.mutate(lambda d: (d.update({"graphs": {}, "current_graph": "", "bindings": {}}), None)[1])
        print(f"  {output.glyph(output.OK)} registry cleared")
    if args.all and not args.purge_registry and data.get("bindings"):
        # Say plainly that the bindings remain (they do nothing
        # without a bound harness) and how to forget them.
        print(f"\nKept {len(data['bindings'])} directory binding(s) in {paths.control_file()} "
              "(memory stays off there: no harness is bound); "
              "`neptune-memory uninstall --all --purge-registry` forgets them.")
    opted_out = [name for name in targets if name not in still_bound]
    if args.all and opted_out:
        # Uninstall records opt-outs, so a later `setup` binds
        # nothing. Only for harnesses actually unbound: a still-bound one has
        # its own failure line above and may have no opt-out.
        print(f"setup will not rebind {', '.join(opted_out)} until neptune-memory harness unignore NAME "
              "(or harness auto on)")
    root = paths.checkout_root()
    print("\nLeft in place: the checkout" + (f" ({root})" if root else "")
          + ", its venv, the shared neptune-memory-* launchers"
          + (f" (and {left_link}, which could not be removed)" if left_link else "")
          + f", captured data under {paths.data_dir()}, and every graph.")
    return rc


def register(sub, mcp_sub) -> None:
    p = sub.add_parser("uninstall", help="remove every harness binding and unit the control center installed",
                       description="Remove what the control center installed: harness bindings, the "
                                   "background daemon and the ~/.local/bin/neptune-memory link. The checkout, "
                                   "its venv, local memories and everything in AWS stay.")
    p.add_argument("--all", action="store_true", help="every recorded harness, the daemon and the launcher link")
    p.add_argument("--harness", action="append", help="only this harness (repeatable)")
    p.add_argument("--keep-daemon", action="store_true",
                   help="with --all: leave the background daemon unit installed and running")
    p.add_argument("--purge-registry", action="store_true",
                   help="with --all or --harness NAME (naming every recorded harness): also forget "
                        "graphs and directory bindings (not standalone, and refused while another "
                        "harness stays bound; to forget only graphs or bindings, use `graph remove` "
                        "or `scope unbind`)")
    p.add_argument("--yes", action="store_true", help="no confirmation prompt (required without a terminal)")
    p.set_defaults(func=cmd_uninstall)
