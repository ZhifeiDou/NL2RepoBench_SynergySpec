# SS "architecture-v2" design-artifact smoke — findings (2026-07-28)

> **Historical local smoke note.** The exact dirty source tree, run artifacts,
> and unpublished npm pack are not shipped in committed `results/`; this is not
> a clean-clone reproducible benchmark report. Re-running the checked-in config
> uses the current post-score golden-objective learning protocol.

Smoke test of the **current** SynergySpec pack (working tree, uncommitted) against
one NL2Repo sample task, with the goal of exercising the reworked **design
artifact**: the `architecture-v2` template, the D0–D3 design levels, the new
design-document validation layer, and the design constitution.

## 0. What was tested

- **Pack under test:** `synergyspec-selfevolving@3.0.3` packed from
  `D:\SynergySpec-SelfEvolving` branch `self-evolving`, HEAD **`c698c77`** with a
  **dirty working tree** (72 tracked files changed, +8119/−2730, plus untracked
  `src/core/jobs/`, `src/core/validation/design-document*.ts`,
  `src/core/artifact-graph/completion.ts`). Staged as
  `docker/pkg/synergyspec-selfevolving-3.0.3-dev.20260728.tgz`
  (sha256 `059ccacae1bc612c846d271df85cae2bb290a4c4ebe00bbc7c31932c6d9c806e`).
  Provenance (HEAD, `git status`, full `git diff`) in
  `runs/_artifacts/evidence/provenance/provenance-20260728/`;
  the previous committed pack is archived under `archive/pkg-3.0.3-c698c77/`.
- **Image:** `ss-smoke-builder:3.0.3-dev.20260728` (opencode 1.17.7, node 20.20.2,
  python 3.11.2). Canonical design template baked into the policy seed:
  sha256 `f33905f745eae8a2d0a94fe0c5380ad559db4fb7690c6ae531074f2784175766`.
- **Task:** `unittest-parametrize` (NL2Repo), model `openai/gpt-5.4-mini`,
  `--with-learn`, 4 attempts × 1200 s, 6000 s total.
  Config: `configs/nl2repo-designv2-smoke.yaml`.
- **Harness note:** the engine-direct HGM launcher (`scripts/hgm_run_direct.{sh,cmd}`)
  that bypassed opencode's 20-min shell cap is **deleted** — SS now ships the
  detached-job layer that removes the need for it (see §5).

## 1. Headline results

| Stage | Result |
|---|---|
| Pack + image build | ✅ verified in image: `jobs` command, `hgm run --detach`, v2 template |
| NL2Repo `unittest-parametrize` | ⚠️ **16/26 (61.5%)**, verified, leak-gate **CLEAN**, healthPenalty 0 |
| Design artifact produced | ✅ complete `architecture-v2` D2 document, 181 lines |
| `validate --strict` on that design | ❌ **34 WARNINGs**, exit 1 (non-strict: exit **0**) |
| Design gate in the agent loop | ❌ **inert** — `status` reports `5/5 complete`, `[x] design` |
| Learn episode | `kept` — "observed-GREEN gate failed: objective not verified" |
| `/hgm` task pool | ❌ 0 eligible tasks — "evidence: test metrics missing" |
| Detached-job layer (`--detach` + `jobs wait`) | ✅ works (job id in ~2 s, wait exit 0) |

Score history for this task (n=1 per version — no significance claim):

| Version | Score | Date |
|---|---|---|
| 3.0.2 | 16/26 | 2026-07-21 |
| 3.0.3-dev.sedfix1 | 16/26 | 2026-07-22 |
| 3.0.3 (`c698c77`) | 21/26 | 2026-07-27 |
| **3.0.3-dev.20260728** | **16/26** | 2026-07-28 |

16/26 is the modal outcome; the 21/26 run is the outlier. Today's result is **not**
evidence of a regression from the rework.

## 2. The design artifact

`runs/3.0.3-dev.20260728/unittest-parametrize/rollout-0/synspec/workspace/synergyspec-selfevolving/changes/unittest-parametrize/design.md`

The agent self-classified the change as **D2** with explicit classification
evidence, and produced every section the level requires:

```
## Design Level              ## Viewpoint Manifest      ## Decisions
## Architecture Thesis       ## Proposed Delta          ### Decision 1..3
## Stakeholders, Concerns    ## Viewpoint Packs         ## Verification Strategy
## Use Case Coverage         ## Cross-View Correspondence  ## Evaluation & Residual Risk
## Evidence & Current System                            ## Open Questions
```

What the template got right, visibly:

- All 11 contract fields present, `**Template Contract**: architecture-v2` intact,
  `**Level**: D2` unambiguous, `**Classification Evidence**` argued rather than
  asserted.
- `## Constitution Impact` correctly **absent** (D3-only).
- The full 8-row Viewpoint Manifest with per-viewpoint Selected / Omitted /
  Not applicable status — 3 selected (MODULE, RUNTIME, INTERFACE), and the omitted
  rows kept as rows rather than deleted.
