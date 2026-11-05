// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Scope tree — shared between the Neptune Memory page and the session-bar control.
 *
 * One implementation on purpose. The page and the control must agree on what
 * "nested" means: if they disagree about a cycle, a dangling parent, or which
 * branch a scope belongs to, the same graph renders as two different shapes and
 * the user cannot tell which one is lying.
 *
 * Imported relatively (`./scope-tree.mjs`) rather than through the dashboard's
 * import map — the browser resolves it against the serving directory, so this
 * keeps the app's no-build-step property intact.
 *
 * @module neptune-memory/scope-tree
 */

/**
 * Build a parent→children forest from a flat scope list.
 *
 * Two robustness rules, both chosen so no bindable scope can silently vanish
 * from a picker:
 *
 * - A scope whose declared parent is unknown is re-homed to the root rather
 *   than dropped.
 * - A parent cycle is broken by treating the scope reached first as a root.
 *
 * Consequence worth relying on: `countNodes(buildTree(xs)) === xs.length` for
 * any input, so a picker can always show an honest "N of M".
 *
 * @param {Array<{id:string,name:string,kind?:string,parent?:string}>} scopes
 * @returns {Array<{scope:object,children:Array}>} root nodes
 */
export function buildTree(scopes) {
  const list = Array.isArray(scopes) ? scopes : [];
  const byId = new Map(list.map((s) => [s.id, s]));
  const nodes = new Map(list.map((s) => [s.id, { scope: s, children: [] }]));
  const roots = [];

  for (const s of list) {
    const node = nodes.get(s.id);
    const parent = s.parent && byId.has(s.parent) && s.parent !== s.id ? s.parent : '';
    if (!parent) {
      roots.push(node);
      continue;
    }
    let cur = parent;
    let hops = 0;
    let cyclic = false;
    while (cur && hops++ < 64) {
      if (cur === s.id) {
        cyclic = true;
        break;
      }
      cur = (byId.get(cur) || {}).parent || '';
    }
    if (cyclic) roots.push(node);
    else nodes.get(parent).children.push(node);
  }

  const sortRec = (l) => {
    l.sort((a, b) => String(a.scope.name).localeCompare(String(b.scope.name)));
    l.forEach((n) => sortRec(n.children));
  };
  sortRec(roots);
  return roots;
}

/** Total nodes in a forest. @param {Array} list @returns {number} */
export function countNodes(list) {
  return (list || []).reduce((acc, n) => acc + 1 + countNodes(n.children), 0);
}

/**
 * Prune a forest to branches containing a match, keeping ancestors.
 *
 * Filtering a tree by dropping non-matching nodes would orphan matches from
 * their context — a milestone called "M1" is meaningless without the project
 * above it. So a node survives if it matches OR any descendant matches, and the
 * ancestors of a match are retained precisely to preserve that context.
 *
 * @param {Array} roots
 * @param {string} query case-insensitive; empty returns the forest unchanged
 * @returns {{tree: Array, matches: Set<string>}} matches holds the ids that
 *   matched directly, so a caller can render ancestors differently
 */
export function filterTree(roots, query) {
  const q = String(query || '').trim().toLowerCase();
  if (!q) return { tree: roots, matches: new Set() };
  const matches = new Set();

  const hit = (s) =>
    String(s.name || '').toLowerCase().includes(q) ||
    String(s.id || '').toLowerCase().includes(q);

  const walk = (nodes) => {
    const kept = [];
    for (const n of nodes) {
      const children = walk(n.children);
      const self = hit(n.scope);
      if (self) matches.add(n.scope.id);
      if (self || children.length) kept.push({ scope: n.scope, children });
    }
    return kept;
  };
  return { tree: walk(roots), matches };
}

/**
 * Ancestor ids on the path to a scope, for auto-expanding to a selection.
 *
 * Excludes the target itself: expanding the target would open its children,
 * which is a different intent from revealing it.
 *
 * @param {Array} roots
 * @param {string} id
 * @returns {Set<string>} ancestor ids (empty when not found or at root)
 */
export function ancestorsOf(roots, id) {
  const out = new Set();
  if (!id) return out;
  const walk = (nodes, trail) => {
    for (const n of nodes) {
      if (n.scope.id === id) {
        trail.forEach((t) => out.add(t));
        return true;
      }
      if (walk(n.children, [...trail, n.scope.id])) return true;
    }
    return false;
  };
  walk(roots, []);
  return out;
}

/**
 * Flatten a forest into render rows, honouring collapse state.
 *
 * A collapsed node's subtree is omitted entirely, but the node still reports
 * `childCount` so the caller can show what is hidden rather than implying the
 * branch is empty.
 *
 * @param {Array} roots
 * @param {Set<string>} expanded ids whose children are shown
 * @returns {Array<{scope:object,depth:number,childCount:number,expanded:boolean}>}
 */
export function flatten(roots, expanded) {
  const open = expanded || new Set();
  const rows = [];
  const walk = (nodes, depth) => {
    for (const n of nodes) {
      const childCount = n.children.length;
      const isOpen = childCount > 0 && open.has(n.scope.id);
      rows.push({ scope: n.scope, depth, childCount, expanded: isOpen });
      if (isOpen) walk(n.children, depth + 1);
    }
  };
  walk(roots, 0);
  return rows;
}

/** Every id in a forest that has children — the "expand all" set. */
export function branchIds(roots) {
  const out = new Set();
  const walk = (nodes) => {
    for (const n of nodes) {
      if (n.children.length) {
        out.add(n.scope.id);
        walk(n.children);
      }
    }
  };
  walk(roots || []);
  return out;
}
