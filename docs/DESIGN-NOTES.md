# Design notes: what this repo copies from good artifacts (and avoids from bad ones)

Compiled 2026-07-20 from a survey of top-tier eval artifact repos, official
venue standards, and the SWE-Chain benchmark. Sources cited inline.

## Patterns adopted (KEEP)

| # | Pattern | Exemplar | Where it lands here |
|---|---------|----------|---------------------|
| 1 | Per-instance Docker with layered builds; environments fully specified — conda/pip "latest" caused SWE-bench's original harness to drift by machine and forced a full Docker rewrite | [SWE-bench docker redesign](https://github.com/SWE-bench/SWE-bench/tree/0c0de95298dc502afa94b49bd8384e5f3ef81790/docs/20240627_docker) | `docker/builder.Dockerfile` (agent), per-task GHCR grading images |
| 2 | **Oracle run as a permanent regression test**: a known-good solution must always score 100% through the scorer | [SWE-bench experiments validation](https://github.com/SWE-bench/experiments) | `sseval oracle` CI lane (planned) |
| 3 | Results are artifacts: per-run `{output.jsonl, logs/, trajs/, manifest.yaml}`; leaderboard entries rejected without them | [swe-bench/experiments layout](https://github.com/SWE-bench/experiments) | `results/<experiment>/` layout + trajectory export |
| 4 | Every behavior-changing configuration input participates in run identity; secrets stay out of it | [SWE-agent](https://github.com/SWE-agent/SWE-agent), [AgentBench configs/](https://github.com/THUDM/AgentBench) | `configHash` covers the canonical experiment YAML plus `opencodeConfigHash`, a deterministic hash of the complete immutable mounted opencode-config snapshot. Credentials are a separate read-only auth mount |
| 5 | Ship raw per-instance outputs so others re-derive tables | [HELM](https://github.com/stanford-crfm/helm), lm-eval `--log_samples` | trajectory + pytest logs in run artifacts |
| 6 | Pin the SUT itself: exact version + integrity hash, never `@latest` at container start; image tags encode SUT versions | [OpenHands/benchmarks](https://github.com/OpenHands/benchmarks) (`{SDK_SHA}-{INSTANCE_TAG}` tags, vendored SDK submodule) | builder image tag = ss_version; `ARG SS_VERSION` / `ARG OPENCODE_VERSION` pin both npm installs (no `@latest`). An unpublished dev pack is accepted only when its filename matches `SS_VERSION` and its local `docker/pkg/SHA256SUMS` entry verifies. New result rows record the built image's content ID plus a hash of the captured tool-version file; registry-package integrity and the grading-image digest remain unrecorded (*Not yet true*, below) |
| 7 | One benchmark = one subdirectory with identical CLI conventions | [OpenHands/benchmarks](https://github.com/OpenHands/benchmarks) | `benchmarks/{nl2repo,swechain}/` |
| 8 | Resumable runs (re-run skips completed instances) | [OpenHands swebench-infer](https://github.com/OpenHands/benchmarks/blob/main/benchmarks/swebench/README.md) | Per-cell run dirs, and resume *within* a cell: attempts share a bind-mounted workspace + `_ocdata`, so a fresh container picks the session up via `opencode run --continue`. Resume *across* cells is not implemented — `sseval run` re-executes every cell in the config (*Not yet true*, below) |
| 9 | Versioned task data with checksums, not loose browsable folders | [SWE-bench HF datasets](https://github.com/SWE-bench/SWE-bench), lm-eval | specs versioned in-repo. Grading images are still resolved through a mutable tag (`benchmark.image_template`, `…/{task}:1.0`) — there is no `tasks/<name>/task.yaml` and no digest is pinned or recorded (*Not yet true*, below) |
| 10 | Standard hygiene: LICENSE, CITATION, attribution, CI smoke-running every documented command | all six surveyed repos | LICENSE, NOTICE, CITATION.cff and `benchmarks/nl2repo/ATTRIBUTION.md` are in-repo. CI installs the package, runs unit/static checks, dry-runs every config, regenerates reports, and validates the builder context; credentialed Docker/model and oracle lanes remain operator-run (*Not yet true*, below) |

## Anti-patterns avoided (AVOID)

1. **Underspecified environments** → numbers drift by machine ([SWE-bench's own
   pre-Docker harness](https://github.com/SWE-bench/SWE-bench/tree/0c0de95298dc502afa94b49bd8384e5f3ef81790/docs/20240627_docker)).
2. **Hardcoded external services** the eval silently depends on — AgentBench's
   SPARQL endpoint went down and killed the task
   ([#153](https://github.com/THUDM/AgentBench/issues/153)). Everything the
   eval itself needs is vendored in-image. Egress blocking is not implemented;
   `docker.egress` therefore accepts only `open` and rejects `blocked` before a
   run starts, instead of accepting a policy label it cannot enforce
   (PROTOCOL, "Not yet enforced → Egress blocking").
3. **Images without build context in-repo**
   ([AgentBench #152](https://github.com/THUDM/AgentBench/issues/152)).
4. **Harness micro-differences reported as the same number** — the
   Llama-65B MMLU 30-point discrepancy
   ([HF post-mortem](https://huggingface.co/blog/open-llm-leaderboard-mmlu)).
   The intended control is that every table cites harness commit + config hash.
   Config identity is now in force: the canonical hash of experiment YAML plus
   the complete immutable opencode-config snapshot namespaces the physical run
   root and is part of the result-row key; the component tree hash is also
   recorded as `opencodeConfigHash`. Harness identity is still absent, so
   `sseval report` renders "Harness provenance is UNRECORDED in these rows"
   instead of a commit citation. See *Not yet true* below.
5. **Answer leakage into task statements** — "[The SWE-Bench
   Illusion](https://arxiv.org/html/2506.12286v3)" (up to 76% buggy-file
   identification from memorization; verbatim solution matches), and
   "[AI Agents That Matter](https://arxiv.org/abs/2407.01502)" (inadequate
   holdouts across agent benchmarks). Two of the four countermeasures are in
   force: the **leak gate is mandatory** (`index.decide_verdict` allowlists the
   single verdict `clean`, so a run that was never attested clean is `invalid`,
   not valid) and the **memorization caveat is stated in PROTOCOL**. The other
   two are specified only — **egress blocking** is unimplemented (and requests
   for it fail closed) and a
   **held-out canary subset** was never built — which leaves the leak gate as
   the sole backstop against a contaminated run. See *Not yet true* below.
6. **Doc/entry-point drift after refactors** — OpenHands' own eval scripts
   pointed at pre-refactor paths
   ([PR #5223](https://github.com/All-Hands-AI/OpenHands/pull/5223)). The
   control is that CI exercises the package, complete unit suite, every
   committed config under `--dry-run`, deterministic report regeneration, and
   the builder context. Live commands needing credentials remain operator-run.

## Venue-standards mapping (what "camera-ready" requires)

Distilled from the NeurIPS paper checklist & code policy, AAAI-26
reproducibility checklist, ICLR/ICML guidance, and ACM artifact badging
(v1.1). Hard requirements this repo commits to. These are **commitments for the
camera-ready artifact, not a description of the current tree** — where a bullet
is already implemented it says so inline, and everything else is itemised under
*Not yet true* below:

- README results table + exact regeneration command per number.
- Pinned deps (lockfile), Dockerfiles with pinned bases, compute/cost
  disclosure (**including total tokens + dollar cost per experiment** for the
  API model).
- N runs per condition stated everywhere; variance + paired statistical tests
  (bootstrap/sign test — implemented in `sseval.stats`).
- **Exact model snapshot IDs + access dates + all sampling params + verbatim
  prompts/scaffolding in-repo**; explicit non-determinism caveat (closed-API
  inference is non-deterministic even at temperature 0; results are tied to a
  served snapshot window).
- Every third-party asset cited with version + license (NOTICE /
  ATTRIBUTION.md); benchmark selection motivated (PROTOCOL).
- For ACM "Available": archive the tagged release on Zenodo with a DOI —
  GitHub alone does not qualify.

Honest claim for closed-API agents: "reproduced within reported variance
while the model snapshot is served" — stated that way in the paper.

## Not yet true — intent, not state (audited 2026-07-30)

Everything above describes patterns this repo *adopts*. Several of the controls
those patterns name are specified but not implemented, and were previously
written here in the present tense — which is the single worst failure mode for
a document whose whole job is to say which controls ran. They are relocated
here rather than deleted: a dropped ambition is indistinguishable from one that
was never held, and a reader comparing this file against a run has to be able
to tell the difference. `docs/PROTOCOL.md` → "Not yet enforced" is authoritative
for run-time controls; `docs/REPRODUCING.md` → "Not yet automated (roadmap)" is
authoritative for the operator-facing steps. This table covers the claims this
document used to make.

| Claim as previously written here | State on 2026-07-30 |
|---|---|
| "Every table cites harness commit + config hash" (AVOID #4) | Schema-5 rows carry `experimentId`, the full canonical combined `configHash`, the component `opencodeConfigHash`, `egress`, the builder image content ID, and a hash/pointer for the captured builder-tool versions; cell paths include the combined config hash's 12-character prefix. They still carry no harness version/commit, grading-image digest, or scorer version. Historical schema-1 rows carry none of the newer fields. Overlay `version` and config identity cannot stand in for the missing harness build identity. |
| "egress is a recorded policy" (AVOID #2); "egress blocking" (AVOID #5) | New rows record the only supported policy, `open`. Blocking remains unimplemented because there is no internal network/model-API proxy; any `blocked` request is rejected before run planning, so an unenforced policy cannot be mislabeled. Every number collected to date used open egress. |
| "held-out canary subset" (AVOID #5) | Not built. There is no canary task set, published or unpublished. |
| "CI must execute every README command" (AVOID #6); "CI (planned)" (KEEP #10); "`sseval oracle` CI lane (planned)" (KEEP #2) | CI now installs the package, runs the full unit suite and static checks, dry-runs every committed config while hashing ignored paths for side effects, regenerates committed reports, and validates the builder package context. It deliberately does not run credentialed model calls, live Docker grading, or the still-unimplemented oracle lane. |
| "task metadata carries grading-image digests" (KEEP #9) | The `benchmarks/nl2repo/tasks/` tree exists and is load-bearing (`start.md`, `test_case_count.txt`, `test_commands.json`, `test_files.json` per task, all read on every scored run) — but it carries no `task.yaml` and no grading-image digest. Every config resolves the grader through the mutable tag `ghcr.io/…/{task}:1.0`, so the authoritative grading environment can change under a published number without anything in the repo noticing. Tracked in `docs/REPRODUCING.md` → "Not yet automated". |
| "`ss_build.sh --continue` semantics" / "re-run skips completed instances" (KEEP #8) | `ss_build.sh` has no `--continue` flag; the `--continue` in that script is opencode's, used to resume a session across attempts *inside* one cell. `Runner.run_cell` re-seeds `start.md` and re-runs unconditionally, so re-running a config re-executes cells that already completed. Resuming a campaign today means hand-narrowing `benchmark.tasks` in a copy of the config (e.g. `configs/nl2repo-resume.yaml`). |
| "Pinned deps (lockfile)" (venue mapping) | Direct/build/dev dependencies are `==`-pinned in `pyproject.toml`, and the complete transitive resolution is committed in `uv.lock`. CI and the reproducing guide install with `uv sync --frozen --extra dev`, so lock drift is a hard failure rather than an implicit re-resolution. |
| "compute/cost disclosure … total tokens + dollar cost per experiment" (venue mapping) | Not recorded by the harness on any row or in any manifest. It is a per-experiment fill-in obligation only (`docs/REPRODUCING.md` → "Disclosure obligations"). |
| "Results are artifacts … others re-derive tables" (KEEP #3, #5) | Curated `results/` records and provenance are committable (ignore rules are root-anchored), and CI regenerates every committed report exactly. Historical rows still lack the complete artifact/provenance bundle needed to rebuild the run itself. |
| "archive the tagged release on Zenodo with a DOI" (venue mapping) | Not done; no tagged release, no DOI. |

What *is* in force, so the contrast is legible: the mandatory leak gate as an
allowlist on the verdict `clean`; the ban on model fallback in scored runs
(config rejected outright); cells scoped to the overlay version under test and
never pooled across it; the denominator check that grades a short collection
`degraded`; exclusive per-cell locking; host-only transcript attestation;
fail-closed build/score/objective identity checks; disposable scoring and
learning workspaces; strict lineage validation; publishable-row-only evidence
harvest; and the bootstrap/sign-test machinery in `sseval.stats`. Scoring also
uses an offline, dependency-free candidate install, import-origin preflight,
and an unprivileged networkless grading container. These are substitution and
configuration-forgery defenses, not a process-isolation claim: candidate code
still executes in the pytest process and can mutate its reporting state after
the preflight.

## SWE-Chain (second benchmark) — integration facts

- Paper: *SWE-Chain: Benchmarking Coding Agents on Chained Release-Level
  Package Upgrades*, [arXiv 2605.14415](https://arxiv.org/abs/2605.14415)
  (CUHK-ARISE, 2026-05). Distinct from ChainSWE (2607.02606).
- Code: https://github.com/CUHK-ARISE/SWE-Chain (Apache-2.0). Dataset:
  https://huggingface.co/datasets/mhlam/SWE-Chain (Apache-2.0; 155 rows:
  chain_id, step_id, package, prev_ver, next_ver, specs).
- Tasks: 12 upgrade chains over 9 Python packages; the agent's own step-k
  output is step k+1's input (state carries; compounding errors measured —
  a distinctive stressor for a self-evolving overlay).
- Eval: per-package Docker images, workspace at `/app`; golden target-version
  tests hidden from the agent (`oracle/`); metrics Resolving / Precision / F1
  over upgrade-related tests; one "Build+Fix" pass allowed for non-behavioral
  execution errors.
- Integration contract: add a headless CLI wrapper under the SWE-Chain repo's
  `agent/` dir (mirroring its claudecode/codex/opencode wrappers); pipeline is
  `load_dataset.py → run.sh <chain> <agent> <provider> <model> <effort> →
  eval.sh`. The harness snapshots workspace diffs itself — no patch format.
- Caveats: v1 benchmark (May 2026), no public leaderboard, chains are
  inherently sequential (parallelism is across chains, not steps).
