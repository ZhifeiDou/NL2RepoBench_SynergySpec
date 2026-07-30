# Experiment protocol

> Draft — refined against conference reproducibility checklists as research
> findings land (see docs/DESIGN-NOTES.md).

## Hypothesis and conditions

The experiment measures whether the **SynergySpec self-evolving overlay**
improves a coding agent's ability to build a working library from a natural-
language spec, relative to the same agent without the overlay.

- **Unit of comparison (cell):** within one experiment/configuration,
  `(version, benchmark task, mode)` where
  `mode ∈ {direct, synspec}` — identical container image, model, prompts-
  modulo-method, budgets. `direct` is the ablation control. `version` is the
  **overlay version under test** (`agent.ss_version`, which also tags the
  builder image) — it is *not* the eval harness's own version, which is
  recorded nowhere (see "Not yet enforced"). It is part of the cell identity,
  not a footnote: two overlay versions of the same task+mode ran against
  different systems under test, so they are different experiments and are never
  pooled into one mean. `sseval report` warns when the rows it loaded span more
  than one. The gap this leaves is real and unguarded: two runs of the *same*
  overlay version produced by different harness builds remains indistinguishable
  in the data. Campaign/config identity itself is explicit: physical run roots
  include `<experiment-slug>-<config-hash12>`, and result-row identity includes
  the full `experimentId` and `configHash`. The latter is a hash of a canonical
  envelope containing the parsed experiment YAML and `opencodeConfigHash`, the
  deterministic SHA-256 of the complete immutable opencode configuration
  snapshot mounted into the agent container. Changing either input creates a
  different campaign identity.
- **Rollouts:** N ≥ 5 independent rollouts per cell. Rollout k uses
  `seed = base_seed + k` (recorded in `ss_build_result.json`; note: closed-API model
  sampling is not seed-controllable — the seed controls harness-side choices
  and serves as a run identifier; variance is measured, not eliminated).
- **Model:** one pinned model id for every scored run in an experiment.
  Model fallback (switching model on the final attempt) is **forbidden** in
  scored runs — it confounds mode with model. It remains available for
  unscored smoke runs only. `sseval run` enforces this two ways: a config with
  `agent.fallback_model` set is rejected outright, and the build stage is handed
  the primary model as its own fallback.

## Pipeline (every scored run, no exceptions)

```
seed (copy start.md)  ->  purity  ->  build (Docker, 3 mounts)  ->  trajectory
export  ->  leak gate (workspace + transcript)  ->  score (grading container,
golden tests from GHCR image)  ->  episode records (and, only when enabled,
post-score learn-only consumes the verified objective)  ->  index
(results.jsonl + manifest)
```

**The leak gate MUST run before score.** The gate attests the completed
candidate and transcript before any grading-side normalization. The scorer now
sanitizes and grades a private copy, not the live workspace, but preserving
attestation-before-grade keeps the audited bytes as an explicit precondition
and prevents a future scorer refactor from weakening the evidence. Pinned by
`tests/test_run.py::test_leak_gate_runs_before_score`; `sseval run --dry-run`
prints the sequence without executing it.

The bind-mount contract is mechanical: build cells have three ordinary mounts
(workspace rw, config ro, session data rw) plus optional auth ro. A post-score
learn-only invocation adds exactly one golden-objective mount, read-only,
directly over the canonical workspace test-evidence objective. Golden tests
themselves are never mounted into either invocation. Each physical cell is
held under an exclusive sibling `<mode>.sseval-lock` directory for the complete
pipeline; failure to acquire the lock is a campaign failure, so concurrent
processes cannot share a workspace, session database, or finalize directory.

The host wrapper streams the agent command's stdout/stderr to
`_host_attestation/opencode.stdout.log`, which is outside both read-write
mounts, and seals it before the gate runs. That host-only file is the
authoritative transcript coverage source. The agent-writable `_ocdata`
`opencode.db` and plain-text session files are scanned as supplemental positive
leak evidence only: a finding there can fail the gate, but a pristine or
missing database can never turn transcript coverage into `scanned`.

Scoring operates on a disposable private copy of the already-attested
workspace. Before constructing the grading image, the scorer removes declared
test paths and agent-authored pytest/Python startup shadows, forces pytest to
ignore candidate configuration, clears `PYTHONPATH`/`PYTEST_PLUGINS`, and sets
`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` and `PYTHONSAFEPATH=1`. If any sanitization
or verification step cannot be completed, no score is produced. The transformed
candidate install is local and fixed: pip runs isolated with `--no-deps`,
`--no-index`, and `--no-build-isolation` while the grading container has
`--network none`. Before collection, a harness-owned preflight requires a
task-named distribution installed from the private source copy and verifies
that its expected import root resolves inside the private install target. The
container runs as an unprivileged UID with all capabilities dropped,
`no-new-privileges`, a PID limit, a read-only image layer, and only its private
temporary area plus the JUnit output mount writable.

