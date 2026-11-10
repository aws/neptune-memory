# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Neptune Memory page UI tests — the rebuilt, wizard-free page.

There is no browser here and no build step, so this suite pins the failures
that actually blank an app page: an import specifier the dashboard's import map
cannot resolve, an external asset that `permissions.network: false` will never
fetch, JSX that no compiler will ever see, the wrong export shape for
``React.lazy``, and a backend path that is not one of the contract routes.

Then, when Node is present, it *renders* the module against a hook stub and
clicks its controls, because a page that parses and still throws on its first
render is indistinguishable from a page that does not parse at all. The render
pass drives the MCP servers card end to end: it flips a checkbox, applies the
selection, and registers a custom server — asserting the exact bodies the
backend contract expects, because the card is the whole reason the wizard came
out.

@module test_ui_page
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
DIST = APP_ROOT / "ui" / "dist"
PAGE = DIST / "page.mjs"
CONTROL = DIST / "session-control.mjs"
TREE = DIST / "scope-tree.mjs"

MODULES = (PAGE, CONTROL, TREE)

#: Exactly what `static/dist/index.html`'s import map provides. A bare specifier
#: outside this set 404s at load time and blanks the page.
HOST_SPECIFIERS = frozenset({
    "react", "react-dom", "react-dom/client", "react/jsx-runtime",
    "@kirocrew/app-sdk", "@kirocrew/app-sdk/ui", "lucide-react",
})

#: Every app route either surface may reach, verbatim from ``register_routes``.
CONTRACT_ROUTES = frozenset({
    "/status",
    "/settings",
    "/scopes",
    "/bindings",
    "/bindings/apply-to-folder",
    "/bindings/unbind",
    "/resolve",
    "/session-status",
    "/sessions",
    "/rewire",
    "/log",
    "/job",
    "/job/cancel",
    "/mcp/servers",
    # The custom form. The ONE route in this app that takes a command, and the
    # only one this page may send one to.
    "/mcp/servers/custom",
})

#: Paths this UI used to call, deleted with the wizard and with the app-local
#: decision, phase, source and run stores before it. Named here so a copy-paste
#: from an old revision fails loudly instead of 404ing after the operator has
#: committed to an action.
DELETED_ROUTES = (
    "/bootstrap/state",
    "/bootstrap/phase",
    "/bootstrap/sources",
    "/bootstrap/ledger",
    "/bootstrap/runs",
    "/bootstrap/servers",
    "/bootstrap/wiring",
)

IMPORT_RE = re.compile(r"^import\b[^;]*?from\s+['\"]([^'\"]+)['\"]", re.M)
DYNAMIC_RE = re.compile(r"import\(\s*['\"]([^'\"]+)['\"]\s*\)")


