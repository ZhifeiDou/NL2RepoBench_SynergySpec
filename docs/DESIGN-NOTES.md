# Design notes: what this repo copies from good artifacts (and avoids from bad ones)

Compiled 2026-07-20 from a survey of top-tier eval artifact repos, official
venue standards, and the SWE-Chain benchmark. Sources cited inline.

## Patterns adopted (KEEP)

| # | Pattern | Exemplar | Where it lands here |
|---|---------|----------|---------------------|
| 1 | Per-instance Docker with layered builds; environments fully specified — conda/pip "latest" caused SWE-bench's original harness to drift by machine and forced a full Docker rewrite | [SWE-bench docker redesign](https://github.com/SWE-bench/SWE-bench/tree/0c0de95298dc502afa94b49bd8384e5f3ef81790/docs/20240627_docker) | `docker/builder.Dockerfile` (agent), per-task GHCR grading images |
| 2 | **Oracle run as a permanent regression test**: a known-good solution must always score 100% through the scorer | [SWE-bench experiments validation](https://github.com/SWE-bench/experiments) | `sseval oracle` CI lane (planned) |
| 3 | Results are artifacts: per-run `{output.jsonl, logs/, trajs/, manifest.yaml}`; leaderboard entries rejected without them | [swe-bench/experiments layout](https://github.com/SWE-bench/experiments) | `results/<experiment>/` layout + trajectory export |
| 4 | Single config file fully determines a run; `.env.example` for secrets | [SWE-agent](https://github.com/SWE-agent/SWE-agent), [AgentBench configs/](https://github.com/THUDM/AgentBench) | `configs/*.yaml` |
| 5 | Ship raw per-instance outputs so others re-derive tables | [HELM](https://github.com/stanford-crfm/helm), lm-eval `--log_samples` | trajectory + pytest logs in run artifacts |
| 6 | Pin the SUT itself: exact version + integrity hash, never `@latest` at container start; image tags encode SUT versions | [OpenHands/benchmarks](https://github.com/OpenHands/benchmarks) (`{SDK_SHA}-{INSTANCE_TAG}` tags, vendored SDK submodule) | builder image tag = ss_version; manifest records npm tarball sha512 |
| 7 | One benchmark = one subdirectory with identical CLI conventions | [OpenHands/benchmarks](https://github.com/OpenHands/benchmarks) | `benchmarks/{nl2repo,swechain}/` |
| 8 | Resumable runs (re-run skips completed instances) | [OpenHands swebench-infer](https://github.com/OpenHands/benchmarks/blob/main/benchmarks/swebench/README.md) | `ss_build.sh --continue` semantics, per-cell run dirs |
| 9 | Versioned task data with checksums, not loose browsable folders | [SWE-bench HF datasets](https://github.com/SWE-bench/SWE-bench), lm-eval | task metadata carries grading-image digests; specs versioned in-repo |
| 10 | Standard hygiene: LICENSE, CITATION, attribution, CI smoke-running every documented command | all six surveyed repos | LICENSE/NOTICE/ATTRIBUTION/CITATION.cff + CI (planned) |

## Anti-patterns avoided (AVOID)

1. **Underspecified environments** → numbers drift by machine ([SWE-bench's own
   pre-Docker harness](https://github.com/SWE-bench/SWE-bench/tree/0c0de95298dc502afa94b49bd8384e5f3ef81790/docs/20240627_docker)).
2. **Hardcoded external services** the eval silently depends on — AgentBench's
   SPARQL endpoint went down and killed the task
   ([#153](https://github.com/THUDM/AgentBench/issues/153)). Everything here is
   vendored in-image; egress is a recorded policy.
3. **Images without build context in-repo**
   ([AgentBench #152](https://github.com/THUDM/AgentBench/issues/152)).
4. **Harness micro-differences reported as the same number** — the
   Llama-65B MMLU 30-point discrepancy
   ([HF post-mortem](https://huggingface.co/blog/open-llm-leaderboard-mmlu)).
   Every table cites harness commit + config hash.
5. **Answer leakage into task statements** — "[The SWE-Bench
   Illusion](https://arxiv.org/html/2506.12286v3)" (up to 76% buggy-file
   identification from memorization; verbatim solution matches), and
   "[AI Agents That Matter](https://arxiv.org/abs/2407.01502)" (inadequate
   holdouts across agent benchmarks). Hence: leak gate mandatory, egress
   blocking, memorization caveat in PROTOCOL, and a held-out canary subset
   (planned) never published in-repo.
6. **Doc/entry-point drift after refactors** — OpenHands' own eval scripts
   pointed at pre-refactor paths
   ([PR #5223](https://github.com/All-Hands-AI/OpenHands/pull/5223)). CI must
   execute every README command.

## Venue-standards mapping (what "camera-ready" requires)

Distilled from the NeurIPS paper checklist & code policy, AAAI-26
reproducibility checklist, ICLR/ICML guidance, and ACM artifact badging
(v1.1). Hard requirements this repo commits to:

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