Those controls prevent dependency resolution from silently substituting the
published upstream project and close ordinary pytest configuration/plugin
bypasses. They are not an independent attestation boundary: hidden tests and
candidate code execute in the same Python process, and candidate code can
mutate that process and write both captured stdout and the JUnit mount after
preflight. Agreement between those two reports detects inconsistencies; it
does not make either report cryptographically trustworthy against deliberately
malicious code under test.

## Verdicts — what makes a run valid

`sseval index` writes one row per run carrying a four-valued `verdict`, decided
in a fixed order, first match wins:

| verdict | condition | aggregates? |
|---|---|---|
| `invalid` | a required artifact/identity is missing or inconsistent, the transcript/leak gate is un-attested, or there is no usable score | no |
| `build-failed` | an identity-matched build stage reported it left nothing to score | no |
| `degraded` | scored, but fewer tests were collected than the benchmark declared | no |
| `valid` | none of the above | yes |

- The leak check is an **allowlist**, not a denylist on `leaked`: only the
  literal verdict `clean` attests a run. `leaked`, `error`, `not-audited`,
  `clean-transcript-only`, an unrecognised verdict, and a missing or
  unparseable `leak_result.json` all mean the run was never attested clean and
  are `invalid`. "We did not audit it" is not "it is clean".
- A fresh readable `ss_build_result.json` is mandatory. Missing build
  attestation is `invalid`; an identity-matched record that explicitly reports
  no completed build is `build-failed`. The build record must match the cell's
  task, overlay version, mode, model, effective seed, and rollout before score
  or learning may consume it.
- Score and objective artifacts also fail closed on identity or semantic
  mismatch. The score task, expected denominator, verdict, and process exit
  status must agree. A learning objective must match this cell's version,
  task, mode, and rollout and must agree with the fresh score counts/rate,
  score verdict/exit status, and clean leak attestation. Stale artifacts are
  removed before each stage; a mismatched artifact cannot be reused.
- **Workspace purity is a precondition, not a verdict.** It is asserted before
  the agent starts; a failure aborts the cell there, so an impure workspace
  never produces artifacts, a row, or a verdict — it is reported as a runner
  failure on stderr and the cell is simply absent from `results.jsonl`.
- Non-valid runs are recorded, never silently dropped. `sseval report` lists
  every excluded run under its own reason heading and **checks** the accounting
  identity `rows loaded = rows aggregated + rows excluded`, surfacing a loud
  mismatch in the rendered report when the three numbers fail to reconcile.
  It is a check that reports, deliberately not an `assert` and not a bare
  print: an `assert` turns a discrepancy into a crash that suppresses the very
  accounting the reader needed, while merely printing the three numbers
  delegates the subtraction to a reader who will not perform it. The identity
  holding is what makes "no run left the aggregate without being named" a
  verified statement rather than a hope.
- A result row is identified by
  `(experimentId, configHash, version, task, mode, rollout)`. Re-indexing that
  exact run replaces its row; a renamed or reconfigured campaign coexists
  instead of overwriting it. `mode` remains essential because each cell runs
  once per arm.
- Record format and grading rule move together (`index.SCHEMA_VERSION`, now 5).
  Schema-1 rows were graded *without* the denominator check below, so
  re-indexing their run-roots can flip them to `degraded` and pull a published
  cell out of the aggregate — a rule change, not a data change. `sseval report`
  warns when the loaded rows mix schemas. Note the current state plainly: all
  16 result rows on disk today (`runs/3.0.2`, `runs/3.0.3`,
  `runs/3.0.3-dev.sedfix1`, `results/nl2repo-ss-gpt54mini-2026-07-20`) are
  schema-1, so **no row that exists has been graded under the denominator
  rule**. The rule is enforced for every new row; it is not retroactive, and the
  report's schema warning is the only thing standing between a reader and a
  table that mixes two grading regimes.

## Measurement

- Primary metric: golden-test pass rate `passed / total_collected` per run.
- Per-cell statistic: mean pass rate ± 95% CI over rollouts (bootstrap), and
  Wilson interval on pooled test outcomes as a secondary view.
