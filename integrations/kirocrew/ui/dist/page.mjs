// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * NeptuneMemory — KiroCrew dashboard page.
 *
 * A React component, default-exported, because the dashboard loads app UI with
 * `React.lazy(() => import(url))` — so the module's default export must be a
 * component. (An earlier version exported a `mount(el)` function and produced
 * React error #306: "Element type is invalid… Lazy element type must resolve to
 * a class or function." The manifest's `mountFunction` field is not consulted
 * on this code path.)
 *
 * **No build step.** The dashboard ships an import map for `react`,
 * `@kirocrew/app-sdk` and `@kirocrew/app-sdk/ui`, so bare specifiers resolve to
 * the host's own singletons at load time. That means no bundler, no npm
 * install, and — critically — no second copy of React, which would break hooks.
 * The cost is `createElement` instead of JSX, since JSX needs a compiler.
 *
 * Shared components are used through `safe()`: if the host's export shape ever
 * changes, a section degrades to plain elements instead of throwing and taking
 * the whole page down with it.
 *
 * The wizard this page used to open is gone. What replaced it is one card —
 * **MCP servers** — that wires servers into the NeptuneMemory agents
 * globally, plus a short guide. Commands an edition adds to the Command Bar
 * (the backend's `extensions.commands`, from `app_extensions()`) each get a
 * step in that guide; the public app adds none.
 *
 * @module neptune-memory/page
 */

import { createElement as e, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import * as UI from '@kirocrew/app-sdk/ui';
import { branchIds, buildTree, countNodes, filterTree, flatten } from './scope-tree.mjs';

// ---------------------------------------------------------------------------
// Defensive component resolution
// ---------------------------------------------------------------------------

/**
 * Resolve a shared component, falling back to a plain element.
 * @param {string} name Export name in `@kirocrew/app-sdk/ui`
 * @param {string} tag Fallback intrinsic tag
 * @returns {any} A component or tag name usable as the first createElement arg
 */
function safe(name, tag) {
  const c = UI && UI[name];
  return typeof c === 'function' ? c : tag;
}

const Card = safe('Card', 'div');
const CardTitle = safe('CardTitle', 'h3');
const PageHeader = safe('PageHeader', 'div');
const Btn = safe('Btn', 'button');

/** Card wrapper that works whether Card is the host's or a plain div. */
function Panel(title, children, actions) {
  const head = e(
    'div',
    { className: 'flex items-center gap-2 mb-3' },
    e(CardTitle, { key: 't' }, title),
    e('div', { key: 's', className: 'flex-1' }),
    ...(actions || []),
  );
  return e(Card, { className: 'mb-4' }, head, ...(Array.isArray(children) ? children : [children]));
}

/** Button with a mandatory title, per KiroCrew's accessibility rule. */
function button(label, onClick, opts = {}) {
  const props = {
    // Callers already pass `key` for the buttons they render from an array —
    // the maintenance job row. Dropping it made React reconcile that row by
    // position and warn on every render.
    key: opts.key,
    onClick,
    title: opts.title || label,
    'aria-label': opts.title || label,
    disabled: !!opts.disabled,
  };
  if (Btn === 'button') {
    props.className =
      'px-2.5 py-1 text-[12px] rounded border border-border text-text disabled:opacity-50';
  } else {
    props.variant = opts.primary ? 'primary' : undefined;
    props.size = 'sm';
  }
  return e(Btn, props, label);
}

function labelled(text, control, hint) {
  return e(
    'label',
    { className: 'block mb-2.5' },
    e('div', { key: 'l', className: 'text-[11px] text-muted mb-1' }, text),
    control,
    hint ? e('div', { key: 'h', className: 'text-[10px] text-muted mt-1' }, hint) : null,
  );
}

// The backfill language model settings (PUT /settings validates them with the
// backfill's own rules; construer_select reads them from config.json).
const CONSTRUER_FIELDS = ['construer_model_id', 'construer_account', 'construer_region',
  'construal_concurrency'];

// ariaLabel: optional; defaults to the placeholder. Pass one when two fields
// on the page share a placeholder (two account ids), so each stays findable.
function textField(value, onChange, placeholder, ariaLabel) {
  return e('input', {
    type: 'text',
    value: value || '',
    placeholder: placeholder || '',
    'aria-label': ariaLabel || placeholder || 'value',
    onChange: (ev) => onChange(ev.target.value),
    className:
      'w-full px-2 py-1.5 text-[12px] rounded border border-border bg-transparent text-text',
  });
}

// ---------------------------------------------------------------------------
// API — one fetch idiom for the whole app, shared with the session control
// ---------------------------------------------------------------------------

const API = '/api/apps/neptune-memory';

/** The backfill project list's groups (``routes.BACKFILL_GROUPS``), in order. */
const BACKFILL_GROUPS = [
  ['in progress', 'In progress'],
  ['needs attention', 'Needs attention'],
  ['completed', 'Completed'],
];
/** The warning shown before a retry of a [config] stop. */
const RETRY_WARNING = 'Retrying without a fix fails the same way. Fix what it names first, then confirm.';

async function call(path, method = 'GET', body) {
  try {
    const res = await fetch(API + path, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
      credentials: 'same-origin',
    });
    const text = await res.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { ok: false, error: text.slice(0, 200) };
    }
    if (!res.ok && data.error == null) data.error = `HTTP ${res.status}`;
    return data;
  } catch (err) {
    return { ok: false, error: String((err && err.message) || err) };
  }
}

// ---------------------------------------------------------------------------
// Maintenance job descriptions — every side effect named in full
// ---------------------------------------------------------------------------

// The edition's host tooling, as /status serves it (backend/routes.py
// _tooling_view): provider choices and ui_* strings. The public tree has
// none, and these descriptions are the public pipeline's.
const uiText = (t, key) => ((t && t.text) || {})[key] || '';
const fill = (tpl, c, t) => tpl.replace(/\{(aws_profile|account_id|iam_role|aws_provider)\}/g,
  (_, k) => c[k] || (k === 'aws_provider' ? ((t && t.default_provider) || '(unset)') : '(unset)'));

const JOBS = {
  credentials: {
    label: 'Update credentials',
    title: (t) => uiText(t, 'ui_credentials_title') || 'Check that the AWS profile resolves credentials',
    lines: (c, t) => (uiText(t, 'ui_credentials_lines')
      ? uiText(t, 'ui_credentials_lines').split('\n').map((l) => fill(l, c, t))
      : [
        `Check that profile "${c.aws_profile || '(unset)'}" resolves credentials: aws sts get-caller-identity --profile ${c.aws_profile || '(unset)'}, or the checkout venv's boto3 when the AWS CLI is not installed.`,
        'Nothing is written to ~/.aws: the profile and its credential chain are yours. A failure shows the chain\u2019s own error, naming the setting to fix.',
      ]),
  },
  update: {
    label: 'Update code',
    title: () => 'Pull the checkout, then re-run venv, setup, and launchers',
    lines: () => [
      'In the NeptuneMemory checkout: run git pull --ff-only.',
      'Re-run bin/setup (venv + install + skills + agents) and bin/install-launchers.',
      'A branch with no upstream makes the pull a no-op — the pipeline warns and continues.',
    ],
  },
  fresh: {
    label: 'Fresh install',
    title: () => 'Create the checkout if absent, then install everything',
    lines: (c, t) => [
      'Everything Update credentials does.',
      `Create the checkout at the Installation path (default ~/KiroCrew_NeptuneMemory) if none exists \u2014 ${uiText(t, 'ui_fresh_source') || 'a git clone of the App Store\u2019s own clone'} \u2014 then build the venv and install the launchers.`,
      'Then everything Update code does. This can take several minutes.',
    ],
  },
};

// ---------------------------------------------------------------------------
// Page
// ---------------------------------------------------------------------------

