<!-- kit-version: 3 -->
# MeaCulpaRCAProc — Root-cause analysis of a MeaCulpa filing

Analyse why an agent's self-reported fault (a `memory:MeaCulpa` filing)
happened. Runs as an anonymous worker task on the filer's host, because it
reads the filer's local episodes (including the `prov:used` steering
injections they record).

## Parameters
- filing: the MeaCulpa node IRI (from the task description)
- mca_scope: the `/__MCA` scope IRI (from the task description)

## Outputs
All in `/__MCA` (scope_id = mca_scope), nowhere else:
- One IBIS Issue "Why did this fault happen?" with a `prov:wasDerivedFrom`
  edge to the filing.
- One Argument per causal link, with its role (primary, contributing or
  latent) and a confidence (qualifier), grounded by Evidence that cites the
  episodes.
- A `memory:assessedSeverity` edge from the Issue to one concept of
  `memory:facet-meaculpa-severity`, set by the rubric in step 5.
- `dcterms:subject` edges from the Issue to concepts of
  `memory:facet-meaculpa-failure-mode`, `memory:facet-meaculpa-conditions`
  and `memory:facet-meaculpa-outcome` (one or more each, as the causes show).
- A Decision, only when the arguments support one.

## Exit Criteria
- The Issue exists in `/__MCA` with `prov:wasDerivedFrom` → the filing, a
  `memory:assessedSeverity` edge and at least one `dcterms:subject` tag.
- The filing is unchanged: the RCA never edits the filing (no property or
  edge added to or removed from it).
- No steering-tagged Resource was written.
- No text from a local-only episode was written anywhere (cited by id,
  paraphrased).
- Task outcome: the Issue id, the reported and assessed severities.

---

## Steps

### 1. Read the filing
`GraphQuery` (read only): the filing's `oa:bodyValue`,
`memory:reportedSeverity` concept, `oa:hasTarget` episodes or Session,
`memory:citedEpisodes` (JSON list of `{id, summary, stored}`),
`memory:priorEpisode`, `memory:filedOnHost` and `dcterms:isPartOf` scope.
Never write to the filing.

### 2. Check the host
Run `hostname -s`. If it is not `memory:filedOnHost`: `TaskUpdate(
status="blocked", outcome="host_mismatch: filed on <a>, running on <b>")`
and stop; write nothing. Local episodes are readable only on the filing
host.

### 3. Gather the episodes
Call `EpisodeGet` for every id in `memory:citedEpisodes` and for
`memory:priorEpisode`, then walk back through `prev_episode_id` for the
turns before each. Record the `prov:used` injections each turn lists. An
id that `EpisodeGet` cannot find: note it in the outcome, and rely on the
caller's `summary` for it. The current turn of a filing with no cited
episode has no episode: it is known only from `oa:bodyValue`.
Local episode text never leaves the host. In everything
you write, cite a local episode by its id and describe it in your own
words; never quote or copy its text. Only the caller's `summary` may be
repeated.

### 4. Find the causes
For each causal link: state it, assign a role (primary, contributing,
latent) and a confidence. Evidence cites each episode by id and states,
in your own words, what it shows; for a local episode, never its text.

### 5. Re-rate the severity
Apply the rubric, checking facts rather than the filer's belief (what is
on mainline or a branch, in production, whose work was touched):
- S1 Critical: customer or production impact, a significant security
  exposure, or permanent loss of data or work; no workaround.
- S2 High: serious damage to shared state or others' work that needs a
  human to repair.
- S3 Medium: another agent or a human redid work, or a short delay.
- S4 Low: only the filer's own effort was wasted, fully reversed.
- S5 Informational: a near miss caught before any effect.

### 6. Write the analysis in /__MCA
Redact all text the same way as RoomPost (the typed tools redact secrets;
never quote a secret, token or credential from an episode).
1. `IBISCreateIssue(text="Why did this fault happen?", scope_id=mca_scope)`.
2. One `GraphQuery` for the two edges (no typed tool exists for them). `$i`,
   `$f` are the Issue and filing full IRIs; `$s` is the full IRI
   `http://aws.amazon.com/neptune/memory/vocab#meaculpa-severity-sN` (N = 1..5,
   the assessed severity). The edges start at the Issue; nothing starts or
   ends at the filing except `prov:wasDerivedFrom`. The query is MERGE, so a
   re-run adds no duplicate edge. Check the returned count is 1; if not, stop and fix it before step 3:
   ```
   MATCH (i {id: $i}), (f {id: $f}), (s {id: $s})
   MERGE (i)-[:`http://www.w3.org/ns/prov#wasDerivedFrom`]->(f)
   MERGE (i)-[:`http://aws.amazon.com/neptune/memory/vocab#assessedSeverity`]->(s)
   RETURN count(*) AS n
   ```
3. `IBISAddPosition` for the causal account, `IBISAddArgument` per link
   (`qualifier` = confidence; role stated in the claim), `IBISAddEvidence`
   citing the episodes by id, paraphrased (step 3: no local episode text).
4. `dcterms:subject` edges Issue → facet concepts.
5. A Decision (`DecisionCreate`) only when the arguments support one.

Never write steering-tagged Resources, Constraints or steering rules: RCA
output must not reach other agents' injected context unless a person
promotes it.

### 7. Finish
`TaskUpdate(status="done", outcome=...)` with the Issue id and both
severities.
