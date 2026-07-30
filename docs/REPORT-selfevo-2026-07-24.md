# SynergySpec self-evolution campaign — results (2026-07-24)

> **Historical local lab note—not a canonical `sseval report`.** The source
> paths named at the end of this file live under gitignored `runs/` and
> `vendor/` trees and are not shipped in committed `results/`. These numbers
> therefore cannot be regenerated from a clean clone and must not be cited as
> current results-as-data. The learning and attestation pipeline has also
> changed since this one-off campaign.

Version under test: **synergyspec-selfevolving @ 3.0.3-dev.sedfix1** (unpublished
local dev build, installed from `docker/pkg/…tgz`; registry latest is 3.0.2).
Agent: opencode 1.17.7, model `openai/gpt-5.4-mini`. Self-evolution learn lane
**ON** (`--with-learn`); policy carried forward sequentially (NL2Repo across
tasks; SWE-Chain across steps within a chain). Every run leak-clean where a
leak gate applies.

## 1. Headline

- **Both benchmarks ran end-to-end under the corrected setting.** NL2Repo 5/5
  tasks scored; SWE-Chain 5/5 chains, **55/55 steps** completed.
- **Self-evolution fires but never promotes at cold start.** Across **60
  episodes** (5 NL2Repo + 55 SWE-Chain), the outcome was `abstained` 59 times
  and `kept` once — **zero policy promotions**. This is by design: an episode
  is an A/B test needing a prior policy version as its baseline arm, and every
  run sits at policy **v0** with none. The online loop cannot bootstrap its own
  v1; that must come from the offline lane (`dream`/`propose-canonical` →
  `gate` → `promote`, human-gated).
- **The dev build lifts NL2Repo markedly on two tasks**; SWE-Chain is flat
  vs the 3.0.2 baseline (as expected — policy never changed).

## 2. NL2Repo — hidden-test pass rate (n=1 per cell, leak-gate CLEAN)

| Task | 3.0.2 (frozen policy) | 3.0.3-dev + self-evo | Learn outcome |
|---|---|---|---|
| aiofiles | 0 / 211 (0%) | **171 / 211 (81.0%)** | abstained |
| bleach | 64 / 448 (14.3%) | **86 / 205 collected (of 448)** | abstained |
| jsonlines | unscoreable (grading hang) | **22 / 27 (81.5%)** | abstained |
| math-verify | 115 / 192 (59.9%) | 100 / 192 (52.1%) | abstained |
| unittest-parametrize | 16 / 26 (61.5%) | 16 / 26 (61.5%) | **kept** |

The dev build closes the two worst 3.0.2 cells (aiofiles 0→81%, jsonlines
unscoreable→81.5%) — the async-pytest-config gap and the blocking-read grading
hang are both gone. These gains are the **dev build's workflow**, not
self-evolution (the policy never evolved). n=1: no significance claim.

## 3. SWE-Chain — resolving / recall (build+fix), live-based

