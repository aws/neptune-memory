# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Manifest parity tests.

A test that fails when the manifest and the filesystem drift apart is worth
more than a dozen value assertions, because every bug this file pins is
invisible until a human opens the page.

@module test_manifest
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = json.loads((APP_ROOT / "app.json").read_text(encoding="utf-8"))

HOST_SPECIFIERS = {
    "react", "react-dom", "react-dom/client", "react/jsx-runtime",
    "@kirocrew/app-sdk", "@kirocrew/app-sdk/ui", "lucide-react",
}

CRONS = MANIFEST.get("crons", [])

#: The skill directory as declared, so a renamed declaration moves every check
#: below with it. ``_register_skills`` joins the entry onto the app root and
#: links it as ``skills/<dirname>``, which is what the cron messages address.
SKILL_ENTRY = (MANIFEST.get("skills") or [""])[0]
SKILL_DIR = APP_ROOT / SKILL_ENTRY

#: Where a registered skill's SOPs land at runtime. Built from the declaration
#: rather than typed twice — a rename that misses one of the two would otherwise
#: pass here and dangle at 3am.
SOP_PREFIX = f"~/.kiro/crew/skills/{Path(SKILL_ENTRY).name}/sops/"
_SOP_REF_RE = re.compile(re.escape(SOP_PREFIX) + r"([A-Za-z0-9._-]+\.md)")

#: The snake_case tools the deleted bootstrap MCP server carried (all of them
#: named ``bootstrap_*``). Their work is done by the memory server's existing
#: typed tools, or by nothing at all. Any such name surviving in a manifest
#: string is a step an unattended run cannot take. The one ``bootstrap_*``
#: name the manifest does carry is the consent config key. The exact list of
#: the deleted names is pinned on the internal edition's manifest in
#: edition/test/test_kirocrew_manifest_bootstrap.py (E6).
_DELETED_TOOL_RE = re.compile(r"\bbootstrap_(?!autonomy_consent\b)[a-z_]+\b")

#: The six CamelCase Bootstrap* MCP tools that briefly replaced them on the
#: memory server — deleted too (zero MCP tool additions was the agreed
#: direction). A manifest string naming one sends a session at a call that
#: cannot resolve.
_DELETED_BOOTSTRAP_MCP_RE = re.compile(
    r"\bBootstrap(?:Preflight|RegistryList|ReportEmit|ScopeEnsure"
    r"|ProcedureEnsure|SourcesDiscover)\b"
)

#: The agent every cron runs as. Rendered by the PACKAGE's ``bin/setup``, not
#: shipped inside the app: the prompt, the 52-tool allowlist and the role table
#: all arrive with a package update, and a copy frozen in this directory would go
#: stale on every one of them.
RUNNER_AGENT = "NeptuneMemory"

#: The package checkout this app lives in. Absent once the app is installed by
#: directory copy, which is why every check against it skips rather than fails.
CHECKOUT = APP_ROOT.parent.parent

#: An interpreter that can import ``kiro_crew``. Only the gateway's own
#: ``validate()`` decides whether a manifest installs, so the manifest is pinned
#: against the real thing rather than a local re-implementation of its rules.
#: Overridable because the mirror checkout is a developer path, not a contract.
#: Env-only, NO personal-path default: a hardcoded directory made every
#: gateway-dependent test silently skip on any other host including CI,
#: so their green claimed validator coverage never exercised.
GATEWAY_PYTHON = os.environ.get("NM_KIROCREW_PYTHON", "") or "/nonexistent"


def _gateway_validate(tmp_path: Path) -> list[str]:
    """``AppManifest.validate()`` as the gateway runs it, at install time.

    Runs out of process so the suite needs no ``kiro_crew`` on its own path, and
    with HOME and KIROCREW_HOME both pointed at *tmp_path*: importing gateway
    modules can materialize a data home, and a leak there once rewrote 17 real
    agent configs.
    """
    program = (
        "import json,sys\n"
        "from pathlib import Path\n"
        "from kiro_crew.apps.manifest import AppManifest\n"
        "root = Path(sys.argv[1])\n"
        "m = AppManifest.from_json_file(root / 'app.json')\n"
        "print(json.dumps(m.validate(root)))\n"
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "KIROCREW_HOME": str(tmp_path / "crew"),
    }
    out = subprocess.run(
        [GATEWAY_PYTHON, "-c", program, str(APP_ROOT)],
        capture_output=True, text=True, env=env, timeout=120,
    )
    assert out.returncode == 0, f"gateway validate() crashed: {out.stderr[-2000:]}"
    return json.loads(out.stdout.strip().splitlines()[-1])


