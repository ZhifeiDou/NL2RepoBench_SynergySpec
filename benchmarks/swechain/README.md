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
  sha, or convert to a git submodule before release).
- Dataset: https://huggingface.co/datasets/mhlam/SWE-Chain (155 transitions,
  12 chains, 9 packages).
- Upstream's own opencode wrapper installs `opencode-ai` **unpinned** — our
  runner pins `opencode-ai@$SSEVAL_OPENCODE_VERSION` and
  `synergyspec-selfevolving@$SSEVAL_SS_VERSION`, and records the overlay's npm
  `dist.integrity` into `/app/.sseval-ss-integrity` for the run manifest.

## Usage

```bash
# one-time: install + register the wrapper in the checkout
python install_adapter.py --checkout ../../vendor/SWE-Chain

cd ../../vendor/SWE-Chain
python load_dataset.py                      # pull specs from HF

# control (ablation): plain pinned opencode
SSEVAL_MODE=direct SSEVAL_OPENCODE_VERSION=1.17.7 \
  bash run.sh data/<chain>.jsonl synergyspec <provider> <model> <effort>

# treatment: SynergySpec overlay
SSEVAL_MODE=synspec SSEVAL_SS_VERSION=<ver> \
  bash run.sh data/<chain>.jsonl synergyspec <provider> <model> <effort>

bash eval.sh results/<chain>/<agent-model>/chain.json
```

Metrics come from upstream eval: Resolving / Precision / F1 over
upgrade-related tests, with resolved/regressed/preserved buckets per step.
Import chain-level JSON into `results/` via `sseval index --suite swechain`
(adapter-side conversion: TODO).

## Caveats

- First-run items to verify against upstream (adapter written from the pinned
  commit's source, not yet exercised end-to-end): the `--command
  synspec-propose/-continue` flow inside their single-prompt-per-step loop,
  and whether `synergyspec init` output in `/app` perturbs their workspace
  diff snapshotting (if so: init into a sibling dir and symlink).
- Chains are sequential by construction — parallelize across chains, not steps.
- v1 benchmark (2026-05), no public leaderboard; report harness commit with
  any number.