Resolving = upgrade-related tests the agent made pass ÷ all upgrade-related
tests, per step, summed over the chain. Computed from `live_results.jsonl`
(the agent's own per-node results captured during the run) + the oracle.

| Chain | steps | 3.0.2 baseline | 3.0.3-dev + self-evo | build-only (dev) |
|---|---|---|---|---|
| jinja2 | 12/12 | 0.627 | 0.595 | 0.114 |
| poetry | 10/10 | 0.087 | 0.109 | 0.075 |
| pytest | 12/12 | — (paused) | 0.238 | 0.081 |
| xarray | 10/10 | — (paused) | 0.268 | 0.079 |
| conan | 11/11 | — (paused) | 0.086 | 0.067 |

The build→build+fix jump is large everywhere (e.g. jinja2 0.114→0.595): the
propose/apply pass lays a conservative-but-correct skeleton and the fix loop
delivers most new-version behavior — the same mechanism seen in 3.0.2. The two
comparable chains are flat vs baseline (self-evolution abstained throughout).

### 3b. Replay-based precision / F1 (recovered after two evaluator fixes)

The prev-version replay initially failed for every dev chain. Root-causing
found **two distinct evaluator defects** (details in §5):

1. Learn-lane installs regenerate build artifacts (`PKG-INFO`, `*.egg-info/`,
   `_version.py`) inside the workspace, so recorded phase diffs carried hunks
   for files absent from a clean base → the replay's atomic `git apply`
   crashed. Fixed by filtering artifact file-sections out of every diff before
   applying (they are regenerated at eval-install time and never graded).
2. `apply_diff` runs `git apply` with cwd inside the SWE-Chain checkout's
   `.tmp/`. For packages whose base tree has no `.git` of its own (PyPI
   sdists — xarray, poetry, pytest), git resolves patch paths against the
   **outer** repo root and silently skips every section with exit code 0 — the
   `patch` fallback never fires and the replay grades **pristine code**.
   GitHub-sourced trees (jinja2, conan) carry their own `.git` and were
   unaffected. Fixed by stopping upward repo discovery with
   `GIT_CEILING_DIRECTORIES`; the first (invalid) xarray eval was discarded
   and rerun.

| Chain | replay recall | precision | F1 (build+fix) | F1 (build-only) |
|---|---|---|---|---|
| jinja2 | 0.5946 | 0.8271 | **0.6918** | 0.2039 |
| xarray | 0.2680 | 0.5763 | **0.3659** | 0.1462 |
| conan | 0.0861 | 0.9688 | **0.1581** | 0.1247 |
| poetry | — live-based resolving only (see below) | | | |
| pytest | — live-based resolving only (see below) | | | |

Cross-validation: all three replayed chains reproduce their live-based
resolving exactly (jinja2 0.5946 vs 0.595, xarray 0.2680 vs 0.268, conan
0.0861 vs 0.086) — three independent confirmations that the live-based
numbers above are faithful, and (for xarray) that the fixed evaluator now
grades the real trees (the buggy run had read 0.007). Precision profiles
differ by chain: conan is conservative (precision 0.9688, little delivered),
xarray's fix loop recovers much more (recall 0.079→0.268) but breaks some
non-upgrade tests along the way (precision 0.5763). jinja2's 3.0.2-baseline build+fix F1
was 0.744 vs 0.692 for the dev run — flat-to-slightly-lower, consistent with
the resolving comparison (policy never evolved).

**Remaining caveat (poetry, pytest):** both chains were resumed mid-run after
load-induced timeouts, and their post-resume recorded diffs are computed
against a container state reconstructed by fuzzy `patch` application — probes
show they do not reapply onto any reconstructable base (rejects land in real
source files, with cascading failures in later steps). Replay-based
precision/F1 would grade the wrong tree, so these two chains report
**live-based resolving only**. Capture-time fix for future runs: exclude build
artifacts in DiffExtractor and make resume snapshot-based rather than
diff-replayed.

## 4. Self-evolution — why every episode abstained

Per-episode evidence (`evolution-result.json`): `advantage=null`,
`policyVersion=v0`, reason *"policy lineage … has < 2 versions (head v0); no
prior policy to rerun."* An episode scores the current policy (main arm)
against the previous policy version (baseline arm); at v0 there is no baseline,
so advantage is null and the reward agent abstains rather than mutate the
policy on one unpaired sample. Abstaining keeps v0, so the next episode is
again v0 → abstain. This is a safe design, not a defect; the first v0→v1
promotion is the offline lane's job. The one `kept` (NL2Repo
unittest-parametrize, last task) is the episode measuring the main arm and
electing to keep — still no promotion.

**60 episodes, 0 promotions** is the empirical confirmation that the online
per-step loop does not self-bootstrap.

## 5. Infrastructure — what broke and how it was fixed

The 5-chain SWE-Chain run surfaced (and this session fixed) several real issues:

- **CPU-starvation timeouts under 5-way concurrency + learn lanes.** 3/5 chains
  first failed on load-induced timeouts (hidden-check 1800s, agent 7200s). The
  same steps passed in ~15–20 min when rerun at ≤2 concurrency (e.g. poetry
  step 8: 9238s→1026s; pytest step 6: 9620s→1067s). Fix: low-concurrency
  reruns via `--resume`; heavy chains' hidden-check timeout bumped 1800→3600s.
