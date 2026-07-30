# NL2Repo task provenance and attribution

The task specifications in `tasks/<name>/` (the `start.md` natural-language
specs, `test_case_count.txt`, `test_commands.json`, `test_files.json`) are
derived from **NL2RepoBench**:

- Repository: https://github.com/multimodal-art-projection/NL2RepoBench
- Grading images: `ghcr.io/multimodal-art-projection/nl2repobench/<task>:1.0`

## Golden tests are not in this repository — by design

The golden evaluation suites are the upstream projects' own test suites,
packaged inside the NL2RepoBench GHCR images. `sseval score` builds a grading
container `FROM` the task's image and copies the agent workspace into it at
evaluation time. This means:

1. the agent-under-test can never read the golden tests (they exist only in
   the grading image, which is never mounted into the build container), and
2. this repository does not redistribute upstream test suites, avoiding the
   license-compliance burden of carrying third-party code.

The task metadata currently records only the mutable `:1.0` grading-image tag,
not an image digest. Results are therefore **not** tied to an immutable
test-suite image; disclose this provenance limitation until per-task digests
are added and enforced.

## Upstream projects referenced by the task set

| Task | Upstream project | License (verify against upstream at release) |
|---|---|---|
| aiofiles | https://github.com/Tinche/aiofiles | Apache-2.0 |
| bleach | https://github.com/mozilla/bleach | Apache-2.0 |
| jsonlines | https://github.com/wbolster/jsonlines | BSD-3-Clause |
| math-verify | https://github.com/huggingface/math-verify | Apache-2.0 |
| unittest-parametrize | https://github.com/adamchainz/unittest-parametrize | MIT |

> NOTE: the license column is best-effort and MUST be re-verified against each
> upstream repository before any public release or paper submission. The
> `start.md` specs describe the upstream projects' APIs and may quote
> docstrings/signatures; they are distributed here under NL2RepoBench's terms
> with this attribution.

## Known validity caveat (disclose in any paper)

The task specs name real, widely mirrored open-source libraries. Frontier
models have seen these libraries during training, so absolute pass rates
partly measure memorization. Comparative claims (e.g. synspec vs direct mode
under an identical model) remain meaningful; absolute claims should be
qualified. See docs/PROTOCOL.md ("Contamination").
