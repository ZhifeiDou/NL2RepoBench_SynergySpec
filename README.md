# sseval

Reproducible evaluation harness for **synergyspec-selfevolving** coding-agent
experiments. Runs an opencode agent (with or without the SynergySpec overlay)
inside an isolated Docker container against benchmark tasks, grades the result
in a separate container holding the golden tests, audits every run for
contamination, and regenerates all reported numbers from committed run records.

> Status: under construction — extracted and hardened from the
> SS_nl2repo_smoking_test lab archive (2026-07).

## Design principles

1. **Isolation by construction.** The agent works in a container with exactly
   three mounts (workspace / read-only config / session data). Golden tests
   exist only in the grading image and are never present in, or mounted into,
   the build container. Workspace purity is checked before the agent starts.
2. **No number without provenance.** Every scored run emits a manifest (task,
   mode, model, seed, image digests, harness commit). Reported tables are
   generated from `results/` by `sseval report` — never written by hand.
3. **A run without a clean leak-gate verdict is invalid.** The leak gate is a
   mandatory pipeline stage, not an optional audit.
4. **Controls are first-class.** `direct` mode (same agent, no SynergySpec) is
   the paired ablation; N rollouts per cell with recorded seeds; one pinned
   model per experiment — model fallback is forbidden in scored runs.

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
docs/              PROTOCOL.md (experiment design), REPRODUCING.md (exact steps)
results/           committed results-as-data; papers' tables regenerate from here
runs/              (gitignored) live run state
tests/             harness unit tests
```

## Quickstart

```bash
pip install -e .
docker build -t ss-smoke-builder:<ssver> --build-arg SS_VERSION=<ssver> -f docker/builder.Dockerfile docker/
sseval run --config configs/default.yaml --set experiment.name=demo agent.ss_version=<ssver> agent.model=<model>
sseval report --results results/
```

(Fuller instructions land in docs/REPRODUCING.md as the port completes.)

## License

Apache-2.0 (see LICENSE). Task provenance and third-party attribution: NOTICE
and benchmarks/nl2repo/ATTRIBUTION.md.
