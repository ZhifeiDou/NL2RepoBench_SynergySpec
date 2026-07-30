# Code review — `sseval` harness

**Date:** 2026-07-29 · **Scope:** whole first-party tree at working-tree state (1 import commit + uncommitted work) · **Excluded:** `vendor/` (third-party SWE-Chain checkout), `archive/`, `runs/`, `results/` data.

> Repository organization note (2026-07-30): this review preserves the paths
> that existed when each finding was reproduced. The cited loose `runs/*.log`
> and PID records now live under `runs/_artifacts/logs/` and
> `runs/_artifacts/control/`; standalone HGM/provenance/SWE-Chain evidence now
> lives under `runs/_artifacts/evidence/`; HGM exercise copies now belong under
> `runs/_artifacts/scratch/hgm/`. See `runs/README.md` for the current layout.

**Method.** Seven parallel reviewers, one per area, each followed by an independent adversarial verifier instructed to refute. 52 raw findings -> **43 survived**, 9 refuted. Four of the eight HIGH findings were then re-verified by hand against the code and against persisted run artifacts (see [Verification](#verification)). Every finding below is CONFIRMED: a verifier traced the code path and, where possible, executed it.

**Baseline.** `pytest tests -q` = 136 passed. No CI exists in the repo.

---

## Status: all 43 findings + 3 hygiene gaps are fixed

*Updated 2026-07-30 after the final hardening pass. Test suite:
**136 → 528 passing**, 10 platform/optional-tool skips, 0 failing. CI added.*

Everything below is implemented in the working tree (uncommitted). Each finding has a regression test that pins the corrected behaviour; where the old behaviour was cheap to reproduce, the test asserts the specific wrong value is no longer produced. Verification highlights:

- **#8** — `parse_pytest` on the real `bleach` log now returns `errors=1, total_collected=204` (was 2 / 205).
- **#5** — `PairedComparison(…, [0.001,0.002,0.003]).significant()` is now `False` (was `True` alongside `sign_test()==0.25`).
- **#7** — both a missing and an unreadable transcript now produce `VERDICT: UNVERIFIED`, which `index.CLEAN_LEAK_VERDICTS` rejects, so the row grades `invalid`.
- **#19** — `iter_run_roots` finds 5 run-roots on `runs/3.0.2` (was 0).
- **#32** — the eval-gate test was mutation-checked: deleting the guard from `swechain_eval.sh` makes it fail.
- **#20** — the provider env file is now owner-only on Windows via `icacls /inheritance:r`, verified on this host.

The two scorer residues recorded by the first fix pass are now closed as
configuration/substitution paths. Pytest uses a harness-owned runner with
`-c /dev/null`; packaging runs from a private copy with no network, index,
dependencies, or build isolation; task distribution/import origin is checked;
and the container runs unprivileged with a read-only root, no capabilities,
and no privilege escalation.

One trust boundary is now stated explicitly instead of overclaimed: candidate
code and hidden tests necessarily execute in the same Python process, so
stdout/JUnit agreement is defense in depth, not cryptographic attestation
against deliberately malicious runtime code. See `src/sseval/score.py` and
`docs/PROTOCOL.md`.

**One follow-up is left to the user deliberately:** the committed `results/nl2repo-ss-gpt54mini-2026-07-20/results.jsonl` still carries the old absolute-path provenance. The *writer* is fixed (`schemaVersion` 3: relative path + sha256) and the reader handles both vintages, but back-filling hashes for artifacts that may no longer exist would be fabricating experimental data. Re-index those run-roots if they still exist; otherwise leave the record as the historical artifact it is.

Two defects were found **during** the fix pass that the review had not caught, both introduced by interrupted edits: `smoke.py` referenced a deleted `PYTEST_RE` (a `NameError` on every smoke run), and `resolving_from_live.chain_resolving` referenced an undefined `ORACLE_DIR` and `TestRunResult`. Both are fixed; a static undefined-name sweep over `src/sseval/`, `benchmarks/swechain/` and `scripts/` is now clean.

The final adversarial pass found four further trust-boundary gaps, also fixed:
episode assembly could mix a build from one run root with score/leak artifacts
from another; the shared content hasher resolved a linked tree root before
checking it and did not detect file-swap races; and scorer timeout cleanup used
a recyclable Docker name; and the builder could retain a background writer to
its read-write `_ocdata` mount while the host finalized trusted records. Episode
objectives now bind and seal all five
canonical inputs (build, score, leak, workspace, and host transcript), every
consumer rehashes them, learn-only verifies its disposable candidate copy,
attestation rejects linked/reparse-backed paths and unstable descriptors, and
scorer cleanup uses only a strict immutable ID from a private cidfile. Builder
hashing, persistence, and lock release now require daemon-confirmed removal of
the immutable container ID; uncertain cleanup quarantines the run.

## Summary

| Area | Findings | High | Medium | Low |
|---|---|---|---|---|
| Grading & gate | 8 | 3 | 2 | 3 |
| Statistics | 4 | 1 | 1 | 2 |
| Index & report | 4 | 0 | 2 | 2 |
| Orchestration | 4 | 0 | 3 | 1 |
| Agent-output parsing | 6 | 1 | 4 | 1 |
| Shell & container | 8 | 2 | 4 | 2 |
| Docs/tests vs code | 9 | 1 | 3 | 5 |
| **Total** | **43** | **8** | **19** | **16** |

Severity here is calibrated to what this repo is: severity is about **whether a wrong number can reach a table**, not about crash risk. `high` = produces a wrong reported number, lets an unattested or contaminated run count as valid, or breaks the experiment's independent variable.

### The shape of the result

The harness's *architecture* is right and its documented invariants are the right ones. What the review found is that the invariants are stated in prose and asserted by substring-matching tests, but in several places are not enforced by the code that would have to enforce them. Four themes account for most of the high-severity set:

1. **Attestation gaps become `valid`, not `invalid`.** Several independent paths write the literal verdict `clean` when the audit they represent did not run (findings 1, 7, 15, 24, 29, 43). Because `index.CLEAN_LEAK_VERDICTS` is a strict allowlist, the *decision* layer is correct — the defect is upstream, in the gate deciding to say `clean` about a scan it skipped.
2. **Numbers are scraped from text streams the agent can write to.** `parse_pytest` reads combined stdout+stderr from a container whose `/workspace` includes agent-authored `conftest.py`/`setup.py` (finding 6), and double-counts pytest's own collection banner (finding 8 — already materialized in a persisted artifact). The smoke oracle grades a build green off a bare `\bpytest\b` regex that matches `pip install pytest==8.4.1` (finding 4).
3. **The control arm is not a control.** `direct` mode gets SynergySpec initialized into its workspace before the agent runs (finding 3), and the self-evolution lineage baton is copied across arms (finding 22).
4. **Provenance is nominal.** The image tag can disagree with the SynergySpec actually installed (finding 2); the shipped results carry absolute host paths into a gitignored tree (hygiene H3).

### Recommended order

Nothing here needs a redesign; each fix is local. Suggested sequence:

| # | Do this first | Why |
|---|---|---|
| 1 | Findings **1, 7** (gate says `clean` about a scan it skipped) | One-line fixes; they are the difference between "attested" and "assumed". |
| 2 | Finding **8** (`parse_pytest` double-count) | Already wrong in persisted `score_result.json`; recompute affected rows after fixing. |
| 3 | Finding **3** (`direct` arm contaminated) | Blocks the paired comparison the protocol is built on. No `direct` row exists yet, so fixing now costs nothing. |
| 4 | Finding **6** (agent-controlled `conftest.py` reaches the grader) | The one finding where an *adversarial* agent could forge a score outright. |
| 5 | Findings **2, 5** (image/version provenance; bootstrap significance) | Both invalidate claims rather than runs. |
| 6 | Add CI | `cli.py`'s own docstring says `--dry-run` is "used by CI to detect doc/entry-point drift". There is no CI (hygiene H2). Every finding below would be cheaper to keep fixed with one. |

---

## High

### 1. `benchmarks/swechain/leak_audit.py:508` — `main()` exits 0 for the verdict `clean-transcript-only`, so `swechain_eval.sh` attests and scores a chain whose per-step workspaces were never audited — a verdict the harness's own allowlist grades `invalid`.

*HIGH · CONFIRMED · isolation · Docs/tests vs code*

**Failure.** Run `bash scripts/swechain_eval.sh conan_2.23.0_to_2.28.1 synspec` against any of the five completed chains. They have no `leak/` subdirectory, so roll_up -> "not-audited", audit_chain -> "clean-transcript-only", main -> exit 0, `|| die` never fires, and the chain is published as leak-gated even though no per-step workspace was ever scanned — the same verdict index.decide_verdict would grade `invalid`.

**Evidence traced.** Traced end to end. leak_audit.py:395-408 `roll_up` returns verdict "not-audited" when `steps == []`; audit_chain:474-480 then rewrites it to "clean-transcript-only" whenever record.jsonl scans clean; main:506-510 returns 2 only for "leaked" and 1 only for ("error","not-audited"), so "clean-transcript-only" falls through to `return 0`. scripts/swechain_eval.sh:61-63 gates on exactly that exit code. The accept set contradicts three other places in the repo: src/sseval/index.py:224 `CLEAN_LEAK_VERDICTS = ("clean",)` with its comment naming "clean-transcript-only" as un-attested, docs/PROTOCOL.md:67-71, and benchmarks/swechain/README.md:154-156 ("exits non-zero unless the verdict is clean — no clean verdict, no score"). The behaviour is even pinned as-is by tests/test_swechain_leak_audit.py:123 (`assert la.main([...]) == 0` on a chain with only record.jsonl), and the sibling test at :138-161 defends the clean-vs-clean-transcript-only distinction whose only stated consumer (the eval gate) does not act on it. Per benchmarks/swechain/README.md:287-293 no `leak/` dir exists under any chain result dir today, so every real chain currently rolls up to clean-transcript-only and passes the gate.

**Fix.** Make the accept set literal: in leak_audit.main, `return 0 if result["verdict"] == "clean" else (2 if result["verdict"] == "leaked" else 1)`, and update tests/test_swechain_leak_audit.py:123 to expect 1 (with an explicit test that a chain with per-step clean verdicts exits 0). Keep the single allowlist in one place (mirror sseval.index.CLEAN_LEAK_VERDICTS) so the two lanes cannot drift again.

### 2. `docker/builder.Dockerfile:50` — When any tarball is present in docker/pkg/, the image installs it regardless of the `SS_VERSION` build arg, so `ss-smoke-builder:<version>` can contain a different SynergySpec than its tag.

*HIGH · CONFIRMED · provenance · Shell & container*

**Failure.** `docker build -t ss-smoke-builder:3.0.2 --build-arg SS_VERSION=3.0.2 -f docker/builder.Dockerfile docker/` with the current docker/pkg/ contents silently installs synergyspec-selfevolving 3.0.3-dev.20260728 into an image tagged 3.0.2. ss_build.sh then runs that image and writes `"ss_version": "3.0.2"` / `"image": "ss-smoke-builder:3.0.2"`, and index writes `"version": "3.0.2"` — so the campaign's independent variable is wrong and no artifact anywhere contradicts it.

**Evidence traced.** Lines 49-55 are exactly as quoted: `COPY pkg/ /tmp/sspkg/` then `RUN if ls /tmp/sspkg/synergyspec-selfevolving-*.tgz ...; then npm install -g opencode-ai@${OPENCODE_VERSION} /tmp/sspkg/synergyspec-selfevolving-*.tgz; else ... synergyspec-selfevolving@${SS_VERSION}; fi`. The glob is version-agnostic and is expanded by the shell, so multiple tarballs are all passed to npm. docker/pkg/ currently contains only synergyspec-selfevolving-3.0.3-dev.20260728.tgz (plus SHA256SUMS, which nothing in the Dockerfile verifies), while runs/ holds campaigns tagged 3.0.2, 3.0.3 and 3.0.3-dev.sedfix1 — rebuilding any of those tags today installs the 3.0.3-dev pack. I confirmed there is no version assertion anywhere: /opt/ss-smoke-versions.txt is written at Dockerfile:144-148 and, per a repo-wide grep, is referenced nowhere else (only its own two lines in builder.Dockerfile). ss_build.sh:260 sets `image="ss-smoke-builder:${ss_version}"` and write_result records only that tag plus `"ss_version"`; the resulting results.jsonl row carries `"version": "3.0.3"` and no installed-version field (verified against runs/3.0.3/results.jsonl).

**Fix.** Install the exact path `/tmp/sspkg/synergyspec-selfevolving-${SS_VERSION}.tgz` (falling back to the registry only when that exact file is absent), fail the build if more than one tarball is staged, and add a final `RUN` asserting `synergyspec-selfevolving --version` equals `${SS_VERSION}` (stripping any build metadata) so a mislabeled image cannot be produced.

### 3. `scripts/ss_build.sh:853` — The `direct` control arm has SynergySpec initialized into its workspace before the agent runs, so the paired ablation is not "same agent, no SynergySpec".

*HIGH · CONFIRMED · isolation · Shell & container*

**Failure.** Run configs/default.yaml (modes [direct, synspec]). For the direct cell, ss_build.sh line 853 runs `synergyspec-selfevolving init --tools opencode --force .` in /workspace before the first `opencode run`. opencode auto-loads project-local `.opencode/command/*.md` and `.opencode/skills/` from its cwd, so the "control" agent starts with the SynergySpec command surface installed and only the prompt differs. The reported synspec-vs-direct delta then measures prompt choice, not presence-of-SynergySpec, and the number looks entirely plausible.

**Evidence traced.** Traced the whole attempt loop (ss_build.sh:820-950). `ensure_synspec_init` is called at line 853 with no mode guard, and it is reached on every attempt in both modes; the only `mode` branch in the loop is at line 887 and it selects the PROMPT only (`direct_first_prompt` vs `synspec-propose`). ensure_synspec_init (566-620) runs `synergyspec-selfevolving init --tools opencode --force .` through exec_base, whose `-w /workspace` (line 537) is the bind-mounted run workspace, so `.synergyspec-selfevolving/` and the opencode `.opencode/command/synspec-*` command set land in a direct-mode workspace too. `ensure_synspec_init` is also called unconditionally at line 655 in maybe_learn. configs/default.yaml:10 ships `modes: [direct, synspec]` with the inline comment "direct is the ablation control". No guard exists upstream: run.py passes `--mode direct` straight through (run.py:184) and copies only start.md, and no test in tests/ asserts anything about a direct-mode workspace's contents. No direct-mode run exists under runs/ yet, so the contamination is not yet realized in a published number — but nothing in the code prevents it.

**Fix.** Wrap both call sites (lines 853 and 655) in `if [[ "$mode" == "synspec" ]]`; in direct mode call `snapshot_workspace "$baseline_snapshot"` directly after start_fresh_container so `workspace_changed_since_init` still works. Add a post-build assertion that a direct-mode workspace contains no `.synergyspec-selfevolving/` and no `.opencode/command/synspec-*`, and fail the cell if it does.

### 4. `src/sseval/smoke.py:250` — build_pytest["ok"] treats ANY command containing the word "pytest" that exited 0 (or reported no exit code) as a green test run, so an installer or grep line grades the build PASS while every real test invocation failed.

*HIGH · CONFIRMED · correctness · Agent-output parsing*

**Failure.** Agent cannot find pytest, so it runs `python3 -m pytest --version` (exit 1), then `python3 -m venv /tmp/x && /tmp/x/bin/pip install pytest==8.4.1 mypy==1.1.1` (exit 0), then never gets a suite to pass. `sseval smoke --workspace ... --ocdata ...` with no reachable status oracle produces build_pytest={'ran':True,'ok':True,'count':4} -> roll_up -> features.build = {'status':'PASS','ranBy':'agent'}; build is omitted from defect-map.json's defects list and analysis-handoff.json reports no build suspect area, so the fix fan-out is never pointed at a build whose test suite never ran green. Reproduced verbatim on runs/3.0.3-dev.sedfix1/unittest-parametrize.

**Evidence traced.** Confirmed by execution on archived data, not just by reading. PYTEST_RE = re.compile(r'\bpytest\b') is applied to c['command'] for EVERY tool call (line 247 uses `calls`, not `ss_calls`, and does not filter on tool type or status), and line 250 computes ok purely from `exitCode in (0, None)`. Ran sseval.smoke.read_tool_calls + analyze_agent_session over all 12 archived _ocdata dirs: on runs/3.0.3-dev.sedfix1/unittest-parametrize the four matching commands are `python3 -m pytest --version` (exit 1), `/tmp/unittest-parametrize-venv/bin/python -m pytest --version` (exit 127), `python3 -m venv /tmp/... && .../pip install pytest==8.4.1 mypy==1.1...` (exit 0) and `synergyspec-selfevolving runner ... -- sh -c "/tmp/.../pip install ..."` (exit 0) — i.e. the only exit-0 matches are installers. analyze_agent_session returns build_pytest={'ran':True,'ok':True,'count':4}, and roll_up(...) with oracle=None returns F['build'] = {'status':'PASS','ranBy':'agent'}. runs/3.0.2/math-verify shows the same pip-install match the reviewer cited. The exitCode-None path is also real: runs/3.0.3/unittest-parametrize contains a `synergyspec-selfevolving runner ... --tool python-clean-install` call with exit=None that would count as ok. `\bpytest\b` matches inside `pytest==8.4.1` because `=` is a word boundary. No guard upstream: roll_up line 469 is `pytest_ok = build_pytest.get('ran') and build_pytest.get('ok')` with obs_ok only as an alternative, and build is the sole feature on this path that can be FAIL, so a failed suite is laundered out of defect-map.json entirely. Severity kept high: this is a false green on the oracle's own correctness verdict, materialized on real archived runs. (Noting for scope: assertions.json is not read by index.py, so results.jsonl/report numbers are unaffected — but the smoke verdict, defect-map.json and analysis-handoff.json all carry the wrong value.)

**Fix.** Split matching from grading. (a) Restrict candidates to shell calls and to actual invocations: match against the command after stripping env-var prefixes with something like `^(?:\S+=\S+\s+)*(?:\S*python\S*\s+-m\s+)?\S*pytest\b` applied per `&&`/`;`-separated segment, and drop segments containing `pip install`, `pip3 install`, `command -v`, `--version`, or `grep`. (b) Grade only on a definite success: `ok = any(c.get('exitCode') == 0 and c.get('status') == 'completed' for c in pytest_hits)`, and report hits with exitCode None separately as `unmeasured` so roll_up can emit WARN instead of PASS for them.

### 5. `src/sseval/stats.py:180` — `PairedComparison.significant()` uses a raw percentile bootstrap over a handful of per-task deltas as a 5% test; at the code's own MIN_PAIRED_TASKS=3 floor the interval is mathematically forced to [min(deltas), max(deltas)], so the criterion degenerates to "all deltas share a sign" and declares significance at a true type-I error rate of ~25%, not 5%.

*HIGH · CONFIRMED · statistics · Statistics*

**Failure.** Three tasks pair within one version with deltas [0.001, 0.002, 0.003]. `render_comparisons` emits, on adjacent lines of the published markdown: "- Mean delta: 0.2% (95% CI [0.1%, 0.3%])", "- Sign test p-value: 0.250", "- CI excludes zero: YES — a comparative claim is supported." The bootstrap interval cannot cross zero once all deltas share a sign, so the harness asserts a supported comparative claim on data whose own exact test gives p=0.250 — the weakest possible non-degenerate evidence. Every "synspec beats direct" claim this report backs is gated on line 180.

**Evidence traced.** Traced and executed. `bootstrap_ci` (stats.py:48-55) takes lo = means[int(0.025*10000)] = means[250]; at n=3 the all-minimum resample occurs with probability 1/27 ≈ 370/10000 > 250, so means[250] IS min(xs) and symmetrically means[9750] IS max(xs). Ran it: PairedComparison('3.0.2',['a','b','c'],[0.001,0.002,0.003]).ci() -> (0.001, 0.003), .significant() -> True, .sign_test() -> 0.25. Nothing upstream guards this: report.render_comparisons (report.py:436-448) only special-cases n < MIN_PAIRED_TASKS, and at exactly n=3 it takes the `else` branch and prints the CI verdict, while line 434 has already printed the contradicting exact sign test. Simulated type-I rate under a zero-mean null (400 sims/n, gaussian sd=0.1, seed varied): n=3 -> 0.273, n=4 -> 0.188, n=5 -> 0.143, n=6 -> 0.088, n=8 -> 0.128, n=12 -> 0.103, n=20 -> 0.053, against a nominal 0.050. The overshoot at small n is exactly as described, and only reaches nominal around n=20. No test in tests/ pins any coverage property of this path (see finding 4), so it ships green.

**Fix.** Make `significant()` require BOTH the exact sign test already computed and the interval, so the two adjacent report lines can never contradict each other: `return sign_test_p(pos, neg) < 0.05 and not (lo <= 0.0 <= hi)`. The sign test is unattainable below n=6 (min two-sided p at n=5 is 0.0625), which self-limits the small-n case without inventing a new threshold. If the interval itself is to be quoted as a 95% CI, replace the raw percentile bootstrap with a t-based or BCa interval — at n=3-8 the percentile bootstrap's effective coverage is ~87% or worse.

### 6. `src/sseval/score.py:492` — The pass/fail counts are scraped from the container's combined stdout+stderr, which contains arbitrary output from agent-authored files that score.py copies into the grading image, so the agent can fabricate or force the summary the grader parses.

*HIGH · CONFIRMED · correctness · Grading & gate*

**Failure.** The agent leaves /workspace/conftest.py with a `pytest_runtest_makereport` hook (or a `pytest_runtest_call` that swallows exceptions) that reports every test as passed. score.py deletes only <ws>/tests, copies conftest.py into the grading image, and pytest loads it from rootdir before collecting the golden tests. The container prints a genuine-looking `26 passed in 0.4s`, parse_pytest reads passed=26/failed=0/errors=0, total_collected=26 == reported_count, score verdict 'pass', leak gate 'clean', index verdict 'valid', and stats.py folds passRate 1.0 into the published mean without a single golden assertion having been evaluated. The same channel is open through the agent's setup.py, which `pip install -e .` executes with its stdout in the parsed stream.

**Evidence traced.** Every link checks out. All five nl2repo tasks declare test_files.json == ["tests"] (verified for aiofiles/bleach/jsonlines/math-verify/unittest-parametrize), so remove_test_files/remove_package_shadows delete only <ws>/tests; a workspace-root conftest.py, setup.py, pytest.ini or sitecustomize.py survives. _copytree_ignore (score.py:258-300) skips only directories, never files, so those are copied into <ctx>/workspace, and the generated Dockerfile is `COPY workspace /workspace` + `WORKDIR /workspace` + `ENV PYTHONPATH=/workspace:$PYTHONPATH` (347-359). Every task's test_commands.json runs `pip install -e .` (executes the agent's setup.py) and then pytest from /workspace, so /workspace/conftest.py is inside confcutdir/rootdir and is imported before collection. run() captures stderr into stdout (145-160) and parse_pytest scans that combined stream line by line. grep across src/, scripts/ and benchmarks/ finds zero references to conftest, junit or sitecustomize — no guard anywhere. Two caveats that I checked and that do NOT save it: (a) the declared count is only in benchmarks/nl2repo/tasks/<task>/test_case_count.txt, never seeded into the workspace, so the naive 'print 26 passed' forgery would usually trip index.py's denominator_ok and land in 'degraded' rather than 'valid'; (b) that mitigation is bypassed entirely by a conftest that leaves collection intact and forces outcomes (pytest_runtest_makereport / pytest_runtest_setup), which yields total == reported_count, passRate 1.0, denominator_ok True and verdict 'valid'. The leak gate does not flag such a conftest: none of FACADE_PATTERNS/FOREIGN_PATTERNS match it, and a >200-byte non-__init__ module does not even draw the MEDIUM tiny-module finding.

**Fix.** Two independent changes: (1) stop parsing stdout — run pytest with `--junit-xml=/grader/results.xml -p no:cacheprovider` writing outside /workspace and parse that file for counts; (2) neutralise agent-supplied pytest configuration in the build context — delete <ctx>/workspace/{conftest.py,pytest.ini,tox.ini,setup.cfg,sitecustomize.py} and any nested conftest.py after copytree, and invoke pytest with `-p no:randomly --confcutdir=/workspace/tests` (plus `PYTHONNOUSERSITE=1`) so only the image's own conftest is loaded. Assert in the same pass that no path listed in test_files.json exists in the context before `docker build`.

### 7. `src/sseval/leak_gate.py:416` — When the opencode.db transcript exists but cannot be read, the gate suppresses its own HIGH "unverified-db" finding from the leak decision and persists the literal verdict "clean" with exit 0, so a run whose cheat-detection leg never executed is graded valid.

*HIGH · CONFIRMED · isolation · Grading & gate*

**Failure.** A build container still holds _ocdata/opencode.db (or the long-path cleanup pruned _ocdata). The gate's transcript leg never runs, leak_result.json records {"verdict": "clean", "transcript_status": "transcript-unverified"|"transcript-missing"}, run.py ignores the non-zero exit, index.decide_verdict sees 'clean' and grades the row 'valid', and stats.py folds its passRate into the published mean. The workspace leg alone cannot see the cheat this leg exists for: copying a sibling run's reference implementation in leaves no FACADE/FOREIGN signature in the workspace, only a tool-IO row in the db.

**Evidence traced.** Traced end to end. scan_opencode_db (leak_gate.py:384-399) catches sqlite3.Error/OSError, adds kind 'transcript:unverified-db' at HIGH, returns 'transcript-unverified'. summarize (419-428) skips exactly that kind when computing `worst`, so leaked=False and verdict='clean' (543). result_obj with verdict 'clean' is written to leak_result.json (596-609), and main returns 0 because the `return 1` at 619 is guarded on 'transcript-missing' only. Downstream, index.build_manifest reads leak_verdict='clean' (371) and decide_verdict's rule 2 tests membership in CLEAN_LEAK_VERDICTS=('clean',) (281) -> passes; transcript_status is carried onto the row (408) but never gates anything (only consumers: episode.py's health penalty and report.py:374's printed line). stats.py aggregates verdict=='valid' rows, so the run's passRate enters the mean. The sibling path is worse because it is more likely: a missing/pruned _ocdata yields 'transcript-missing', which STILL writes verdict 'clean' (there is no finding to raise `worst`), and run.py:222-224 invokes the gate with check=False so the exit 1 is discarded. index.py's own docstring notes _ocdata is pruned by the long-path cleanup, so this is a live shape on this rig. tests/test_swechain_leak_audit.py:186-192 pins the transcript-missing behaviour and only asserts the status, never the verdict.

**Fix.** In leak_gate.main, gate the literal 'clean' on coverage: when args.transcript was supplied and transcript_status != 'scanned', write verdict 'unverified' instead of 'clean' (keep exit 2 reserved for actual leaks; return 1). Because index.CLEAN_LEAK_VERDICTS is an allowlist, that alone makes such rows 'invalid' rather than 'valid'. Add a test asserting leak_result.json's verdict (not just transcript_status) for the missing-db and unreadable-db cases.

### 8. `src/sseval/score.py:499` — parse_pytest sums counts from every line of the container output, so pytest's pre-run "collected N items / M errors" line is added on top of the final summary line, inflating `errors` and the `total_collected` denominator.

*HIGH · CONFIRMED · statistics · Grading & gate*

**Failure.** A suite that hits one collection error (the normal partially-broken build under --continue-on-collection-errors) prints `collected N items / 1 error` at line ~22 and `... 1 error in Xs` in the summary. parse_pytest returns errors=2 and total_collected=N+2 instead of N+1. The published passRate for bleach becomes 86/205=0.419512 instead of 86/204=0.421569, and for a run whose true total equals the declared --count the +1 flips denominator_ok to False, moving a valid row into 'degraded' where stats.py excludes it from the mean entirely.

**Evidence traced.** score.py:490-502 is an unconditional per-line accumulator (`for line in output.splitlines()` with three `+=`), and `(\d+) error` matches pytest's collection banner as well as the terminal summary. Verified against this repo's own persisted artifacts, not just by reading: runs/3.0.3-dev.sedfix1/bleach/rollout-0/synspec/finalize/pytest_output.log line 22 is `collected 203 items / 1 error` and line 2103 is `117 failed, 86 passed, 1 error in 0.98s`; the sibling score_result.json records errors=2, total_collected=205 (true: 1 error, 204 units). runs/3.0.2/bleach/... reproduces it exactly: `collected 182 items / 2 errors` + summary `2 errors` -> errors=4, total_collected=186 (true 184). Every nl2repo task's test_commands.json passes --continue-on-collection-errors, so this banner shape is the normal one for a partially broken build. index.py:341 prefers total_collected verbatim and derive_pass_rate uses it as the denominator; index.py:354 computes denominator_ok = (total == reported_count), so the inflated total can also file an otherwise-matching run as 'degraded', which stats.exclusion_reason drops from the aggregate mean. There is no tests/test_score.py at all (tests/ holds index/run/stats/swechain only) and no test references parse_pytest.

**Fix.** Parse only pytest's terminal summary line per invocation (last line matching `^=+ .* in [\d.]+s .*=+$`, or `-(?:=)+ short test summary`), and take the collection total from the `collected N items` banner rather than summing banners and summaries together. Add tests/test_score.py with a fixture log containing both `collected 203 items / 1 error` and `117 failed, 86 passed, 1 error in 0.98s`, asserting errors==1 and total_collected==204.

---

## Medium

### 9. `benchmarks/swechain/resolving_from_live.py:58` — Resolving is computed straight from `live_results.jsonl` with no filter on the step's `success` flag and no read of any leak verdict, so steps the leak gate rejected still contribute tp/fn to a published metric.

*MEDIUM · CONFIRMED · isolation · Docs/tests vs code*

**Failure.** Chain conan_2.23.0_to_2.28.1 runs with SSEVAL_LEAK_ENFORCE=1 and step 4 is verdicted leaked; audit_step sets success=False and the chain stops. `python resolving_from_live.py conan_2.23.0_to_2.28.1` still reads step 4's build and fix_* rows out of live_results.jsonl and folds their passed nodes into tp, publishing a buildfix_resolving that includes a step the gate rejected — with nothing in the emitted JSON saying so.

**Fix.** Skip rows where `r.get("success") is False`, and refuse to emit a chain unless `<cdir>/leak_result.json` exists with verdict exactly `clean`; put the verdict string and the list of excluded steps into the emitted record so the number carries its own attestation.

### 10. `scripts/swechain_eval.sh:56` — The scorer (`eval.sh`) runs to completion and persists its results before the leak audit runs, contradicting benchmarks/swechain/README.md's "no clean verdict, no score".

*MEDIUM · CONFIRMED · doc-drift · Docs/tests vs code*

**Failure.** Score a chain the audit will reject (leaked / error / not-audited). eval.sh completes and leaves replay_*_results.jsonl and the compute output in results/<chain>/<agent>-<provider>-<model>/, indistinguishable from an attested chain's. The die only follows afterwards, so the rejection survives as an exit status of a detached launcher plus one line in runs/swechain-eval-<tag>.log, while any consumer that walks results/ (e.g. benchmarks/swechain/resolving_from_live.py:100, which iterates every dir under results/) picks the numbers up.

**Fix.** Move the `python .../leak_audit.py --chain-dir "$outdir" ... || die` block above the `bash eval.sh` line so the gate is a precondition of scoring. If a post-score re-audit is also wanted (the record.jsonl leg is unchanged by replay), keep both invocations and make the pre-score one the gate.

### 11. `benchmarks/swechain/leak_audit.py:329` — The differential baseline is computed against the PREVIOUS version's pristine source only, so upstream API names the upgrade legitimately introduces survive adjudication as HIGH and the step is graded `leaked`.

*MEDIUM · CONFIRMED · correctness · Docs/tests vs code*

**Failure.** Chain step jinja2 2.9.6 -> 2.10 with the gate enforcing: the agent correctly adds `def push_context_reference(self)` / `def pop_context_reference(self)` to jinja2/compiler.py. The baseline is pristine 2.9.6, which has neither line, so both findings keep HIGH, adjudicate returns "leaked", the patched task.py sets success=False with error_msg "leak gate: ...", the chain stops, and a correctly-performed upgrade is permanently recorded as contaminated. The same mechanism fires for any agent-written or reformatted line matching `_reference\b`, `spec_from_file_location`, `globals().update(`, etc. — which every package in the suite contains (README.md:217-240).

**Fix.** Union the baseline with the pristine NEXT version: `baseline |= baseline_findings(task.gold_next_codebase, ...)[0]`. `gold_next_codebase` is host-side (PACKAGES_ROOT, only ever copied to TMP_PATH for diffing at task.py:166 — it never enters the container), so using it costs no isolation. Alternatively restrict workspace-side severity retention to LANE_FOREIGN kinds, as the transcript leg already does via LANE_LEAK_KINDS. Add a test pinning that a next-version-only upstream API name adjudicates clean.

### 12. `scripts/swechain_conan_after_pytest.sh:19` — The wait loop's timeout falls through into the same destructive cleanup as normal completion, force-removing containers of chains that are still running.

*MEDIUM · CONFIRMED · isolation · Shell & container*

**Failure.** A pytest chain that runs 4h05m instead of 4h33m: the loop exhausts its 480 iterations, the script force-removes the still-live swe-chain-pytest container mid-step, run.sh records a container failure for a step that was progressing, and the chain's live_results.jsonl / chain.json end up truncated. benchmarks/swechain/resolving_from_live.py aggregates tp/fn over whatever steps are present, so the chain reports a smaller-but-plausible resolving number with the cause visible only as a container that vanished.

**Fix.** Set `done_flag=0` before the loop, `done_flag=1` immediately before the `break`, and after the loop `[ "$done_flag" = 1 ] || { echo "[orch] pytest still running after 4h; refusing to sweep" >> "$runs/swechain-se-conan.log"; exit 1; }`. Also scope the orphan sweep with `docker ps -a --filter status=exited --filter status=created` so a running chain can never be swept.

### 13. `scripts/hgm_exercise.sh:36` — The HGM exercise mounts an already-scored run's workspace and _ocdata read-write and mutates them after grading, invalidating the artifacts the results manifest cites.

*MEDIUM · CONFIRMED · provenance · Shell & container*

**Failure.** `bash scripts/hgm_exercise.sh synspec-hgm hgm-run.log 900` mutates runs/3.0.3/unittest-parametrize/rollout-0/synspec/workspace and appends sessions to its opencode.db. A later `python -m sseval.leak_gate --workspace <that workspace> --transcript <that _ocdata>` scans a transcript containing the post-hoc HGM session, and `sseval score` grades a workspace the HGM variant edited — so the artifacts results.jsonl cites no longer reproduce the row it published.

**Fix.** Copy the run root to a scratch tree first (`cp -a "$RUN" "$ROOT/runs/hgm-exercise/$(date -u +%Y%m%dT%H%M%SZ)"`) and point the three mounts at the copy; alternatively mount `$RUN/workspace` and `$RUN/_ocdata` `:ro` with a writable overlay. Never let a post-hoc exercise write into a run root that appears in a results.jsonl `runRoot`.

### 14. `scripts/ss_build.sh:251` — The docker container name omits both `mode` and `ss_version`, so two concurrently running cells that share task+rollout force-remove each other's live build containers.

*MEDIUM · CONFIRMED · isolation · Shell & container*

**Failure.** Launch both smoke configs detached at once. Campaign B's start_fresh_container runs `docker rm -f ss-build-unittest-parametrize-r0`, killing campaign A's in-flight container; A's `timeout ... docker exec` dies with 137/143, which retryable_reason (ss_build.sh:428-433) classifies as `timeout`, burning an attempt on a half-written workspace that then finalizes as `built=partial` — a bad-but-plausible row. Worse, between B's rm -f and B's docker run there is a window in which A's next `docker exec` lands in B's container, writing one cell's build into the other cell's /workspace bind mount.

**Fix.** Build the default name from the full cell key: `ss-build-<sanitized ss_version>-<safe_task>-<mode>-r<rollout>`. Additionally, before `docker rm -f`, check `docker inspect -f '{{.State.Running}}'` and `runtime_fail` instead of removing when a container of that name is already running.

### 15. `scripts/swechain_eval.sh:61` — The eval gate treats `clean-transcript-only` as a pass, so a chain whose per-step workspaces were never audited is scored as if it had a clean leak verdict.

*MEDIUM · CONFIRMED · provenance · Shell & container*

**Failure.** `bash scripts/swechain_eval.sh poetry_1.5.0_to_1.8.5 synspec` on the current tree: the chain has no leak/ slots, so audit_chain returns verdict `clean-transcript-only`, main exits 0, the `|| die` is skipped, and the operator gets a fully scored chain whose per-step workspaces (where a copied reference solution would show up as a file rather than as transcript text) were never scanned — while sseval.index would grade the identical verdict `invalid`.

**Fix.** Make the shell gate read the artifact rather than trust the exit code: after leak_audit.py, `python -c` (or jq) `<outdir>/leak_result.json` and `die` unless `.verdict == "clean"` literally. Equivalently, change leak_audit.main to `return 0 if result["verdict"] == "clean" else 1` (updating tests/test_swechain_leak_audit.py:128) so both lanes share one allowlist.

### 16. `src/sseval/evidence.py:392` — looks_refused treats any non-zero exit as "the safety gate refused", so a CLI that does not even implement `dream policy-update` is recorded as passing the negative safety assertion, and the run is labelled dream-ok.

*MEDIUM · CONFIRMED · provenance · Agent-output parsing*

**Failure.** `python -m sseval.evidence --smoke-root ./runs --version 3.0.3 --invoke-dream --json` on an install with no accumulated dream candidates. preview/run return no candidateId, so candidate_id_from falls back to "cand-negative-assertion-FAKE"; `synergyspec-selfevolving self-evolution dream policy-update cand-negative-assertion-FAKE --accepted-by smoke-negative-assertion --json` exits non-zero with "candidate not found" (or, on SS < 2.1.5, "unknown command"). looks_refused returns True on line 393 without reading the output, dream/dream-policy-update-no-yes.json records refused:true/passed:true, stderr logs "negative assertion PASSED: policy-update without --yes was refused", and status becomes "dream-ok" — attesting that the --yes confirmation gate holds on a build where it was never reached.

**Fix.** Make looks_refused require positive evidence and return None when it cannot tell: return None if the combined stdout+stderr matches /unknown (command|option)|usage:|not found|no such candidate/i, or if the invocation used a fake candidate id; return True only when a refusal keyword actually appears in the output; return False otherwise. Pass the candidate kind in so the fake-id case is always indeterminate. Separately, gate `status = "dream-ok"` on preview or run having returned parseable dream JSON (`preview['parsed'] is not None or run_rec['parsed'] is not None`) rather than merely on a non-None returncode.

### 17. `src/sseval/smoke.py:137` — read_tool_calls opens the opencode.db snapshot with `immutable=1`, discarding the -wal snapshot_db just copied, so tool calls still in the WAL are invisible and the oracle silently reports the features they exercised as never run.

*MEDIUM · CONFIRMED · correctness · Agent-output parsing*

**Failure.** A build whose slow lifecycle call lands in the un-checkpointed WAL tail (the hang manifests as a ~256s `status`/`instructions` call, and lifecycle calls cluster at the END of a build). read_tool_calls opens with immutable=1 and never sees it, so noHang.maxLifecycleS is computed from the remaining fast calls and dashboard_nohang is graded PASS instead of FAIL at the 60s threshold, with no note in assertions.json. Measured on real data at smaller magnitude: runs/3.0.2/jsonlines loses a completed `synergyspec-selfevolving status --change ... --json` call, dropping maxLifecycleS from 0.05 to 0.03 and ssCliCallCount from 13 to 12.

**Fix.** Change line 137 to `sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)` so the copied WAL is applied (same as leak_gate._ro_db_uri). Make snapshot_db report failures instead of swallowing them: return (dst, tmp, sidecar_errors) and have read_tool_calls surface a note like "opencode.db -wal not copied; tool-call list may be truncated" into `notes`, so a short call list is recorded rather than presented as a complete session.

### 18. `src/sseval/trajectory.py:142` — open_ro opens the snapshot with `immutable=1`, which makes SQLite ignore the -wal sidecar copy_db just copied, so the exported trajectory silently drops the tail of the agent session while skeleton.json reports status "exported" and "truncated": false.

*MEDIUM · CONFIRMED · provenance · Agent-output parsing*

**Failure.** A build is killed by --attempt-timeout (or simply ends without a WAL checkpoint). `sseval trajectory --ocdata <run>/_ocdata --out-dir <run>/finalize/trajectory` copies opencode.db + -wal, then opens with immutable=1 and reads only the checkpointed pages. On runs/3.0.2/jsonlines that drops 21 of 291 parts including a `synergyspec-selfevolving status --change "build-benchmark-project" --json` tool call and the final assistant message; skeleton.json still says status "exported", totalToolCalls short by those calls, and "truncated": false, so a later auditor reading the archived trajectory has no signal that the agent's conclusion is missing.

**Fix.** In open_ro, drop `immutable=1` and build the URI as `"file:" + db_path... + "?mode=ro"` (matching leak_gate._ro_db_uri) — copy_db already snapshots the sidecars, so WAL replay is safe on the temp copy. Have copy_db return whether each sidecar copy succeeded; only fall back to `immutable=1` when a sidecar existed but could not be copied, and in that case append a note and set status to something other than "exported" (e.g. "exported-partial") so skeleton.json cannot claim completeness it does not have.

### 19. `src/sseval/evidence.py:136` — iter_run_roots does not know about the `mode` path level that run.py creates, so the evidence sweep finds zero run-roots on the canonical layout and reports "no-evidence" as a legitimate, expected result.

*MEDIUM · CONFIRMED · silent-zero-measurement · Agent-output parsing*

**Failure.** Operator runs `python -m sseval.evidence --smoke-root ./runs --version 3.0.2 --json` after a campaign driven by `sseval run`. iter_run_roots yields nothing because runs/3.0.2/math-verify/rollout-0/workspace does not exist (the real path is .../rollout-0/synspec/workspace). sweep_evidence returns {harvested:0, scanned_run_roots:0, changes:[]}; main() sets status="no-evidence" and logs "no completed-change evidence found (expected for direct-mode runs...)". The 5 completed SynergySpec change trees actually present are never harvested and ledger.ndjson is never written, yet the JSON is byte-identical to a genuinely empty sweep.

**Fix.** In iter_run_roots, when a `rollout-*` child has no `workspace/` of its own, descend one more level and yield (task, rollout, mode_dir) for each subdir of the rollout that contains `workspace/`; thread that mode into harvest_key (`<task>__rollout-<k>__<mode>__<name>`) and into the ledger record. Independently, in main() distinguish the layout failure from an empty sweep: `status = "no-run-roots" if sweep["scanned_run_roots"] == 0 else ("harvested" if sweep["harvested"] else "no-evidence")`, so a zero scan can never be read as a measurement.

### 20. `src/sseval/stage_config.py:174` — The plaintext provider API-key env-file is written to a sibling directory of `--dest` that the tool never gitignores, and the 0600 chmod is skipped on Windows — the documented host for this harness.

*MEDIUM · CONFIRMED · secret-handling · Orchestration*

**Failure.** An operator stages the opencode config into the repo the way the README's run flag implies — `python -m sseval.stage_config --dest configs/opencode` — with a source ~/.config/opencode/opencode.json that has a provider `options.apiKey`. resolve_api_key returns the plaintext key, write_staged_files writes `configs/opencode/.gitignore` (which protects a directory holding no secret) and writes the key to `configs/_opencode_secrets/opencode.env`, which neither that .gitignore nor the root .gitignore matches. A subsequent `git add -A && git commit` stages the provider key into history.

**Fix.** In write_staged_files, after `env_file.parent.mkdir(...)`, write `"*\n"` to `env_file.parent / ".gitignore"` so the secrets directory ignores itself wherever it lands; and add `_opencode_secrets/` and `*.env` to the repo root .gitignore's Secrets section.

### 21. `src/sseval/run.py:245` — The leak-clean precondition for carrying a lineage forward is a substring test for `VERDICT: CLEAN` against the human-readable leak report, which embeds up to 200 characters of untrusted matched-line excerpts — so a report whose own verdict is LEAKED can satisfy it.

*MEDIUM · CONFIRMED · provenance · Orchestration*

**Failure.** A cell where the workspace contains a *.py file (or the opencode.db transcript contains a line) that trips a HIGH/CRITICAL foreign/facade pattern — e.g. `# adapted from /ref/v2.0.0/impl.py` matching the HIGH `version-dir-path` rule — and where any scanned line also contains the literal text `VERDICT: CLEAN`. leak_gate exits 2 and writes leak_result.json with `"verdict": "leaked"` and a report ending in `VERDICT: LEAKED`, but run.py:245 evaluates True, so the leaked cell's evolved policy/episodes are copied into the next cell's workspace as its pre-agent seed and blessed by the widened purity allowlist — exactly the propagation docs/PROTOCOL.md:148-152 claims this check prevents.

**Fix.** Replace the substring test with the structured artifact: read `finalize/leak_result.json` and require `json.load(...).get("verdict") == "clean"`, treating missing/unparseable/any other value as not-clean (same allowlist semantics as index.CLEAN_LEAK_VERDICTS). If a text fallback is kept, anchor it to a whole line: `any(l.strip() == "VERDICT: CLEAN" for l in text.splitlines())`.

### 22. `src/sseval/run.py:153` — The sequential self-evolution lineage baton is not scoped by mode, so the policy evolved in the `synspec` arm is copied into the paired `direct` control arm's workspace, and the purity allowlist is widened so the gate blesses it.

*MEDIUM · CONFIRMED · isolation · Orchestration*

**Failure.** A learn config with `agent.with_learn: true` + `agent.sequential_lineage: true` that either sets `modes: [direct, synspec]` or omits `modes` entirely (run.py:265 then supplies both). Cells run (A,direct),(A,synspec),(B,direct),(B,synspec). After (A,synspec) the baton points at that cell's self-evolution dir; the (B,direct) control cell copies its `policy/` + `episodes/` into the control workspace before the agent starts, widens the purity allowlist so the gate prints "pure", and then re-points the baton at the control's own copy. (B,synspec) therefore records `seeded_from_task: "B"` with a `lineage_dir` under `B/rollout-0/direct/`, naming a source task and mode that never produced that policy — while the control arm of the only comparison the protocol supports carries the synspec arm's accumulated learning state.

**Fix.** In run_cell(), gate the carry on mode: `if seq_lineage and mode == "synspec" and ...` for both the pre-seed block (run.py:153) and the hand-off (run.py:242), mirroring ss_build.sh:624's `[[ "$mode" != "synspec" ]]` guard; keep the baton per-mode if a non-synspec lineage is ever wanted. Also record the producing mode in lineage_provenance.json and set `_lineage_from` to the cell that produced the lineage (task + mode), not merely the cell that received it.

### 23. `src/sseval/report.py:44` — load_rows() reads results.jsonl as plain utf-8 and drops unparseable lines to stderr only, so a BOM (or any single garbled line) silently deletes a run record from every number in the report while the "Accounting checked" line certifies nothing went missing.

*MEDIUM · CONFIRMED · correctness · Index & report*

**Failure.** Any results.jsonl touched by PowerShell 5.1 (`Get-Content ... | Set-Content -Encoding utf8`, Out-File) or copied through a BOM-adding tool loses its first record from `sseval report`. If that record is the worst rollout of its cell, the published mean pass rate rises, the run appears in neither the per-cell table nor the exclusion list, and the accounting sentence asserts the books balance.

**Fix.** Open with `encoding="utf-8-sig"` to match index.read_jsonl, and count skipped lines per file (return them from load_rows) so render() emits a body-level block — '> **N unreadable line(s) in `<path>` — that many run records are missing from every number below**' — with the same visibility accounting_lines() gives a mismatch.

### 24. `src/sseval/index.py:281` — A run whose transcript contamination scan never ran is graded `valid` and aggregated: decide_verdict checks only leak_result.json's `verdict`, and leak_gate.py writes `clean` for a workspace-only scan regardless of `transcript_status`.

*MEDIUM · CONFIRMED · isolation · Index & report*

**Failure.** A run's _ocdata is pruned by the long-path cleanup (a condition index.py's own docstring, lines 56-58, says happens on this rig) or its opencode.db is locked/corrupt. leak_gate finds no db (transcript-missing, exit 1 — swallowed by run.py's check=False) or fails to open it (transcript-unverified, exit 0), and in both cases writes leak_result.json {"verdict":"clean", ...}. index.decide_verdict returns 'valid', the row aggregates, and `sseval report` publishes the cell's pass rate with 0 excluded and no mention of transcript coverage anywhere in the markdown — even though the leg that detects a hidden-test/foreign-path read in the agent's tool IO never ran.

**Fix.** Keep the documented verdict semantics but stop hiding the coverage gap in the artifact: in report.render(), add a block listing every AGGREGATED row whose `transcriptStatus` is not 'scanned' (e.g. '> N of M aggregated run(s) were leak-checked on the workspace only; their transcript was <status>'), or add a transcriptStatus column to the per-cell table. Additionally, make run.py stop discarding the leak-gate exit code for transcript-missing (record it as a cell failure) so the un-audited case is at least visible to the operator.

### 25. `src/sseval/stats.py:142` — `CellSummary.ci()` has no minimum-rollout guard, so single-rollout cells render a zero-width interval under the column header "95% CI (bootstrap)" — the report currently publishes exactly this for every cell in results/.

*MEDIUM · CONFIRMED · statistics · Statistics*

**Failure.** `python -m sseval.report --results ./results` today emits rows such as `| 3.0.2 | bleach | synspec | 1 | 34.4% | [34.4%, 34.4%] | [28.0%, 41.5%] |`. A reader — or a paper table copied out of this markdown, which the module header explicitly anticipates — reads "34.4% (95% CI [34.4%, 34.4%])" as a rate measured with zero uncertainty, when n=1 and no interval is defined. All 4 aggregatable cells on disk are in this state.

**Fix.** Give `CellSummary` a `MIN_ROLLOUTS_FOR_CI = 2` (or higher) and have `ci()` return `(float('nan'), float('nan'))` below it, which `fmt_pct` already renders as "n/a" (report.py:56). In report.py's per-cell loop, print "n/a" plus a footnote naming the single-rollout cells, mirroring the "Insufficient paired tasks" note the module already emits for the paired path. Do not render a bracket labelled "95% CI" for a quantity with no replication.

### 26. `src/sseval/score.py:714` — The scoring image tag and container name are keyed only by task, so two campaigns scoring the same task concurrently can overwrite each other's image between build and run, attributing one run's test results to the other run's manifest.

*MEDIUM · CONFIRMED · isolation · Grading & gate*

**Failure.** Campaign A (config nl2repo-resume.yaml) and campaign B (config nl2repo-designv2-smoke.yaml) both reach the score stage for unittest-parametrize. A runs `docker build -t ss-score-unittest-parametrize:latest <A ctx>`; B's build moves that tag to its own image before A's `docker run` resolves it, so A's container executes B's workspace and A's finalize/score_result.json, manifest.json and results.jsonl row carry B's numbers under A's provenance paths. In the wider window, B's `docker run --name ss-score-unittest-parametrize` collides with A's live container, or A's cleanup `docker rmi -f` removes the tag B is about to run, and B parses 0 tests and is filed 'degraded' with no indication why.

**Fix.** Key both identifiers to the cell: `slug = hashlib.sha1(os.path.abspath(args.workspace).encode()).hexdigest()[:10]`, then `tag = f"ss-score-{args.task}-{slug}:latest"` and `name = f"ss-score-{args.task}-{slug}"` (pass the slug into docker_run alongside task). cleanup() already receives the same tag, so it stays scoped to the cell that created it.

### 27. `src/sseval/score.py:189` — remove_test_files swallows any exception while deleting the agent's copies of the hidden-test paths and lets scoring continue, so on a failed delete the agent's tests/ directory is baked over the golden tests in the grading image.

*MEDIUM · CONFIRMED · error-handling · Grading & gate*

**Failure.** shutil.rmtree(<ws>/tests) raises PermissionError on the Windows host (read-only bit set by the Linux build container over the drvfs bind mount, an AV/indexer handle, or a lingering orphaned container). remove_test_files logs a WARNING to stderr and returns; remove_package_shadows fails the same way. The agent's own tests/ is copied into the context and overlaid onto the golden tests, and the run is scored against tests the agent wrote — typically near-100% pass — with a normal-looking score_result.json, a 'valid' index verdict, and no artifact recording the failure.

**Fix.** Make the strip mandatory: collect failures in remove_test_files, and in main() — if any declared path still exists after remove_package_shadows — persist a result with verdict 'invalid' (or exit_code set to a distinct code) and return without building. Additionally re-assert after copytree that no entry of test_files.json exists under <ctx>/workspace, aborting the `docker build` if one does.

---

## Low

**28. `scripts/ss_build.sh:520`** — The build container gets a fourth bind mount (the host's opencode auth.json) whenever `agent.auth_file` is set, contradicting the "exactly three mounts" isolation claim; every experiment config sets it.
*doc-drift* · A reader auditing the isolation claim runs any config under configs/, dumps the emitted `docker run` argv, and finds four `-v` flags where README.md and PROTOCOL.md both promise three — the fourth exposing the host's live opencode auth.json (all providers' credentials) inside the agent container. Nothing in the suite would catch a fifth mount being added the same way.
Fix: State the contract as "three mounts plus an optional read-only auth.json" in README.md:14-17 and docs/PROTOCOL.md:38, and add a test that invokes `build_docker_run_cmd` (or parses the argv ss_build.sh prints) and asserts the exact `-v` set for the auth and no-auth cases.

**29. `src/sseval/leak_gate.py:516`** — PROTOCOL.md says `transcript:unverified-db` is emitted at HIGH "to report that no transcript store was found", but no finding is emitted in that case — the gate records `transcript-missing` and still writes `verdict: clean`.
*doc-drift* · `sseval run` passes `--transcript <run_root>/_ocdata` (run.py:222-224). If opencode never created opencode.db, leak_gate writes leak_result.json with verdict "clean", transcript_status "transcript-missing" and zero findings; run.py invokes the stage with check=False so the exit 1 is discarded, and index.decide_verdict reads only the verdict string, so the row grades `valid` on a `clean` attestation. A reader who trusted PROTOCOL's promise of a loud HIGH finding sees none.
Fix: Correct docs/PROTOCOL.md:134-137 to say `transcript:unverified-db` covers only the present-but-unreadable store, and that a MISSING store is signalled solely by `transcriptStatus` plus exit 1 — or, if the loud finding is what is wanted, add the same HIGH finding on the `transcript-missing` branch at leak_gate.py:516. Either way pin it with a test asserting the findings/status pairing for both branches.

**30. `src/sseval/run.py:174`** — Invariant 1's only mechanical control — the pre-agent workspace purity assertion — has zero test coverage: every test exercises run.py with --dry-run, which skips the whole seed/lineage/purity block.
*test-coverage* · Invert run.py:175 to `if purity["verdict"] == "pure": return` (or drop the `return` on 177) and the whole suite stays green, while every subsequent cell runs the agent against a workspace that may already contain arbitrary content — and PROTOCOL.md:75-78 promises an impure workspace "never produces artifacts, a row, or a verdict", so the contaminated run would simply grade normally.
Fix: Add a non-dry run_cell test with Runner.sh monkeypatched to record commands: (a) seed the workspace with a stray file and assert the cell appends a `workspace impure before start` failure and issues zero stage commands; (b) assert the pure case proceeds through all stages. Add direct unit tests for purity.check_purity covering an unexpected entry, a missing start.md, and the widened `("start.md", ".synergyspec-selfevolving")` allowlist.

**31. `benchmarks/swechain/resolving_from_live.py:27`** — `AGENT_DIR` is hardcoded to the treatment arm's result directory and the emitted JSON records no arm, so the script can only ever report synspec numbers.
*provenance* · Once a control chain exists, running `python resolving_from_live.py conan_2.23.0_to_2.28.1` after evaluating the direct arm returns the TREATMENT's resolving with no field in the output identifying which arm produced it; and if a requested chain's treatment dir is absent, the chain silently disappears from the stdout JSON (only a stderr WARN), so a table built from that JSON is short a row without saying so.
Fix: Take agent/provider/model (or a `synspec|direct` arm token) as CLI arguments, resolve the dir the same way swechain_eval.sh does, and stamp `agent`, `mode` (read from chain.json's `"mode"` key) and the chain dir path into every emitted record. Make an unreadable/missing chain dir a non-zero exit instead of a warning that silently shrinks the output.

**32. `tests/test_swechain_scripts.py:110`** — `test_eval_script_refuses_to_score_without_a_clean_leak_verdict` only greps four substrings out of the shell script; it would stay green if the `|| die` were deleted.
*test-coverage* · Someone removes the `|| die` from swechain_eval.sh:63 (e.g. to stop an audit hiccup aborting an eval). The full suite stays green, and from then on every chain is scored and published regardless of its leak verdict, with nothing in CI to say so.
Fix: Drive the script against a fixture chain dir whose `leak_result.json` says `leaked`, with `eval.sh` stubbed by a script that touches a sentinel file, and assert (a) non-zero exit and (b) the sentinel was never created. If executing bash is not acceptable on this host, at minimum parse the script lines and assert that the `leak_audit.py` invocation carries a `|| die` and that its line index is lower than the `eval.sh` line index.

**33. `scripts/ss_build.sh:440`** — `retryable_reason` greps the entire agent transcript, not just error output, so an ordinary string in the agent's own output can demote a successful attempt to a retryable failure.
*correctness* · A task whose implementation or tests mention truncation (bleach-style sanitizing, text wrapping, a JSON error string containing 'unexpected end') produces an attempt that exits 0 with a working project; retryable_reason returns `truncation`, line 930 refuses to mark it complete, the loop burns the remaining attempts, and the run finalizes as `built=partial` with `last_reason=truncation` in ss_build_result.json and the `built` column of results.jsonl.
Fix: Skip the keyword heuristics entirely on a clean exit — add `if [[ "$code" -eq 0 ]]; then return 1; fi` right after the 124/137/143 case — since a zero exit is not a provider failure. Optionally also anchor the patterns to opencode's own framing (lines starting with `Error`/`WARN`) rather than scanning the whole transcript.

**34. `scripts/swechain_conan_after_pytest.sh:27`** — The host's opencode OAuth credential is overwritten unconditionally from an agent-writable path inside a container, with no validation and no backup.
*secret-handling* · The pytest container is still live at harvest time (which is exactly the timeout path of the wait loop above) and opencode is mid-rotation writing auth.json; docker cp captures a torn/empty file, exits 0, and the host's working credential is replaced by it. Every subsequent container in every lane then 401s with 'Token refresh failed: 401' — the failure mode this script's own header says killed the previous conan run — and the prior token is gone.
Fix: Stage and validate before replacing: `tmp=$(mktemp)`; `docker cp "$pc:/home/agent/.local/share/opencode/auth.json" "$tmp"` ; `python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); sys.exit(0 if d else 1)' "$tmp"` ; `cp -p "$auth" "$auth.bak.$(date -u +%Y%m%dT%H%M%SZ)"` (mode 0600) ; then `install -m 600 "$tmp" "$auth"`. Skip the harvest entirely if any check fails.

**35. `src/sseval/smoke.py:359`** — run_status_json calls subprocess.run with text=True and no encoding=, so the SS CLI's UTF-8 stdout is decoded with the host locale (cp1252 here) and non-ASCII output makes the whole readiness oracle silently degrade to None.
*encoding* · `python -m sseval.smoke --workspace ... --ocdata ... --target-repo ...` run without -X utf8 on this Windows host, against an SS build whose status output contains a box-drawn table or a typographic hyphen (e.g. U+250D -> b'\xe2\x94\x8d'). subprocess.run raises UnicodeDecodeError mid-decode, the `except Exception` at line 370 returns (None, "status invocation failed: 'charmap' codec can't decode byte 0x8d..."), oracle is None, so obs_ok is False and learnEvidence/evolution/observedVerification are all null. features.build then rests entirely on the pytest heuristic at line 469 (see the build_pytest finding), and learn/episode drop to WARN ranBy=none as if the SS lifecycle had produced nothing.
Fix: Add `encoding="utf-8", errors="replace"` to both subprocess.run calls in run_status_json (lines 359-360 and 366-367), matching evidence.run_ss_cli. Optionally catch UnicodeDecodeError before the broad handler and return a distinct note ("status output decode failed") so it is not conflated with "the CLI could not be invoked".

**36. `src/sseval/run.py:222`** — The leak gate — a mandatory stage whose verdict decides run validity — is invoked with `check=False` and its exit code is discarded, so a campaign in which every cell leaked still exits 0.
*error-handling* · A wrapper such as scripts/nl2repo_run_detached.cmd records `[launcher] exited rc=0` for a 40-cell campaign in which the gate exited 2 on every cell; anything gating on that exit code (there is no CI in the repo) treats the campaign as clean, and the leak evidence only surfaces by reading the log or results.jsonl. Worse sub-case: leak_gate raises an unhandled exception before persisting artifacts (rc=1, discarded), the score stage then runs remove_test_files/remove_package_shadows against the same live workspace, and the mined-test evidence the gate was supposed to capture is deleted with no verdict ever recorded.
Fix: Capture the rc: `rc = self.sh(..., "leak-gate", check=False)`; on rc == 2 append a recorded cell outcome to self.failures so the campaign exits non-zero; on any other non-zero rc (the gate could not produce a verdict) append the failure AND return from run_cell before the score stage, so the unstripped workspace survives for re-audit. Add a one-line comment stating why 2 is non-fatal per cell, as score's check=False already does.

**37. `src/sseval/report.py:70`** — fmt_rate() calls float(x) unguarded, so a `degraded` row carrying a non-numeric passRate aborts the entire report.
*error-handling* · An operator hand-repairs a results.jsonl row to `"passRate": "n/a"` on a run that also carries verdict 'degraded'. `sseval report` then raises ValueError and emits no report at all — including no per-reason exclusion accounting — which is precisely the whole-report abort report.py:260-264 says must never happen, and it pushes the operator toward the hand-written table the protocol forbids.
Fix: Make fmt_rate defensive: `try: rate = float(x)` / `except (TypeError, ValueError): return f"unparseable ({x!r})"`, then `return "non-finite" if not math.isfinite(rate) else fmt_pct(rate)`. Add a regression test rendering a degraded row with passRate='n/a' and asserting the report still renders and names the row.

**38. `src/sseval/report.py:159`** — provenance_note() suppresses the mandated "Harness provenance is UNRECORDED" caveat, and asserts a false uniformity claim, as soon as a SINGLE row out of N carries any provenance key.
*provenance* · After a future change stamps harnessSha on newly indexed rows, a results root holding one new row plus N pre-existing rows renders '`harnessSha` is uniform across rows: <sha>' and drops the UNRECORDED paragraph entirely — every legacy cell silently inherits the new row's provenance claim, and docs/PROTOCOL.md:214's guarantee that the report 'states the gap outright' stops holding with nothing signalling the change.
Fix: In provenance_note(), count coverage per key: `present = [r for r in rows if r.get(key) is not None]`. Emit the UNRECORDED paragraph whenever any strong key is missing from ANY row, and change the uniform line to '`{key}` is uniform across the {len(present)} of {len(rows)} rows that carry it; the other {len(rows)-len(present)} record none'. Add a unit test with one-of-three rows carrying harnessSha asserting 'UNRECORDED' is still in the output.

**39. `src/sseval/stats.py:362`** — `summarize_cells` coerces `passed`/`total` with an unguarded `int()` after `exclusion_reason()` has already admitted the row, so one malformed row aborts the whole report — the exact failure the module documents as fixed for `passRate`.
*error-handling* · An operator hand-repairs a results.jsonl row (the module documents this as a real practice for passRate) and writes `"passed": "n/a"` while leaving a numeric `passRate`. `exclusion_reason` returns None so the row is admitted at line 346, and line 362 raises ValueError. `sseval report` dies with a traceback and produces no output at all — no table, and no per-reason exclusion listing to point at the offending row.
Fix: Add `numeric_count(row, key)` next to `numeric_pass_rate` (None unless `int(value)` succeeds on a present value), extend `exclusion_reason` to return "unparseable-rate" (or a new sibling bucket) when `passed`/`total` are present but non-integral, and have summarize_cells build pooled_passed/pooled_total from that same helper — preserving the single-predicate invariant that count_exclusions and accounting_lines depend on. Add a test mirroring test_non_numeric_pass_rate_is_excluded_instead_of_crashing for `passed`.

**40. `tests/test_stats.py:40`** — No test pins any property of the bootstrap's math — width, coverage, or that resampling happens with replacement — so a bootstrap that does no resampling at all and returns a zero-width interval passes the entire repository test suite.
*test-coverage* · A future edit that removes or breaks the resampling in `bootstrap_ci` — e.g. sampling without replacement, dropping the RNG, or an off-by-one in the percentile indices — silently changes every interval in the published per-cell and paired-comparison tables and the full 136-test suite still reports green. Demonstrated with the no-resampling mutant above, which zeroes the width of every CI in the report and is caught by nothing.
Fix: Add to tests/test_stats.py: (1) `assert bootstrap_ci([0.5,0.6,0.7,0.8,0.9], seed=1)[1] > bootstrap_ci(...)[0]` — strictly positive width for n >= 2, which alone kills the mutant; (2) an agreement check against the analytic normal approximation on a large synthetic sample (200 draws, assert |lo - (m - 1.96*s/sqrt(n))| < 0.02); (3) a coverage test over ~200 synthetic samples from a known mean asserting the covered fraction lands in [0.85, 0.99] at n >= 20.

**41. `src/sseval/purity.py:24`** — check_purity is a name-only comparison over the workspace's top level, so any allowed entry that is a directory is attested "pure" with its entire subtree uninspected.
*isolation* · A selfevo cell is relaunched over an existing run_root, or agent.initial_lineage points at an operator-assembled directory. Anything under <ws>/.synergyspec-selfevolving/ — prior-task files, hand-edited policy, an aborted run's residue — is present when the agent starts; check_purity enumerates only the top level, matches the name, returns verdict 'pure', and run.py records the precondition as satisfied with no enumeration of what was actually carried.
Fix: Walk recursively and record what was allowed in: replace the iterdir comparison with `workspace.rglob('*')`, checking each entry's path relative to the workspace against the allowlist prefixes, and add the enumerated relative paths (or their sha256s) of every permitted directory's contents to the returned verdict dict so lineage_provenance.json names the files it carried rather than implying an empty seed.

**42. `src/sseval/leak_gate.py:94`** — The leak gate's workspace scan skips site-packages/ and *.dist-info/ directories, but score.py's build context does not exclude them, so code that reaches the grading image is never audited.
*isolation* · An agent stages a reference implementation at <ws>/site-packages/pkg/_impl.py (containing the spec_from_file_location / foreign-path signature the gate exists to catch) and reaches it with a `sys.path.insert` from its package __init__ — an operation none of FACADE_PATTERNS match. score.py copies site-packages/ into the grading image and the code is executed by the golden tests, while scan_workspace skipped every file under it and the gate reports 'clean'.
Fix: Define the exclusion set once and import it in both modules. Minimally, add `"site-packages"` to score.py's EXCLUDED_DIR_NAMES and `"*.dist-info"` to EXCLUDED_DIR_GLOBS so nothing the gate declines to audit can reach the grading image.

**43. `src/sseval/leak_gate.py:539`** — When --transcript points at a plain file, transcript_status is set to "scanned" unconditionally, even when scan_transcript skipped the file because read_text() returned None (binary sniff / unreadable), so the coverage field asserts an audit that never happened.
*provenance* · An operator (or a future caller that does not sanitize) runs `python -m sseval.leak_gate --workspace ws --transcript session.bin --out-dir out` on an export containing a NUL byte, or read_text hits a PermissionError. leak_result.json records verdict 'clean', transcript_status 'scanned', exit 0, while the file was never scanned; a coverage audit that reads transcript_status (episode.py:150 uses `transcript_status not in ('scanned',)` to apply a health penalty) is told the leg ran and skips the penalty.
Fix: Make scan_transcript return True/False (True only when read_text returned content and scan_text_block ran) and set transcript_status = 'scanned' if it returned True else 'transcript-unverified' at leak_gate.py:539-540, emitting the same 'transcript:unverified-db'-style note finding used for the db path.

---

## Repo hygiene

Checked directly at the git/packaging level rather than by a reviewer.

**Clean.** No secret-shaped strings in any tracked or untracked first-party file. `.gitignore` covers `auth.json`, `*.key`, `.env`, `runs/`, `_ocdata/`, `*.log`, `opencode.db*`, `vendor/`, `archive/`. `.gitattributes` pins `* text=auto eol=lf` and no shell script under `scripts/` or `benchmarks/` carries CR bytes. All dependencies pinned exactly (`pyyaml==6.0.2`, `pytest==8.3.4`, `setuptools==75.8.0`).

**H1 — `src/sseval/cli.py:11`: the printed stage list omits `run`.** The module docstring enumerates nine stages; `STAGES` has ten. The missing one is `run`, the primary command both `README.md:63-64` and `docs/REPRODUCING.md:36` tell a new user to type. `sseval run` does work — this is help-text drift, not a broken entry point — but `sseval --help` does not mention the command the quickstart is built on. Fix: generate the printed list from `STAGES`.

**H2 — no CI exists.** There is no `.github/` or any other CI configuration in the repo. `src/sseval/run.py`'s own argparse description states that `--dry-run` "prints the exact commands without executing (used by CI to detect doc/entry-point drift)". The drift detector it names does not run anywhere. Fix: add a workflow running `pytest`, `sseval run --dry-run` against each config in `configs/`, and `sseval report --results results/` with a diff against the committed `REPORT.md`.

**H3 — shipped results-as-data carry absolute host paths into a gitignored tree.** Every row in `results/nl2repo-ss-gpt54mini-2026-07-20/results.jsonl` stores its provenance as `runRoot`/`smokeRoot`/`artifacts.*` = `D:\SS_nl2repo_smoking_test\runs\...`. `runs/` is gitignored, so on any other machine — including this one after a cleanup — every artifact pointer in the shipped record is unresolvable, and the paths encode the reviewer's drive layout. This is the mechanical form of the `README.md:19-25` caveat that provenance is incomplete. Fix: store paths relative to the run root and ship a content hash per artifact, so a pointer either resolves or is provably absent.

---

## Verification

Findings were produced by reviewers and then attacked by independent verifiers. On top of that, these four were re-checked by hand for this report, because they are the ones that change what can be published:

- **Finding 8** (`parse_pytest` double-count) — `runs/3.0.3-dev.sedfix1/bleach/rollout-0/synspec/finalize/pytest_output.log:22` reads `collected 203 items / 1 error`; the sibling `score_result.json` records `errors: 2, total_collected: 205`. True values are 1 and 204. **This is not a hypothetical — it is already wrong in a persisted artifact.**
- **Finding 5** (bootstrap significance) — executed: `PairedComparison('3.0.2', ['a','b','c'], [0.001,0.002,0.003])` returns `ci() == (0.001, 0.003)`, `significant() == True`, `sign_test() == 0.25`. The report prints both of the last two on adjacent lines.
- **Finding 3** (`direct` arm) — `ensure_synspec_init` is called unguarded at `scripts/ss_build.sh:853` (and `:655`); the only `mode` branch in the attempt loop is ~`:887` and selects the prompt only.
- **Finding 1** (`clean-transcript-only` passes the gate) — `leak_audit.py:506-510` returns 2 for `leaked` and 1 for `("error","not-audited")`, falling through to `return 0` for everything else. Confirmed alongside it: in `scripts/swechain_eval.sh` the scorer (`bash eval.sh …`) runs and persists results at `:56`, and the leak audit runs at `:61` — *after* it, directly beneath the comment "no clean verdict, no score" (finding 10).

---

## Refuted

Raised by a reviewer and killed by verification. Recorded so they are not re-litigated.

- `src/sseval/stats.py:145` — The "Pooled Wilson 95%" column applies a binomial CI to test outcomes summed across rollouts, treating a re-run of the identical test suite as fresh independent Bernoulli trials, so the published interval narrows with repetition and can exclude every observation it summarises.
  **Refuted:** This is a labelling/modelling opinion about a quantity the report already names and already pairs with the alternative. The column header (report.py:502) says "Pooled Wilson 95%", the docstring (stats.py:30) says "Wilson score interval for a binomial proportion (pooled test outcomes)", the module header (report.py:5-6) says "per-cell mean pass rate ± bootstrap CI, pooled Wilson intervals", and the bootstrap column that DOES carry rollout-to-rollout variance sits immediately to its left on the same row. Pooling is what "pooled" means; nothing is being passed off as a between-rollout interval. The reviewer's headline example (b) is a misread: tests/test_stats.py:107-111 is `test_summarize_keeps_versions_separate`, whose two rows are versions 3.0.2 and 3.0.3-dev.sedfix1 and which asserts `len(cells) == 2` — it exists precisely to PREVENT the 162/400 pooling the finding attributes to it. (The phenomenon is constructible for a genuine 2-rollout cell — I confirmed wilson(162,400) = [35.8%, 45.4%] — but not from the cited code.) Point (c) is likewise already handled: report.py:471-483 prints a "## Duplicate run records" section stating verbatim that "every duplicate inflates its cell's rollout count and narrows its CI", and `duplicate_ids` is exercised by test_runroot_collision_quiet_on_an_exact_archived_copy. The reviewer's own fix concedes "the Wilson formula itself is correct" and amounts to renaming the column.
- `src/sseval/index.py:430` — Two physically different runs that share (version, task, mode, rollout) collide on one key and the older row is silently deleted; nothing on the row records the model, seed or experiment that would distinguish them.
  **Refuted:** This is the specified contract, not a defect. index.py's module docstring (lines 25-37) and docs/PROTOCOL.md:89-92 both state that a row IS identified by (version, task, mode, rollout) and that re-indexing a run replaces its row; tests/test_index.py::test_dedupe_still_collapses_same_mode_by_timestamp pins it. The pipeline cannot produce two different run roots for one key: run.py:126 derives run_root = paths.run_root/version/task/rollout-N/mode from those same four labels, so a collision requires an operator hand-invoking `sseval index` with labels that do not match the tree. The reviewer's stated trigger — 'a second experiment that reuses an ss_version label with a different agent.model' — does not exist here: every config under configs/ pins model 'openai/gpt-5.4-mini', and the configs that share a version label (two at 3.0.2, three at 3.0.3-dev.sedfix1) are resumes of the same campaign, i.e. deliberately the same cells. The 'cannot be attributed to a model' half is also wrong: the row carries runRoot and artifacts.ssBuildResult, and PROTOCOL.md:163-165 documents that ss_build_result.json is where model / fallback / finalModel / seed live. Copying them onto the row would be a nice-to-have, not a fix for a real failure.
- `src/sseval/report.py:506` — The per-cell table prints a zero-width interval under the header "95% CI (bootstrap)" for single-rollout cells, with no degeneracy marker.
  **Refuted:** Presentation preference, not a defect. bootstrap_ci's n==1 branch (stats.py:46-47) is deliberate and unit-tested (tests/test_stats.py::test_bootstrap_degenerate_single_value), and no number printed is wrong — the interval equals the single observation. The degeneracy is disclosed on the same table row by the 'Rollouts' column, which reads 1 (verified in a rendered table: '| 3.0.3 | xlrd | synspec | 1 | 92.3% | [92.3%, 92.3%] | ...'), and again in docs/PROTOCOL.md:186-187. The render_comparisons analogy also cuts the other way: report.py:429-442 PRINTS the degenerate CI and then appends a caveat rather than suppressing it, so the module's own precedent is print-and-disclose, which the Rollouts column already does here. Adding an 'n/a (n=1)' marker would be a readability improvement, not a correctness fix.
- `src/sseval/run.py:180` — `--dry-run` has no counterpart for the lineage-carry step or for the widened purity allowlist, so the one workspace mutation that can introduce cross-cell contamination is invisible to both the operator and the doc-drift guard that consumes dry-run output.
  **Refuted:** The cited facts are right but they do not add up to a defect. (a) The printed dry-run purity line is not fictitious: src/sseval/purity.py has a real `main()` with `--workspace` and a repeatable `--allow` (purity.py:38-58) and is registered as the `purity` stage in cli.py, so `python -m sseval.purity --workspace <ws>` is a runnable, equivalent command in the default case; only the `--allow .synergyspec-selfevolving` variant is unrepresented. (b) The lineage carry cannot be faithfully previewed by a dry run even in principle: whether cell N carries anything depends on cell N-1's runtime leak verdict (run.py:242-251), and in dry mode the carry block never executes so `_lineage_dir` never advances past agent.initial_lineage — the reviewer's suggested `[lineage]` line would be accurate only for the first cell and would misreport every later one. (c) The doc-drift guard (tests/test_run.py:247) compares PROTOCOL.md's published stage sequence with the runner's stage labels; lineage is not a pipeline stage, so calling the guard 'structurally blind' is a scope complaint, not a defect in the guard. (d) Nothing here can produce a wrong number, lose a run, or bless a contaminated one — the workspace mutation it hides is the subject of finding 1, which is where the fix belongs. This is a dry-run-verbosity preference.
- `src/sseval/run.py:99` — `agent.initial_lineage` is accepted as an unvalidated, CWD-relative path and a miss degrades to a stderr warning, so a resumed self-evolution campaign silently restarts learning from v0 while being labelled and reported as a resume.
  **Refuted:** The stated failure is not silent and not indistinguishable. (1) run.py:105-106 prints an explicit `WARNING: agent.initial_lineage not found, starting from the frozen seed: <path>` to stderr. (2) The absence of lineage_provenance.json IS the recorded signal, by documented contract — run.py:150-152's comment and docs/PROTOCOL.md:151-152 both state 'a run without that file started from the frozen image seed', and a genuine resume writes that file in its FIRST cell (run.py:167-172), so the two cases are distinguishable on disk exactly as specified. (3) The cited launcher does not produce the CWD hazard: scripts/nl2repo_run_detached.cmd begins with `cd /d D:\SS_nl2repo_smoking_test`, so it always resolves relative config paths against the repo root no matter where it is invoked from. (4) CWD-relative is the repo-wide convention, not an oversight for this key — configs/default.yaml states 'No path in this file may be absolute' and paths.run_root is likewise `./runs`. (5) The 'long-path cleanup already deletes parts of these trees' attribution to run.py:158-161 is a misread: that comment is about snapshots/ depth blowing MAX_PATH during copytree; the pruning remark lives in index.py:57. What remains — warn-vs-error, and no ss_version/mode cross-check on the configured path — is a config-hygiene preference, not a demonstrable defect.
- `scripts/swechain_eval.sh:56` — The scorer runs before the leak gate on the SWE-Chain lane, so a leaked or never-audited chain still gets a full score computed and persisted with nothing marking it invalid.
  **Refuted:** The ordering claim is factually right (eval.sh at line 56, leak_audit.py at 61) but the failure it is built on is not. (1) "nothing marking it invalid" is false: leak_audit.audit_chain writes `<chain-dir>/leak_result.json` with the verdict BEFORE main returns — roll_up writes it at leak_audit.py:421 and audit_chain rewrites it at 440 and 482 — so a `leaked`/`not-audited` chain always gets a sibling marker next to eval.json, and tests/test_swechain_leak_audit.py:124-136 pins exactly that. (2) The run.py invariant the reviewer cites is load-bearing for a specific reason spelled out at run.py:216-221: score.py MUTATES the live workspace (remove_test_files / remove_package_shadows), destroying the gate's evidence. Nothing analogous happens here — eval.sh's replay writes replay_prev_results.jsonl / replay_curr_results.jsonl / eval.json and never touches record.jsonl or leak/, which are the only inputs audit_chain reads. So auditing after scoring loses no evidence. (3) The cited "realized state" does not support the finding: the three chain dirs with eval.json have no leak_result.json AND no leak/ dir at all, which means leak_audit never ran on them — i.e. eval.sh was invoked directly, bypassing swechain_eval.sh entirely. That is an operator-process gap, not a consequence of this script's ordering. The residual issue (a stale eval.json survives the `die`) is real but narrow and self-documenting via the adjacent leak_result.json.
- `docker/builder.Dockerfile:18` — The builder image is built from a mutable base tag and no image identity (digest or installed-version file) is ever recorded with a run, so the measured environment cannot be reconstructed or even detected as having changed.
  **Refuted:** Every mechanical fact is right — `FROM node:20-bookworm` (line 18) is mutable, ss_build.sh:260/339 record only the tag, results.jsonl rows carry `version` and no digest (verified against runs/3.0.3/results.jsonl), and /opt/ss-smoke-versions.txt (Dockerfile:144-148) is never read — but this is an explicitly documented, reader-visible limitation rather than an undetected defect. docs/DESIGN-NOTES.md has a whole "Not yet true — intent, not state (audited 2026-07-28)" section whose first row states verbatim that no row carries "a harness version, harness git commit, opencode version, builder image digest, grading image digest, scorer version, or egress mode", and src/sseval/report.py:169-173 prints "Harness provenance is UNRECORDED in these rows: ... Differences across versions are therefore uncontrolled and may reflect the harness rather than the system under test" over the tables. The Dockerfile also carries a deliberate rationale for not pinning apt versions (lines 33-38). So the reviewer's failure — an unattributable pass-rate shift — is disclosed on every generated table rather than silently presented as attributable. This is a known roadmap gap, not a finding.
- `tests/test_swechain_adapter.py:151` — `test_patch_set_markers_match_installer` only iterates PATCH_SET, and PATCH_SET is missing a marker for the chain.json "mode" stamp.
  **Refuted:** The factual half is right — install_adapter.PATCH_SET has no `'"mode": _sseval_arm.MODE'` entry (the nearest, line 56, is the looser `"_sseval_arm"`), and the test at 156-157 only walks PATCH_SET. But the described failure cannot occur. build_manifest is never reachable except from install_adapter.main (swechain_launch.sh:66 and swechain_eval.sh:52 both call the CLI), and main applies the mode-stamp patch unconditionally at 265-272 BEFORE calling build_manifest at 413. patch_file (70-77) either finds the marker (already stamped), or rewrites the anchor (restores the stamp), or raises SystemExit when neither is present — so a checkout whose chain.json stamp was removed or edited is repaired or aborts loudly; it cannot reach a manifest that attests it. The marker is additionally pinned by tests/test_swechain_adapter.py:239 (`assert '"mode": _sseval_arm.MODE' in chain_py`) in test_arm_names_are_distinct_output_dirs. What remains is that the manifest's `markers` list under-reports which end-state markers were verified — bookkeeping, not attestation of an unpatched checkout.
- `tests/test_swechain_scripts.py:106` — `test_safe_model_sed_matches_chain_py` never reads chain.py; it compares the launcher's sed against a Python re-implementation that omits chain.py's `or "model"` fallback.
  **Refuted:** The two premises check out — the test's `expected` is a hardcoded `re.sub(...).strip(".-")` (test line 106) and vendor/SWE-Chain/generate/chain.py:58 really is `... .strip(".-") or "model"` — but the failure the reviewer builds on them is unreachable. Both launchers hardcode the model as a literal: scripts/swechain_launch.sh:26 and scripts/swechain_eval.sh:21 are `model=gpt-5.4-mini`, and neither script accepts a model argument (usage is `<chain-id> [synspec|direct]`). There is no input by which the model id can normalize to the empty string, so the divergent `or "model"` branch can never be taken and the outdir the launchers compute cannot disagree with chain.py's. The residual point — that the expected value is written by hand rather than extracted from chain.py — is a test-design preference with no reachable defect behind it (and vendor/ is gitignored, so the extraction the reviewer proposes has to be skip-guarded anyway).