def _assert_imports_resolve(path: Path) -> None:
    """Every import in *path* must resolve with no bundler."""
    import re as _re

    source = path.read_text(encoding="utf-8")
    for spec in _re.findall(r"^import .*? from '([^']+)';", source, _re.M):
        if spec.startswith("./") or spec.startswith("../"):
            target = (path.parent / spec).resolve()
            assert target.is_file(), f"{path.name} imports {spec!r}, which is not shipped"
        else:
            assert spec in HOST_SPECIFIERS, (
                f"{path.name} imports {spec!r}, which is not in the dashboard import map"
            )


class TestUiEntryPaths:
    """``ui.entry`` is resolved by the dashboard as ``/apps/{name}/ui/{entry}``.

    So it is relative to the app's ``ui/`` directory, **not** the app root —
    despite what ``docs/app-kit/manifest-reference.md`` says ("Path to ESM
    bundle (relative to app root)"). Getting this wrong produced a doubled
    path and a blank page:

        Failed to fetch dynamically imported module:
        http://localhost:7777/apps/neptune-memory/ui/ui/dist/page.mjs
    """

    def test_entry_is_not_prefixed_with_ui(self):
        entry = MANIFEST["ui"]["entry"]
        assert not entry.startswith("ui/"), (
            f"ui.entry is {entry!r}; the dashboard already prefixes /ui/, so this "
            "resolves to /apps/<name>/ui/ui/... and 404s"
        )

    def test_entry_resolves_to_a_real_file_under_ui(self):
        entry = MANIFEST["ui"]["entry"]
        assert (APP_ROOT / "ui" / entry).is_file()

    @pytest.mark.parametrize("idx", range(len(MANIFEST["ui"]["pages"])))
    def test_every_page_entrypoint_is_relative_to_ui_and_exists(self, idx):
        page = MANIFEST["ui"]["pages"][idx]
        ep = page.get("entryPoint") or MANIFEST["ui"]["entry"]
        assert not ep.startswith("ui/")
        assert (APP_ROOT / "ui" / ep).is_file()

    def test_bundle_default_exports_a_component(self):
        """The dashboard loads app UI with ``React.lazy(() => import(url))``, so
        the module's DEFAULT export must be a component. Exporting a
        ``mount(el)`` function instead produces React error #306 and a blank
        page — which is exactly how this was found."""
        entry = MANIFEST["ui"]["entry"]
        source = (APP_ROOT / "ui" / entry).read_text(encoding="utf-8")
        assert "export default function" in source, (
            "ui entry must default-export a React component"
        )

    def test_bundle_imports_resolve_without_a_bundler(self):
        """There is no build step, so every import must resolve in the browser
        unaided: either a bare specifier the dashboard's import map provides, or
        a relative path to a file this app actually ships. An npm package name
        that is not in the map would 404 and blank the page."""
        entry = MANIFEST["ui"]["entry"]
        _assert_imports_resolve(APP_ROOT / "ui" / entry)

    def test_bundle_does_not_use_jsx(self):
        """JSX needs a compiler; this app ships the exact bytes it serves."""
        entry = MANIFEST["ui"]["entry"]
        source = (APP_ROOT / "ui" / entry).read_text(encoding="utf-8")
        import re as _re
        assert not _re.search(r"return \s*<[A-Za-z]", source)


class TestBackendHookPaths:
    """Each ``backend.hooks`` value is ``module.path:callable`` resolved from the
    app root. A typo here surfaces only as a degraded app at enable time."""

    @pytest.mark.parametrize("key", ["routes", "on_startup", "on_shutdown"])
    def test_hook_module_and_callable_exist(self, key):
        spec = MANIFEST["backend"]["hooks"][key]
        dotted, _, fn = spec.partition(":")
        assert dotted and fn, f"{key} must be 'module.path:callable', got {spec!r}"
        path = APP_ROOT / (dotted.replace(".", "/") + ".py")
        assert path.is_file(), f"{key} points at a missing module: {path}"
        assert f"def {fn}(" in path.read_text(encoding="utf-8")


