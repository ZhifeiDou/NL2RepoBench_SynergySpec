# Repository layout and retention

The repository separates maintained source, curated results, live experiment
state, and the legacy lab archive.

| Path | Purpose | Retention rule |
| --- | --- | --- |
| `src/`, `tests/` | Maintained harness code and tests | Tracked and reviewed |
| `configs/`, `scripts/`, `docker/` | Reproducible experiment inputs and tooling | Tracked and reviewed |
| `benchmarks/` | First-party task metadata and adapters | Tracked; third-party checkout stays under `vendor/` |
| `docs/` | Protocol, reproduction guidance, reviews, and reports | Tracked |
| `results/` | Curated results-as-data | Tracked; never mixed with live state |
| `runs/` | Local live and historical run state | Gitignored except for `runs/README.md` |
| `archive/` | Frozen pre-`sseval` lab snapshots | Gitignored except for `archive/README.md` |
| `vendor/` | Pinned external reference checkout | Local and gitignored |

## Live runs

Canonical run roots stay directly below `runs/` in one of these layouts:

```text
runs/<version>/<task>/rollout-N/<mode>/
runs/<experiment-slug>-<config-hash12>/<version>/<task>/rollout-N/<mode>/
```

Those paths can be recorded in manifests and curated result rows, so cleanup
must not rename them. The generated `runs/results_index.csv` also remains at
the root.

Everything operational rather than canonical belongs below
`runs/_artifacts/`:

```text
_artifacts/
├── control/swechain/{baseline,evaluation,selfevo}/
├── evidence/{hgm,provenance,swechain}/
├── logs/{build,hgm,nl2repo,swechain}/
├── scratch/hgm/
└── tools/
```

The launch scripts create these paths before writing. This keeps new logs and
PID records from accumulating beside run roots.

## Local generated state

`.venv/`, test/type/lint caches, `build/`, `logs/`, and `probe_ss/` are local
tool state. They are intentionally ignored and retained in place because
moving them can invalidate the active environment. Normal cleanup may delete
and recreate such paths, but this repository reorganization deliberately did
not do so because it was performed under a no-deletion requirement.

## Safe reorganization policy

- Never use `git clean` as an organizing tool.
- Do not rename canonical run roots or legacy archive snapshots.
- Move auxiliary artifacts only after checking for live writers.
- Compare regular-file SHA-256 values and link targets before and after a move.
- Update every script and documentation reference in the same change.
- Promote publication inputs into `results/`; do not publish directly from
  `runs/`.
