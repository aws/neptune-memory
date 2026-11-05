// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * NeptuneMemory — session-bar control.
 *
 * The compact counterpart of the full Neptune Memory page: it answers the one
 * question that belongs in the composer — "which memory scope is *this* chat
 * writing to?" — and lets you change it without leaving the conversation.
 *
 * Contributed through `contributes.sessionControls[]` in app.json and loaded by
 * KiroCrew's `SessionControlHost`, which hands it the active session's identity
 * as `props.session`. That identity is the whole reason this slot exists: an
 * app cannot discover the active session key from its own page.
 *
 * Same no-build-step contract as the page: bare specifiers resolve through the
 * dashboard's import map, so this shares the host's single React instance and
 * uses `createElement` rather than JSX.
 *
 * @module neptune-memory/session-control
 */

import { createElement as e, useCallback, useEffect, useMemo, useState } from 'react';
import { ancestorsOf, branchIds, buildTree, countNodes, filterTree, flatten } from './scope-tree.mjs';

const API = '/api/apps/neptune-memory';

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

/**
 * Human sentence for how the effective scope was decided.
 *
 * "unbound" is a real, intended state — there is no default scope, so an
 * unbound chat captures nothing rather than filing somewhere arbitrary. An
 * explicit opt-out is worded differently from never having chosen: one is a
 * decision to confirm back, the other is an invitation to make one.
 */
function sourceLabel(source, detail) {
  switch (source) {
    case 'session':
      return 'set for this chat only';
    case 'folder':
      return `from folder ${detail}`;
    case 'session-none':
      return 'memory is off for this chat';
    case 'folder-none':
      return `memory is off for folder ${detail}`;
    default:
      return 'no scope — this chat is not captured';
  }
}

/**
 * @param {{ session: { sessionKey: string, folderId: string, folderName: string, cwd: string, agent: string, model: string, workspace: string }, onClose: function }} props
 */
