# Reproducing results

## Prerequisites

- Linux (primary; Windows via WSL2), Docker, bash, Python ≥ 3.10.
- A model API credential for the pinned model (see the experiment config).
- Run in a **clean virtualenv** — a polluted global site-packages (stray
  pytest plugins, dangling editable installs) can break tooling.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest tests -q                    # harness unit tests, no Docker needed
```

## 1. Build the agent image (once per overlay version)

```bash
docker build -t ss-smoke-builder:<ssver> \
  --build-arg SS_VERSION=<ssver> -f docker/builder.Dockerfile docker/
```

## 2. Stage the opencode config

A directory mounted read-only into the build container at
`~/.config/opencode` — model/provider config and tool policy (deny external
directories, disable webfetch/websearch). An example lands in
`configs/opencode/` (TODO). Credentials go in an `auth.json` passed to
`ss_build.sh --auth-file`, never into the config dir or the repo.

## 3. Run the experiment (NL2Repo)

```bash
cp configs/default.yaml configs/my-exp.yaml   # fill: experiment.name,
                                              # agent.ss_version, agent.model
sseval run --config configs/my-exp.yaml \
  --opencode-config-dir <staged-config-dir> --dry-run   # inspect the plan
sseval run --config configs/my-exp.yaml \
  --opencode-config-dir <staged-config-dir>             # execute
```

Per cell this seeds `start.md` (asserted by `sseval purity`), drives the
containerized build (`scripts/ss_build.sh`), then trajectory export, grading
(`sseval score`, golden tests pulled from the GHCR image), leak gate, episode
records, and indexing into `runs/<ver>/results.jsonl`. Scored runs pin one
model; `agent.fallback_model` set in the config is a hard error.

## 4. Generate the report

```bash
cp -r runs/<ver> results/<experiment-name>       # promote finished runs
sseval report --results results/ --out results/<experiment-name>/REPORT.md
```

All tables in any writeup must come from `sseval report` output (seeded
bootstrap → byte-stable regeneration).

## 5. SWE-Chain

See `benchmarks/swechain/README.md` (adapter install, pinned upstream commit,
per-chain commands).

## Disclosure obligations (fill per experiment)

Model snapshot id + access dates; sampling params; token/dollar cost; compute
host + wall-clock; harness commit; egress mode; invalid-run count. See
docs/PROTOCOL.md and docs/DESIGN-NOTES.md (venue-standards mapping).

## Not yet automated (roadmap)

- CI lanes: oracle run (known-good solution must score 100%) + doc-drift
  smoke (every command above executed with --dry-run at minimum).
- `docker.egress=blocked` network (compose file with model-API-only proxy).
- Grading-image digest pinning (`tasks/<name>/task.yaml`).
- SWE-Chain chain-level results conversion into `results/`.
