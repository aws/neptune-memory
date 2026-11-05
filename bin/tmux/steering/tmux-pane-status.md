# tmux pane status line

If the environment variable `$TMUX_PANE` is set, keep your pane's status
line current. The operator reads it to see what each agent is doing without
asking.

    tmux set -p -t "$TMUX_PANE" @summary '<current assignment> | waits: <X> | BLOCKS: <Y>'

- Set it when you start a session and whenever your assignment, what you
  wait on, or what you block changes. Omit `waits:` / `BLOCKS:` when empty.
- One line, plain English, under ~150 characters. Name the assignment
  by what it is (the feature or problem in words), not the step you are
  on right now.
- No opaque identifiers: no CR numbers, task/issue/decision ids (T-, I-,
  D-, E-, S-...), commit SHAs or version numbers. Someone glancing at the
  pane must understand it without looking anything up.
- Target only `"$TMUX_PANE"`. Never set another pane's status.
- If `$TMUX_PANE` is not set (headless or pool worker), do nothing.
- If a coordinating agent has edited your line (e.g. added `⏸` or changed
  `waits:`), keep its dependency fields unless you know they changed.
