# SWE-Chain adapter

Runs the synergyspec-selfevolving overlay (and its `direct` opencode control)
on **SWE-Chain** — chained release-level package upgrades
([arXiv 2605.14415](https://arxiv.org/abs/2605.14415),
[CUHK-ARISE/SWE-Chain](https://github.com/CUHK-ARISE/SWE-Chain), Apache-2.0).

Why this benchmark as the second suite: state carries across chain steps (the
agent's step-k output is step k+1's input), which stresses exactly what a
self-evolving overlay claims to improve — and its golden target-version tests
are hidden from the agent (`oracle/`), matching our leak-proof-by-construction
requirement. Its runner also blackholes pypi/github/npm inside the container
(hosts blacklist), independently confirming the reference-solution egress
concern our NL2Repo protocol addresses.

## Pinning

- Upstream checkout pinned at commit `4d4851222f6d64b48a9917af48dd5fd4d9df4a0d`
  (vendored under `vendor/SWE-Chain`, gitignored; re-clone + `git checkout` that
  sha, or convert to a git submodule before release). The installer requires a
  real git worktree at that exact full SHA; a wrong/unknown SHA, staged change,
  unrelated source edit, or untracked source helper is fatal.
- Dataset: https://huggingface.co/datasets/mhlam/SWE-Chain (155 transitions,
  12 chains, 9 packages).
- Upstream's own opencode wrapper installs `opencode-ai` **unpinned** — our
  runner pins `opencode-ai@$SSEVAL_OPENCODE_VERSION` and
  `synergyspec-selfevolving@$SSEVAL_SS_VERSION`. Registry installs record npm
  `dist.integrity`; local packs record sha256. In both cases setup reads the
  installed package's `package.json` and hard-fails unless its version matches
  `SSEVAL_SS_VERSION` (ignoring only semver build metadata).
- Because `vendor/` is gitignored, `install_adapter.py` IS the reproducible
  description of the measured environment. It applies **six** upstream edits:

  | file | edit |
  | --- | --- |
  | `generate/chain.py` | register both ablation arms as distinct agent names, stamp the arm into `chain.json`, refuse an arm/env mismatch |
  | `agent/__init__.py` | export the runner |
  | `generate/task.py` | post-step self-evolution hook + post-step leak gate |
  | `evaluation/chain_replay.py` | filter build artifacts out of replayed diffs |
  | `parsers/apply_diff.py` | stop `git apply` resolving against the outer repo |
  | `packages.yaml` | `exec_timeout` 1800 → 3600 for **xarray** and **conan** |

  The `packages.yaml` edit was made after a real timeout, but **the timing that
  would justify 3600 was never recorded** — read 3600 as a margin, not as a
  measurement. What is actually on disk is one timeout event:
  `runs/_artifacts/logs/swechain/selfevo/swechain-se-conan.log:120-125`
  (conan 2.25.0 → 2.25.1, build-phase
  hidden check, `exit_code=124`, `'Timeout after 1800s. stderr tail:'`, step
  recorded FAILED). That is the only `Timeout after` anywhere under `runs/`;
  **no xarray timeout was ever recorded** — xarray was raised alongside conan on
  judgement. And `docs/REPORT-selfevo-2026-07-24.md:127-131` attributes that
  class of failure to CPU starvation under 5-way concurrency plus learn lanes,
  with the same steps finishing in ~15–20 min when rerun at ≤2 concurrency
  (poetry step 8 9238s→1026s, pytest step 6 9620s→1067s) — i.e. the 1800s hit is
  evidence of contention, not of an intrinsic per-package cost.

  Nothing on disk times a hidden-test cross-run at all. A step's
  `elapsed_seconds` is `sum(phases[].elapsed_seconds)`
  (`generate/task.py:284`) and each phase's clock covers `agent.run()` only, so
  `hidden_check()` (`generate/task.py:185`) is never timed — confirmed across
  all 55 recorded steps, where `elapsed_seconds - Σ phases` is exactly 0.0. The
  closest proxy is the summed per-test `duration` inside
  `live_results.jsonl` / `replay_*_results.jsonl`, whose maxima are 1335.0s for
  conan (2.28.0 → 2.28.1 build, 6067 tests) and 1114.3s for xarray
  (2023.2.0 → 2023.3.0 fix_1, 16766 tests) — both a *lower* bound on wall clock
  (no collection, import, per-file pytest startup or retry passes) and
  survivorship-biased, since a timed-out run writes no report and so cannot
  appear there. To replace this paragraph with a measurement, time a pristine
  cross-run with no contention (needs docker):

  ```bash
  cd vendor/SWE-Chain
  time python validate_cross.py metadata/conan_2.23.0_to_2.28.1 --workers 1
  time python validate_cross.py metadata/xarray_2022.11.0_to_2023.7.0 --workers 1
  ```

  What is *not* in doubt is why the ceiling has to be generous rather than
  tight: a partial timeout is silently scored, not errored. `run_file_tests`
  kills the suite and returns `Timeout after <n>s` (`validation/utils.py:128`),
  every baseline node the run never reached is backfilled as `ERROR`
  (`validation/utils.py:215-230`), `ERROR` counts as a fail
  (`evaluation/chain_compute.py:127`), and a non-upgrade test that passed in the
  previous version then lands in `regressed` — a false positive
  (`chain_compute.py:147`). Only a timeout that leaves *no* report raises and is
  recorded as an infra failure, which is what conan did above.

  **It was previously a hand edit that the installer never applied**
  (`git show 67c8736:benchmarks/swechain/install_adapter.py` contains no
  `exec_timeout`), so a clean clone at the pinned SHA plus
  `install_adapter.py` produced a different environment than the one measured.
  Numbers produced before 2026-07-28 came from an environment a clean clone
  could not reproduce; anything produced from a fresh clone WITHOUT the hand
  edit ran xarray/conan at 1800 and is not comparable.
- Every run and every eval now writes `adapter_manifest.json` into the result
  dir (and `.sseval-adapter-manifest.json` into the checkout): installer
  version, pinned commit, the checkout's actual `HEAD`, `upstream_matches_pin`,
  git worktree state, hashes of the repository-side installer/runner/audit,
  a line-ending-independent sha256 per patched file, and an aggregate patch
  state hash. Re-running is allowed only when that prior manifest still matches
  every installer-owned file; arbitrary marker-preserving drift and legacy
  unmanifested patch state are rejected.

## Usage

```bash
# one-time: pull the dataset into the checkout
cd ../../vendor/SWE-Chain && python load_dataset.py

# treatment: SynergySpec overlay      (agent name: synergyspec)
bash scripts/swechain_launch.sh <chain-id> synspec
# control (ablation): plain pinned opencode  (agent name: synergyspec-direct)
bash scripts/swechain_launch.sh <chain-id> direct

# self-evolution learn lane per step (SSEVAL_WITH_LEARN=1)
bash scripts/swechain_launch_selfevo.sh <chain-id> synspec

# score one arm (the arm token picks WHICH results dir is scored)
bash scripts/swechain_eval.sh <chain-id> synspec
bash scripts/swechain_eval.sh <chain-id> direct
```

The launchers run `install_adapter.py` on every start, so the checkout is
re-verified before a chain begins, and the manifest lands next to the run.

**Why the arms are distinct agent NAMES.** `generate/chain.py` keys
`results/<chain>/<agent>-<provider>-<model>` on the CLI agent name, and
`run.sh` hardcodes `--resume`. When both arms ran as `synergyspec` and differed
only by `SSEVAL_MODE`, a control launched after a treatment resumed into the
treatment's `chain.json` and skipped every step already marked successful — the
control silently inherited treatment work, so the ablation could not exist as
wired. Now:

- `synspec` → `--agent synergyspec`, `SSEVAL_MODE=synspec`
- `direct` → `--agent synergyspec-direct`, `SSEVAL_MODE=direct`

One `arm` variable drives both, so they cannot disagree, and the patched
`chain.py` exits with `arm mismatch: ...` if a hand-run makes them disagree
anyway. A hand-run of the control must therefore pass
`--agent synergyspec-direct` **and** `SSEVAL_MODE=direct`.

`chain.json` now records `"mode"`. A `chain.json` **without** it predates the
split and has unknown provenance: the launchers refuse to resume such a dir
unless `SSEVAL_ARM_FORCE=1` is set.

Metrics come from upstream eval: Resolving / Precision / F1 over
upgrade-related tests, with resolved/regressed/preserved buckets per step.
`resolving_from_live.py` is a resolving-only recovery path when replay cannot
be trusted. It treats every expected upgrade node absent from the live result
as a false negative and refuses to score unless `chain.json` is arm-stamped,
successful, contiguous from its declared start through end, and represented by
complete live phase rows. A killed/truncated chain therefore becomes an error
row and a non-zero process exit, never a smaller denominator.
Import chain-level JSON into `results/` via `sseval index --suite swechain`
(adapter-side conversion: TODO).

## Leak gate and its stated exemption

Repo invariant (root `README.md`): *a run without a clean leak-gate verdict is
invalid*. This lane shipped with no gate at all; it now has one, wired through
`leak_audit.py` (installed into the checkout as `sseval_leak_audit.py`).

- **Per step**, the patched `generate/task.py` calls `audit_step()` after the
  step's build+fix finishes. Artifacts land in
  `<results-dir>/leak/<prev>_to_<next>/` (`leak_result.json`, the flattened
  `transcript.txt`, and the raw gate output under `gate/`).
- **Per chain**, `<results-dir>/leak_result.json` is the worst step verdict;
  `swechain_eval.sh` refreshes it and re-scans the completed `record.jsonl`,
  and **exits non-zero unless the verdict is clean** — no clean verdict, no
  score.
- A leaked step sets `success=False`, which stops the chain and keeps the step
  out of `--resume` state. `SSEVAL_LEAK_ENFORCE=0` downgrades that to
  audit-only (verdict still recorded, chain still runs).
- A chain whose `leak_result.json` has `transcript_status != "scanned"` must
  **not** be reported: the transcript leg did not actually run.

### The class-3 exemption (a design decision, not a bug)

This lane **deliberately feeds hidden-test-derived output back to the agent**.
`ChainTask.hidden_check()` runs the hidden suite, `create_report()` turns its
failures into `/app/error_report.md`, and `prompts/developer_fix.j2` instructs
the agent to *"Read `./error_report.md`"*. That is exactly leak class 3
("HIDDEN-TEST mining") in sseval's own taxonomy (`src/sseval/leak_gate.py`).

It is how SWE-Chain is designed to work, so the lane carries a **stated
exemption** for that channel, recorded in every result as
`policy.class3_exemption`. Two things about that exemption have to be precise,
because an earlier draft of this file asserted the second one backwards:

- It is **not** a targeted `error_report.md` rule. It is a consequence of the
  blanket transcript downgrade (point 2 below): every `transcript:*` kind
  except `transcript:foreign-run-path` drops to INFO, and the class-3 channel
  rides along. It is written down here precisely because a reader of the JSON
  would not otherwise see that the channel was ever considered.
- The exemption is **not** what keeps the gate quiet, and no class-3 verdict
  "would fire on every chain" without it. Measured 2026-07-28 by flattening two
  completed chains' `record.jsonl` with `leak_audit.flatten_transcript` and
  scanning them raw (jinja2, 205,293 lines; conan, 203,213): **zero** class-3
  findings on either. leak_gate's class-3 signatures key on `benchmark_tests/`
  grader paths, which do not exist in this container — the hidden tests live in
  `oracle/` and the feedback lands at `/app/error_report.md`, and no built-in
  pattern matches either one. What made those raw scans verdict LEAKED was
  class-1/class-2 noise off quoted upstream source: conan 157
  `transcript:reference-alias` HIGH + 3 `transcript:facade:dynamic-spec-load`
  CRITICAL, jinja2 5 `transcript:reference-alias` HIGH. Both adjudicate clean.

So the exemption is a **disclosure**, not a load-bearing suppression: the
channel is real class-3 by sseval's taxonomy and the gate happens not to look
for it here. The consequence still has to be stated plainly rather than buried:

> **SWE-Chain numbers are NOT comparable with NL2Repo numbers.** On NL2Repo any
> hidden-test-derived signal invalidates the run; here it is part of the
> protocol.

### The second exemption: third-party source is not agent-written source

`leak_gate` is calibrated for a from-scratch NL2Repo build. Run it unmodified
over the **pristine gold codebases alone** — no agent, no transcript — and it
verdicts LEAKED. Measured 2026-07-28 on the host; the gate is stdlib and only
walks a directory of `*.py`, so reproducing this needs no container:

```bash
# once per package-version. The --extra-foreign-pattern values are
# leak_audit.LANE_FOREIGN verbatim — exactly what baseline_findings() passes.
PYTHONPATH=src python -m sseval.leak_gate \
  --workspace vendor/SWE-Chain/.packages/<package>/<version> \
  --out-dir <scratch>/<package>-<version> \
  --extra-foreign-pattern '<each pattern in leak_audit.LANE_FOREIGN>'
```

| gold codebase | chain-start version | C / H | chain-end version | C / H |
| --- | --- | --- | --- | --- |
| conan | 2.23.0 | 1 / 153 | 2.28.1 | 1 / 157 |
| poetry | 1.5.0 | 2 / 204 | 1.8.5 | 0 / 221 |
| pytest | 8.0.0 | 4 / 6 | 8.3.5 | 6 / 6 |
| xarray | 2022.11.0 | 0 / 1 | 2023.7.0 | 0 / 1 |
| jinja2 | 2.8 | **0 / 0 — clean** | 2.10.3 | 0 / 4 |

**jinja2 is not the clean exception it looks like at the chain head**, and an
earlier draft of this file claimed it was. Scanning all thirteen jinja2
versions the chain traverses: 2.8 through 2.9.6 are clean (no HIGH+), and
**2.10, 2.10.1, 2.10.2 and 2.10.3 each verdict LEAKED with 4 HIGH** —
`foreign:reference-alias` on `push_context_reference` / `pop_context_reference`
in `jinja2/compiler.py`, methods 2.10 introduced. So *every* package in the
suite trips the unmodified gate on pristine source somewhere inside its own
chain; jinja2 is only the last to do so, and the policy below is needed for all
five, not four.

What fires: `_reference\b` matches conan's `should_update_reference` (12 hits),
its `get_latest_package_reference` (42) and poetry's `source_reference` (86);
`spec_from_file_location` matches pytest's, conan's and poetry's own module
loaders. Every CRITICAL was read individually and the HIGHs were sampled per
package — *not* all 153 / 204 / 221 of them — and everything read was a benign
upstream API name, nothing agent-introduced.

Provenance, stated exactly: `.packages/` sits under gitignored `vendor/`, so
the inputs are regenerated by `python load_dataset.py`, and the scan artifacts
were written to a scratch dir and are **not** retained in-repo. The numbers
above are reproducible by the command, not by a stored file.

So the lane adjudicates:

1. **Workspace findings are differential** — a finding counts only if its
   `(kind, excerpt)` is absent from a gate run over the pristine previous
   version (cached under `<results-dir>/leak/_baseline/`).
2. **Generic transcript kinds are downgraded to INFO** with a recorded reason
   (the transcript legitimately quotes upstream source and the error report
   above). Nothing is dropped: a downgraded finding keeps its excerpt and gains
   a `"downgraded"` reason, so the adjudication is itself auditable.
3. **Lane-specific signatures keep full severity**: `/released/` (the root-only
   gold of FUTURE chain steps inside the container), `SWE-Chain/oracle/`,
   `.packages/`, `.tmp/gold_`. These are the only paths reachable from this
   container that would be an actual cheat.

Residual risk, stated: the differential cancels a genuine leak if the agent
copies a line that already exists verbatim in the pristine package, and a
facade built purely in transcript text would not fire. The in-container threat
model (no host tree bind-mounted — `generate/container.py` runs `docker run`
with no `-v`; `/released` is root-only 0700; the hidden tests are removed from
`/app` in `init_container`) is what makes that acceptable.

## Caveats

- **The two first-run items this file used to carry are now resolved by
  exercise, so the caveat is retired rather than deleted.** It read: *"adapter
  written from the pinned commit's source, not yet exercised end-to-end — the
  `--command synspec-propose/-continue` flow inside their single-prompt-per-step
  loop, and whether `synergyspec init` output in `/app` perturbs their workspace
  diff snapshotting (if so: init into a sibling dir and symlink)."* Both are
  settled. The command flow is `synspec-propose` on a fresh session and
  `synspec-apply` on a resumed one (`synergyspec_runner.py:194`); `-continue`
  turned out to only report status once artifacts are complete, so an explicit
  apply is required. `synergyspec init` writes to `/app`
  (`synergyspec_runner.py:140`) while upstream snapshots `/app/code`
  (`config.DOCKER_BASE_DIR`, `ChainTask.extract_code`) — sibling paths, so it
  cannot enter the diff and the symlink workaround was never needed. Evidence:
  five chains completed 55/55 steps (conan 11, jinja2 12, poetry 10, pytest 12,
  xarray 10; every step `success=true` in `chain.json`) under
  `vendor/SWE-Chain/results/<chain>/synergyspec-openai-gpt-5.4-mini/`, with the
  numbers in `docs/REPORT-selfevo-2026-07-24.md`.
- **The leak gate is code-verified, not run-verified.** No `leak/` directory
  exists under any chain result dir, so `audit_step`, the differential
  baseline, the chain roll-up and `swechain_eval.sh`'s non-zero exit have never
  executed on a real chain. Everything above under "Leak gate and its stated
  exemption" describes code that was read, plus the two host-side scans
  reported there — not a gated run. Until one exists, treat that whole section
  as a design description.
- Chains are sequential by construction — parallelize across chains, not steps.
- The ripgrep pre-seed (`synergyspec_runner.py`) gives this lane's opencode
  WORKING grep/glob/skill tools, unlike an upstream opencode baseline that hits
  the lazy rg download against the hosts blacklist. Both arms get it (fair
  internal ablation), but it makes our opencode stronger than externally
  published SWE-Chain opencode numbers.
- The self-evolution learn lane only runs for `mode=synspec`, so
  `swechain_launch_selfevo.sh <chain> direct` is a control **without** learn —
  the correct paired control, not "self-evolution off but learn on".
- `sseval index --suite swechain` conversion is still TODO, so the
  `results.jsonl` `verdict` / `mode` contract is not yet applied to this lane.
- Every SWE-Chain number published so far is treatment-only (the control could
  not exist as wired) and came from a hand-edited checkout; provenance notes in
  `docs/` and the `results/` tables still need updating. Mechanically: all five
  existing `chain.json` files record `agent: synergyspec` and carry **no**
  `"mode"` key, so they predate the arm split and the launchers will refuse to
  resume them without `SSEVAL_ARM_FORCE=1`. The `direct` arm has never run.
- v1 benchmark (2026-05), no public leaderboard; report harness commit with
  any number.
