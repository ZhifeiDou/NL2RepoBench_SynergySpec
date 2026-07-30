# Reproducing results

## Prerequisites

- Linux (primary; Windows via WSL2), Docker, bash, Python ≥ 3.10.
- A model API credential for the pinned model (see the experiment config).
- Use the committed `uv.lock`; do not resolve an ad-hoc global environment.

```bash
python -m pip install --disable-pip-version-check uv==0.11.18
uv sync --frozen --extra dev
uv run --frozen --extra dev pytest tests -q  # harness tests; no Docker
```

`uv sync --frozen` creates the project `.venv` from the checked-in transitive
lock and fails rather than silently changing it.

## 1. Build the agent image (once per overlay version)

```bash
docker build -t ss-smoke-builder:<ssver> \
  --build-arg SS_VERSION=<ssver> -f docker/builder.Dockerfile docker/
```

Published registry versions require no local package. For an unpublished
version, place exactly
`docker/pkg/synergyspec-selfevolving-<ssver>.tgz` in the build context and add
its SHA-256 entry to `docker/pkg/SHA256SUMS`; the builder verifies both the
filename/version match and the content hash. Tarballs are deliberately
gitignored, so historical configs that name an unpublished build are not
clean-clone reproducible unless that exact external pack is supplied.

## 2. Stage the opencode config

A directory mounted read-only into the build container at
`~/.config/opencode` — model/provider config and tool policy (deny external
directories, disable webfetch/websearch). A checked-in example is available in
`configs/opencode/`. Credentials go in an `auth.json` passed to
`ss_build.sh --auth-file`, never into the config dir or the repo.

`sseval run` requires a top-level `opencode.json`, rejects links/junctions and
embedded secret material anywhere in this tree, copies the complete tree to a
temporary immutable snapshot, and verifies that the source did not change
during the copy. The deterministic snapshot SHA-256 is recorded as
`opencodeConfigHash`. The campaign `configHash` covers both the parsed
experiment YAML and that snapshot hash, so changing any mounted configuration
file creates a different physical/result identity.

## 3. Run the experiment (NL2Repo)

```bash
cp configs/default.yaml configs/my-exp.yaml   # fill: experiment.name,
                                              # agent.ss_version, agent.model
uv run --frozen --extra dev sseval run --config configs/my-exp.yaml \
  --opencode-config-dir <staged-config-dir> --dry-run   # inspect the plan
uv run --frozen --extra dev sseval run --config configs/my-exp.yaml \
  --opencode-config-dir <staged-config-dir>             # execute
```

Per cell this seeds `start.md` (asserted by `sseval purity`), drives the
containerized build (`scripts/ss_build.sh`), exports the trajectory, runs the
leak gate, grades a private candidate copy (`sseval score`, golden tests from
the GHCR image), assembles the episode objective, optionally invokes
post-score `ss_build.sh --learn-only`, and indexes the result. Scored runs pin
one model; `agent.fallback_model` set in the config is a hard error.
Build cells use three ordinary mounts (workspace rw, config ro, session data
rw) plus optional auth ro. Learn-only adds one more read-only mount: the
harness-owned golden objective directly over its canonical workspace evidence
path, preventing the evolving agent from rewriting its reward. The host
captures agent stdout/stderr under `_host_attestation/`, outside both
read-write mounts; this is the authoritative transcript, while
`_ocdata/opencode.db` is supplemental leak evidence only. A schema-3 episode
objective seals the canonical build, score, leak, workspace, and host
transcript bytes. The runner rehashes all five before learning, and learn-only
additionally hashes its disposable workspace copy and requires it to match the
scored candidate.

The runner holds a sibling `<mode>.sseval-lock` directory for the whole cell.
A second process targeting the same physical identity fails closed rather than
sharing mutable state. It also deletes stale stage outputs before use and
requires build, score, objective, and final manifest identities/statuses to
agree with the planned task/version/mode/model/seed/rollout. A missing or
mismatched build record prevents scoring; any final manifest whose verdict is
not `valid` makes the campaign command fail.