def _src(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _code(path: Path) -> str:
    """Source with block and line comments stripped, so prose never matches."""
    text = re.sub(r"/\*.*?\*/", "", _src(path), flags=re.S)
    return re.sub(r"^\s*//.*$", "", text, flags=re.M)


def _imports(source: str):
    return IMPORT_RE.findall(source) + DYNAMIC_RE.findall(source)


class TestModuleLoadability:
    """The failure modes that blank a no-build-step page at load time."""

    def test_the_page_and_its_helpers_are_shipped(self):
        for path in MODULES:
            assert path.is_file(), f"{path.name} is missing from ui/dist"

    def test_the_wizard_modules_are_gone(self):
        """Deleted with the bootstrap wizard. A stale copy would be dead code the
        next reader mistakes for a live surface."""
        assert not (DIST / "bootstrap-wizard.mjs").exists()
        assert not (DIST / "wizard-kit.mjs").exists()

    @pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
    def test_every_import_resolves_without_a_bundler(self, path: Path):
        for spec in _imports(_src(path)):
            if spec.startswith("./") or spec.startswith("../"):
                target = (path.parent / spec).resolve()
                assert target.is_file(), f"{path.name} imports {spec}, which does not exist"
            else:
                assert spec in HOST_SPECIFIERS, (
                    f"{path.name} imports {spec!r}, which the dashboard's import map "
                    "does not provide — the page would 404 at load"
                )

    @pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
    def test_no_external_asset_reference(self, path: Path):
        """`permissions.network: false` — a CDN URL would never load."""
        assert not re.search(r"https?://(?!localhost|127\.0\.0\.1)[^'\"\s]+\.(js|css|woff)", _code(path))

    @pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
    def test_no_jsx_survives(self, path: Path):
        """No compiler ever sees these bytes."""
        assert not re.search(r"return\s*<[A-Za-z]", _code(path))
        assert not re.search(r"=>\s*<[A-Za-z][^=]", _code(path))

    @pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
    def test_the_bytes_parse_as_a_module(self, path: Path):
        node = shutil.which("node")
        if not node:
            pytest.skip("node is not available")
        proc = subprocess.run(
            [node, "--check", str(path)], capture_output=True, text=True, timeout=60,
        )
        assert proc.returncode == 0, f"{path.name} does not parse: {proc.stderr[-2000:]}"

    def test_the_page_default_exports_a_component(self):
        """`React.lazy(() => import(url))` needs a default export that is a
        function — error #306 is what the wrong shape produces."""
        assert re.search(r"export default function \w+", _src(PAGE))

    @pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
    def test_no_stale_team_memory_label(self, path: Path):
        """The rename Team Memory -> Neptune Memory. No title-case stale label
        may survive in any UI string, tooltip, aria-label or test — a copy-paste
        from an old revision must fail here, not ship the retired name."""
        assert "Team Memory" not in _src(path)


class TestBackendPaths:
    """Every path the UI names must be a route the backend registers."""

    @pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
    def test_every_named_path_is_a_contract_route(self, path: Path):
        for hit in re.findall(r"['\"`](/(?:mcp|bootstrap)[^'\"`?]*)", _code(path)):
            assert hit in CONTRACT_ROUTES, f"{path.name} names {hit}, which is not a contract route"

    @pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
    def test_no_module_names_a_route_that_was_deleted(self, path: Path):
        code = _code(path)
        for gone in DELETED_ROUTES:
            assert f"'{gone}'" not in code and f'"{gone}"' not in code, (
                f"{path.name} still names {gone}, which no longer exists"
            )

    def test_call_sites_only_reach_the_apps_own_api(self):
        """One fetch idiom, prefixed with the app's own base — the page holds no
        credential for anything wider, and a raw core-API call would 403."""
        code = _code(PAGE)
        assert "/api/apps/neptune-memory" in code
        for hit in re.findall(r"fetch\(\s*['\"]([^'\"]+)", code):
            assert hit.startswith("/api/apps/neptune-memory") or hit == "API + path", hit


class TestTheGuideReplacesTheWizard:
    """The wizard came out; what stands in for it is three sentences and Ctrl+K."""

    def test_no_in_page_wizard_view_remains(self):
        code = _code(PAGE)
        assert "BootstrapWizard" not in code
        assert "setView" not in code


class TestTheMcpCardContract:
    """Static halves of the card's promises; the render test drives the rest."""

    def test_the_selection_post_carries_names_only(self):
        """The body is `{select: [...]}` — never a command, env, url or headers.
        The backend refuses those keys, so building one would only ever 400."""
        code = _code(PAGE)
        post = re.search(r"call\('/mcp/servers', 'POST',\s*({[^}]*})", code)
        assert post, "the apply call is missing"
        assert "select" in post.group(1)
        for banned in ("command", "env", "url", "headers"):
            assert banned not in post.group(1)

    def test_the_custom_form_posts_env_names_never_values(self):
        code = _code(PAGE)
        custom = re.search(r"call\('/mcp/servers/custom', 'POST',\s*{(.*?)}\)", code, re.S)
        assert custom, "the custom register call is missing"
        assert "env_keys" in custom.group(1)
        assert re.search(r"\benv\s*:", custom.group(1)) is None

    def test_the_env_hint_points_a_secret_at_kirocrew_settings(self):
        src = _src(PAGE)
        assert "MCP Servers" in src and "Add custom" in src
        assert "world-readable" in src

    def test_the_custom_result_never_claims_a_sign_in(self):
        """`started` means the process ran — no probe anywhere can establish that
        anyone is signed in, so the page must not say so."""
        assert "signed in" not in _code(PAGE)

    def test_every_button_carries_a_title(self):
        """KiroCrew's accessibility rule, and the tooltip is the only place some
        of these actions explain themselves."""
        code = _code(PAGE)
        for match in re.finditer(r"button\(\s*['\"]([^'\"]+)['\"]", code):
            label = match.group(1)
            tail = code[match.start():match.start() + 1200]
            assert "title" in tail, f"button {label!r} has no title in reach"


# ---------------------------------------------------------------------------
# Render smoke test
# ---------------------------------------------------------------------------

_REACT_STUB = r"""
/* Minimal React stand-in: enough of the hook contract to render the module and
   re-render it after a state change, so this run exercises the real load and
   write paths rather than only the parser. */
export const __h = { i: 0, store: new Map(), effects: [], keyless: [], dupes: [] };
function checkKeys(type, args) {
  for (const arg of args) {
    if (!Array.isArray(arg)) continue;
    const seen = new Set();
    for (const el of arg.flat(Infinity)) {
      if (!el || typeof el !== 'object' || el.type === undefined) continue;
      const k = el.props && el.props.key;
      if (k === undefined || k === null) __h.keyless.push(`${String(type)} > ${String(el.type)}`);
      else if (seen.has(k)) __h.dupes.push(`${String(type)} > key ${String(k)}`);
      else seen.add(k);
    }
  }
}
export function createElement(type, props, ...children) {
  checkKeys(type, children);
  return {
    type,
    props: props || {},
    children: children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false),
  };
}
export function useState(initial) {
  const k = `s${__h.i++}`;
  if (!__h.store.has(k)) __h.store.set(k, typeof initial === 'function' ? initial() : initial);
  return [__h.store.get(k), (v) => __h.store.set(k, typeof v === 'function' ? v(__h.store.get(k)) : v)];
}
export function useRef(initial) {
  const k = `r${__h.i++}`;
  if (!__h.store.has(k)) __h.store.set(k, { current: initial });
  return __h.store.get(k);
}
export function useMemo(fn) { __h.i += 1; return fn(); }
export function useCallback(fn) { __h.i += 1; return fn; }
export function useEffect(fn) { __h.i += 1; __h.effects.push(fn); }
"""

#: Deliberately EMPTY: `safe()` then falls back to plain intrinsic tags, which
#: is both the degraded path the page promises to survive and what lets the
#: tree scanner below see every button and its title.
_UI_STUB = "export {};\n"

_PAGE_RUNNER = r"""
import { __h } from 'react';

const fails = [];
const fail = (m) => fails.push(m);

// Field-for-field what `routes._tiers` builds. The three tiers cover the
// readings the card can draw: a built-in with a wired count, a catalog server
// that resolves, one that does not, one already attached, and a detected one.
const SERVERS = {
  ok: true,
  tiers: {
    builtin: [
      { key: 'neptune-memory', display_name: 'neptune-memory', tier: 'builtin',
        why: 'the memory server itself', wired_agents: 10, target_agents: 10 },
      { key: 'kirocrew-core', display_name: 'kirocrew-core', tier: 'builtin',
        why: "KiroCrew's control plane", wired_agents: 10, target_agents: 10 },
    ],
    catalog: [
      { key: 'example-chat-mcp', display_name: 'Example chat', category: 'comms', auth_kind: 'sso',
        resolves: true, auth_ok: true, verified: false,
        human_steps: [{ tool: 'example-login', command: 'example-login --refresh', why: 'human-only' }],
        roles: ['primary'], read_tools: ['search'], tier: 'catalog', attached: true,
        wired_agents: 10, seen_in: [] },
      { key: 'example-docs-mcp', display_name: 'Example documents', category: 'docs', auth_kind: 'sso',
        resolves: true, auth_ok: true, verified: false,
        human_steps: [{ tool: 'example-login', command: 'example-login --refresh', why: 'human-only' }],
        roles: ['primary'], read_tools: [], tier: 'catalog', attached: false,
        wired_agents: 0, seen_in: [] },
      { key: 'example-calendar-mcp', display_name: 'Example calendar', category: 'calendar', auth_kind: 'sso+oauth',
        resolves: false, auth_ok: false, verified: false, human_steps: [],
        roles: ['primary'], read_tools: [], tier: 'catalog', attached: false,
        wired_agents: 0, seen_in: [] },
    ],
    detected: [
      { key: 'wiki-docs-mcp', display_name: 'wiki-docs-mcp', category: '', auth_kind: '',
        resolves: true, auth_ok: null, verified: null, human_steps: [], roles: [],
        read_tools: [], tier: 'detected', attached: false, wired_agents: 0, seen_in: ['crew-registry'] },
    ],
  },
  selected: ['example-chat-mcp'],
  target_agents: 10,
  settings_url: '/capabilities?tab=mcp',
  blocking: [],
  advisory: [{ server: 'example-chat-mcp', step: 'example-login', command: 'example-login --refresh', why: 'human-only' }],
  degraded: [],
};

const requests = [];
globalThis.fetch = async (url, init) => {
  const method = (init && init.method) || 'GET';
  const body = init && init.body ? JSON.parse(init.body) : null;
  const bare = String(url).replace('/api/apps/neptune-memory', '').split('?')[0];
  requests.push({ path: `${method} ${bare}`, body });
  let payload = { ok: false, error: `unrouted ${method} ${bare}` };
  if (method === 'GET' && bare === '/status') {
    payload = { ok: true, config: { aws_profile: 'p', account_id: '123456789012', iam_role: 'Admin' },
                doctor: { ok: true, checks: [{ name: 'graph_id', ok: true, detail: 'g-x' }] },
                checkout_version: { state: 'behind', local: 'aaaaaaaaaaaa', remote: 'bbbbbbbbbbbb',
                                    detail: 'the remote moved past this checkout — run Update code in Maintenance',
                                    branch: 'feature-x', mainline: 'mainline', on_mainline: false },
                bindings: { folders: {}, sessions: {} },
                // One neutral edition command: the guide gives it a step (E6).
                extensions: { commands: [{ id: 'example-command', title: 'Run the example command',
                                           subtitle: 'An edition adds it to the palette',
                                           hint: 'Takes one example argument.' }],
                              skills: ['example-skill'], error: '' } };
  } else if (method === 'GET' && bare === '/scopes') {
    payload = { ok: true, supported: true, scopes: [{ id: 'scope/S-1', name: 'Demo', kind: 'project', parent: '' }] };
  } else if (method === 'GET' && bare === '/job') payload = { ok: true, job: null, running: false };
  else if (method === 'GET' && bare === '/mcp/servers') payload = SERVERS;
  else if (method === 'POST' && bare === '/mcp/servers') {
    const counts = {};
    (body.select || []).forEach((k) => { counts[k] = 10; });
    payload = { ok: true, selected: body.select || [], wired: body.select || [], configs: 10,
                wired_agents: counts, target_agents: 10,
                pruned: [], unwired: 0, rejected: [], blocking: [], advisory: [],
                settings_url: SERVERS.settings_url };
  } else if (method === 'POST' && bare === '/mcp/servers/custom') {
    payload = { ok: true, registered: true, configs: 10,
                probe: { started: true, tools: ['t1'], error: '' },
                effect: { plane: 'kirocrew', kind: 'mcp-entry', id: body.name, recorded: true },
                rejected: [], env_keys: body.env_keys || [], read_tools: [],
                selected: ['example-chat-mcp', body.name], settings_url: SERVERS.settings_url, error: '' };
  }
  const text = JSON.stringify(payload);
  return { ok: true, status: 200, text: async () => text };
};

globalThis.window = {
  location: { search: '' }, localStorage: { getItem: () => null, setItem: () => {} },
  matchMedia: () => ({ matches: false }), history: { replaceState: () => {} },
};
globalThis.document = {
  getElementById: () => null, createElement: () => ({}),
  head: { appendChild: () => {} }, hidden: false,
};
globalThis.setInterval = () => 0;
globalThis.clearInterval = () => {};

const Page = (await import('./page.mjs')).default;

let tree = null;
const fresh = () => ({ tags: new Set(), classes: new Set(), titles: [], labels: [], text: [], nodes: [] });
function walk(node, out) {
  if (node === null || node === undefined) return out;
  if (Array.isArray(node)) { node.forEach((n) => walk(n, out)); return out; }
  if (typeof node !== 'object') { if (typeof node === 'string') out.text.push(node); return out; }
  if (typeof node.type === 'string') out.tags.add(node.type);
  const p = node.props || {};
  if (p.className) String(p.className).split(' ').forEach((c) => c && out.classes.add(c));
  if (p.title) out.titles.push(String(p.title));
  if (p['aria-label']) out.labels.push(String(p['aria-label']));
  out.nodes.push(node);
  (node.children || []).forEach((c) => walk(c, out));
  return out;
}
const scan = () => walk(tree, fresh());
const prose = () => scan().text.join(' ');
const byTitle = (re, type) => scan().nodes.find(
  (n) => (!type || n.type === type) && n.props.title && re.test(String(n.props.title)));
const byLabel = (re, type) => scan().nodes.find(
  (n) => (!type || n.type === type) && n.props['aria-label'] && re.test(String(n.props['aria-label'])));
const settle = () => new Promise((r) => setTimeout(r, 0));

async function pass() {
  __h.i = 0;
  __h.effects = [];
  __h.keyless = [];
  __h.dupes = [];
  tree = Page();
  if (__h.keyless.length) fail(`keyless array child: ${[...new Set(__h.keyless)].join(' | ')}`);
  if (__h.dupes.length) fail(`duplicate sibling keys: ${[...new Set(__h.dupes)].join(' | ')}`);
  for (const fn of __h.effects) await fn();
  await settle(); await settle();
}

const need = (cond, why) => { if (!cond) fail(why); };

// 1 — first render loads everything and renders every card.
await pass();
await pass(); // second pass with the fetched state in the store
let s = scan();
need(requests.some((r) => r.path === 'GET /mcp/servers'), 'the MCP servers were never read');
need(prose().includes('MCP servers'), 'no MCP servers card');
need(prose().includes('built-in'), 'the built-in tier is not badged');
need(prose().includes('neptune-memory') && prose().includes('kirocrew-core'),
  'the two built-in servers are not both reported');
need(prose().includes('Known servers'), 'no catalog tier heading');
need(prose().includes('Already on this host'), 'no detected tier heading');

// 1b — the getting-started guide: folded by default, then driven end to end.
need(prose().includes('Getting started'), 'no getting-started header');
need(!prose().includes('Install the package'), 'the guide is not folded by default');
const expand = byLabel(/Expand the getting started guide/, 'button');
need(!!expand, 'no expand control on the folded guide');
if (expand) {
  expand.props.onClick();
  await pass();
  need(prose().includes('What is NeptuneMemory?'), 'expanding did not reveal the intro slide');
  need(prose().includes('1 / 6'), 'no slide counter');
  // Walk every slide via the arrow; each pinned phrase lives on its own slide.
  const phrases = [
    ['persistent memory graph', 'Neptune Analytics'],
    ['Fresh install'],
    ['Neptune Analytics graph', 'team can access', 'credentials job'],
    ['data sources', 'custom server'],
    // The edition command's step (the /status extensions above).
    ['Run the example command', 'Ctrl+K', 'An edition adds it to the palette',
     'Takes one example argument.'],
    ['Memory scope chip', 'Apply to folder', 'recording nothing'],
  ];
  for (const ph of phrases[0]) need(prose().includes(ph), `slide 1 is missing "${ph}"`);
  // The palette shortcut renders on the command step, not on the last one.
  let sawKbd = scan().tags.has('kbd');
  for (let i = 1; i < phrases.length; i++) {
    const next = byTitle(/^Next step$/, 'button');
    need(!!next && !next.props.disabled, `no live Next arrow before slide ${i + 1}`);
    if (!next || next.props.disabled) break;
    next.props.onClick();
    await pass();
    for (const ph of phrases[i]) need(prose().includes(ph), `slide ${i + 1} is missing "${ph}"`);
    sawKbd = sawKbd || scan().tags.has('kbd');
  }
  const nextEnd = byTitle(/^Next step$/, 'button');
  need(!!nextEnd && nextEnd.props.disabled, 'the Next arrow is not disabled on the last slide');
  need(sawKbd, 'the palette shortcut is not a real kbd element');
  const fold = byLabel(/Fold the getting started guide/, 'button');
  need(!!fold, 'no fold control on the open guide');
  if (fold) { fold.props.onClick(); await pass(); }
  need(!prose().includes('nothing runs unattended'), 'folding did not hide the slides');
  // Re-expanding restarts at the intro — the slide index must not leak a fold.
  const expand2 = byLabel(/Expand the getting started guide/, 'button');
  if (expand2) {
    expand2.props.onClick();
    await pass();
    need(prose().includes('1 / 6'), 're-expanding did not reset to slide 1');
    const fold2 = byLabel(/Fold the getting started guide/, 'button');
    if (fold2) { fold2.props.onClick(); await pass(); }
  }
}
need(prose().includes('example-login --refresh'), 'the advisory sign-in step is not shown');
need(prose().includes('10/10 agents'), 'the wired count chip is not rendered for an attached server');
need(prose().includes('update available'), 'the version row does not surface a stale checkout');
need(prose().includes('branch: feature-x (not mainline)'), 'a side branch is not warned about');

// 2 — checking a server and applying posts names only.
const docs = byLabel(/Wire Example documents/, 'input');
need(!!docs, 'no checkbox for an unattached catalog server');
if (docs) {
  docs.props.onChange();
  await pass();
  const apply = byTitle(/^Wire the checked servers/, 'button');
  need(!!apply, 'no Apply control once the draft differs');
  if (apply) need(!apply.props.disabled, 'Apply is disabled with unsaved changes pending');
  if (apply && !apply.props.disabled) {
    await apply.props.onClick();
    await settle();
    const post = requests.find((r) => r.path === 'POST /mcp/servers');
    need(!!post, 'Apply never posted the selection');
    if (post) {
      need(Array.isArray(post.body.select), 'the posted body has no select list');
      need(post.body.select.includes('example-docs-mcp'), 'the flipped server is not in the post');
      need(post.body.select.includes('example-chat-mcp'), 'the already-attached server was dropped');
      for (const k of ['command', 'env', 'url', 'headers']) {
        need(!(k in post.body), `the selection post carries ${k}`);
      }
    }
  }
}

// 3 — the custom form posts a command to the one route that takes one.
await pass();
const toggle = scan().nodes.find(
  (n) => n.type === 'button' && /custom server form|server this host does not have/i.test(String(n.props.title || '')));
need(!!toggle, 'no way to open the custom server form');
if (toggle) {
  toggle.props.onClick();
  await pass();
  const inputs = scan();
  const nameField = inputs.nodes.find((n) => n.type === 'input' && n.props['aria-label'] === 'my-server');
  need(!!nameField, 'no name field in the custom form');
  // Drive the form through its own state setters.
  const name = inputs.nodes.find((n) => n.props.placeholder === 'my-server');
  const cmd = inputs.nodes.find((n) => n.props.placeholder === '/abs/path/to/server');
  need(!!name && !!cmd, 'the custom form is missing its fields');
  if (name && cmd) {
    name.props.onChange({ target: { value: 'byo-mcp' } });
    await pass();
    scan().nodes.find((n) => n.props.placeholder === '/abs/path/to/server')
      .props.onChange({ target: { value: '/usr/bin/byo-mcp' } });
    await pass();
    const register = byTitle(/^Register the server/, 'button');
    need(!!register, 'no register control in the custom form');
    if (register) {
      await register.props.onClick();
      await settle();
      const post = requests.find((r) => r.path === 'POST /mcp/servers/custom');
      need(!!post, 'the custom form never posted');
      if (post) {
        need(post.body.name === 'byo-mcp', 'the name did not survive to the post');
        need(post.body.command === '/usr/bin/byo-mcp', 'the command did not survive');
        need(Array.isArray(post.body.env_keys), 'env_keys is not a list');
        need(!('env' in post.body), 'the custom post carries an env VALUE map');
      }
    }
  }
}

// 4 — accessibility floor: every button has a title, every checkbox a label.
s = scan();
for (const n of s.nodes) {
  if (n.type === 'button' && !n.props.title) fail('a button carries no title');
  if (n.type === 'input' && n.props.type === 'checkbox' && !n.props['aria-label']) {
    fail('a checkbox carries no aria-label');
  }
}

console.log(JSON.stringify({
  fails,
  paths: [...new Set(requests.map((r) => r.path))],
}));
"""


def _node_run(tmp_path_factory, name: str, runner: str, modules: tuple):
    """Run *runner* against the real modules with a hook stub, and parse its JSON."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available, so the render smoke test cannot run")
    work = tmp_path_factory.mktemp(name)
    react = work / "node_modules" / "react"
    react.mkdir(parents=True)
    (react / "package.json").write_text(
        json.dumps({
            "name": "react", "version": "0.0.0", "type": "module",
            "main": "index.mjs", "exports": {".": "./index.mjs"},
        }),
        encoding="utf-8",
    )
    (react / "index.mjs").write_text(_REACT_STUB, encoding="utf-8")
    sdk = work / "node_modules" / "@kirocrew" / "app-sdk"
    sdk.mkdir(parents=True)
    (sdk / "package.json").write_text(
        json.dumps({
            "name": "@kirocrew/app-sdk", "version": "0.0.0", "type": "module",
            "exports": {".": "./index.mjs", "./ui": "./ui.mjs"},
        }),
        encoding="utf-8",
    )
    (sdk / "index.mjs").write_text("export {};\n", encoding="utf-8")
    (sdk / "ui.mjs").write_text(_UI_STUB, encoding="utf-8")
    for module in modules:
        (work / module).write_text((DIST / module).read_text(encoding="utf-8"), encoding="utf-8")
    (work / "run.mjs").write_text(runner, encoding="utf-8")

    # HOME and KIROCREW_HOME both pinned inside the tmp tree, and the rest of the
    # environment dropped. This subprocess has no business reading either one,
    # and a pytest tmpdir leaked into a real agent config once left every
    # KiroCrew-managed agent on this host unable to start.
    proc = subprocess.run(
        [node, "run.mjs"], cwd=work, capture_output=True, text=True, timeout=90,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(work),
            "KIROCREW_HOME": str(work / ".kiro" / "crew"),
            "NODE_PATH": str(work / "node_modules"),
        },
    )
    assert proc.stdout.strip(), (
        f"{name} threw while rendering (exit {proc.returncode}):\n{proc.stderr[-4000:]}"
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def rendered(tmp_path_factory):
    """Render the page in Node, drive the MCP card, and report what happened."""
    return _node_run(
        tmp_path_factory, "nm-page", _PAGE_RUNNER, ("page.mjs", "scope-tree.mjs"),
    )


class TestRender:
    """What a browser would see, without a browser."""

    def test_it_renders_and_every_assertion_in_the_harness_holds(self, rendered):
        assert rendered["fails"] == []

    def test_every_path_it_actually_called_is_a_contract_route(self, rendered):
        for entry in rendered["paths"]:
            method, path = entry.split(" ", 1)
            assert path in CONTRACT_ROUTES, f"{entry} is not a contract route"
            assert method in {"GET", "POST", "PUT"}, f"{entry} uses an unexpected method"

    def test_the_card_was_driven_end_to_end(self, rendered):
        """The harness clicked Apply and Register; both writes must have fired."""
        assert "POST /mcp/servers" in rendered["paths"]
        assert "POST /mcp/servers/custom" in rendered["paths"]