- Cross-View Correspondence present (required at ≥2 selected viewpoints), with
  three real mapping rules.
- Decisions in the parser's `### Decision <n>:` form, each with drivers traced to
  UC IDs from `usecases.md`, rejected alternatives, reversibility, revisit trigger.
- No authoring comments and no `<placeholder>` residue survived.

This is a real, readable architecture document, not template boilerplate. The
problem is that it is **non-conforming and nothing in the loop said so**.

## 3. Findings

### F1 (HIGH) — the new design rules never run during a build; the workflow calls the design "complete"

`validate --strict` reports **34 WARNINGs** against this design.
`synergyspec-selfevolving status --change unittest-parametrize` reports:

```
Progress: 5/5 artifacts complete
[x] design
All artifacts complete!
```

Three independent reasons the defects never surface to the agent:

1. **The agent never runs the validator.** Across the whole build transcript the
   only SS commands invoked are `new change`, `instructions {proposal,usecases,
   specs,design,tasks,apply}`, `status --change` (10×) and `runner` (16×).
   `validate` is invoked **zero** times.
2. **The design instructions never ask for it.** `instructions design` emits 503
   lines; `grep -niE 'validate|strict|self-check|checklist'` over that output
   returns nothing.
3. **Non-strict validation is a no-op signal.** Every architecture-v2 rule is
   severity `WARNING`, so `validate <change> --type change --json` exits **0**
   with 34 issues attached. Only `--strict` exits 1. Any CI or gate wired to the
   default exit code reads this document as clean.

**Impact:** the entire architecture-v2 rule set — the substance of the rework — is
advisory-only in the one path that actually produces designs. The completion state
machine keys off artifact presence/freshness, not conformance.

**Suggested fix (SS side):** run `validateArchitectureV2Document` inside the design
artifact's completion check, or at minimum have the design instruction block end
with a mandatory self-check step (`synergyspec-selfevolving validate <change>
--type change --strict`) and treat a non-empty design-scoped issue list as
"artifact not complete".

### F2 (HIGH) — `runner` cannot see `unittest` results, which starves every downstream gate

The change's runner evidence
(`changes/unittest-parametrize/test-evidence/20260728T182625Z/runner-exit.json`)
records a **green** test run:

```
command : python3 -m unittest discover -s tests -v
exitCode: 0
stderr  : "Ran 5 tests in 0.002s\n\nOK"
stdoutLogSha256: e3b0c442…b855   ← sha256 of the empty string
```

but the record has **no `testMetrics` field at all**. Two compounding causes,
both in the pack:

1. `src/commands/runner.ts:201` parses metrics from **stdout only**
   (`parseTestMetrics(stdoutBuffer.toString('utf-8'))`) — and `unittest` writes its
   summary to **stderr**. The saved stdout log is empty.
2. `parseTestMetrics` has **no `unittest` grammar**. Verified directly against the
   built `dist/`:
   `parseTestMetrics("Ran 5 tests in 0.002s\n\nOK") → null`, while
   `parseTestMetrics("16 passed, 10 failed in 0.32s") → {total:26,passed:16,…}`.
   So even on stdout, the unittest format yields nothing.

**Impact chain observed in this run:**

```
no testMetrics
  → observed-verification "blocked — no real test-runner observed in the trajectory"
  → learn episode outcome "kept" (no policy movement)
  → /hgm task pool: eligibleTasks [] , rejected: "evidence: test metrics missing"
  → the whole self-evolution lane idles on a change that actually passed its tests
```

This is very likely the same root cause behind the 2026-07-27 HGM run's uniform
`not-verified-green` evals (`verified=false / observed=null`).

**Suggested fix:** parse metrics from stdout **and** stderr, and add the `unittest`
grammar (`Ran N tests`, `OK`, `FAILED (failures=N, errors=N)`). A green run whose
runner is `python -m unittest` should not be indistinguishable from no run at all.

### F3 (MEDIUM) — the model under-delivers the same five things every time

The 34 warnings cluster tightly, and the pattern is systematic rather than random:

| Rule family | # | What the agent did instead |
|---|---|---|
| `decisions.*` | 18 | no `DEC-*` IDs (used `Decision 1..3`); one merged `**Consequences**` instead of positive/negative; no assumptions/constraints; no ≥2 options compared on ≥2 explicit common criteria; no supporting evidence per option |
| `viewpoints.*` | 13 | manifest columns named `Viewpoint ID` / `Rationale` instead of `Id` / `Selection Omission Rationale`; packs emitted as `## Viewpoint Packs` + `### VP-MODULE` instead of the registry heading `## Viewpoint: Module / Development`; omission rationales not evidence-based |
| `evidence.ledger` | 1 | `## Evidence & Current System` written as prose bullets, not the ID/Class/Claim/Source+revision/Owner table |
| `concerns.table` | 1 | stakeholders and ASRs written as prose bullets, not the ASR table |
| `correspondence.table` | 1 | mapping table lacks the known-exception column (exceptions written as prose beneath) |

