# sseval

Reproducible evaluation harness for **synergyspec-selfevolving** coding-agent
experiments. Runs an opencode agent (with or without the SynergySpec overlay)
inside an isolated Docker container against benchmark tasks, grades the result
in a separate container holding the golden tests, audits every run for
contamination, and regenerates all reported numbers from committed run records.

> Status: under construction — extracted and hardened from the
> SS_nl2repo_smoking_test lab archive (2026-07).

## Design principles

1. **Isolation by construction.** A build cell has exactly three ordinary
   mounts (workspace rw / config ro / session data rw), plus an optional
   read-only auth file. Golden tests exist only in the grading image. The
   separate post-score learn-only invocation may add one read-only mount: the
   harness-owned golden `objective.json` directly over its canonical
   test-evidence path. Learning runs against a disposable copy of the scored
   workspace. The objective seals the canonical build, score, leak, workspace,
   and host-transcript bytes; both the runner and learn-only path rehash them,
   and learn-only also requires its disposable workspace to match the scored
   candidate byte-for-byte. Only the resulting `policy/` and `episodes/` trees
   can become durable lineage. Workspace purity is checked before the agent
   starts, and an exclusive per-cell lock prevents two processes from mutating
   the same physical run root.
2. **No number without provenance.** Every scored run emits a manifest keyed by
   `(experimentId, configHash, version, task, mode, rollout)`, carrying the
   model, effective seed, build/score/leak outcome, and the paths of the
   artifacts each field came from. `configHash` covers both the canonical
   experiment YAML and the immutable snapshot hash of the complete mounted
   opencode config tree; that component is also recorded separately as
   `opencodeConfigHash`. Physical cell state is namespaced under
   `<run_root>/<experiment-slug>-<config-hash12>/...`, so campaigns with the
   same overlay version cannot overwrite one another. Reported tables come from
   `results/` by `sseval report` — never written by hand. *Provenance is not yet
   complete*: schema-5 rows record both configuration hashes, open egress, the
   builder image's content ID, and a hash of the captured builder-tool versions,
   but still carry no harness commit, grading-image digest, or scorer version.
   Historical schema-1 rows carry none of those newer fields. The report
   discloses the remaining gaps on its own tables. See docs/PROTOCOL.md →
   "Not yet enforced".
3. **A run without a clean leak-gate verdict is invalid.** The leak gate is a
   mandatory pipeline stage, not an optional audit, and it runs *before* the
   scorer. Its authoritative transcript is host-captured stdout/stderr stored
   outside both read-write mounts; agent-writable `opencode.db` data is
   supplemental and can reveal a leak, but cannot attest coverage. The scorer
   sanitizes a private workspace copy, disables pytest plugin autoload, and
   removes agent-authored startup/test shadows without changing the audited
   workspace. Its timeout cleanup uses the immutable container ID captured in
   a private cidfile, never a recyclable Docker name. Only the literal verdict
   `clean` attests a run; anything else, including a missing verdict, is
   un-attested and grades `invalid`. On the NL2Repo path this is enforced in
   the pipeline; the SWE-Chain lane audits per step via
   `benchmarks/swechain/leak_audit.py`.
4. **Controls are first-class.** `direct` mode (same agent, no SynergySpec) is
   the paired ablation; N rollouts per cell, with the seed recorded in
   `ss_build_result.json`; one pinned model per experiment — model fallback is
   forbidden in scored runs and a config that sets one is rejected. *No `direct`
   row has been indexed yet*, so the paired comparison currently has no data
   behind it (docs/PROTOCOL.md → "State of the recorded data").

## Layout

```
configs/           experiment configs (yaml); default.yaml documents every key
docker/            builder.Dockerfile — the agent toolchain image
scripts/           ss_build.sh — containerized build-attempt loop
src/sseval/        pipeline stages: score, leak_gate, trajectory, episode,
                   evidence, index, smoke, stats, report + cli entry point
benchmarks/
  nl2repo/         task specs + metadata (golden tests NOT redistributed;
                   see benchmarks/nl2repo/ATTRIBUTION.md)
  swechain/        second benchmark adapter (in progress)
docs/              protocol, reproduction, review, and repository-layout guides
results/           committed results-as-data; papers' tables regenerate from here
runs/              live run state; auxiliary artifacts grouped under _artifacts/
tests/             harness unit tests
```

Live cell artifacts use
`runs/<experiment-slug>-<config-hash12>/<version>/<task>/rollout-N/<mode>/`.
The append-safe aggregate remains `runs/<version>/results.jsonl`; its expanded
identity key keeps separate experiments/configurations distinct. A live cell
also owns the sibling `<mode>.sseval-lock` directory for the duration of its
run; another process that targets the same identity fails closed rather than
sharing state.

See `docs/REPOSITORY-LAYOUT.md` and `runs/README.md` before reorganizing local
experiment artifacts. Canonical run roots are provenance-bearing and stay in
place; logs, PID records, standalone evidence, and scratch copies belong below
`runs/_artifacts/`.

## Quickstart

```bash
python -m pip install --disable-pip-version-check uv==0.11.18
uv sync --frozen --extra dev
docker build -t ss-smoke-builder:<ssver> --build-arg SS_VERSION=<ssver> -f docker/builder.Dockerfile docker/
uv run --frozen --extra dev sseval run --config configs/<your-experiment>.yaml --opencode-config-dir configs/opencode --dry-run
uv run --frozen --extra dev sseval run --config configs/<your-experiment>.yaml --opencode-config-dir configs/opencode
uv run --frozen --extra dev sseval report --results results/
```

There is no `--set`: a config is passed whole and is **not** merged with
`configs/default.yaml`, so the file you pass must be complete. Copy
`configs/default.yaml` and edit it rather than overriding keys on the command
line. `--opencode-config-dir` is required. Start with `--dry-run`, which prints
the full cell plan and every stage command without running anything. At run
start the complete opencode config tree is copied to a temporary immutable
snapshot and hashed; links, embedded secret files, a missing top-level
`opencode.json`, or a tree that changes during snapshotting are rejected.
`uv.lock` pins the complete Python environment; `--frozen` refuses to rewrite
it or resolve a different dependency set.

(Fuller instructions: docs/REPRODUCING.md.)

## License

Apache-2.0 (see LICENSE). Task provenance and third-party attribution: NOTICE
and benchmarks/nl2repo/ATTRIBUTION.md.
