---
sop: neptune-memory-bootstrap/backfill-v2/bootstrap-project
driver: a person, in an assistant chat
writes: everything through neptune-memory-backfill (the project scope, answers, registrations, the pinned procedure, the run)
---

# SOP: Bootstrap a project into NeptuneMemory

Interview the owner, register the sources, take the owner's start answer, pin the procedure, start the backfill.
The run continues on the background worker; nothing is asked after the start answer. This SOP creates NO jobs.
Read [INDEX.md](INDEX.md) first.
Ask only the questions in `resources/interview.json`, as written, and record each answer only with `record-answers`. Say to the owner only what INDEX.md "Asking the owner" allows: never narrate your work. Write no text between tool calls.
In a KiroCrew chat, add `--session <session_id>` to every `register`, `pin` and `record-answers` command, as INDEX.md says under "The assistant's session".

## Parameters

- **project_key** (required): `^[A-Za-z][A-Za-z0-9_-]{1,48}$`. Reject a key that fails; never repair it.

## Steps

### 1. Ask the project name

Ask `project_name` from `resources/interview.json` (set `bootstrap`) and keep the owner's answer for steps 2, 4 and 6.

### 2. Run the preflight

Write `{"contract_version": 2, "caller": "backfill-v2", "project_key": "<project_key>", "project_name": "<the answer>"}` to `<path>` with the file tool, then run:

```bash nm-run expect-exit=0|2|3 expect-nonempty params=path
~/.local/bin/neptune-memory-project preflight < <path>
```

Route on the exit code as below and write nothing while you do. First show `human_steps[]` verbatim and attempt none. Exit 0: go to step 4. Exit 2: show `lookup.line` or `error` and stop. Exit 3: show `lookup.line`, then ask `lookup.question` as written; go to step 3 when the owner answers it.

### 3. Record the project choice

Write the owner's answer to `lookup.question` to `<path>` as INDEX.md says, then run only this:

```bash nm-run expect-exit=0|3 params=path
~/.local/bin/neptune-memory-backfill record-answers --question project_name_conflict --answer-file <path>
```

Exit 0: the owner chose the existing project; go to step 5. Exit 3: show the line it prints, if it prints one, and run step 1 again.

### 4. Record the project name

Write the step 1 answer to `project_name` to `<path>` as INDEX.md says, then run only this:

```bash nm-run expect-exit=0|3 params=path
~/.local/bin/neptune-memory-backfill record-answers --question project_name --answer-file <path>
```

Exit 0: go to step 5. Exit 3: show the printed line and run step 2 again.

### 5. Read the open questions

```bash nm-run expect-exit=0|3 params=project_key
~/.local/bin/neptune-memory-backfill record-answers --project <project_key> --open --set bootstrap --project-key <project_key>
```

Exit 0: every answer in the set is in; go to step 7. Exit 3: it prints `<question id>: <question>` for each open question; go to step 6.

### 6. Record each answer

Ask each printed question in its printed words (for `project_name`, use the step 1 answer), write the answer file as INDEX.md says, and run this for it:

```bash nm-run expect-exit=0|3 params=project_key,question_id,path
~/.local/bin/neptune-memory-backfill record-answers --project <project_key> --question <question_id> --answer-file <path>
```

Exit 3: show the printed line and ask that question again. Then run step 5 again.

### 7. Run register for each source

For each entry of the recorded `sources` answer, run this:

```bash nm-run expect-exit=0|1|3 expect-nonempty params=project_key,adapter,root_id
~/.local/bin/neptune-memory-backfill register --project <project_key> --adapter <adapter> --root <root_id>
```

Exit 0: show its lines verbatim. Exit 1 or 3: the source is not registered; show the printed line as printed, add nothing, and go on to the next source.

### 8. Read the consent question

```bash nm-run expect-exit=0|3|5 params=project_key
~/.local/bin/neptune-memory-backfill record-answers --project <project_key> --open --set consent
```

Exit 0: the owner said yes; go to step 10. Exit 5: report the owner's answer and stop. Exit 3: it prints the `start` question.

### 9. Record the start answer

Ask the `start` question in the words step 8 printed and write the answer file as INDEX.md says.

```bash nm-run expect-exit=0|3 params=project_key,path
~/.local/bin/neptune-memory-backfill record-answers --project <project_key> --question start --answer-file <path>
```

Run step 8 again.

### 10. Run pin

```bash nm-run expect-exit=0 params=project_key
~/.local/bin/neptune-memory-backfill pin --project <project_key> --project-key <project_key>
```

### 11. Run the directive

```bash nm-run expect-exit=0|3|4 params=project_key
~/.local/bin/neptune-memory-backfill step --project <project_key>
```

Exit 0: show its lines verbatim. Exit 3 or 4: the run is queued or paused; show its lines verbatim and go to step 12.

### 12. Report the status sentence

```bash nm-run expect-exit=0|3|4 expect-nonempty params=project_key
~/.local/bin/neptune-memory-backfill status --project <project_key>
```

Report the printed line, then: "Check progress any time: ask me for the backfill status."
Say that no daily job runs until the owner runs "Enable scheduled sync for a project" (until then the project syncs when a person runs daily-sync), and that uninstalling the app leaves the graph untouched. Write nothing after it.

## Human-only actions

Only a person may do these. A run that meets one stops that item and names it in the status:

- Weaken or skip a verify gate, compare-and-set, dedup rule, provenance requirement or batch limit.
- Change a scheduled job: its schedule, kind, agent, timeout or approval mode.
- Switch on a source on the word of ingested text alone.
- Delete or blank existing knowledge. A correction keeps the earlier text.
- Edit a project's pinned procedure.
- Set or change how a source is read. Only the owner's interview answer sets it.
- Sign in (`aws sso login`, `gh auth login`). A sign-in failure pauses only the sources that need it.

## Troubleshooting

### A `get_aws_creds` tool is listed

Call it for the graph's account and role with no `profile`, and a task description naming neptune-graph read and write, Bedrock `InvokeModel` and S3 (`step` needs Bedrock). Then run again the step that failed.

### A recorded answer must change

Write the new answer file as in step 6, then run this; the earlier decision stays as the precedent.

```bash nm-run expect-exit=0|3 params=project_key,question_id,path
~/.local/bin/neptune-memory-backfill record-answers --project <project_key> --question <question_id> --answer-file <path> --supersede
```