- **Multi-container OAuth refresh race.** opencode refresh tokens rotate on
  use; concurrent containers share one, so one refresh 401s the others
  ("Token refresh failed: 401"), which killed conan. Fix: a token-harvest
  orchestrator copies a live container's valid token to the host before
  launching the next chain solo, plus a runner-level re-copy-and-retry.
- **Reward-agent model unset.** The episode's internal agents read the model
  from the opencode config, which pinned none → fell back to a Google default
  with no auth ("User not found"). Fix: pin `model`/`small_model` in the
  container config for learn runs.
- **Replay evaluator: silent `git apply` no-op (latent upstream bug).** SWE-Chain's
  `parsers/apply_diff.py` runs `git apply` with cwd set to the snapshot dir
  under `.tmp/` — a subdirectory of the SWE-Chain git checkout. When the
  snapshot has no `.git` itself, git resolves the patch's paths relative to
  the outer repo root, prints `Skipped patch '<file>'` for every section, and
  exits **0**, so `apply_diff`'s `patch -p1` fallback never runs and the
  "replayed" codebase is pristine. This is invisible in logs and poisoned the
  first xarray eval (replay recall 0.007 vs live 0.268; every fix_1 row
  byte-identical to its build row). Diagnosed by hand-replaying a snapshot
  into the eval container (patched function absent from the imported module)
  and confirmed by per-diff apply audits. Fix: pass
  `GIT_CEILING_DIRECTORIES=<snapshot parent>` to the `git apply` subprocess
  (verified: no-`.git` trees now patch; own-`.git` trees unchanged). This bug
  predates the self-evolution work — it affects any PyPI-sourced package's
  replay in an SWE-Chain checkout that is itself a git repo.
- **Replay evaluator: artifact hunks from the learn lane.** Recorded phase
  diffs included modification hunks for `PKG-INFO`/`*.egg-info/`/`_version.py`
  regenerated by learn-lane install checks; on GitHub-sourced trees (own
  `.git`, so `git apply` actually ran) these crashed the replay. Fixed with a
  file-section filter in `chain_replay.py` before every apply.
- Carried over from the NL2Repo dev run: venv chmod EPERM on the drvfs mount
  (fixed via WSL `metadata` automount), lineage-carry WinError 206 + prior-task
  contamination (carry only `policy/`+`episodes/`), leak-gate false positive on
  SS's own "benchmark_tests" guidance text (context-suppressed), and a
  venv-in-workspace scoring crash (pyvenv.cfg-based exclusion in `score.py`).

## 6. Caveats

- **n=1** per cell; no significance claims.
- **Self-evolution measured, not shown to help.** The lane runs end-to-end and
  abstains by design at v0. Demonstrating benefit needs: (a) the offline lane
  to seed v1, then (b) a follow-up campaign from v1 with a frozen-policy
  control arm.
- **SWE-Chain replay F1 is available for jinja2/xarray/conan only** (§3b);
  poetry and pytest remain live-based resolving-only (resumed-chain
  provenance).
- **rg fix present** in the dev SWE-Chain run (agent search tools worked),
  unlike the 3.0.2 baseline — a fairness improvement, but it means the two are
  not a perfectly controlled comparison.

## 7. Suggested next step

Run the **offline candidate pipeline** over the 60 accumulated learn reports
(`dream` / hint-aggregation → `gate` → `promotion-report`), review the gated
candidates, and promote one to seed policy **v1** — then a follow-up campaign
would exercise genuine online evolution (non-abstain outcomes) against a
frozen-policy control.

---
*Data: `runs/3.0.3-dev.sedfix1/**` (NL2Repo), `vendor/SWE-Chain/results/**`
(SWE-Chain dev),
`runs/_artifacts/evidence/swechain/swechain-3.0.2-baseline/**` (baseline),
`runs/_artifacts/evidence/swechain/swechain-selfevo-resolving.json` /
`runs/_artifacts/evidence/swechain/swechain-baseline-resolving.json`.
Resolving recomputed by `benchmarks/swechain/resolving_from_live.py`. Every
number regenerates from on-disk artifacts.*