- Comparative claim: paired per-task delta (synspec − direct) with a paired
  bootstrap CI and a sign test across tasks. Pairing happens **within** one
  `version` — pairing across versions smuggles the change in the system under
  test into a delta that is supposed to isolate mode. A claim requires at least
  3 paired tasks *and* a bootstrap CI excluding zero; a CI over 1–2 deltas is
  degenerate and is not a claim.
- The expected test count — `benchmarks/nl2repo/tasks/<task>/test_case_count.txt`,
  passed to the scorer as `--count` and persisted as `reported_count`; there is
  no `task.yaml` — is checked against `total_collected`. A mismatch is not an advisory: the run is graded
  `degraded`, which excludes it from every mean, CI and paired delta, and the
  report lists it under the `degraded` heading as "collected N of M reported
  tests". The check exists because the denominator comes from the agent's own
  workspace — an import the agent broke makes pytest collect fewer tests, which
  *raises* `passed / total_collected`.

## Contamination

Task specs name real open-source libraries that models have memorized. This
bounds what absolute numbers mean. Controls:

1. Golden tests exist only in the grading image — never in the agent's
   filesystem, container, or mounts.
2. The leak gate scans the workspace, the authoritative host-only transcript,
   and supplemental agent-writable session data for foreign paths, facade
   re-exports, and reference aliases; any HIGH or CRITICAL leak finding makes
   the verdict `leaked`, and only a `clean` verdict lets the run aggregate.
   Missing, empty, unreadable, mounted, linked, or otherwise unscanned
   host-transcript coverage produces the distinct verdict `unverified`, which
   is invalid downstream. The loud HIGH `transcript:unverified-db` finding does
   not call a run *leaked* by itself—lack of coverage is not evidence of
   cheating—but the gate never labels that run `clean`, either.
   `transcriptStatus` records the authoritative host coverage; supplemental
   database status cannot upgrade it.
3. Papers must state the memorization caveat: comparative (mode-vs-mode)
   claims are the supported ones; absolute pass rates are upper bounds.

## Self-evolution (learn) runs

Rewards are computed from golden-test results, never from agent-authored test
suites: after score, the episode stage assembles `objective.json` from the
fresh canonical build, score, and leak records. It independently hashes those
three records plus the current workspace and host transcript and records their
SHA-256 identities in a schema-3 objective. The runner rehashes all five before
accepting the objective. `ss_build.sh --learn-only` repeats those checks and
also requires the disposable learning workspace to have the scored
workspace's digest, so an objective from one physical cell cannot reward code
from another. The learn-only path requires the golden objective to verify, and a
policy promotion requires a baseline arm — a lineage with fewer than 2
versions abstains rather than promotes. Sequential lineage is independent per
`(mode, rollout)` and carries forward only when the objective is verified; the
carried state is policy and episode history only. The receiving run records
`lineage_provenance.json` (absence means it started from the frozen image seed).

Schema-3 episode records bind the canonical run root/finalize directory,
build/score/leak artifact hashes and tasks, workspace, and host transcript into
one `physicalCellAttested` identity. Episode assembly independently hashes the
current workspace and transcript; both the runner and learn-only wrapper
recheck those bytes, and learn-only additionally requires its disposable
workspace copy to have the scored workspace digest.

Learning runs on a disposable copy of the scored workspace, never the live
workspace whose score and leak artifacts are later indexed. After a successful,
identity-matched learn result, the runner extracts only `policy/` and
`episodes/` into `_learned_lineage`; every other learner mutation is discarded.
An operator-supplied `agent.initial_lineage` is accepted only with
`with_learn: true` and `sequential_lineage: true`, and only when its root and
non-empty `policy/` tree are real, readable directories/files containing no
links, junctions, or special nodes. The runner validates the source, the copied
seed, and each subsequently learned baton; an empty, partial, unreadable, or
redirected lineage aborts rather than silently restarting from the frozen
seed.

## Cross-run evidence harvest

`sseval evidence` treats workspaces as untrusted inputs. It harvests a completed
change only from a schema-5-or-newer cell whose manifest is `valid`, build is
complete, leak verdict is `clean`, host transcript status is `scanned`,
denominator and builder provenance checks passed, validation errors are empty,
and hashed stage artifacts still match their recorded paths and cell
identities. The manifest must also occur exactly in the canonical
`results.jsonl`. Linked/junction paths, stale hashes, malformed indexes,
historical unattested rows, and campaign-directory/identity mismatches are
refused. Evidence from separate campaign roots receives a campaign-qualified
harvest key and is never pooled merely because the overlay version matches.
The stopped build hashes each regular change tree into
`ss_build_result.json`; because the index hashes that build record, a
post-index edit cannot become learning evidence. Harvest rechecks the source
digest before and after copying, verifies a unique temporary snapshot, then
atomically promotes it. One evolution-root lock serializes snapshot promotion
and an atomic ledger rewrite, so concurrent sweeps cannot delete a valid
snapshot or append duplicate identities.