export default function MemoryScopeControl({ session, onClose }) {
  const [resolved, setResolved] = useState(null);
  const [scopes, setScopes] = useState([]);
  const [filter, setFilter] = useState('');
  const [busy, setBusy] = useState(false);
  const [expanded, setExpanded] = useState(() => new Set());
  const [applied, setApplied] = useState('');
  const [error, setError] = useState('');
  const sessionKey = (session && session.sessionKey) || '';
  // A KiroCrew folder is a dashboard grouping with its own id, NOT a directory:
  // every chat in an instance can share one working directory, so a directory
  // cannot tell two folders apart.
  const hostFolderId = (session && session.folderId) || '';
  const hostFolderName = (session && session.folderName) || '';

  const load = useCallback(async () => {
    // Send our directory with the very first resolve. A chat that has never
    // been bound has no recorded directory — and KiroCrew only writes one once
    // the chat runs a turn — so without this hint a folder binding would read
    // as "unbound" in a brand-new chat.
    const q = sessionKey
      ? `?session_key=${encodeURIComponent(sessionKey)}` +
        (hostFolderId ? `&folder_id=${encodeURIComponent(hostFolderId)}` : '') +
        (hostFolderId && hostFolderName
          ? `&folder_name=${encodeURIComponent(hostFolderName)}`
          : '')
      : '';
    const [r, sc] = await Promise.all([call('/resolve' + q), call('/scopes')]);
    if (r.ok) setResolved(r);
    else setError(r.error || 'could not resolve the scope');
    setScopes(Array.isArray(sc.scopes) ? sc.scopes : []);
  }, [sessionKey, hostFolderId, hostFolderName]);

  useEffect(() => {
    load();
  }, [load]);

  const bind = async (scopeId) => {
    if (!sessionKey) {
      setError('This chat has no session key yet — send a message first.');
      return;
    }
    setBusy(true);
    setError('');
    setApplied('');
    const res = await call('/bindings', 'PUT', {
      target: 'session',
      id: sessionKey,
      scope_id: scopeId,
      // Tell the server our folder while we know it: KiroCrew's session map has
      // no entry until this chat runs a turn, and a hook payload never carries
      // folder identity at all.
      folder_id: hostFolderId || undefined,
      folder_name: hostFolderName || undefined,
    });
    setBusy(false);
    if (!res.ok) {
      setError(res.error || 'bind failed');
      return;
    }
    await load();
  };

  const source = (resolved && resolved.source) || '';
  const hasOwnBinding = source === 'session' || source === 'session-none';
  const isOff = source === 'session-none' || source === 'folder-none';
  const isPrivate = !!(resolved && resolved.private);
  const folderPrivate = !!(resolved && resolved.folder_private);
  // Prefer what the SERVER recorded over what the host passed: a stale client
  // must not be able to bind another folder.
  const folderId = (resolved && resolved.folder_id) || hostFolderId || '';
  const folderName =
    (resolved && resolved.folder_name) || hostFolderName || folderId || '';

  const unbind = async (mode) => {
    setBusy(true);
    setError('');
    setApplied('');
    const res = await call('/bindings/unbind', 'POST', { session_key: sessionKey, mode });
    setBusy(false);
    if (!res.ok) setError(res.error || 'could not change this chat');
    await load();
  };

  const togglePrivate = async () => {
    setBusy(true);
    setError('');
    setApplied('');
    const res = await call('/bindings/private', 'POST', {
      session_key: sessionKey,
      private: !isPrivate,
    });
    setBusy(false);
    if (!res.ok) setError(res.error || 'could not change private mode');
    await load();
  };

  const applyToFolder = async () => {
    setBusy(true);
    setError('');
    setApplied('');
    const res = await call('/bindings/apply-to-folder', 'POST', {
      session_key: sessionKey,
      folder_id: folderId,
      folder_name: folderName,
    });
    setBusy(false);
    if (!res.ok) {
      setError(res.error || 'could not apply to the folder');
      return;
    }
    // Report how many chats actually changed: "applied" with nothing switched
    // would be the same false success the old build reported.
    const n = typeof res.switched === 'number' ? res.switched : 0;
    const what = res.unbound ? 'memory is off' : 'this scope applies';
    setApplied(
      `${res.folder_name || folderName} \u2014 ${what} for ${
        n <= 1 ? 'this chat' : `${n} chats`
      } in the folder`,
    );
    await load();
  };

  const roots = useMemo(() => buildTree(scopes), [scopes]);
  const { tree, matches } = useMemo(() => filterTree(roots, filter), [roots, filter]);

  // Reveal the scope currently in effect without expanding its own children:
  // the point is to show where it sits, not to open it.
  useEffect(() => {
    if (!resolved || !resolved.scope_id || !roots.length) return;
    const anc = ancestorsOf(roots, resolved.scope_id);
    if (anc.size) setExpanded((prev) => new Set([...prev, ...anc]));
  }, [roots, resolved]);

  // While filtering, every surviving branch is opened: a match hidden inside a
  // collapsed ancestor reads as "no results".
  const effectiveExpanded = useMemo(
    () => (filter.trim() ? branchIds(tree) : expanded),
    [filter, tree, expanded],
  );
  const rows = useMemo(() => flatten(tree, effectiveExpanded), [tree, effectiveExpanded]);

  const toggle = (id) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  return e(
    'div',
    { className: 'p-3' },

    // -- header -----------------------------------------------------------
    e(
      'div',
      { className: 'mb-2' },
      e('div', { className: 'text-[12px] text-text font-medium' }, 'Memory scope'),
      e(
        'div',
        { className: 'text-[10px] text-muted truncate', title: sessionKey || undefined },
        sessionKey || 'no session yet',
      ),
    ),

    // -- what is in effect right now ---------------------------------------
    e(
      'div',
      { className: 'mb-2 pb-2 border-b border-border' },
      resolved
        ? e(
            'div',
            null,
            e(
              'div',
              {
                className: resolved.scope_id
                  ? 'text-[12px] text-text font-mono break-all'
                  : 'text-[12px] text-warn',
              },
              resolved.scope_id || 'unbound',
            ),
            e(
              'div',
              { className: 'text-[10px] text-muted' },
              sourceLabel(resolved.source, resolved.detail),
            ),
          )
        : e('div', { className: 'text-[11px] text-muted' }, 'Resolving…'),
    ),

    error
      ? e('div', { role: 'alert', className: 'text-[11px] text-danger mb-2 break-words' }, error)
      : null,

    // -- pick a scope for THIS session -------------------------------------
    e('input', {
      type: 'text',
      value: filter,
      placeholder: 'Filter scopes…',
      'aria-label': 'Filter scopes',
      onChange: (ev) => setFilter(ev.target.value),
      className:
        'w-full mb-2 px-2 py-1 text-[11px] rounded border border-border bg-transparent text-text',
    }),

    scopes.length === 0
      ? e(
          'div',
          { className: 'text-[11px] text-muted mb-2' },
          'No scopes available. Check the graph settings on the Neptune Memory page.',
        )
      : e(
          'div',
          {
            role: 'group',
            'aria-label': 'Scopes',
            className: 'max-h-[220px] overflow-y-auto border border-border rounded mb-1',
          },
          rows.length
            ? rows.map((r) => {
                const s2 = r.scope;
                const active = resolved && resolved.scope_id === s2.id;
                // While filtering, a row kept only to give a match its context
                // is dimmed so the actual hits stand out.
                const contextOnly = !!filter.trim() && !matches.has(s2.id);
                return e(
                  'div',
                  {
                    key: s2.id,
                    'aria-current': active ? 'true' : undefined,
                    className:
                      'flex items-center gap-1 hover:bg-[color-mix(in_srgb,var(--bg-elevated)_84%,var(--text))] ' +
                      (active ? 'bg-accent-subtle' : ''),
                    style: { paddingLeft: `${4 + r.depth * 12}px` },
                  },
                  // Disclosure. Its own control so clicking it never binds —
                  // exploring the tree must not change what this chat writes to.
                  r.childCount
                    ? e(
                        'button',
                        {
                          key: 'tw',
                          onClick: (ev) => {
                            ev.stopPropagation();
                            toggle(s2.id);
                          },
                          title: r.expanded
                            ? `Collapse ${s2.name}`
                            : `Expand ${s2.name} (${r.childCount})`,
                          'aria-label': r.expanded
                            ? `Collapse ${s2.name}`
                            : `Expand ${s2.name}`,
                          className:
                            'shrink-0 w-4 text-[9px] text-muted hover:text-text bg-transparent border-none cursor-pointer p-0',
                        },
                        r.expanded ? '\u25be' : '\u25b8',
                      )
                    : e('span', { key: 'tw', className: 'shrink-0 w-4' }),
                  e(
                    'button',
                    {
                      key: 'bind',
                      disabled: busy,
                      onClick: () => bind(s2.id),
                      title: `Bind this session to ${s2.id}`,
                      'aria-label': `Bind this session to ${s2.name}`,
                      className:
                        'flex-1 min-w-0 text-left py-1.5 pr-2 flex items-center gap-1.5 bg-transparent border-none cursor-pointer ' +
                        (active ? 'text-accent' : contextOnly ? 'text-muted' : 'text-text'),
                    },
                    e('span', { className: 'text-[10px] shrink-0' }, active ? '\u25c9' : '\u25cb'),
                    e('span', { className: 'text-[11px] truncate flex-1' }, s2.name),
                    r.childCount && !r.expanded
                      ? e('span', { className: 'text-[9px] text-muted shrink-0' }, `${r.childCount}`)
                      : null,
                    s2.kind
                      ? e('span', { className: 'text-[9px] text-muted shrink-0' }, s2.kind)
                      : null,
                  ),
                );
              })
            : e(
                'div',
                { className: 'px-2 py-1.5 text-[11px] text-muted' },
                'No scopes match the filter.',
              ),
        ),

    // Honest count: buildTree never drops a scope, so "shown of total" is a
    // statement about collapse and filtering, not about lost data.
    scopes.length
      ? e(
          'div',
          { className: 'flex items-center gap-2 mb-2' },
          e(
            'span',
            { className: 'text-[9px] text-muted flex-1' },
            [
              `${rows.length} shown`,
              filter.trim() ? `${countNodes(tree)} match` : null,
              `${scopes.length} in the graph`,
            ].filter(Boolean).join(' \u00b7 '),
          ),
          e(
            'button',
            {
              onClick: () =>
                setExpanded((prev) => (prev.size ? new Set() : branchIds(roots))),
              disabled: !!filter.trim(),
              title: filter.trim()
                ? 'Every branch is open while a filter is active'
                : expanded.size ? 'Collapse every branch' : 'Expand every branch',
              'aria-label': expanded.size ? 'Collapse all' : 'Expand all',
              className:
                'text-[9px] text-muted hover:text-text bg-transparent border-none cursor-pointer p-0 disabled:opacity-50',
            },
            expanded.size ? 'collapse all' : 'expand all',
          ),
        )
      : null,

    // -- folder, promotion and opt-out -----------------------------------
    e(
      'div',
      { className: 'flex flex-col gap-1.5' },
      folderId
        ? e(
            'div',
            { key: 'folder', className: 'text-[10px] text-muted truncate', title: folderId },
            `folder: ${folderName}`,
          )
        : e(
            'div',
            { key: 'nofolder', className: 'text-[10px] text-muted' },
            'this chat is not in a folder, so it cannot be applied to one',
          ),
      applied
        ? e(
            'div',
            { key: 'ok', className: 'text-[10px] text-ok break-all' },
            `applied to ${applied}`,
          )
        : null,
      e(
        'div',
        { key: 'row', className: 'flex items-center gap-2 flex-wrap' },
        // Applying carries whatever this chat resolves to — a scope OR an
        // opt-out — so unbinding then applying turns memory off folder-wide.
        // That is why there is no separate folder-unbind button.
        e(
          'button',
          {
            onClick: applyToFolder,
            disabled: busy || !folderId || !(resolved && (resolved.scope_id || isOff)),
            title: !folderId
              ? 'This chat is not in a folder'
              : isOff
                ? `Turn memory off for every chat in ${folderName}`
                : !(resolved && resolved.scope_id)
                  ? 'Pick a scope first'
                  : isPrivate
                    ? `Use this scope for every chat in ${folderName} — private travels with it (folder-wide, nothing recorded)`
                    : folderPrivate
                      ? `Use this scope for every chat in ${folderName} — this chat records, so folder-wide privacy turns OFF and every chat in it records again`
                      : `Use this scope for every chat in ${folderName}`,
            'aria-label': 'Apply to folder',
            className:
              'text-[11px] px-2 py-1 rounded border cursor-pointer bg-transparent ' +
              (busy || !folderId || !(resolved && (resolved.scope_id || isOff))
                ? 'border-border text-muted opacity-50 cursor-not-allowed'
                : 'border-accent text-accent'),
          },
          isOff ? 'Turn off for folder' : 'Apply scope to folder',
        ),
        // Off is per chat, and stays per chat until the button above is pressed.
        isOff
          ? null
          : e(
              'button',
              {
                onClick: () => unbind('off'),
                disabled: busy,
                title: 'Stop capturing this chat. Only this chat — its folder is unchanged.',
                'aria-label': 'Turn memory off for this chat',
                className:
                  'text-[11px] text-muted hover:text-text px-2 py-1 rounded border border-border bg-transparent cursor-pointer',
              },
              'Turn off here',
            ),
        // Private is the one-way valve: reads keep flowing in, this chat's
        // words stop flowing out. Distinct from off, which stops both.
        isOff
          ? null
          : e(
              'button',
              {
                onClick: togglePrivate,
                disabled: busy,
                title: isPrivate
                  ? 'Private is on: nothing from this chat is recorded. Click to record again.'
                  : resolved && resolved.scope_id
                    ? 'Keep reading memory here, but record nothing from this chat.'
                    : 'Record nothing from this chat (it has no scope; otherwise it is captured unscoped).',
                'aria-label': isPrivate
                  ? 'Turn private mode off — record this chat again'
                  : 'Turn private mode on — read memory, record nothing',
                'aria-pressed': isPrivate,
                className:
                  'text-[11px] px-2 py-1 rounded border bg-transparent cursor-pointer ' +
                  (isPrivate
                    ? 'border-accent text-accent'
                    : 'text-muted hover:text-text border-border'),
              },
              isPrivate ? 'Private: on' : 'Private',
            ),
        // Present whenever this chat overrides its folder, in either direction.
        hasOwnBinding && folderId
          ? e(
              'button',
              {
                onClick: () => unbind('follow-folder'),
                disabled: busy,
                title: `Drop this chat's own setting and follow folder ${folderName}`,
                'aria-label': 'Follow the folder again',
                className:
                  'text-[11px] text-muted hover:text-text px-2 py-1 rounded border border-border bg-transparent cursor-pointer',
              },
              'Follow folder',
            )
          : null,
        hasOwnBinding && !folderId
          ? e(
              'button',
              {
                onClick: () => unbind('follow-folder'),
                disabled: busy,
                title: "Remove this chat's scope",
                'aria-label': 'Clear this chat',
                className:
                  'text-[11px] text-muted hover:text-text px-2 py-1 rounded border border-border bg-transparent cursor-pointer',
              },
              'Clear',
            )
          : null,
        e('span', { key: 'sp', className: 'flex-1' }),
        e(
          'a',
          {
            href: '/apps/neptune-memory',
            onClick: () => onClose && onClose(),
            title: 'Open the full Neptune Memory page',
            className: 'text-[11px] text-accent no-underline hover:underline',
          },
          'Settings \u2192',
        ),
      ),
    ),
  );
}
