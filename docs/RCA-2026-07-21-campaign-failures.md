# RCA: Repeated failures of the SS evaluation campaign (2026-07-19 → 2026-07-21)

> **Historical local lab note.** This incident record cites logs, session
> transcripts, and vendored checkout state from gitignored operator-local
> trees. It is retained as engineering history, not as a clean-clone
> reproducible result report; current behavior is defined by the code, tests,
> and protocol in this repository.

**Scope.** The first full run of the sseval harness (NL2Repo lane) plus the SWE-Chain lane
suffered 13 distinct failure incidents before reaching steady state. This document is the
root-cause analysis. Evidence was gathered by four parallel read-only forensic agents
(chain event streams, run logs, code patches treated as defect fossils, session
transcript), mapped against the operator's 13 hypotheses, and each root-cause cluster was
then adversarially verified by an independent agent instructed to refute it.

**TL;DR.** Only **one** failure mode ever repeated (session-lifecycle kills, three
rounds). Everything else was a one-shot latent defect surfaced *serially* because there
was no preflight smoke lane, and each defect cost a full launch–diagnose–fix cycle
because of observability debt. No failure was a benchmark-task or model failure — all
were infrastructure. As of this writing the campaign runs clean: zero recurrence of any
fixed defect (verified: `Model not found` and `pipefail` have **0 hits** in the current
chains' event streams).

---

## 1. Failure inventory (adversarially verified)

| ID | Incident | Verification | Fix (on disk) |
|---|---|---|---|
| H1 | SWE-Chain launch 1 died instantly: `set: pipefail: invalid option name` — Windows clone gave `.sh` files CRLF | **confirmed** (git diff `--ignore-cr-at-eol` shows the working-tree change is purely CR removal) | CR stripped from all `.sh` |
| H2 | Launch 2 died ~74 s/step: `Model not found: gpt-5.4-mini/.` — upstream `chain.py` composes `provider/model` only for the literal agent name `"opencode"` | **confirmed** (patch anchor proves upstream form; fix at `vendor/SWE-Chain/generate/chain.py:54`) | condition extended to `synergyspec` via `install_adapter.py` |
| H3 | nohup relaunch died silently — WSL2 shuts the VM down seconds after the last `wsl.exe` client exits; nohup guards SIGHUP, not VM shutdown | **consistent** (mechanism encoded in `scripts/swechain_launch.sh` header; transcript records the death) | detached launcher keeps a Windows-side client alive |
| H4 | Three rounds of simultaneous 5-chain kills on session-lifecycle events (compaction/restart); containers `Exited (255)` = daemon death | **consistent** (a leftover `Exited (255)` remnant still visible; kill waves in transcript) | chains detached from session via `Start-Process` |
| H5 | Early NL2Repo builds broke: `wsl.exe` argv processing eats backslashes, mangling `D:\x` paths inside bash | **confirmed** (`src/sseval/run.py` `win_to_wsl`/`bash_path` with the mechanism documented in docstrings) | all bash-side paths converted to `/mnt/d/...` |
| H6 | Git-Bash/MSYS rewrote `/mnt/d/...` args into `C:/Program Files/Git/mnt/...` when calling wsl | **session-witnessed only** (no disk artifact — the failure lived in an interactive shell) | commands piped via stdin instead of argv |
| H7 | Scoring crashed `WinError 1920` — Windows cannot stat Linux venv symlinks (`lib64`) during copytree | **confirmed** (`score.py` symlink-skip rewrite documents the exact error; `EXCLUDED_DIR_GLOBS` widened) | skip all symlinks + venv-glob exclusion |
| H8 | SS 3.0.2 `synspec-continue` no-ops after propose ("No next artifact… Run /synspec-apply"), burning ~70 s per retry | **confirmed** (`ss_build.sh:843-846` and the SWE-Chain wrapper both encode the routing fix) | retries route to `synspec-apply` when no implementation exists |
| H9 | Propose-only workspace (artifacts, no code) falsely counted as build success (scored 1/33) | **consistent** (`workspace_has_implementation()` gate at `ss_build.sh:398-403` + `synspec_no_implementation` reason) | implementation gate before "built" |
| H10 | jsonlines grading hung: container exit 137, 27 collected / 0 parsed — blocking-read bug in agent-written `_iter_lines` | **confirmed** (`nl2repo-campaign.log:1222-1233` + finalize artifacts) | recorded as honest failure; per-test timeout on roadmap |
| H11 | Relaunched chain logs were 197 bytes — Python stdout block-buffered when redirected; diagnostics died in the buffer | **consistent** (`PYTHONUNBUFFERED=1` in the detached launcher; original truncated logs since overwritten) | unbuffered logging |
| H12 | SWE-Chain initially cloned into repo root — a `cd` to scratchpad failed silently before `git clone` | **consistent** (clean endpoint: `vendor/` gitignored, no root residue) | moved to `vendor/`, gitignored |
| H13 | Bare host pytest broke — global py312 has dangling editable installs pointing at deleted archive paths | **confirmed** (`__editable___*_finder.py` files in site-packages point at dead paths) | `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` workaround; uninstall pending approval |

## 2. Root causes

### C2 — Lifecycle coupling (the only *repeated* failure; corroborated, high confidence)
Multi-hour campaign processes were coupled to the interactive session lifecycle:
harness-tracked background tasks die on compaction/session restart, and the WSL VM is a
hidden transitive dependency that shuts down seconds after its last client exits — taking
dockerd and every container with it (`Exited (255)`). It recurred **three times** because
the kill telemetry is ambiguous (a "killed" status carries no cause, so user intervention
could not be distinguished from mechanical kills) and because the VM-idle dependency was
invisible until containers were found dead with daemon-death exit codes.
**Fix:** chains run as detached `Start-Process` `wsl.exe` clients that outlive the
session and keep the VM alive; `--resume` + diff replay make any future kill cheap.

### C3 — Undocumented third-party contracts (corroborated, high confidence)
Three integration assumptions failed only at runtime: SWE-Chain hard-keys provider/model
composition to the literal agent name `"opencode"` (H2); SynergySpec 3.0.2 requires an
explicit `synspec-apply` after propose — `synspec-continue` no-ops (H8); and a
propose-only workspace looks like success to a naive completion gate (H9). No cheap
one-step integration smoke test existed to catch any of these before a full campaign.

### C4 — Observability debt (corroborated, high confidence)
Failures were silent or ambiguous: buffered logs died with their process (H11), the nohup
death left no artifact (H3), unscoreable runs were silently dropped from the report
(fixed: "Valid but unscoreable" section in `report.py`), and kill notifications carry no
cause (C2). Consequence: each defect cost a full launch–diagnose–fix cycle instead of
being caught in one.

### C1 — Platform seams (partially refuted as originally stated)
The adversarial verifier confirmed the kernel — CRLF (H1), backslash-eating wsl argv
(H5), Windows-unstatable Linux symlinks (H7), block-buffered stdout (H11) are all real
silent-rewrite defects of the Windows → Git-Bash → wsl.exe → bash → Docker stack — but
refuted the framing that this cluster caused "most" launch failures, and noted the MSYS
path-rewriting incident (H6) left no disk artifact. Corrected claim: platform seams
contributed ~5 one-shot defects; lifecycle coupling (C2) caused the most *repeated*
failures.

## 3. Why it failed *so many times* (the meta-cause)

1. **Serial surfacing of latent defects.** This was the first full integration run of a
   new harness across a four-layer platform stack with three third-party components.
   With no staged smoke lane, each latent defect could only be discovered by launching a
   full campaign, failing, fixing, and relaunching. 12 of 13 incidents happened exactly
   once — the system was learning, not thrashing.
2. **Each discovery was expensive** because of C4: silent logs, artifact-free deaths,
   and cause-free kill events turned one-minute diagnoses into full cycles.
3. **The one genuine repeat (C2)** persisted through three rounds because two hidden
   dependencies stacked: session lifecycle → wsl.exe clients → WSL VM → dockerd →
   containers. Killing the top of that chain silently destroyed the bottom.
4. **None of it was the science failing.** No incident was a model or benchmark-task
   failure; the NL2Repo results (including 0% cells) are honest task outcomes, and the
   current SWE-Chain campaign runs with zero recurrence of any fixed defect.

## 4. New findings surfaced by this RCA (updated same day — see §6)

- **opencode ripgrep failure bursts — DIAGNOSED, fix applied for future runs:**
  opencode 1.17.7 ships no rg binary; it lazily downloads one from github.com at
  FIRST use into `~/.local/share/opencode/bin/rg`. SWE-Chain's hosts blacklist
  nullroutes github before the agent starts, so the download fails and the agent's
  grep/glob/skill tools fail 100% of the time — 280 failed calls, **zero successes,
  in all five chains of the current campaign**, which therefore ran with the agent's
  native search disabled (bash fallbacks only). Validity caveat: uniform across all
  chains/steps, so internally consistent, but absolute scores underestimate
  capability — and note upstream opencode baselines under the same blacklist would
  be equally impaired. Fix: `synergyspec_runner.py` now pre-seeds pinned rg 15.1.0
  at the exact resolver path before the blacklist is installed.
- **npm EPERM on drvfs mounts — DIAGNOSED, fix applied:** `synergyspec-selfevolving
  init` drops a local dashboard plugin; opencode's plugin auto-loader then
  background-installs its deps into `/workspace/.opencode/node_modules`, and npm's
  chmod of bin scripts fails on the 9p mount (EPERM), aborting the install and
  stalling attempt 1 ~70 s. No opencode.json switch exists; `ss_build.sh` now
  redirects `node_modules` onto container-local overlayfs via symlink (skipped by
  scoring's symlink exclusion). Cosmetic for scored results.
- **SWE-Chain grading always exits 0:** all `exit_code` fields in `live_results.jsonl`
  are 0 regardless of failures — per-test status/`failed_imports`/`collection_error` are
  the only truth; never use exit codes as a failure discriminator here.
- **Forensic blind spot:** `ss_build_logs/*.log` contain ANSI/NUL bytes, so
  directory-mode ripgrep silently skips them as binary; grep them by explicit path.
- Benign but recurring: `runpy` double-import RuntimeWarning at chain launch.

## 5. Preventive actions

1. ✅ **Preflight checker** — `scripts/preflight.py` (static checks + `--wsl` live
   checks); would have caught H1, H2, H5, H11 and missing auth in under a minute.
2. ✅ **`eol=lf`** — already pinned repo-wide in `.gitattributes`; the vendored clone
   is covered by preflight's CRLF scan instead.
3. ✅ **Kill attribution** — `swechain_launch.sh` writes
   `runs/_artifacts/control/swechain/baseline/swechain-<name>.pid` at start
   and an `exit=` line on normal termination; a pid file with no exit line and
   no live pid = external kill.
4. ✅ **Per-test grading timeout** — `score.py`: probe-gated, pinned `--no-deps`
   pytest-timeout install; `--timeout-method=signal` so the suite continues and the
   summary still parses; condition stamped into `score_result.json`
   (`test_timeout_s`). Adversarially reviewed; thread-method and unpinned-install
   defects in the first draft were caught and corrected.
5. ✅ **ripgrep + npm EPERM** — diagnosed and fixed (see §4).
6. ✅ **Host cleanup** — 17 dangling py312 editables removed (targets verified dead
   first; live installs untouched); bare pytest autoload works again.

## 6. Remediation log (2026-07-21, same day)

All six preventive actions applied and verified. Additional cleanup: five
mangled-path fossil directories (`D:SS_nl2repo_smoking_test...` — pre-fix H5
artifacts of 2026-07-20 22:47) removed from the repo root after confirming
`run.py` now routes `--ocdata` through `bash_path()`. Outstanding decision for
the operator: whether the current SWE-Chain campaign's uniform rg impairment
(§4) is acceptable for its smoke-campaign purpose or warrants a rerun with the
pre-seeded runner.

---
*Produced 2026-07-21 with a 9-agent forensic workflow (4 evidence miners → hypothesis
mapping → 4 adversarial cluster verifiers); all quoted evidence is on disk in this repo.
The live campaign was not touched: mining was read-only from the Windows side.*
