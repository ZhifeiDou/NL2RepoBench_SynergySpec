# Experiment protocol

> Draft — refined against conference reproducibility checklists as research
> findings land (see docs/DESIGN-NOTES.md).

## Hypothesis and conditions

The experiment measures whether the **SynergySpec self-evolving overlay**
improves a coding agent's ability to build a working library from a natural-
language spec, relative to the same agent without the overlay.

- **Unit of comparison (cell):** `(benchmark task, mode)` where
  `mode ∈ {direct, synspec}` — identical container image, model, prompts-
  modulo-method, budgets. `direct` is the ablation control.
- **Rollouts:** N ≥ 5 independent rollouts per cell. Rollout k uses
  `seed = base_seed + k` (recorded in the run manifest; note: closed-API model
  sampling is not seed-controllable — the seed controls harness-side choices
  and serves as a run identifier; variance is measured, not eliminated).
- **Model:** one pinned model id for every scored run in an experiment.
  Model fallback (switching model on the final attempt) is **forbidden** in
  scored runs — it confounds mode with model. It remains available for
  unscored smoke runs only.

## Pipeline (every scored run, no exceptions)

```
build (Docker, 3 mounts)  ->  score (grading container, golden tests from
GHCR image)  ->  leak gate (workspace + transcript)  ->  trajectory export
->  episode records  ->  index (results.jsonl + manifest)
```

A run is **invalid** unless: workspace purity check passed before the agent
started; the leak gate produced a clean verdict; the score stage produced a
parseable result. Invalid runs are recorded (never silently dropped) and
excluded from analysis; the invalidity rate is itself reported.

## Measurement

- Primary metric: golden-test pass rate `passed / total_collected` per run.
- Per-cell statistic: mean pass rate ± 95% CI over rollouts (bootstrap), and
  Wilson interval on pooled test outcomes as a secondary view.
- Comparative claim: paired per-task delta (synspec − direct) with a paired
  bootstrap CI and a sign test across tasks. A claim requires the CI to
  exclude zero.
- The expected test count from task metadata is asserted against
  `total_collected`; mismatch flags the run for review (collection errors
  can silently shrink the denominator).

## Contamination

Task specs name real open-source libraries that models have memorized. This
bounds what absolute numbers mean. Controls:

1. Golden tests exist only in the grading image — never in the agent's
   filesystem, container, or mounts.
2. The leak gate scans workspace and the full agent transcript for foreign
   paths, facade re-exports, and reference aliases; any HIGH+ finding
   invalidates the run.
3. Egress: `docker.egress=blocked` runs the build container on an internal
   network with a proxy allowlisting only the model API endpoint, so the
   agent cannot `pip download` / `git clone` the reference implementation.
   Runs must record which egress mode was active; headline numbers use
   blocked mode.
4. Papers must state the memorization caveat: comparative (mode-vs-mode)
   claims are the supported ones; absolute pass rates are upper bounds.

## Self-evolution (learn) runs

Episodes may only consume runs that are valid per this protocol. A policy
promotion requires a baseline arm — a lineage with fewer than 2 versions
abstains rather than promotes. Rewards are computed from golden-test results,
never from agent-authored test suites.

## Provenance

Every run's manifest records: harness git commit, ss_version,
opencode_version, builder image tag + digest, grading image digest, model id,
mode, task, rollout index, seed, egress mode, timestamps, and attempt/budget
consumption. `sseval report` regenerates every reported table from the
committed `results/` records; hand-edited numbers are a protocol violation.
