# NL2Repo adapter

Tasks from **NL2RepoBench** (see ATTRIBUTION.md): build a working Python
library from a natural-language spec, graded against the upstream project's
own test suite.

## Layout

```
tasks/<name>/start.md            the ONLY file seeded into the agent workspace
tasks/<name>/test_case_count.txt expected golden-test count (asserted vs collected)
tasks/<name>/test_commands.json  grading commands run inside the grading container
tasks/<name>/test_files.json     workspace paths deleted before grading (agent's
                                 own tests cannot shadow the golden suite)
tasks/task_difficulty.csv        upstream difficulty ratings
```

## Leak-proofing (by construction, not convention)

1. The agent workspace is seeded with `start.md` only, asserted by
   `sseval purity` before the agent container starts (exit 2 on any extra
   file). This closes the old harness's host-lane leak, where the whole seed
   tree — golden tests included — was copied into the workspace.
2. Golden tests are **not in this repository**. Grading builds
   `FROM ghcr.io/multimodal-art-projection/nl2repobench/<task>:1.0` and copies
   the finished workspace in. The build container never sees that image.
3. Every scored run passes the leak gate (workspace + full transcript scan)
   or is `invalid`.

TODO before release: record each grading image's sha256 digest in a
`tasks/<name>/task.yaml` (pin by digest, not tag) and add the held-out canary
task recommended by the artifact research (never published in-repo).

## Known validity caveat

Specs name real libraries; absolute pass rates partly measure memorization
(see docs/PROTOCOL.md "Contamination" and ATTRIBUTION.md). Mode-vs-mode
comparisons under one pinned model are the supported claims.
