# Live run workspace

This directory contains local, gitignored experiment state. Keep the two kinds
of content separate:

```text
runs/
├── README.md
├── results_index.csv
├── <version>/...
├── <experiment-slug>-<config-hash12>/<version>/...
└── _artifacts/
    ├── control/       launcher PID and completion records
    ├── evidence/      standalone provenance and diagnostic bundles
    ├── logs/          launcher, build, HGM, and SWE-Chain logs
    ├── scratch/       retained post-run exercise copies
    └── tools/         one-off operational helpers
```

The version and experiment directories are canonical run roots. Do not rename
or manually reorganize them: manifests and curated results can identify those
paths as provenance. `results_index.csv` also stays at the root because the
indexer regenerates it there.

Auxiliary material belongs under `_artifacts/`, never loose beside canonical
run roots. Launchers in `scripts/` create the needed subdirectories.

Historical auxiliary artifacts were sorted into `_artifacts/` on 2026-07-30.
The operation moved files without changing their contents; no canonical run
root or curated result was moved.

## 2026-07-30 relocation map

Basenames were preserved:

| Former location | Current location |
| --- | --- |
| `runs/{aiofiles-rescore,designv2-smoke,nl2repo-campaign,selfevo-campaign}.log` | `_artifacts/logs/nl2repo/` |
| `runs/{hgm-smoke-imagebuild,imagebuild-20260728}.log` | `_artifacts/logs/build/` |
| `runs/{hgm-preview,hgm-run,hgm-run-direct}.log` | `_artifacts/logs/hgm/` |
| `runs/swechain-{conan,jinja2,poetry,pytest,xarray}.log` | `_artifacts/logs/swechain/baseline/` |
| `runs/swechain-eval-*.log` | `_artifacts/logs/swechain/evaluation/` |
| `runs/swechain-se-*.log` | `_artifacts/logs/swechain/selfevo/` |
| `runs/swechain-eval-*.pid` | `_artifacts/control/swechain/evaluation/` |
| `runs/swechain-se-*.pid` | `_artifacts/control/swechain/selfevo/` |
| `runs/hgm-*` evidence directories and checksum | `_artifacts/evidence/hgm/` |
| `runs/provenance-20260728/` | `_artifacts/evidence/provenance/provenance-20260728/` |
| `runs/swechain-3.0.2-baseline/` and resolving JSON | `_artifacts/evidence/swechain/` |
| `runs/prepull.sh` | `_artifacts/tools/prepull.sh` |

The move covered 72 regular files totaling 292,345,252 bytes. Every
destination file was checked against its source SHA-256 immediately after the
move, with zero missing files or mismatches.
