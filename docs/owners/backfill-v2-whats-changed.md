# What changed in the NeptuneMemory backfill

This page is for the owners of projects that NeptuneMemory reads into memory. It says what is new in the backfill, what you need to do, and what you will see while it runs.

## If your project moved to the new backfill

This project moved to the new backfill. To sync it now, run the attended step: ~/.local/bin/neptune-memory-backfill step --project <project_key>. Replace <project_key> with the project key shown in the last message of "Enable scheduled sync for a project". "Enable scheduled sync for a project" in Ctrl+K sets up its daily sync job and your weekly report. Do not bootstrap it again.

Remove the job named `nm-<project_key>-daily-sync` (and `nm-<project_key>-weekly-report` if present) in the Schedule view, then continue. Until you remove it, that old job changes nothing in the project.

## The entries in Ctrl+K

Ctrl+K shows one entry for each of these:

- "Bootstrap a project into NeptuneMemory", marked "An agent interviews you, registers the sources and starts the first backfill". It sets up a new project and starts its first backfill. It asks all its questions first; after your answer to the start question it asks nothing more.
- "Enable scheduled sync for a project", marked "Create the daily sync and weekly report jobs for a bootstrapped project". It asks you to remove the old jobs, makes the daily sync job, and makes the weekly report job when you say yes. Its last message shows the project's scope id.

The entries of the earlier backfill are no longer in Ctrl+K. A project set up with the earlier backfill keeps its existing jobs, and they keep running, until it is moved to the new backfill.

## Keeping the project up to date

"Enable scheduled sync for a project" makes the daily sync job, `nm-<project_key>-sync`. Every day at 03:00 UTC (started up to an hour later) it runs the step above with no assistant, so it costs no language model turn of its own. When the run needs you, you get one message that day instead of a failed job: when the background worker is down the message says how to start it; when a sign-in expired, or a run waits on you, the status command says what to do; when your go-ahead for the backfill has expired (after 90 days) the message says how to give it again, and the daily sync goes on by itself after that. A project you paused gets no message. You can change the job's time in the Schedule view; setting up scheduled sync again keeps the time you chose. To read what is new right away, run the attended step above in a terminal on this computer, or ask the assistant to run the daily sync for the project. The step hands the work to the background worker on this computer and returns; the reading goes on after you close the chat.

## What you will see

While a backfill runs you get a short message when it starts, when each source is done or paused, and when the run ends. For example:

- "Backfill for <project> started: reading <N> sources."
- "<source> in <project> is done: <k> of <k> items read."
- "<source> in <project> is paused: <reason>." The status command below says what to do next.
- "Backfill for <project> is done: <N> sources, <M> items."

In KiroCrew these messages appear in the notification bell under Backfills. With kiro-cli or Claude Code the assistant tells you each one, word for word, on your next message, when the assistant runs in the project's scope (the scope in its folder's `neptune-memory-state/scope-id`, with the hooks `bin/setup` installs); the hooks the NeptuneMemory control center installs (`neptune-memory hook`) pass on the notices of the folder's project too. An assistant with no project scope tells you none, so check with the status command or the KiroCrew bell. In tmux a paused source and the end of a run also show as a message in your session and ring its bell.

To see where a backfill is, run `~/.local/bin/neptune-memory-backfill status --scope <scope_id>`. It answers in seconds. While a source is still being read it says "<k> of <n> items read (not yet checked)"; once its reading has finished, status checks that every item was saved in full, which can take a few minutes on a large source; after the run has ended it shows the result recorded then. Add `--coverage` to check now. When a source needs a person, its line names the first item and why. Add `--diagnose` to see why each paused source is stuck and what to do; for a source you can start again it prints the command to run. In KiroCrew the NeptuneMemory app page has the same status, the retry for each source, and a Diagnose button that restarts the background worker when it is not running or cannot make progress.

When a sign-in on this computer has expired, the backfill pauses and the message names the sign-in. Sign in again, then follow the next step the message names.

## Which sources are read, and how

Read by committed code: Code repositories are read through git on this computer, from GitHub. GitHub pull requests and issues are read with this computer's GitHub sign-in (`gh auth login`), read-only: it cannot change anything there. NeptuneMemory's own code decides what is read; the assistant does not.

Read by the assistant: no source in this release. A later release may let the assistant make the list of items for a source that has no committed reader. Such a source will show as "listed by the assistant, not verified": nothing proves that list is complete, and that source never counts toward the backfill being done, even when every listed item was read.

Not read in this release: any source that is not a GitHub repository.

Before anything is read, the bootstrap shows you each source it found and asks you to confirm how it is read. Your answers are kept in the project, and a source is read only the way you confirmed.

## Getting help

When a message says to ask the person who looks after the backfill, do that. They have an on-call runbook for stuck backfills (`docs/operations/backfill-v2.md` in the NeptuneMemory repository).