export default function NeptuneMemoryPage() {
  const [config, setConfig] = useState({});
  const [tooling, setTooling] = useState({ providers: [], text: {} });
  const [doctor, setDoctor] = useState(null);
  // The backend's sentence when the agent configs for this graph name
  // another region than the app uses ('' when they agree).
  const [regionNote, setRegionNote] = useState('');
  // The checkout freshness verdict: {state, local, remote, detail, branch,
  // mainline, on_mainline} — the Status card's proactive "run Update code?".
  const [version, setVersion] = useState(null);
  // Commands an edition adds (GET /status `extensions`); none in the public app.
  const [extensions, setExtensions] = useState({ commands: [], skills: [], error: '' });
  const [bindings, setBindings] = useState({ folders: {}, sessions: {} });
  const [scopes, setScopes] = useState([]);
  const [scopesSupported, setScopesSupported] = useState(true);
  const [filter, setFilter] = useState('');
  const [expanded, setExpanded] = useState(() => new Set());
  const [notice, setNotice] = useState(null);
  const [job, setJob] = useState(null);
  const [pendingJob, setPendingJob] = useState('');
  const [appLog, setAppLog] = useState('');
  const [draft, setDraft] = useState({});
  // MCP servers card state. `mcpDraft` is the checkbox set the user is editing;
  // it only reaches the backend on Apply, so browsing costs no writes.
  const [mcp, setMcp] = useState(null);
  const [mcpDraft, setMcpDraft] = useState(() => new Set());
  const [mcpBusy, setMcpBusy] = useState(false);
  const [customOpen, setCustomOpen] = useState(false);
  const [custom, setCustom] = useState({ name: '', command: '', args: '', env_keys: '' });
  const [customResult, setCustomResult] = useState(null);
  // Getting-started guide: folded by default, choice persisted; slide index is
  // per-visit. localStorage is absent in the test harness, so every touch is
  // guarded — a throwing storage must degrade to "folded", never a blank page.
  const [guideOpen, setGuideOpen] = useState(() => {
    try { return window.localStorage.getItem('nm-guide-open') === '1'; } catch { return false; }
  });
  const [guideSlide, setGuideSlide] = useState(0);
  const guideAutoOpened = useRef(false);
  const setGuide = (open) => {
    setGuideOpen(open);
    try { window.localStorage.setItem('nm-guide-open', open ? '1' : '0'); } catch { /* harness */ }
  };
  // Backfill v2 buttons: one project key, the last reply; the
  // project list (its newest run and group) and the Retry waiting for its
  // confirm step (2026-11-26).
  const [bf, setBf] = useState({ project: '', busy: false, reply: null, confirm: null, list: null });
  const timer = useRef(0);
  const bfListed = useRef(false);

  const notify = useCallback((text, kind) => setNotice({ text, kind: kind || 'info' }), []);

  const refreshStatus = useCallback(async (freshVersion, opts) => {
    const st = await call('/status' + (freshVersion ? '?fresh_version=1' : ''));
    if (st.ok) {
      setConfig(st.config || {});
      setTooling(st.tooling || { providers: [], text: {} });
      // keepDraft: a background refresh (job completion poll) must not
      // clobber field edits the operator typed but has not saved yet.
      if (!(opts && opts.keepDraft)) setDraft(st.config || {});
      setDoctor(st.doctor || { ok: false, checks: [] });
      setRegionNote((st.region_mismatch && st.region_mismatch.message) || '');
      setVersion(st.checkout_version || null);
      setBindings(st.bindings || { folders: {}, sessions: {} });
      setExtensions(st.extensions || { commands: [], skills: [], error: '' });
    } else {
      notify(st.error || 'could not load status', 'bad');
    }
  }, [notify]); // eslint-disable-line react-hooks/exhaustive-deps

  const refreshMcp = useCallback(async () => {
    const r = await call('/mcp/servers');
    if (!r.ok) {
      setMcp({ error: r.error || 'could not read the MCP servers' });
      return;
    }
    setMcp(r);
    setMcpDraft(new Set(Array.isArray(r.selected) ? r.selected : []));
  }, []);

  const pollJob = useCallback(() => {
    if (timer.current) return;
    const tick = async () => {
      const r = await call('/job');
      setJob(r.job || null);
      if (!r.running) {
        clearInterval(timer.current);
        timer.current = 0;
        refreshStatus(false, { keepDraft: true });
      }
    };
    timer.current = setInterval(tick, 2000);
    tick();
  }, [refreshStatus]);

  // Auto-expand the guide exactly once, when the config has loaded and names
  // no graph — the fresh-install moment where a walkthrough beats a wall of
  // unconfigured settings. A stored fold choice (either way) wins over this.
  useEffect(() => {
    if (guideAutoOpened.current || !config || !Object.keys(config).length) return;
    let stored = null;
    try { stored = window.localStorage.getItem('nm-guide-open'); } catch { /* harness */ }
    if (stored === null && !config.graph_id) {
      guideAutoOpened.current = true;
      setGuideOpen(true);
    }
  }, [config]);

  useEffect(() => {
    let alive = true;
    (async () => {
      const [sc, jr] = await Promise.all([call('/scopes'), call('/job')]);
      if (!alive) return;
      await refreshStatus();
      await refreshMcp();
      if (!alive) return;
      setScopes(Array.isArray(sc.scopes) ? sc.scopes : []);
      setScopesSupported(sc.supported !== false);
      setJob(jr.job || null);
      // A job started before this page was opened must still stream, or the
      // log looks empty while work is happening.
      if (jr.running) pollJob();
    })();
    return () => {
      alive = false;
      if (timer.current) clearInterval(timer.current);
    };
  }, [refreshStatus, refreshMcp, pollJob]);

  // The backfill projects for the Project key list: read once when the page
  // opens, and again from its Refresh button. A failed read keeps the panel
  // usable with this computer's keys (the reply's ``local``).
  const loadProjects = useCallback(async () => {
    setBf((x) => ({ ...x, list: { ...(x.list || {}), loading: true } }));
    const r = await call('/backfill/projects');
    // Keep the chosen key only if the new list still offers it (the same
    // keys projectPicker shows); otherwise clear it, with its reply and
    // confirm step, so the buttons cannot act on a project the list dropped.
    const offered = new Set([
      ...(Array.isArray(r.projects) ? r.projects : []).map((p) => p.project_key),
      ...((r.ok ? r.unlisted : r.local) || []),
    ]);
    setBf((x) => (!x.project || offered.has(x.project)
      ? { ...x, list: { ...r, loading: false } }
      : { ...x, list: { ...r, loading: false }, project: '', reply: null, confirm: null }));
  }, []);
  useEffect(() => {
    if (bfListed.current) return;
    bfListed.current = true;
    loadProjects();
  }, [loadProjects]);

  const roots = useMemo(() => buildTree(scopes), [scopes]);

  const toggle = (id) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  /** Re-read the scope list — the sanity check this section exists for. */
  const loadScopes = useCallback(async () => {
    const sc = await call('/scopes');
    setScopes(Array.isArray(sc.scopes) ? sc.scopes : []);
    setScopesSupported(sc.supported !== false);
    notify(
      sc.supported === false
        ? 'The context CLI is unavailable, so scopes cannot be listed.'
        : `${(sc.scopes || []).length} scopes reachable in the graph.`,
      sc.supported === false ? 'bad' : 'ok',
    );
  }, [notify]);

  const save = async () => {
    // The backfill model fields go out only when edited. An unchanged one is
    // left as the file has it, so a Save on another card never re-validates
    // (and so never blocks on) a value someone wrote into config.json by hand.
    const body = { ...draft };
    for (const k of CONSTRUER_FIELDS) {
      if (String(body[k] ?? '') === String(config[k] ?? '')) delete body[k];
    }
    const res = await call('/settings', 'PUT', body);
    if (!res.ok) return notify(res.error || 'save failed', 'bad');
    setConfig(res.config || config);
    setDraft(res.config || draft);
    notify('Saved.', 'ok');
    refreshStatus();
  };

  // -- sections -----------------------------------------------------------

  const versionRow = () => {
    const v = version;
    if (!v) return null;
    const good = v.state === 'current' || v.state === 'ahead';
    const dotCls = good ? 'text-ok' : v.state === 'unknown' ? 'text-muted' : 'text-warn';
    const label =
      v.state === 'current' ? `up to date (${v.local})`
        : v.state === 'ahead' ? `ahead of the remote (${v.local})`
          : v.state === 'behind' ? `update available — ${v.detail}`
            : v.state === 'missing' ? v.detail
              : `version unknown — ${v.detail}`;
    // A side branch is a fact worth its own warning tint, whatever the
    // freshness verdict says: a checkout parked off mainline runs code the
    // remote's tip does not describe.
    const sideBranch = !!(v.branch && v.mainline && !v.on_mainline);
    return e('div', { key: 'ver', className: 'flex gap-2 items-baseline py-0.5' },
      e('span', { key: 'd', className: `${dotCls} text-[11px]`,
        title: `local ${v.local || '?'} · remote ${v.remote || '?'}` }, '●'),
      e('span', { key: 'n', className: 'text-[12px] text-text min-w-[190px]' },
        'neptune-memory code'),
      e('span', { key: 'v', className: 'text-[11px] text-muted break-all' }, label),
      v.branch
        ? e('span', {
            key: 'b',
            className: 'text-[9px] shrink-0 border rounded px-1 ' +
              (sideBranch ? 'text-warn border-warn' : 'text-muted border-border'),
            title: sideBranch
              ? `on branch ${v.branch} — not the remote default (${v.mainline})`
              : `on the remote default branch (${v.mainline || v.branch})`,
          }, sideBranch ? `branch: ${v.branch} (not ${v.mainline})` : v.branch)
        : null,
    );
  };

  const statusSection = () => {
    if (!doctor)
      return Panel(
        'Status — checking…',
        e('div', { key: 'l', className: 'text-[12px] text-muted' }, 'Running probes…'),
        [button('Refresh', () => refreshStatus(true), {
          key: 'rf', title: 'Re-run every probe, including the version check against the remote' })],
      );
    return Panel(
      doctor.ok ? 'Status — ready' : 'Status — not ready',
      [versionRow(), ...((doctor.checks || []).length
        ? doctor.checks.map((c, i) =>
            e(
              'div',
              { key: i, className: 'flex gap-2 items-baseline py-0.5' },
              e(
                'span',
                // ok: null is a row that checked nothing (neutral grey).
                { key: 'd', className: c.ok == null ? 'text-muted text-[11px]'
                  : (c.ok ? 'text-ok text-[11px]' : 'text-warn text-[11px]') },
                '●',
              ),
              e('span', { key: 'n', className: 'text-[12px] text-text min-w-[190px]' }, c.name),
              e('span', { key: 'v', className: 'text-[11px] text-muted break-all' }, c.detail || ''),
            ),
          )
        : [e('div', { key: 'none', className: 'text-[12px] text-muted' }, 'No checks reported.')])],
      [
        button(
          'Re-wire',
          async () => {
            const r = await call('/rewire', 'POST');
            notify(
              r.ok
                ? `Re-wired ${(r.hooks || []).length} hooks, MCP ${r.mcp_state === 'opted-out' ? 'kept off non-NeptuneMemory agents' : (r.mcp ? 'registered' : 'failed')}, agent config ${r.agent_config}`
                : r.error || 'rewire failed',
              r.ok ? 'ok' : 'bad',
            );
            refreshStatus();
          },
          { key: 'rw', title: 'Reinstall the turn hooks and the MCP entry, then re-render the agent config' },
        ),
        button('Refresh', () => refreshStatus(true), {
          key: 'rf', title: 'Re-run every probe, including the version check against the remote' }),
      ],
    );
  };

  /**
   * MCP servers — the simplified wiring surface.
   *
   * One global selection: a checked server is wired into every NeptuneMemory
   * agent config, an unchecked one this app wired is removed. No project key
   * and no per-workspace scoping — agent configs are host-global, so a narrower
   * model only ever pretended to scope.
   */
  const mcpSection = () => {
    if (!mcp) return Panel('MCP servers', e('div', { className: 'text-[12px] text-muted' }, 'Loading…'));
    if (mcp.error)
      return Panel('MCP servers', e('div', { className: 'text-[12px] text-danger' }, mcp.error), [
        button('Retry', refreshMcp, { key: 'r', title: 'Re-read the MCP servers' }),
      ]);

    const tiers = mcp.tiers || {};
    const selectedNow = new Set(Array.isArray(mcp.selected) ? mcp.selected : []);
    const dirty =
      mcpDraft.size !== selectedNow.size || [...mcpDraft].some((k) => !selectedNow.has(k));

    const flip = (key) =>
      setMcpDraft((prev) => {
        const next = new Set(prev);
        if (next.has(key)) next.delete(key);
        else next.add(key);
        return next;
      });

    const dot = (ok, titleText) =>
      e('span', {
        className: (ok === false ? 'text-warn' : ok ? 'text-ok' : 'text-muted') + ' text-[11px] shrink-0',
        title: titleText,
        'aria-label': titleText,
      }, '●');

    const builtinRow = (row) =>
      e('div', { key: row.key, className: 'flex gap-2 items-baseline py-1 border-b border-border' },
        dot(row.wired_agents > 0, `wired into ${row.wired_agents} of ${row.target_agents} agent configs`),
        e('span', { key: 'n', className: 'text-[12px] text-text font-mono min-w-[170px]' }, row.key),
        e('span', { key: 'b', className: 'text-[9px] text-accent shrink-0 border border-accent rounded px-1' }, 'built-in'),
        e('span', { key: 'w', className: 'text-[11px] text-muted' },
          `${row.wired_agents}/${row.target_agents} agents — ${row.why}`),
      );

    const target = mcp.target_agents || 0;
    const serverRow = (row) => {
      const steps = (row.human_steps || []).map((s) => s.command).filter(Boolean).join(' · ');
      const state =
        row.resolves === false ? 'not installed on this host'
          : row.auth_ok === false ? 'blocked — see sign-in'
            : row.resolves ? 'installed' : 'unknown';
      // Reality beside intent: the count is read off the agent configs, so a
      // checked row that reads 0/10 is a wiring problem the operator can see,
      // and a 10/10 one settles "did it reach the agents" without a terminal.
      const wiredChip = row.attached || row.wired_agents > 0
        ? e('span', {
            key: 'w',
            className: 'text-[9px] shrink-0 border rounded px-1 ' +
              (row.wired_agents >= target ? 'text-ok border-ok' : 'text-warn border-warn'),
            title: `declared in ${row.wired_agents} of ${target} NeptuneMemory agent configs right now`,
          }, `${row.wired_agents}/${target} agents`)
        : null;
      return e('label', {
        key: row.key,
        className: 'flex gap-2 items-baseline py-1 border-b border-border cursor-pointer',
      },
        e('input', {
          key: 'c',
          type: 'checkbox',
          checked: mcpDraft.has(row.key),
          'aria-label': `Wire ${row.display_name || row.key} into the NeptuneMemory agents`,
          onChange: () => flip(row.key),
        }),
        dot(row.resolves === false || row.auth_ok === false ? false : row.resolves ? true : null, state),
        e('span', { key: 'n', className: 'text-[12px] text-text min-w-[170px]' },
          row.display_name || row.key),
        e('span', { key: 'k', className: 'text-[10px] text-muted font-mono shrink-0' }, row.key),
        wiredChip,
        row.tier === 'detected'
          ? e('span', { key: 't', className: 'text-[9px] text-muted shrink-0 border border-border rounded px-1' },
              `on this host${(row.seen_in || []).length ? ': ' + row.seen_in.join(', ') : ''}`)
          : e('span', { key: 't', className: 'text-[10px] text-muted shrink-0' }, row.category || ''),
        steps
          ? e('span', { key: 's', className: 'text-[10px] text-muted truncate' }, `sign-in: ${steps}`)
          : null,
      );
    };

    const apply = async () => {
      setMcpBusy(true);
      const r = await call('/mcp/servers', 'POST', { select: [...mcpDraft] });
      setMcpBusy(false);
      if (!r.ok) return notify(r.error || 'could not apply the selection', 'bad');
      const reach = Object.entries(r.wired_agents || {})
        .map(([k, n]) => `${k} ${n}/${r.target_agents}`).join(', ');
      const parts = [
        `wired ${(r.wired || []).length} server(s)` + (reach ? ` — ${reach}` : ''),
        'already-open chats keep their old tool set; new sessions get this wiring',
      ];
      if ((r.pruned || []).length) parts.push(`removed ${r.pruned.join(', ')}`);
      if ((r.rejected || []).length)
        parts.push(`rejected ${r.rejected.map((x) => `${x.key} (${x.reason})`).join('; ')}`);
      notify(parts.join(' — '), (r.rejected || []).length ? 'info' : 'ok');
      refreshMcp();
    };

    const body = [];
    (mcp.degraded || []).forEach((d, i) =>
      body.push(e('div', { key: `deg${i}`, className: 'text-[11px] text-warn mb-1.5' }, d)));

    body.push(
      e('div', { key: 'why', className: 'text-[11px] text-muted mb-2' },
        'A checked server is wired into every NeptuneMemory agent config and kept there — a NeptuneMemory update that rewrites the agents is repaired on the next turn. Unchecking removes exactly what this app wired, nothing else. Already-open chats keep the tool set they started with; the wiring reaches every NEW session. “Already on this host” lists every server any agent on this machine declares.'),
    );

    body.push(e('div', { key: 'bi' }, (tiers.builtin || []).map(builtinRow)));
    if ((tiers.catalog || []).length) {
      body.push(e('div', { key: 'ch', className: 'text-[10px] text-muted uppercase tracking-wider mt-2.5 mb-1' }, 'Known servers'));
      body.push(e('div', { key: 'cat' }, tiers.catalog.map(serverRow)));
    }
    if ((tiers.detected || []).length) {
      body.push(e('div', { key: 'dh', className: 'text-[10px] text-muted uppercase tracking-wider mt-2.5 mb-1' }, 'Already on this host'));
      body.push(e('div', { key: 'det' }, tiers.detected.map(serverRow)));
    }

    const blocking = mcp.blocking || [];
    if (blocking.length) {
      body.push(
        e('div', { key: 'blk', className: 'text-[11px] text-warn mt-2' },
          'Blocked until a person runs: ' +
          [...new Set(blocking.map((s) => s.command))].join(' · ')),
      );
    }
    const advisory = mcp.advisory || [];
    if (advisory.length) {
      body.push(
        e('div', { key: 'adv', className: 'text-[10px] text-muted mt-1' },
          'Sign-ins these servers need (whether they are already done is not knowable here): ' +
          [...new Set(advisory.map((s) => s.command))].join(' · ')),
      );
    }

    body.push(
      e('div', { key: 'apply', className: 'flex gap-2 items-center mt-3' },
        button(mcpBusy ? 'Applying…' : 'Apply', apply, {
          primary: true,
          disabled: mcpBusy || !dirty,
          title: 'Wire the checked servers into the NeptuneMemory agent configs',
        }),
        dirty ? e('span', { key: 'd', className: 'text-[10px] text-muted' }, 'unsaved changes') : null,
      ),
    );

    // -- Add custom -------------------------------------------------------
    body.push(
      e('div', { key: 'cust', className: 'mt-3 border-t border-border pt-2' },
        e('button', {
          key: 'toggle',
          type: 'button',
          onClick: () => { setCustomOpen(!customOpen); setCustomResult(null); },
          title: customOpen ? 'Hide the custom server form' : 'Register a server this host does not have yet',
          'aria-expanded': customOpen ? 'true' : 'false',
          className: 'text-[11px] text-muted hover:text-text bg-transparent border-none cursor-pointer p-0',
        }, (customOpen ? '▾ ' : '▸ ') + 'Add a custom server'),
        customOpen ? e('div', { key: 'form', className: 'mt-2' },
          labelled('Name', textField(custom.name, (v) => setCustom({ ...custom, name: v }), 'my-server')),
          labelled('Command (absolute path)', textField(custom.command, (v) => setCustom({ ...custom, command: v }), '/abs/path/to/server')),
          labelled('Arguments (one per line)',
            e('textarea', {
              value: custom.args,
              rows: 2,
              'aria-label': 'Arguments, one per line',
              onChange: (ev) => setCustom({ ...custom, args: ev.target.value }),
              className: 'w-full px-2 py-1.5 text-[12px] rounded border border-border bg-transparent text-text font-mono',
            })),
          labelled('Environment variable NAMES (comma-separated)',
            textField(custom.env_keys, (v) => setCustom({ ...custom, env_keys: v }), 'MY_FLAG, MY_ALIAS'),
            'Names only — a VALUE is refused: KiroCrew copies a server\u2019s env verbatim into a world-readable agent config. A server that needs a secret belongs in KiroCrew\u2019s own MCP settings (Capabilities → MCP Servers → Add custom).'),
          e('div', { key: 'go', className: 'flex gap-2 items-center' },
            button(mcpBusy ? 'Registering…' : 'Register and probe', async () => {
              setMcpBusy(true);
              setCustomResult(null);
              const r = await call('/mcp/servers/custom', 'POST', {
                name: custom.name.trim(),
                command: custom.command.trim(),
                args: custom.args.split('\n').map((s) => s.trim()).filter(Boolean),
                env_keys: custom.env_keys.split(',').map((s) => s.trim()).filter(Boolean),
              });
              setMcpBusy(false);
              setCustomResult(r);
              if (r.ok) {
                setCustom({ name: '', command: '', args: '', env_keys: '' });
                refreshMcp();
              }
            }, { primary: true, disabled: mcpBusy, title: 'Register the server, start it once to list its tools, and wire it' })),
          customResult ? e('div', {
            key: 'res',
            className: 'text-[11px] mt-2 ' + (customResult.ok ? 'text-ok' : 'text-danger'),
          },
            customResult.ok
              ? `Registered and wired into ${customResult.configs} agent config(s). Probe: ${customResult.probe && customResult.probe.started ? `started, ${(customResult.probe.tools || []).length} tool(s)` : `did not start${customResult.probe && customResult.probe.error ? ' — ' + customResult.probe.error : ''}`}. Nothing is auto-approved.`
              : (customResult.rejected || []).length
                ? `${customResult.rejected[0].field}: ${customResult.rejected[0].reason}`
                : customResult.error || 'registration failed') : null,
        ) : null,
      ),
    );

    return Panel('MCP servers', body, [
      button('Refresh', refreshMcp, { key: 'r', title: 'Re-read the servers and the selection' }),
    ]);
  };

  /**
   * Getting started — a folded step-by-step guide, the static paragraphs'
   * replacement.
   *
   * Instrument-panel minimalism: one slide visible at a time, a segmented
   * progress rail that doubles as navigation, and a few focused sentences per
   * step. The SOPs carry the detail; this panel points — at the Maintenance
   * card, the MCP card, and any command an edition adds to the palette (one
   * step each, after the MCP step). Folded by
   * default (choice persisted, slide index reset on every expand);
   * auto-expands once when the config loads with no graph id, because that is
   * the one moment a walkthrough beats a wall of unconfigured settings.
   *
   * A slide body is a list of segments — strings, or {kbd} for an inline
   * keycap — because the palette shortcut belongs in the sentence that says
   * what to press, not decorating the title.
   */
  const KBD = (k) => ({ kbd: k });
  const BASE_SLIDES = [
    {
      title: 'What is NeptuneMemory?',
      body: [
        'Your agents forget everything between sessions. NeptuneMemory gives them a shared, persistent memory graph on Amazon Neptune Analytics — every conversation, decision, and lesson becomes a searchable, linked record. Agents resume multi-day work with full context, discover what a teammate\u2019s agent already decided and why, and reuse proven procedures instead of re-solving the same problem.',
      ],
    },
    {
      title: 'Install the package',
      body: [
        'NeptuneMemory runs from a local checkout with its own launchers. In the Maintenance card below, run Fresh install — it checks out the package, builds its Python venv, and installs the launchers the hooks and jobs call. It\u2019s idempotent, so re-running it is always safe.',
      ],
    },
    {
      title: 'Create a graph, keep credentials fresh',
      body: [
        'No graph yet? Create a Neptune Analytics graph in an AWS account the whole team can access — shared knowledge in a personal account locks the team out the day they\u2019re away. A graph bills while it runs, so check the cost first. Then save the graph id in Settings below and run the credentials job.',
      ],
    },
    {
      title: 'Choose MCP tools & data sources',
      body: [
        'In the MCP servers card below, pick which servers every NeptuneMemory agent gets — including the ones that read your knowledge sources: Slack channels, code reviews, design docs. A source fetched with builtin tools (a gh or bash command) needs no server at all, and anything the catalog doesn\u2019t know can be added as a custom server.',
      ],
    },
    {
      title: 'Bind chats and folders to the project',
      body: [
        'A chat joins a project through the Memory scope chip in the composer: bind it to your project\u2019s scope and its conversations are captured there, with the project\u2019s context injected back into every turn. Apply to folder binds every chat in the folder at once. Choosing none excludes a chat from capture entirely, and Private keeps reading memory while recording nothing — for working through something sensitive.',
      ],
    },
  ];
  // One step per command an edition adds, after the MCP step: what the
  // command's own title, subtitle and argument hint say, and where to run it.
  const commandSlides = (extensions.commands || []).filter((c) => c && c.title).map((c) => ({
    title: c.title,
    body: [
      'Open KiroCrew Commands (', KBD('Ctrl+K'), ' / ', KBD('\u2318K'),
      `) and run \u201c${c.title}\u201d.` + (c.subtitle ? ` ${c.subtitle}.` : '')
        + (c.hint ? ` ${c.hint}` : ''),
    ],
  }));
  const MCP_STEP = BASE_SLIDES.findIndex((sl) => sl.title === 'Choose MCP tools & data sources') + 1;
  const GUIDE_SLIDES = [
    ...BASE_SLIDES.slice(0, MCP_STEP),
    ...commandSlides,
    ...BASE_SLIDES.slice(MCP_STEP),
  ];

  const guideRail = () =>
    e(
      'div',
      { key: 'rail', className: 'flex items-center gap-1' },
      GUIDE_SLIDES.map((s, i) =>
        e('button', {
          key: i,
          onClick: () => setGuideSlide(i),
          title: `Step ${i + 1}: ${s.title}`,
          'aria-label': `Step ${i + 1}: ${s.title}`,
          'aria-current': i === guideSlide ? 'step' : undefined,
          className:
            'h-1.5 flex-1 rounded-full transition-colors ' +
            (i < guideSlide ? 'bg-accent opacity-40'
              : i === guideSlide ? 'bg-accent'
              : 'border border-border'),
        }),
      ),
    );

  const guideBody = (segs) =>
    segs.map((seg, i) =>
      typeof seg === 'string'
        ? e('span', { key: i }, seg)
        : e('kbd', {
            key: i,
            className: 'px-1 py-0.5 text-[10px] rounded border border-border text-text font-mono',
          }, seg.kbd));

  const guideSection = () => {
    const slide = GUIDE_SLIDES[guideSlide];
    const head = e(
      'button',
      {
        key: 'h',
        onClick: () => {
          if (!guideOpen) setGuideSlide(0);
          setGuide(!guideOpen);
        },
        title: guideOpen ? 'Fold the guide' : 'Expand the guide',
        'aria-label': guideOpen ? 'Fold the getting started guide' : 'Expand the getting started guide',
        'aria-expanded': guideOpen ? 'true' : 'false',
        className: 'w-full flex items-baseline gap-2 text-left bg-transparent border-0 p-0 cursor-pointer',
      },
      e('span', { key: 'c', className: 'text-[11px] text-muted' }, guideOpen ? '\u25be' : '\u25b8'),
      e(CardTitle, { key: 't', className: 'mb-0' }, 'Getting started'),
      e('span', { key: 'n', className: 'text-[11px] text-muted' }, `${GUIDE_SLIDES.length} steps`),
      e('div', { key: 'sp', className: 'flex-1' }),
    );
    const body = !guideOpen
      ? null
      : e(
          'div',
          { key: 'b', className: 'mt-3' },
          e('style', { key: 'kf' },
            '@keyframes nmGuideIn { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: none; } }'),
          guideRail(),
          e(
            'div',
            { key: `s${guideSlide}`, className: 'mt-3 min-h-[64px]', style: { animation: 'nmGuideIn 150ms ease-out' } },
            e(
              'div',
              { key: 'tt', className: 'flex items-baseline gap-2 mb-1' },
              e('span', { key: 'no', className: 'text-[18px] leading-none text-muted opacity-50 font-mono' },
                String(guideSlide + 1).padStart(2, '0')),
              e('span', { key: 'ti', className: 'text-[13px] font-medium text-text' }, slide.title),
            ),
            e('p', { key: 'bd', className: 'text-[12px] text-text leading-relaxed mb-0' }, guideBody(slide.body)),
          ),
          e(
            'div',
            { key: 'nav', className: 'flex items-center gap-2 mt-2' },
            button('\u2190', () => setGuideSlide(Math.max(0, guideSlide - 1)), {
              key: 'prev', title: 'Previous step', disabled: guideSlide === 0 }),
            e('span', { key: 'ct', className: 'text-[11px] text-muted' },
              `${guideSlide + 1} / ${GUIDE_SLIDES.length}`),
            button('\u2192', () => setGuideSlide(Math.min(GUIDE_SLIDES.length - 1, guideSlide + 1)), {
              key: 'next', title: 'Next step', disabled: guideSlide === GUIDE_SLIDES.length - 1 }),
          ),
        );
    return e(Card, { className: 'mb-4' }, head, body);
  };

  /**
   * Read-only scope tree.
   *
   * Deliberately not a picker: binding lives on the composer's Memory scope
   * chip, where the session it applies to is unambiguous. This section exists
   * to answer one question — "are we actually talking to the graph?" — so it
   * shows the hierarchy the graph returned and marks what is currently in
   * effect, and nothing here mutates anything.
   */
  const scopeSection = () => {
    const { tree, matches } = filterTree(roots, filter);
    const effExpanded = filter.trim() ? branchIds(tree) : expanded;
    const rows = flatten(tree, effExpanded);
    // No default scope exists, so "in effect" means "bound by some chat or
    // folder". Marking those is the sanity signal; the page cannot change them.
    // "In use" = bound by some chat or folder. NO_SCOPE ("none") is an explicit
    // opt-out, not a scope, so it must not mark anything as in use.
    const boundIds = new Set(
      [
        ...Object.values(bindings.folders || {}),
        ...Object.values(bindings.sessions || {}),
      ].filter(v => v && v !== 'none'),
    );

    const body = [];
    if (!scopesSupported) {
      body.push(
        e('div', { key: 'w', className: 'text-[12px] text-warn mb-2' },
          'The neptune-memory-context CLI is not available, so scopes cannot be listed.'),
      );
    } else if (!scopes.length) {
      body.push(
        e('div', { key: 'n', className: 'text-[12px] text-muted mb-2' },
          'No scopes returned by the graph. Check the graph ID and AWS profile below, then Refresh.'),
      );
    } else {
      body.push(
        e('div', { key: 'why', className: 'text-[10px] text-muted mb-2' },
          'Read-only \u2014 the hierarchy as the graph returned it. Scopes marked \u201cin use\u201d are bound by a chat or a folder; set them from the Memory scope chip in the composer. There is no default scope.'),
      );
      body.push(e('div', { key: 'f' }, textField(filter, setFilter, 'Filter scopes\u2026')));
      body.push(
        e('div', {
          key: 'tree',
          role: 'group',
          'aria-label': 'Scopes in the graph (read-only)',
          className: 'mt-2.5 border border-border rounded overflow-hidden max-h-[320px] overflow-y-auto',
        }, rows.length ? rows.map((r) => {
          const sc = r.scope;
          const active = boundIds.has(sc.id);
          const contextOnly = !!filter.trim() && !matches.has(sc.id);
          return e('div', {
            key: sc.id,
            'aria-current': active ? 'true' : undefined,
            className: 'flex items-center gap-1 border-b border-border ' + (active ? 'bg-accent-subtle' : ''),
            style: { paddingLeft: `${6 + r.depth * 16}px` },
          },
            r.childCount
              ? e('button', {
                  key: 'tw',
                  onClick: () => toggle(sc.id),
                  title: r.expanded ? `Collapse ${sc.name}` : `Expand ${sc.name} (${r.childCount})`,
                  'aria-label': r.expanded ? `Collapse ${sc.name}` : `Expand ${sc.name}`,
                  className: 'shrink-0 w-4 text-[10px] text-muted hover:text-text bg-transparent border-none cursor-pointer p-0',
                }, r.expanded ? '\u25be' : '\u25b8')
              : e('span', { key: 'tw', className: 'shrink-0 w-4' }),
            e('span', { key: 'n', className: 'text-[12px] py-1.5 truncate flex-1 ' + (active ? 'text-accent' : contextOnly ? 'text-muted' : 'text-text') }, sc.name),
            active ? e('span', { key: 'e', className: 'text-[9px] text-accent shrink-0' }, 'in use') : null,
            r.childCount && !r.expanded
              ? e('span', { key: 'c', className: 'text-[9px] text-muted shrink-0' }, String(r.childCount))
              : null,
            sc.kind ? e('span', { key: 'k', className: 'text-[10px] text-muted shrink-0' }, sc.kind) : null,
            e('span', { key: 'id', className: 'text-[10px] text-muted font-mono shrink-0 pr-2' }, sc.id),
          );
        }) : e('div', { className: 'p-2.5 text-[12px] text-muted' }, 'No scopes match the filter.')),
      );
      const filtering = !!filter.trim();
      const countText = [
        `${rows.length} shown`,
        filtering ? `${countNodes(tree)} match` : null,
        `${scopes.length} in the graph`,
      ].filter(Boolean).join(' \u00b7 ');
      body.push(
        e('div', { key: 'cnt', className: 'flex items-center gap-2 mt-1.5' },
          e('span', { className: 'text-[10px] text-muted flex-1' }, countText),
          e('button', {
            onClick: () => setExpanded((prev) => (prev.size ? new Set() : branchIds(roots))),
            disabled: filtering,
            title: filtering
              ? 'Every branch is open while a filter is active'
              : expanded.size ? 'Collapse every branch' : 'Expand every branch',
            'aria-label': expanded.size ? 'Collapse all' : 'Expand all',
            className: 'text-[10px] text-muted hover:text-text bg-transparent border-none cursor-pointer p-0 disabled:opacity-50',
          }, expanded.size ? 'collapse all' : 'expand all')),
      );
    }
    return Panel(
      scopes.length ? `Scopes \u2014 ${scopes.length} reachable` : 'Scopes',
      body,
      [button('Refresh', loadScopes, { key: 'r', title: 'Re-read the scope list from the graph' })],
    );
  };

  const configSection = () =>
    Panel('Graph connection', [
      e('div', { key: 'g' }, labelled('Neptune graph ID',
        textField(draft.graph_id, (v) => setDraft({ ...draft, graph_id: v }), 'g-abc123xyz'))),
      e('div', { key: 'p' }, labelled('AWS profile',
        textField(draft.aws_profile, (v) => setDraft({ ...draft, aws_profile: v }), 'my-profile'),
        'Required. Session credentials in the environment are scrubbed from agent subprocesses in every sandbox mode, so the graph client must resolve a profile.')),
      e('div', { key: 'r' }, labelled('AWS region',
        textField(draft.aws_region, (v) => setDraft({ ...draft, aws_region: v }), 'us-east-1'),
        "The graph's own region. Exported as NEPTUNE_GRAPH_REGION and AWS_REGION, never as AWS_DEFAULT_REGION. Empty means none chosen: us-east-1.")),
      ...(regionNote
        ? [e('div', { key: 'rw', role: 'status', className: 'text-[11px] text-warn mb-2' }, regionNote)]
        : []),
      e('div', { key: 's' }, labelled('Episode storage',
        e('select', {
          value: draft.episode_storage || 'both',
          'aria-label': 'Episode storage',
          onChange: (ev) => setDraft({ ...draft, episode_storage: ev.target.value }),
          className: 'px-2 py-1.5 text-[12px] rounded border border-border bg-transparent text-text',
        }, ['both', 'local', 'graph'].map((v) => e('option', { key: v, value: v }, v))),
        'local writes JSONL only; graph writes the shared tier only; both writes JSONL first, then the graph.')),
      e('label', { key: 'ce', className: 'flex items-center gap-2 text-[12px] text-text mb-2 cursor-pointer' },
        e('input', { type: 'checkbox', checked: draft.capture_enabled !== false,
          'aria-label': 'Capture turns as episodes',
          onChange: (ev) => setDraft({ ...draft, capture_enabled: ev.target.checked }) }),
        'Capture turns as episodes'),
      e('label', { key: 'cta', className: 'flex items-center gap-2 text-[12px] text-text mb-1 cursor-pointer' },
        e('input', { type: 'checkbox', checked: draft.capture_tool_actions === true,
          'aria-label': 'Capture tool calls as ToolActions',
          onChange: (ev) => setDraft({ ...draft, capture_tool_actions: ev.target.checked }) }),
        'Capture tool calls as ToolActions'),
      e('div', { key: 'ctah', className: 'text-[11px] text-muted mb-2 ml-6' },
        'Off by default. KiroCrew does not yet send the tool name, input or call id, so records are mostly the tool title and its output.'),
      e('label', { key: 'ie', className: 'flex items-center gap-2 text-[12px] text-text mb-3 cursor-pointer' },
        e('input', { type: 'checkbox', checked: draft.inject_enabled !== false,
          'aria-label': 'Inject scope constraints into prompts',
          onChange: (ev) => setDraft({ ...draft, inject_enabled: ev.target.checked }) }),
        'Inject scope constraints into prompts'),
      e('label', { key: 'nmo', className: 'flex items-center gap-2 text-[12px] text-text mb-1 cursor-pointer' },
        e('input', { type: 'checkbox', checked: draft.nm_agents_only === true,
          'aria-label': 'NeptuneMemory agents only',
          onChange: (ev) => setDraft({ ...draft, nm_agents_only: ev.target.checked }) }),
        'NeptuneMemory agents only'),
      e('div', { key: 'nmoh', className: 'text-[11px] text-muted mb-3 ml-6' },
        'Opt the other agents out: agents not named NeptuneMemory* get no neptune-memory MCP server, no context injection and no capture. Running sessions keep their tools until restarted.'),
      e('div', { key: 'sv' }, button('Save', save, { primary: true, title: 'Persist the graph connection settings' })),
    ]);

  const maintenanceSection = () => {
    const isRunning = !!(job && job.status === 'running');
    // Same rule as nmcore.admin.validate: the account and role are required
    // only by an edition that vends credentials; a companion that did not
    // load refuses every job (fail closed), so say why.
    const vends = !!(tooling && tooling.vends_credentials);
    const gate = tooling && tooling.error
      ? `The app's edition companion did not load, so no maintenance job can run: ${tooling.error}`
      : !config.aws_profile
        ? 'Set an AWS profile above before running a maintenance job.'
        : vends && !/^\d{12}$/.test(String(config.account_id || ''))
          ? 'Set a 12-digit AWS account ID to enable the maintenance jobs.'
          : vends && !config.iam_role
            ? 'Set an IAM role to enable the maintenance jobs.'
            : '';

    const body = [];
    if (gate) body.push(e('div', { key: 'g', className: 'text-[12px] text-warn mb-2.5' }, gate));

    body.push(e('div', { key: 'a' }, labelled('AWS account ID',
      textField(draft.account_id, (v) => setDraft({ ...draft, account_id: v }), '123456789012'),
      'The AWS account that owns the graph. Twelve digits.')));
    body.push(e('div', { key: 'r' }, labelled('IAM role',
      textField(draft.iam_role, (v) => setDraft({ ...draft, iam_role: v }), 'Admin'))));
    // Only an edition with provider choices shows the select (host tooling
    // "providers"); the public tree has no provider setting.
    const providers = (tooling && tooling.providers) || [];
    if (providers.length) {
      const dflt = tooling.default_provider ? `default (${tooling.default_provider})` : 'default';
      body.push(e('div', { key: 'p' }, labelled('Federation provider',
        e('select', {
          value: draft.aws_provider || '',
          'aria-label': 'Federation provider',
          onChange: (ev) => setDraft({ ...draft, aws_provider: ev.target.value }),
          className: 'px-2 py-1.5 text-[12px] rounded border border-border bg-transparent text-text',
        }, [['', dflt], ...providers.map((p) => [p.value, p.label || p.value])]
          .map(([v, l]) => e('option', { key: v || 'default', value: v }, l))),
        uiText(tooling, 'ui_provider_help') || providers.map((p) => p.help).filter(Boolean).join(' '))));
    }
    body.push(e('div', { key: 'i' }, labelled('Installation path',
      textField(draft.install_path, (v) => setDraft({ ...draft, install_path: v }), '~/KiroCrew_NeptuneMemory'),
      `Leave blank for the default (~/KiroCrew_NeptuneMemory). ${uiText(tooling, 'ui_install_path_help') || 'A NeptuneMemory checkout (a git clone).'} Enabling the app lands the checkout here automatically when none exists; Fresh install recreates it.`)));
    body.push(e('div', { key: 'sv', className: 'mb-3' },
      button('Save', save, { primary: true, title: 'Persist the maintenance settings' })));

    if (pendingJob) {
      const spec = JOBS[pendingJob];
      body.push(
        e('div', {
          key: 'confirm',
          role: 'alert',
          'aria-label': `Confirm ${spec.label}`,
          className: 'border border-warn rounded p-3 mb-3',
        },
          e('div', { key: 'h', className: 'text-[12px] font-medium mb-1.5 text-text' }, `${spec.label} will:`),
          e('ul', { key: 'l', className: 'ml-4 mb-2 text-[11.5px] text-text list-disc' },
            spec.lines(config, tooling).map((l, i) => e('li', { key: i, className: 'mb-0.5' }, l))),
          e('div', { key: 'b', className: 'flex gap-2' },
            button('Confirm', async () => {
              const mode = pendingJob;
              setPendingJob('');
              const r = await call('/job', 'POST', { mode });
              if (!r.ok) return notify(r.error || 'could not start the job', 'bad');
              notify(`Started ${mode}.`, 'ok');
              pollJob();
            }, { primary: true, title: `Run ${spec.label} now` }),
            button('Cancel', () => setPendingJob(''), { title: 'Do nothing' }))),
      );
    }

    const buttons = Object.keys(JOBS).map((mode) =>
      button(JOBS[mode].label, () => setPendingJob(mode), {
        key: mode, title: JOBS[mode].title(tooling), disabled: isRunning || !!gate,
      }));
    if (isRunning) {
      buttons.push(button('Cancel job', async () => {
        await call('/job/cancel', 'POST');
        notify('Cancellation requested — it takes effect at the next step boundary.', 'info');
      }, { key: 'x', title: 'Stop after the current step finishes' }));
    }
    body.push(e('div', { key: 'btns', className: 'flex gap-2 flex-wrap mb-2.5' }, buttons));

    if (job) {
      const cls = job.status === 'done' ? 'text-ok'
        : job.status === 'running' ? 'text-accent'
          : job.status === 'cancelled' ? 'text-warn' : 'text-danger';
      body.push(e('div', { key: 'st', className: `text-[11px] mb-1.5 ${cls}` },
        `${job.mode} — ${job.status}${job.step && job.status === 'running' ? ` · ${job.step}` : ''}`));
      body.push(e('pre', {
        key: 'log',
        'aria-label': 'Maintenance job log',
        'aria-live': 'polite',
        className: 'm-0 max-h-[220px] overflow-auto text-[11px] text-muted whitespace-pre-wrap font-mono border border-border rounded p-2',
      }, (job.lines || []).join('\n')));
    }
    return Panel('Maintenance', body);
  };

  // Backfill: the page's buttons run the backend routes; the reply is plain
  // text in a <pre> (React escapes it), never rendered as markup.
  const backfill = async (path, method, extra) => {
    setBf((x) => ({ ...x, busy: true, confirm: null }));
    const body = { project: bf.project.trim(), ...(extra || {}) };
    const r = method === 'GET'
      ? await call(`${path}?project=${encodeURIComponent(body.project)}`)
      : await call(path, 'POST', body);
    setBf((x) => ({ ...x, busy: false, reply: r }));
  };
  // Retry runs only after its confirm step, for a source status offered it
  // for (the reply's ``retry``); the backend checks that again before it runs
  // ``settle --retry``, then shows status again.
  const confirmRetry = () => (bf.confirm
    ? backfill('/backfill/settle-retry', 'POST', { source: bf.confirm.source }) : undefined);
  const projectPicker = () => {
    const list = bf.list;
    const rows = list && Array.isArray(list.projects) ? list.projects : [];
    const others = list ? ((list.ok ? list.unlisted : list.local) || []) : [];
    const opt = (key, text) => e('option', { key, value: key }, text);
    const groups = BACKFILL_GROUPS.map(([g, label]) => {
      const mine = rows.filter((p) => p.group === g);
      return mine.length ? e('optgroup', { key: g, label }, mine.map((p) => opt(p.project_key,
        `${p.project_key} \u2014 run ${p.run_key || '?'}, ${p.group}${p.reason ? `: ${p.reason}` : ''}`))) : null;
    }).filter(Boolean);
    if (others.length) {
      groups.push(e('optgroup', { key: 'other', label: list.ok ? 'No run found' : 'On this computer (state not read)' },
        others.map((k) => opt(k, k))));
    }
    const loading = !list || list.loading;
    const none = !loading && !rows.length && !others.length;
    const hint = loading ? 'Reading the backfill projects\u2026'
      : list.ok === false ? (list.error || 'The project list could not be read.')
        : none ? 'No backfill project on this computer yet. Bootstrap one with Ctrl+K first.'
          : 'Each project shows its newest run and whether it is in progress, needs attention or completed.'
            + (list.truncated ? ' The list was cut at its read limit, so some projects or steps were not read.' : '');
    return labelled('Project key', e('div', { className: 'flex gap-2 items-center' },
      e('select', {
        key: 'sel',
        value: bf.project,
        'aria-label': 'Project key',
        disabled: none,
        onChange: (ev) => setBf((x) => ({ ...x, project: ev.target.value, reply: null, confirm: null })),
        className: 'flex-1 px-2 py-1.5 text-[12px] rounded border border-border bg-transparent text-text',
      }, opt('', none ? 'No backfill projects' : 'Choose a project'), ...groups),
      button('Refresh list', loadProjects, { key: 'pl', disabled: bf.busy || (list && list.loading),
        title: 'Read the backfill projects and their newest runs again' })), hint);
  };
  const confirmBox = () => {
    const c = bf.confirm;
    if (!c) return null;
    return e('div', {
      key: 'confirm', role: 'alertdialog', 'aria-label': `Confirm retry of ${c.source}`,
      className: 'mb-2.5 px-2.5 py-2 text-[12px] rounded border border-warn text-text',
    },
    e('div', { key: 'q', className: 'font-medium mb-1' }, `Retry ${c.source}?`),
    c.item ? e('div', { key: 'i' }, `Held item: ${c.item}`) : null,
    e('div', { key: 'w' }, `Why it stopped: ${c.reason || 'not given'}`),
    c.outcome ? e('div', { key: 'o', className: 'text-muted' }, `The step is ${c.status || 'stopped'}: ${c.outcome}`) : null,
    e('div', { key: 'x', className: 'text-warn mt-1' }, RETRY_WARNING),
    e('div', { key: 'b', className: 'flex gap-2 mt-2' },
      button('Confirm retry', confirmRetry, { key: 'y', disabled: bf.busy,
        title: `Run settle --retry for ${c.source}, then show the status again` }),
      button('Cancel', () => setBf((x) => ({ ...x, confirm: null })), { key: 'n', title: 'Do not retry' })));
  };
  const modelSection = () => {
    const set = (k) => (v) => setDraft({ ...draft, [k]: v });
    const body = [];
    if (!config.construer_model_id || !config.construer_account) {
      body.push(e('div', { key: 'g', className: 'text-[12px] text-warn mb-2.5' },
        'Set a model id and an account: until both are set, every backfill on this computer stops before reading anything.'));
    }
    body.push(e('div', { key: 'm' }, labelled('Model id',
      textField(draft.construer_model_id, set('construer_model_id'),
        'us.anthropic.claude-sonnet-4-5-20250929-v1:0', 'Backfill model id'),
      'A US regional inference profile id (us.<vendor>.<model>) on Amazon Bedrock. A bare model id or a global. profile is refused.')));
    body.push(e('div', { key: 'a' }, labelled('Bedrock account',
      textField(draft.construer_account, set('construer_account'), '123456789012',
        'Backfill Bedrock account'),
      'The 12-digit account Bedrock is approved in. It must be the account the worker signs in to.')));
    body.push(e('div', { key: 'r' }, labelled('Bedrock region',
      textField(draft.construer_region, set('construer_region'), 'us-west-2',
        'Backfill Bedrock region'),
      'A US region. Leave it empty to use the AWS region of the graph connection when that is a US region, else us-west-2.')));
    body.push(e('div', { key: 'c' }, labelled('Model calls at once',
      textField(draft.construal_concurrency, set('construal_concurrency'), '1',
        'Backfill model calls at once'),
      'Model calls one backfill task makes at the same time, 1 to 4. Leave it empty for 1.')));
    body.push(e('div', { key: 'sv' },
      button('Save', save, { primary: true, title: 'Persist the backfill language model settings' })));
    return Panel('Backfill language model', body);
  };

  const backfillSection = () => {
    const r = bf.reply;
    const off = bf.busy || !bf.project.trim();
    const buttons = [
      button('Status', () => backfill('/backfill/status', 'GET'), { key: 's', disabled: off }),
      button('Why is my backfill stuck?', () => backfill('/backfill/diagnose', 'POST'),
        { key: 'd', disabled: off, title: 'Diagnose: restarts the background worker if it is the cause' }),
      button('Start', () => backfill('/backfill/start', 'POST'),
        { key: 'g', disabled: off, title: 'Start the background worker so a queued backfill runs' }),
      // One Retry per source status offered it for (a stop whose fix is a
      // retry); never for a torn node, a sign-in, or a running, done or
      // stopped-by-hand source.
      ...((r && r.retry) || []).map((o) => button(`Retry ${o.source}`,
        () => setBf((x) => ({ ...x, confirm: o })), { key: `r-${o.source}`, disabled: off,
          title: `Start the stopped steps of ${o.source} again; asks first` })),
    ];
    // The run's steps with their state and outcome (status's stderr, without
    // ids): why a step is blocked, which the owner lines only summarise.
    const steps = r && (r.tasks || []).length ? ['Steps of the run:', ...r.tasks.map((t) => `  ${t}`)] : [];
    const retried = r && r.retried
      ? [`Retry ${r.retried.source}: ${r.retried.line || r.retried.error || 'no answer'}`] : [];
    const text = r ? [...retried, ...(r.lines || []), r.output || '', ...steps, r.ok === false ? (r.error || '') : '']
      .filter(Boolean).join('\n') : '';
    return Panel('Backfill', [
      e('div', { key: 'pick' }, projectPicker()),
      e('div', { key: 'btns', className: 'flex gap-2 flex-wrap mb-2.5' }, buttons),
      confirmBox(),
      r ? e('pre', {
        key: 'out', 'aria-label': 'Backfill output', 'aria-live': 'polite',
        className: 'm-0 max-h-[220px] overflow-auto text-[11px] text-muted whitespace-pre-wrap font-mono border border-border rounded p-2',
      }, text) : null,
    ]);
  };

  const logSection = () =>
    Panel('Activity log',
      e('pre', {
        'aria-label': 'NeptuneMemory app log',
        'aria-live': 'polite',
        className: 'm-0 max-h-[190px] overflow-auto text-[11px] text-muted whitespace-pre-wrap font-mono',
      }, appLog || 'Load the log to see hook activity and failures.'),
      [button('Load', async () => {
        const r = await call('/log?lines=80');
        setAppLog((r.lines || []).join('\n') || 'Log is empty — no turn has fired a hook yet.');
      }, { key: 'ld', title: 'Tail the app log' })]);

  // -- render -------------------------------------------------------------

  const header =
    PageHeader === 'div'
      ? e('div', { className: 'mb-4' },
          e('h2', { className: 'text-[18px] font-medium text-text' }, 'NeptuneMemory'),
          e('p', { className: 'text-[12px] text-muted' }, 'Shared, graph-backed team memory.'))
      : e(PageHeader, {
          title: 'NeptuneMemory',
          subtitle: 'Shared, graph-backed team memory. Local memory layers are unaffected — this adds the cross-instance tier.',
        });

  return e(
    'div',
    { className: 'flex-1 min-h-0 flex flex-col' },
    header,
    e('div', { className: 'px-6 pb-8 overflow-y-auto flex-1 min-h-0' },
      notice
        ? e('div', {
            key: 'notice',
            role: notice.kind === 'bad' ? 'alert' : 'status',
            className: 'mb-3 px-2.5 py-2 text-[12px] rounded border ' +
              (notice.kind === 'bad' ? 'border-danger text-danger'
                : notice.kind === 'ok' ? 'border-ok text-ok' : 'border-border text-muted'),
          }, notice.text)
        : null,
      statusSection(),
      guideSection(),
      mcpSection(),
      scopeSection(),
      configSection(),
      maintenanceSection(),
      modelSection(),
      backfillSection(),
      logSection()),
  );
}