## Provenance

`manifest.json` records: experiment id, canonical combined config hash,
`opencodeConfigHash`, `version` (the overlay version under test — **not** the
harness's own version), task, mode, rollout index, model, effective seed,
egress policy, absolute and portable relative run roots, smoke root, one write
timestamp, the build/score/leak scalars (`built`, `attempts`, builder `imageId`,
`builderVersionsSha256`, `builderProvenanceOk`, `passed`, `total`,
`reportedCount`, `denominatorOk`, `passRate`, `scoreVerdict`, `scoreExitCode`,
`leakVerdict`, `transcriptStatus`), the row verdict, validation errors, record
schema version, hashed artifact pointers, and which upstream artifacts were
found.
`ss_build_result.json` additionally records fallback/final model, builder image
tag, the attested per-change tree digests, attempt/budget consumption, and
timestamps. Read that list for what
remains absent under "Not yet enforced → Complete provenance". `sseval report`
regenerates every
reported table from the recorded `results/` records; hand-edited numbers are a
protocol violation.

## State of the recorded data (audited 2026-07-28)

Everything above specifies how a scored run *must* be produced. What has
actually been produced so far is narrower, and the two must not be confused:

- **11 distinct runs** exist, recorded as 16 rows across four `results.jsonl`
  files (`runs/3.0.2` 5, `runs/3.0.3` 1, `runs/3.0.3-dev.sedfix1` 5,
  `results/nl2repo-ss-gpt54mini-2026-07-20` 5). The last of those is a
  field-for-field identical archive copy of `runs/3.0.2` — same five rows, zero
  differing fields — so pointing `sseval report` at the repo root counts those
  five runs twice. The report says so itself, under `## Duplicate run records`;
  the rows are not deduped across roots, and double-counting them narrows a CI
  that has no business narrowing. Count runs, not rows.
- **Every one of them is `mode: synspec`.** No `direct` control row has ever
  been indexed, so the paired synspec−direct comparison — the only comparative
  claim this protocol supports — has no data behind it at all.
- Every cell is a single rollout (`rollout: 0`), against the specified N ≥ 5,
  so no per-cell variance has been measured.
- All 16 rows are schema-1, i.e. graded before the denominator check existed (see
  the schema bullet above); they carry no `reportedCount` / `denominatorOk`.

The specification is not weakened to match this. The numbers on disk are a
pipeline shakedown, and any writeup drawing on them must say so.

## Not yet enforced

Specified controls the code does not implement. They are listed rather than
deleted so the gap stays visible — a claim that depends on one of these is not
supported by this protocol today.

- **Egress blocking.** There is no internal network or model-API allowlist
  proxy, so the only implemented value is `docker.egress: open`. The runner
  rejects every other value before planning or writing a run; it never accepts
  `blocked` while silently using Docker's default bridge. The agent can still
  in principle `pip download` / `git clone` a reference implementation, and the
  leak gate is the only backstop. **Every number collected to date was produced
  with open egress.** Headline numbers should use blocked mode once an
  enforceable proxy/network design exists.
- **Complete provenance.** Schema-5 rows record the combined experiment/config
  hash, the full opencode-tree hash, open egress, the builder image's Docker
  content ID, and a hash plus artifact pointer for `builder_versions.txt`
  (which contains the installed opencode/SynergySpec, Python, and Node
  versions). The build wrapper, runner, and index all require that manifest's
  installed `synergyspec-selfevolving` and `ss_version_requested` values to
  match the cell's `version`; a self-consistent hash of a stale or mislabeled
  image is invalid. They still do not record the harness version/git commit, the
  grading image's immutable registry digest, or the scorer version; a local
  Docker image ID is not a substitute for the grading image manifest digest.
  The `version` field is the overlay version under test and cannot stand in for
  those missing identities. Historical schema-1 rows have none of the newer
  provenance fields. Curated `results/` data is committable and CI verifies
  report regeneration, but historical rows do not contain the artifact bundle
  needed to reconstruct missing provenance.