The scorer never normalizes the live audited workspace. In a disposable copy,
it removes declared test paths and candidate-controlled pytest/Python startup
shadows, disables pytest plugin autoload, clears startup import paths, and
refuses to score if those protections cannot be established. Docker timeout
cleanup reads a strict 64-hex immutable container ID from a private cidfile and
never removes by mutable name. When learning is enabled, learn-only runs on
another disposable workspace copy; only validated `policy/` and `episodes/`
output is retained as `_learned_lineage`.

Cell state lives under:

```
runs/<experiment-slug>-<config-hash12>/<version>/<task>/rollout-N/<mode>/
```

The experiment/config namespace prevents campaigns sharing a version from
overwriting one another. Aggregate rows remain in
`runs/<version>/results.jsonl` and are keyed by the full
`(experimentId, configHash, version, task, mode, rollout)` identity; rows also
carry `opencodeConfigHash`, the pinned model, effective seed, open-egress
policy, builder image content ID, and captured builder-version hash.

Resume configs that set `agent.initial_lineage` are operator-local recipes:
the path must already exist, may be set only with both `with_learn` and
`sequential_lineage`, and must contain a non-empty `policy/` tree. Its complete
tree must consist of readable regular directories/files with no links,
junctions, or special nodes. Missing, empty, partial, unreadable, or redirected
lineage is a configuration/runner error, never a warning followed by a
mislabeled restart from the frozen seed.
The currently checked-in configs do not set `initial_lineage`; the
resume-named historical recipes deliberately restart from the frozen image
seed and say so in their comments. If an operator-local lineage recipe is ever
committed, CI's expected-exit list must mark it as a clean-clone rejection.

## 4. (Optional) Harvest completed-change evidence

```bash
uv run --frozen --extra dev sseval evidence \
  --smoke-root runs --version <ssver> --json
```

The harvester discovers both legacy and campaign-namespaced version roots, but
copies evidence only from publishable, fully attested schema-5-or-newer cells.
It requires an exact canonical `results.jsonl` row plus a valid manifest,
complete build, clean host-transcript leak attestation, correct denominator and
builder provenance, and matching hashed stage artifacts/identities. Historical,
malformed, linked, stale, invalid, or degraded cells are reported and skipped;
separate campaigns receive separate harvest keys. Change bytes must match the
tree digests sealed into the indexed build record. Snapshot promotion and
ledger replacement are atomic and serialized by an evolution-root lock, so
parallel invocations remain idempotent.

## 5. Generate the report

```bash
# Promote the aggregate plus the namespaced artifacts selected for release.
mkdir -p results/<experiment-name>
cp runs/<version>/results.jsonl results/<experiment-name>/
cp -r runs/<experiment-slug>-<config-hash12> \
  results/<experiment-name>/run-artifacts
uv run --frozen --extra dev sseval report --results results/ \
  --out results/<experiment-name>/REPORT.md
```

All tables in any writeup must come from `sseval report` output (seeded
bootstrap → byte-stable regeneration). CI regenerates each committed
`REPORT.md` and requires an exact diff.

## 6. SWE-Chain

See `benchmarks/swechain/README.md` (adapter install, pinned upstream commit,
per-chain commands).

## Disclosure obligations (fill per experiment)

Model snapshot id + access dates; sampling params; token/dollar cost; compute
host + wall-clock; harness commit; egress mode; invalid-run count. See
docs/PROTOCOL.md and docs/DESIGN-NOTES.md (venue-standards mapping).

## Not yet automated (roadmap)

- Oracle CI lane (known-good solution must score 100%). Existing CI installs
  the package, runs unit/static checks, dry-runs every config with an
  ignored-path-aware side-effect check, verifies reports, and validates the
  builder context.
- Enforced `docker.egress=blocked` network (compose file with model-API-only
  proxy). Until then the runner rejects `blocked`; only `open` is accepted.
- Grading-image digest pinning (`tasks/<name>/task.yaml`).
- SWE-Chain chain-level results conversion into `results/`.
