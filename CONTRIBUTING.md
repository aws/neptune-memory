# Contributing to NeptuneMemory

Thank you for helping. This page explains how a change gets merged, what
each check on your pull request means, and what to expect from the
maintainers. Security issues do not go here: follow [SECURITY.md](SECURITY.md).

## How a change gets in

1. Fork the repository and push your branch to your fork.
2. Open a pull request against `main`. Fill in the template, including the
   `CHANGELOG:` line (one line for the release notes; the release builds
   `CHANGELOG.md` from these lines). Only the `no-changelog` label exempts a
   PR, and only when a maintainer (write access or above) applied it. A
   check that fails while that line is empty or a placeholder such as
   `none` is planned.
3. The hosted checks run on every push. A maintainer reviews the change.
4. A maintainer merges the approved pull request once the required checks
   pass. Planned: an approved pull request enters a merge queue that runs
   the hosted checks again and the full trusted test set, and merges only
   when both pass.

A push after an approval dismisses it, so a maintainer must approve the
latest push. Maintainers do not push to your branch.

## Checks and what they mean

**What runs today.** Two checks run on every pull request and are
required to merge: `public-lint` and `test-roots` (the hosted-lane tests,
`pytest test/ci test/edition_contract`, with the per-file count check).
There is no merge queue yet. The trusted lane and the other checks below
are planned; this section describes them so contributors know what is
coming.

Tests run in two lanes:

- **Hosted lane.** GitHub-hosted runners, on every pull request, forks
  included. These jobs hold no secrets and no cloud credentials.
- **Trusted lane** (planned). Tests that need a graph engine, a model or
  an agent harness. They run in the project's own isolated cloud account,
  never on a fork's runner, and only on code a maintainer has reviewed.

The checks on a pull request (planned unless marked running):

- `public-lint` (running): scans the change for text that should not be in
  a public repository.
- `test-roots` (running): the hosted-lane test roots listed in
  `tests/registry.toml`, with the per-file count check below.
- `lint`: ruff, workflow linters, the test registry schema, and the
  repository rules below (no submodules).
- `reserved-paths`: fails if the change adds a file under a reserved path
  (listed below).
- `generated-up-to-date`: regenerates the files derived from
  `tests/registry.toml` and fails on any difference. Run
  `python tests/registry_gen.py --write` and commit the result.
- `unit-h`: the hosted-lane tests, plus a per-file count check: each test
  file must execute at least its floor, the number of cases recorded for it
  in `tests/floors-baseline.toml`. Adding cases to a registered file changes
  neither file. A new test file needs an entry in `tests/registry.toml`, with
  `min_executed` set to its collected count; maintainers move that floor into
  the baseline, and raise the floors of files that grew, once per release
  with `python tests/registry_gen.py --refresh-floors`.
- `oss-gate`: a content scan of the change, its commits and its pull
  request text. Its findings are explained in "Gate finding categories".
- `trusted`: the trusted-lane tests. It runs in the merge queue, not on
  each push.
- `trusted-preview`: an optional, advisory run of most trusted-lane tests
  before approval. See "Tests that need a graph".

### Gate finding categories

A gate finding prints a rule id, a category, the path, the line number and
the added line. It never prints the rule itself. The categories are:

- **account id**: a cloud account number.
- **credential**: something shaped like a key, token or password.
- **identity**: a corporate email address in commit metadata, a trailer
  (such as `Co-authored-by:`) or the pull request text, from an account
  that is not a maintainer's linked account.
- **internal tool name**: the name of a tool or service that is not public.
- **internal host**: the host name or URL of a host that is not public.

If you think a finding is wrong, say so on the pull request and a
maintainer will look at it.

## Tests that need a graph

Graph tests cannot be run outside the project's CI today: they need a graph
engine and credentials that are not available to contributors. The hosted
lane runs everything that does not need them, and the full trusted test
set runs only in the merge queue.

To get a trusted-lane result before approval, ask a maintainer on your pull
request for a preview. A maintainer starts it by submitting a review whose
body is exactly `/trusted-preview`. The preview runs the commit that
review was made on, so a later push does not change what runs. It skips
the tests that need a model key, and it is refused if your change edits
`uv.lock`. The result is advisory: it does not block or allow a merge.

A preview posts a short summary: pass or fail, the shards that ran, and the
ids of failing tests that already exist on `main` (at most 20). Failures in
tests your change adds are counted, not named. A maintainer will paste more
detail on request within 2 business days.

## How trusted-lane results are reported

Full logs of trusted-lane runs stay private. The `trusted` check posts a
fixed summary: test ids, counts, pass or fail and, for each failing test,
its assertion message (capped in length) and failing line. When an excerpt
cannot be posted, the summary says "excerpt withheld; a maintainer will add
detail within 2 business days" instead of leaving the failure empty.

A failing trusted test is retried once. A test that keeps failing and then
passing may be quarantined through a reviewed pull request; quarantined
tests still run nightly and are reported.

## Response targets

- First response to a new issue or pull request: within 5 days.
- Approval of workflow runs for an outside contributor's push: within 1
  business day.
- After a fix push that follows a red `trusted` or `trusted-preview`
  result, a maintainer re-reviews within 1 business day.

These targets count the maintainers' business hours, so checks that need a
maintainer may stay pending overnight and at weekends.

## Reverts and re-landing

This repository is also built into an internal edition. If a merged pull
request breaks that build, the maintainers decide within 2 business days
whether to fix forward with a new pull request or to revert. If no fix has
merged by then, the change is reverted. A reverted change is re-landed once
it is fixed, with its original authorship kept. The maintainers will open a
public issue that names the pull request and the failing tests in this
repository.

## Repository rules

- No git submodules: a gitlink points at code that no check fetched, so
  `lint` and the merge checks refuse any change that adds one.
- Do not add files under the reserved paths below. They belong to the
  internal edition, and `reserved-paths` fails a change that adds one.

## Reserved paths

This list is generated from the project's path classification. Do not edit
it by hand.

<!-- BEGIN GENERATED: reserved-paths -->
- `CHANGELOG.md`
- `Config`
- `agent-bridge-for-slack/**`
- `bin/migrations/migrate_source_registration.py`
- `bin/neptune-memory-bootstrap`
- `bin/test-container`
- `ci/**`
- `design/**`
- `docker/**`
- `edition/**`
- `features/**`
- `neptune_memory/kiroom.py`
- `resources/procedures/README.md`
- `test/test_kiroom_session.py`
- `test/test_slack_*.py`
- `tests/nm-test-runner`

A few internal paths are not listed here. A change that adds a file the
internal edition already has breaks the internal build and is reverted, as
described in "Reverts and re-landing".
<!-- END GENERATED: reserved-paths -->

## Becoming a maintainer

Merge rights are currently held by Amazon employees, through GitHub
accounts linked to their employee identity. New maintainers are nominated
by the existing maintainers.

The maintainers are the members of the @aws/neptune-memory team. That team
owns the paths listed in `.github/CODEOWNERS`.

## For maintainers

- Core changes go through GitHub pull requests, including changes by
  Amazon employees. The internal edition takes changes from this
  repository; it does not push changes into it.
- Amazon employees contribute only from their linked GitHub account.
- Break-glass: a severe issue that cannot wait for the normal flow, or an
  embargoed security fix, may be patched in the internal edition first. The
  patch must link the public pull request or private security advisory that
  will retire it, needs two approvals, and is retired when that
  fix merges here through the merge queue. Embargoed fixes follow
  [SECURITY.md](SECURITY.md), and no `/trusted-preview` is run on them.