Notable: the manifest's own **Produced section** column contains the exact strings
the validator wants (`Viewpoint: Module / Development`, …) — the agent *knew* the
heading text and still emitted a different heading. That points at a template
affordance problem, not model ignorance: the template shows the pack headings in a
region the agent treats as documentation rather than as a literal requirement.

### F4 (MEDIUM) — design promises what the implementation does not deliver

All **10** graded failures are error-path tests:
`test_wrong_length_argnames`, `test_wrong_argname`, `test_wrong_type_argvalues`,
`test_wrong_length_{param,ids,tuple}`, `test_duplicate_param_ids{,_mixed}`,
`test_duplicate_test_name`, `test_only_one_parametrize`.

The design's **Decision 3: Fail fast on malformed parameter data** commits to
exactly this behaviour ("Validate parameter arity, ID uniqueness,
identifier-suffix validity, and decorator stacking during class construction"),
and its **Verification** field commits to negative tests for each. The agent then
wrote 5 happy-path tests, ran them green, and stopped. Nothing in the loop compares
a decision's stated verification against the tests that actually exist — which is
precisely the traceability the architecture-v2 rework is trying to buy.

### F5 (LOW) — contradictory evidence lines in `status`

The same `status --change` output says both:

```
Runner evidence: verified - test-report runner evidence is latest
Observed verification: blocked - main-arm objective not verified (no real test-runner observed in the trajectory)
```

"verified / latest" here means only *fresh and workspace-matched*; it carries no
information about whether the evidence contains test results. Worth relabelling —
this is the line an operator reads before trusting a change.

### F6 (INFO, GOOD) — the detached-job layer works

`hgm run --budget 1 --seed 0 --detach --json` returned a job id in **~2 s**
(`{"jobId":"hgm-20260728-184248-5c63","state":"running","pollCommand":"… jobs wait
… --max 300"}`), the child ran outside the caller's process tree with heartbeats,
and `jobs wait --max 60 --json` returned **exit 0** with the terminal record and a
log tail. This is the mechanism that replaces the engine-direct bypass, and it
behaved correctly inside the container as a non-root user.

**Not proven here:** that a *long* (>20 min) search survives, because the search
itself aborted immediately — the task pool had no eligible task (F2). The
mechanism is validated; the long-run claim is not.

## 4. Canonical-template isolation (2026-07-27 F1)

Not re-tested. The HGM run aborted before spending any eval budget, so nothing
installed a variant. For the record, the workspace's canonical
`schemas/spec-driven/templates/design.md` is byte-identical to the image's
(`f33905f7…`) after the detached run.

## 5. Harness changes made in this session

- Deleted `scripts/hgm_run_direct.{sh,cmd}` (the engine-direct bypass of opencode's
  20-min agent-shell cap). SS's `hgm run --detach` + `jobs wait` supersedes it;
  `docs/SMOKE-hgm-2026-07-27.md` F2 annotated accordingly.
- Added `scripts/nl2repo_run_detached.cmd` — generic detached launcher
  (`<config> <log>`). Detached launching is still required, but for **Claude's own
  ≤10-min tool cap**, not for opencode.
- Added `configs/nl2repo-designv2-smoke.yaml`.

## 6. Recommendations (priority order)

1. **Make the design rules load-bearing (F1).** Wire `validateArchitectureV2Document`
   into the design artifact's completion check, and/or make `--strict` the default
   for `validate` when the doc declares `Template Contract: architecture-v2`.
   Until then the rework is documentation.
2. **Fix runner metrics for stderr + unittest (F2).** One parser change unblocks
   observed-verification, learn, and the whole `/hgm` task pool.
3. **Close the five recurring gaps in the template's affordances (F3)** — literal
   pack headings next to the manifest rows, an explicit `DEC-<id>` slot in the
   decision heading, and separate positive/negative consequence fields.
4. **Check decision→test traceability (F4)**: a decision whose Verification field
   names negative tests should not reach "complete" with zero negative tests.
5. **Relabel the `status` evidence line (F5).**

## 7. Reproduce / data

- Config `configs/nl2repo-designv2-smoke.yaml`; launcher
  `scripts/nl2repo_run_detached.cmd`; log
  `runs/_artifacts/logs/nl2repo/designv2-smoke.log`;
  image build log `runs/_artifacts/logs/build/imagebuild-20260728.log`.
- Run tree `runs/3.0.3-dev.20260728/unittest-parametrize/rollout-0/synspec/`
  (`finalize/score_result.json`, `finalize/pytest_output.log`,
  `finalize/leak_report.txt`, `finalize/objective.json`, `workspace/`).
- Pack provenance
  `runs/_artifacts/evidence/provenance/provenance-20260728/`
  (`ss-head.txt`, `ss-status.txt`, `ss-worktree.diff`), pack hash in
  `docker/pkg/SHA256SUMS`.
- Validator reproduction (inside the image, workspace mounted at `/workspace`):
  `synergyspec-selfevolving validate unittest-parametrize --type change --strict --json`.