class TestDeclaredCommands:
    def test_dependency_commands_match_the_clis_actually_invoked(self):
        """The three launchers nmcore resolves must be the three declared."""
        declared = set(MANIFEST["dependencies"]["commands"])
        source = (APP_ROOT / "nmcore" / "__init__.py").read_text(encoding="utf-8")
        for name in ("neptune-memory-context", "neptune-memory-capture", "neptune-memory-mcp"):
            assert name in declared, f"{name} is used but not declared"
            assert name in source


class TestConfigSchemaParity:
    def test_every_schema_property_has_a_default_in_nmcore(self):
        """A field the UI can set but nmcore does not know is silently dropped
        by ``save_config``, which filters to known keys."""
        import sys

        sys.path.insert(0, str(APP_ROOT))
        import nmcore

        schema = MANIFEST["setup"]["configSchema"]["properties"]
        missing = set(schema) - set(nmcore.DEFAULT_CONFIG)
        assert not missing, f"schema declares keys nmcore drops: {sorted(missing)}"


class TestSessionControls:
    """The session-bar control is loaded exactly like the page — same relative
    base, same default-export requirement — so it needs the same parity checks.
    """

    def _controls(self):
        return MANIFEST.get("contributes", {}).get("sessionControls", [])

    def test_at_least_one_is_declared(self):
        assert self._controls(), "the app should contribute a session control"

    @pytest.mark.parametrize(
        "idx", range(len(MANIFEST.get("contributes", {}).get("sessionControls", [])))
    )
    def test_entrypoint_is_relative_to_ui_and_exists(self, idx):
        ep = self._controls()[idx]["entryPoint"]
        assert not ep.startswith("ui/")
        assert (APP_ROOT / "ui" / ep).is_file()

    @pytest.mark.parametrize(
        "idx", range(len(MANIFEST.get("contributes", {}).get("sessionControls", [])))
    )
    def test_bundle_default_exports_a_component(self, idx):
        ep = self._controls()[idx]["entryPoint"]
        src = (APP_ROOT / "ui" / ep).read_text(encoding="utf-8")
        assert "export default function" in src

    @pytest.mark.parametrize(
        "idx", range(len(MANIFEST.get("contributes", {}).get("sessionControls", [])))
    )
    def test_ids_are_kebab_case(self, idx):
        import re as _re

        assert _re.match(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", self._controls()[idx]["id"])

    def test_ids_are_unique(self):
        ids = [c["id"] for c in self._controls()]
        assert len(ids) == len(set(ids))

    def test_within_the_core_per_app_cap(self):
        """KiroCrew caps sessionControls at 2 per app; exceeding it fails install."""
        assert len(self._controls()) <= 2

    def test_declared_under_contributes_not_ui(self):
        """The seam merged as `contributes.sessionControls` (KiroCrew #7573).

        `ui` is where an app declares surfaces of its OWN; a contribution is a row
        inside a surface the host renders and controls. Core reads only the
        `contributes` block, so a declaration left under `ui` installs clean and
        then never renders a chip — which is exactly the silent failure this pins.
        """
        assert "sessionControls" not in MANIFEST.get("ui", {})
        assert MANIFEST.get("contributes", {}).get("sessionControls")

    def test_no_placement_field(self):
        """`placement` was removed from the contract before #7573 merged.

        It survived here as a no-op key core silently drops. Asserting its absence
        keeps the manifest honest about what the host actually reads.
        """
        for c in self._controls():
            assert "placement" not in c

    def test_control_imports_resolve_without_a_bundler(self):
        for c in self._controls():
            _assert_imports_resolve(APP_ROOT / "ui" / c["entryPoint"])


class TestEveryDeclaredEntryPoint:
    """One sweep over every place the manifest names a bundle.

    The per-site classes above each parametrize their own list, so a NEW
    declaration site arrives with no coverage at all — and a bundle path that
    404s is a blank page, not an install error. This walks the manifest instead
    of naming the sites.
    """

    def _entry_points(self) -> list[tuple[str, str]]:
        """``(where it was declared, path relative to ui/)`` for all of them."""
        found: list[tuple[str, str]] = []
        ui = MANIFEST.get("ui", {})
        if ui.get("entry"):
            found.append(("ui.entry", ui["entry"]))
        for i, page in enumerate(ui.get("pages", [])):
            if page.get("entryPoint"):
                found.append((f"ui.pages[{i}]", page["entryPoint"]))
        for i, ctl in enumerate(MANIFEST.get("contributes", {}).get("sessionControls", [])):
            if ctl.get("entryPoint"):
                found.append((f"contributes.sessionControls[{i}]", ctl["entryPoint"]))
        return found

    def test_all_three_declaration_sites_are_covered(self):
        """Guards the sweep itself: a rename that empties one of the three lists
        would otherwise turn this class into a no-op that still passes."""
        sites = {where.split("[")[0] for where, _ in self._entry_points()}
        assert sites == {"ui.entry", "ui.pages", "contributes.sessionControls"}

    def test_every_one_resolves_to_a_shipped_file(self):
        missing = [
            (where, ep) for where, ep in self._entry_points()
            if not (APP_ROOT / "ui" / ep).is_file()
        ]
        assert not missing, f"entryPoints naming no shipped file: {missing}"

    def test_every_one_default_exports_a_component(self):
        """The dashboard loads each with ``React.lazy(() => import(url))``. A
        module with no default export is React error #306 and a blank page."""
        for where, ep in self._entry_points():
            source = (APP_ROOT / "ui" / ep).read_text(encoding="utf-8")
            assert "export default function" in source, f"{where} -> {ep}"

    def test_exactly_one_page_is_declared(self):
        """The dashboard loads ``ui.entry`` for EVERY path under
        ``/apps/<name>``, so a second ``ui.pages`` route renders page.mjs and then
        bounces the user to /sessions. Every other installed app declares one page;
        the wizard is a view inside the entry bundle, reached by a button.
        """
        pages = MANIFEST["ui"]["pages"]
        assert [p["route"] for p in pages] == ["/apps/neptune-memory"]
        assert pages[0]["entryPoint"] == MANIFEST["ui"]["entry"]

    def test_the_wizard_modules_are_gone_and_nothing_imports_them(self):
        """The bootstrap wizard was removed with its kit. A stale copy would be
        dead code the next reader mistakes for a live surface, and a stale
        import would blank the page at load."""
        for name in ("bootstrap-wizard.mjs", "wizard-kit.mjs"):
            assert not (APP_ROOT / "ui" / "dist" / name).exists(), f"{name} still ships"
        entry = (APP_ROOT / "ui" / MANIFEST["ui"]["entry"]).read_text(encoding="utf-8")
        assert "bootstrap-wizard" not in entry
        assert "wizard-kit" not in entry


class TestNoDeveloperPathLeaksIntoTheManifest:
    """A path out of this checkout is correct on one machine and wrong on every
    other, and it fails at spawn time with no install error — the shape the
    ``mcpServers.bootstrap.command`` regression had.
    """

    #: Home-directory prefixes, i.e. the roots a checkout actually sits under.
    _DEV_PATH_RE = re.compile(r"(?:/local)?/home/|/Users/")

    def _strings(self):
        def walk(node, where):
            if isinstance(node, str):
                yield where, node
            elif isinstance(node, dict):
                for k, v in node.items():
                    yield from walk(v, f"{where}.{k}")
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    yield from walk(v, f"{where}[{i}]")

        return list(walk(MANIFEST, "app.json"))

    def test_no_string_names_this_checkout(self):
        offenders = [(w, s) for w, s in self._strings() if str(APP_ROOT) in s]
        assert not offenders, offenders

    def test_no_string_names_any_home_directory(self):
        offenders = [(w, s) for w, s in self._strings() if self._DEV_PATH_RE.search(s)]
        assert not offenders, offenders


class TestEveryShippedModule:
    """Both entry points now share ./scope-tree.mjs, so the import rule has to
    hold for every shipped module — a bad import two hops down blanks the page
    exactly as hard as one in the entry."""

    def _modules(self):
        return sorted((APP_ROOT / "ui" / "dist").glob("*.mjs"))

    def test_there_are_modules_to_check(self):
        assert self._modules()

    @pytest.mark.parametrize("idx", range(len(sorted((APP_ROOT / "ui" / "dist").glob("*.mjs")))))
    def test_imports_resolve(self, idx):
        _assert_imports_resolve(self._modules()[idx])

    def test_the_shared_tree_is_shared_not_duplicated(self):
        """Two copies of the tree let the page and the control disagree about
        the same graph — which is the bug this module exists to prevent."""
        shared = (APP_ROOT / "ui" / "dist" / "scope-tree.mjs")
        assert shared.is_file()
        for name in ("page.mjs", "session-control.mjs"):
            src = (APP_ROOT / "ui" / "dist" / name).read_text(encoding="utf-8")
            assert "./scope-tree.mjs" in src, f"{name} should import the shared tree"
            assert "function buildTree(" not in src, f"{name} still defines its own buildTree"


class TestCapabilitiesNotDeclared:
    """Capabilities this app deliberately does not hold.

    ``cron`` was required here while the interview armed its jobs through
    ``ctx.cron``, and while a host's disable path cleaned declared crons up only
    under the grant. Neither holds now: the sync jobs are created by an agent
    through the kirocrew-cron MCP tools (enable-sync.sop.md), the app declares
    no ``crons``, and KiroCrew 0.9 removes an app's jobs on disable whatever the
    grant (``_cleanup_app_crons``). TestPermissionsMatchTheCode pins it.
    """

    def test_jobs_is_not_declared(self):
        """JobSDK is 0.7.0-mirror-only and absent from the internal 0.6.0.2
        edition. The recurring work runs through the app's own ``POST /job``
        runner, so declaring ``jobs`` would buy a permission that does not
        exist on half the hosts this app installs on."""
        assert "jobs" not in MANIFEST["permissions"]

    def test_spawn_is_not_declared(self):
        """The internal edition's cron governance profile disables spawn, and
        nothing in the bootstrap needs a subagent. An undeclared capability is
        one fewer thing an unattended run holds."""
        assert "spawn" not in MANIFEST["permissions"]


class TestNoMinKiroCrewVersion:
    """Deliberately absent, and it has to stay absent.

    A blind sed once rewrote ``minMeshClawVersion 3.4.0`` as
    ``minKiroCrewVersion 3.4.0``, which gates the app off entirely against the
    KiroCrew 0.6/0.7 hosts it actually runs on. There is no version floor this
    app needs, so declaring one can only ever lock it out.
    """

    def test_the_field_is_absent(self):
        assert "minKiroCrewVersion" not in MANIFEST


class TestNoManifestCrons:
    """The manifest declares NO crons.

    A job's message must carry ONE project's ``scope_id`` and ``project_key``,
    so a singleton job in the manifest only ever served the first project. The
    unit is a job per project, created in an ATTENDED session. The cases that
    pin the internal edition's SOPs on the same rule live in
    edition/test/test_kirocrew_manifest_bootstrap.py (E6).
    """

    def test_the_manifest_declares_no_crons(self):
        assert CRONS == [], (
            "a manifest cron is a singleton that only ever serves the first "
            "project; jobs are created per project in an attended session"
        )


class TestTheCronAgentComesFromThePackage:
    """The crons name an agent this app does not ship, and that is deliberate.

    ``bin/setup`` renders the primary agent plus a role per entry in its ROLES
    table, and a package update lands there. An agent JSON inside this directory
    would be a second copy of something the package owns — right on the day it was
    written and silently stale afterwards.

    The trade is that the file's existence is not this repo's to guarantee: a cron
    naming an unmaterialized agent dies at fire time with ``-32603 Mode '<name>'
    not found``. ``backend/hooks.py:on_startup`` is where that becomes an
    install-time health warning instead of a 3am failure.
    """

    def _roles(self) -> dict:
        setup = CHECKOUT / "bin" / "setup"
        if not setup.is_file():
            pytest.skip("no package checkout beside this app")
        import importlib.machinery
        import importlib.util

        loader = importlib.machinery.SourceFileLoader("nm_bin_setup", str(setup))
        spec = importlib.util.spec_from_loader("nm_bin_setup", loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module.ROLES

    def test_the_app_ships_no_agent_of_its_own(self):
        """Both halves: no manifest declaration, and no directory to declare."""
        assert "agents" not in MANIFEST
        assert not (APP_ROOT / "agents").exists()

    def test_the_crons_name_the_primary_agent_and_never_an_empty_one(self):
        """The primary agent is what ``bin/setup`` renders as its base config —
        full surface, ``fs_write`` to the development workspace included. The
        narrow cron role was removed by explicit choice (capability over
        containment); what this test still pins is that no cron leaves ``agent``
        empty, because an empty agent falls back to ``kirocrew.json``, a config
        any user can edit."""
        for cron in CRONS:
            assert cron["agent"] == RUNNER_AGENT, cron["name"]
        # The retired narrow roles must be gone from the package's table, or a
        # host renders an agent nothing names.
        roles = self._roles()
        for retired in ("NeptuneMemoryRunner", "NeptuneMemoryCron"):
            assert retired not in roles, f"{retired} is retired; the crons run the primary agent"

    def test_startup_asserts_the_agent_file_exists(self):
        """Install time is the only moment this is cheap to notice. ``on_startup``
        must cover the agent and degrade — never raise, which would cost the app its
        routes.

        Asserted on the RESOLVED set rather than on the text of ``hooks.py``: the
        pin is built from ``wiring.NM_AGENTS`` so it cannot drift from the
        core-server pin, and a source-text grep would call that indirection a
        regression while the coverage it checks for is intact.
        """
        import sys

        sys.path.insert(0, str(APP_ROOT))
        from backend import hooks  # noqa: PLC0415

        assert RUNNER_AGENT in hooks.CUSTOM_SERVER_AGENTS, (
            f"backend/hooks.py pins no server to {RUNNER_AGENT}; a missing config "
            "then surfaces as -32603 at the first fire"
        )

    def test_the_cron_messages_name_only_tools_the_memory_server_carries(self):
        """The Bootstrap* tools are DELETED — six removals, zero additions. A
        scheduled run works through the memory server's existing tools (the
        pinned procedure via ``ProcedureRun(run_key)`` + ``TaskAwait``, registry
        reads over ``memory:SourceRegistration`` nodes via ``GraphQuery``/
        ``GraphSearch``, scope ensure via ``ScopeCreate``) plus the shell CLI
        (``neptune-memory-bootstrap`` preflight / registry-list / report-emit).
        The primary agent's tool list is open over that server
        (`@neptune-memory`), so a message naming one cannot be refused by an
        allowlist. What can still break is a message naming a tool that does not
        exist — a deleted Bootstrap* name, or a typo — so tool-shaped tokens are
        pinned here against the known server inventory. Checked over the cron
        messages AND the contributed command prompts, because both are app-
        authored strings a session acts on verbatim."""
        known = {
            "ProcedureRun", "ProcedureGet", "ProcedureCreate", "TaskAwait",
            "GraphQuery", "GraphSearch", "ScopeCreate", "DecisionRecord",
        }
        tool_token = re.compile(
            r"\b(?:Bootstrap|Procedure|Graph|Task|Scope|Decision)[A-Z]\w*\b"
        )
        texts = [(cron["name"], cron["message"]) for cron in CRONS]
        texts += [(c["id"], c["prompt"])
                  for c in MANIFEST.get("contributes", {}).get("commands", [])]
        for name, text in texts:
            named = set(tool_token.findall(text))
            deleted = {n for n in named if n.startswith("Bootstrap")}
            assert not deleted, (
                f"{name} names {sorted(deleted)} — the Bootstrap* tools are "
                "deleted; a refusal per fire, recorded as ok by the host"
            )
            unknown = named - known
            assert not unknown, (
                f"{name} names {sorted(unknown)}, which the memory server "
                "does not carry — a refusal per fire, recorded as ok by the host"
            )


class TestBootstrapConfigSchema:
    """The interview's answers persist where the dashboard can also edit them."""

    def _props(self):
        return MANIFEST["setup"]["configSchema"]["properties"]

    def test_only_the_consent_key_is_declared(self):
        """One bootstrap key, deliberately: the project key, report destination
        and enabled adapters live in the GRAPH (the procedure pin, a scope
        decision, the registry nodes). A config copy of any of them is a second
        ledger nothing reads — the interview writes the graph, and the panel
        offering an unread field teaches users their edits do something."""
        props = self._props()
        assert "bootstrap_autonomy_consent" in props
        for gone in ("bootstrap_project_key",
                     "bootstrap_report_channel",
                     "bootstrap_enabled_adapters"):
            assert gone not in props, gone

    def test_autonomy_consent_defaults_to_off(self):
        """``approval_mode=auto`` is per-run blanket approval that also skips
        ``hooks.on_tool_call``. It is a human's grant, so it cannot arrive as a
        default."""
        prop = self._props()["bootstrap_autonomy_consent"]
        assert prop["type"] == "boolean"
        assert prop["default"] is False

    def test_no_bootstrap_field_collects_a_secret(self):
        """The interview collects a profile NAME, an account id, a role name and
        a graph id. Never a secret value — not in config, not in a prompt, not in
        the graph. Scoped to the fields the interview owns; the pre-existing ones
        only *mention* credentials, in a description telling you why a profile is
        required."""
        banned = ("password", "secret", "token", "credential", "access_key", "private_key")
        for key, prop in self._props().items():
            if not key.startswith("bootstrap_"):
                continue
            haystack = f"{key} {prop.get('title', '')} {prop.get('description', '')}".lower()
            for word in banned:
                assert word not in haystack, f"{key} mentions {word!r}"


class TestUninstallUnwires:
    """``setup.onUninstall`` is not belt-and-braces; it is the only exit that
    runs on three of the four teardown paths.

    ``POST .../disable`` and trust revocation go through ``teardown_app_runtime``
    and do run ``on_shutdown``. ``POST .../uninstall`` and both CLI paths never
    do, and ``hook_reconcile.py`` — which rescues them on a 15s poll in the
    mirror — does not exist in the internal 0.6.0 core.
    """

    #: ``script``, ``subcommand`` — parsed out of the manifest once so every
    #: assertion below is about the string the gateway will actually run.
    _SHELL_RE = re.compile(r"^python3 (\S+\.py) (\w+)$")

    def _command(self):
        return MANIFEST["setup"]["onUninstall"]

    def _parts(self):
        m = self._SHELL_RE.fullmatch(self._command())
        assert m, f"unrecognized onUninstall shape: {self._command()!r}"
        return m.group(1), m.group(2)

    def test_it_is_declared(self):
        assert self._command()

    def test_it_is_a_shell_command_not_a_python_entry_point(self):
        """``setup.*`` are shell (``/bin/bash -c``, cwd = the installed app
        root); ``backend.hooks.*`` are ``module:callable``. A dotted path here
        runs as a command name, fails ENOENT, and the app uninstalls with its
        wiring still in place."""
        assert not re.fullmatch(
            r"[A-Za-z_][\w.]*:[A-Za-z_]\w*", self._command()
        ), "that is the backend.hooks grammar, not a shell command"

    def test_the_script_it_runs_is_shipped_and_relative_to_the_app_root(self):
        """cwd is the INSTALLED app root, so the path is relative or it names a
        developer's checkout and breaks on every other host."""
        script, _ = self._parts()
        assert not Path(script).is_absolute(), script
        assert (APP_ROOT / script).is_file(), script

    def test_it_shares_one_unwire_function_with_on_shutdown(self):
        """Two entry points, one implementation.

        ``on_shutdown`` runs on ``POST .../disable`` and on trust revocation;
        this command runs on uninstall and on both CLI paths. Two
        hand-maintained sequences drift, and the half that drifts is the half
        nobody watches run.
        """
        script, subcommand = self._parts()
        source = (APP_ROOT / script).read_text(encoding="utf-8")
        assert f"def {subcommand}(" in source, f"{script} defines no {subcommand}()"
        assert "def on_shutdown(" in source, (
            f"{script} should host both exits so they cannot diverge"
        )
        body = source.split("def on_shutdown(", 1)[1]
        assert f"{subcommand}(" in body.split("\ndef ", 1)[0], (
            f"on_shutdown should call the same {subcommand}()"
        )

    def test_the_subcommand_is_one_the_script_accepts(self, tmp_path):
        """The manifest string and the script's argv parser are two files that
        must agree, and disagreeing is silent: the uninstall route logs
        "onUninstall script failed" and removes the app anyway, leaving the
        hooks and every per-agent MCP entry behind for good.

        Checked by running the script with NO arguments — which prints its usage
        and exits non-zero without touching anything — and asserting the usage
        names the subcommand the manifest passes. Running the real subcommand
        here would unwire the developer's own host, so HOME and KIROCREW_HOME are
        isolated as well.
        """
        script, subcommand = self._parts()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(tmp_path),
            "KIROCREW_HOME": str(tmp_path / "crew"),
            "NM_KIROCREW_DATA_DIR": str(tmp_path / "data"),
        }
        out = subprocess.run(
            ["python3", script],
            cwd=str(APP_ROOT), capture_output=True, text=True, env=env, timeout=60,
        )
        assert out.returncode != 0, "no-argument invocation should refuse, not act"
        assert subcommand in out.stdout, (
            f"{script} usage does not name {subcommand!r}: {out.stdout.strip()!r}"
        )


class TestTheGatewaysOwnValidator:
    """A manifest that fails ``validate()`` is refused at install.

    Every other test in this file re-states one of core's rules; this one runs
    them. It skips only where ``kiro_crew`` is genuinely unavailable, so a
    checkout without the gateway can still be tested.
    """

    def test_the_manifest_validates(self, tmp_path):
        if not Path(GATEWAY_PYTHON).is_file():
            pytest.skip(f"no kiro_crew interpreter at {GATEWAY_PYTHON}")
        assert _gateway_validate(tmp_path) == []


class TestTheAppDeclaresNoMcpServerOfItsOwn:
    """The app ships no MCP server, and that is the load-bearing fact.

    It used to declare a second one — ``mcpServers.bootstrap``, a stdio binary
    holding fifteen snake_case write-back tools behind an app-token client. The
    bootstrap tools live on the package's own memory server now, which was already
    mounted in every agent session and already reached the graph, so the second
    server was a second copy of the same reach with its own credential to lose.

    The class this replaces pinned the SHAPE of that declaration — which of three
    command forms survives the gateway's rewrite. With nothing declared there is no
    shape to pin, and the requirement that took its place is that nothing comes
    back: a re-added declaration is a second server fanned into ``kirocrew.json``
    and a second inventory to keep honest.
    """

    def test_no_mcp_server_is_declared(self):
        assert "mcpServers" not in MANIFEST, (
            "the app declares an MCP server again; the bootstrap's mechanical "
            "reads are the 3-subcommand CLI, and everything else is the memory "
            "server's existing typed tools, which every agent session already "
            f"mounts: {MANIFEST.get('mcpServers')!r}"
        )

    def test_nothing_in_the_manifest_names_the_deleted_server(self):
        """Its name outlived the declaration once already, in a cron message that
        pointed at a server no longer being registered."""
        blob = json.dumps(MANIFEST)
        for token in ("neptune-memory:bootstrap", "neptune-memory-bootstrap-mcp"):
            assert token not in blob, f"the manifest still names {token!r}"

    def test_no_snake_case_bootstrap_tool_is_named_anywhere(self):
        """The deleted tools. A manifest string naming one sends an
        unattended run at a call that cannot resolve, which reads as a refusal."""
        leaked = sorted(set(_DELETED_TOOL_RE.findall(json.dumps(MANIFEST))))
        assert not leaked, f"the manifest names deleted tools: {leaked}"


class TestPermissionsMatchTheCode:
    """The manifest's ``permissions`` match what the code uses: the official
    registry's bar, where an unused grant is a review finding.

    ``cron`` is the grant that makes KiroCrew build ``ctx.cron``, the app-owned
    cron SDK (``kiro_crew/apps/context.py``). The backend never reads it: the
    per-project sync jobs are created by an agent through the kirocrew-cron MCP
    tools (enable-sync.sop.md), which no app permission gates.

    ``network`` is the install-time disclosure "outbound HTTP access". The
    backend's own subprocesses reach the network: ``git ls-remote`` and
    ``git pull`` on the checkout, ``brazil`` for Fresh install, ``ada`` for
    credentials. When the pattern below stops finding any of them, drop it.
    """

    PERMS = MANIFEST.get("permissions", {})
    CODE = sorted(p for d in ("backend", "nmcore") for p in (APP_ROOT / d).rglob("*.py"))

    def _files_matching(self, pattern: str) -> list[str]:
        rx = re.compile(pattern)
        return [str(p.relative_to(APP_ROOT)) for p in self.CODE
                if rx.search(p.read_text(encoding="utf-8"))]

    def test_cron_is_granted_only_when_the_app_uses_it(self):
        """Granted iff the backend reads ``ctx.cron`` or the manifest declares
        ``crons``: an older host removes declared crons on disable only under
        the grant, so they would outlive the app."""
        users = self._files_matching(r"\bctx\.cron\b|getattr\(\s*ctx\s*,\s*[\"']cron[\"']")
        if MANIFEST.get("crons"):
            users.append("app.json: crons")
        assert (self.PERMS.get("cron") is True) == bool(users), (
            f"permissions.cron is {self.PERMS.get('cron')!r}, used by {users}")

    def test_network_is_declared_while_the_backend_reaches_the_network(self):
        reachers = self._files_matching(
            r"[\"'](ls-remote|pull)[\"']|_which\(\s*[\"'](ada|brazil)[\"']\s*\)")
        assert reachers, "the backend no longer reaches the network: drop permissions.network"
        assert self.PERMS.get("network") is True, f"outbound calls in {reachers}"

    def test_the_api_grant_is_the_namespace_the_ui_calls(self):
        called = {m.group(0)
                  for p in sorted((APP_ROOT / "ui" / "dist").rglob("*.mjs"))
                  for m in re.finditer(r"/api/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+",
                                       p.read_text(encoding="utf-8"))}
        assert called == set(self.PERMS.get("api", [])), called
