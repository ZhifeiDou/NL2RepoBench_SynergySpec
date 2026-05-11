## Context

NL2RepoBench currently drives a single agent — OpenHands in headless Docker — to generate full Python repositories from `start.md` specs. Scoring is delegated to `openhands/post_processor.py`, which strips package files from the workspace, layers it on the canonical test image at `ghcr.io/multimodal-art-projection/nl2repobench/<task>:1.0`, and parses pytest output. The post-processor's only contract with the agent is "leave source files in `workspace/`."

SynergySpec is a spec-driven workflow scaffold (`synergyspec init` writes skill files like `.claude/skills/synergyspec-*.md`) that an AI coding agent reads to discipline itself through a `propose → specs → design → tasks → apply` cycle. OpenHands is not on SynergySpec's supported-tools list — its agent loop won't discover or follow those skill files. Therefore, to evaluate SynergySpec's contribution, we need a SynergySpec-supported agent backbone wired into the benchmark.

Claude Code is the most mature SynergySpec target: it has stable headless-mode invocation, predictable skill-file discovery under `.claude/skills/`, and an established slash-command convention (`/synspec:propose`, `/synspec:apply`). Using the same backbone for both arms (raw Claude Code as baseline, Claude Code + SynergySpec as treatment) keeps the comparison honest — score deltas reflect SynergySpec's contribution, not differences between OpenHands and Claude Code.

Stakeholders: the benchmark operator (designs experiments, runs sweeps), the post-processor (unchanged consumer of the workspace), and the existing OpenHands runner (must keep working unchanged).

## Use Case Coverage
See `usecases.md` "Use Case Traceability Mapping" section for the complete list of use case steps. This design addresses:

- UC1-S1, UC2-S1, UC4-S1: Operator authors `config.json` selecting runner and arm → **Decision 1** (config schema extension).
- UC1-S2, UC2-S2, UC4-S2: Dispatcher routes each task to the configured runner → **Decision 2** (dispatch in `main.py`).
- UC1-S3, UC2-S3: Workspace prep with arm-suffixed directory → **Decision 3** (workspace layout).
- UC1-S4: `synergyspec init --tools claude --force` for treatment arm only → **Decision 4** (init wrapper).
- UC1-S5, UC2-S5: Invoke `claude` CLI headless with arm-specific prompt → **Decision 5** (CLI invocation) and **Decision 6** (prompts module).
- UC1-S6, UC2-S6, UC1-S8: Capture outcome and write result JSON with `runner`/`arm` fields → **Decision 7** (result envelope) and **Decision 2** (orchestrator persists).
- UC1-S7: Hand off to unchanged `post_process_task` → **Decision 7** (no post-processor changes).
- UC1-E4a: `synergyspec init` failure path → **Decision 4** (error envelope, skip Claude).
- UC1-E5a, UC2-E5a: Claude CLI failure / timeout → **Decision 5** (timeout + subprocess management).
- UC1-E6a: Empty workspace tolerance → **Decision 7** (always post-process).
- UC1-E7a: Propagate post-processor errors → **Decision 7** (don't rewrite).
- UC3-S1..UC3-S4, UC3-E3a: Smoke-test path → emerges naturally from the dispatcher; no special code path needed.
- UC4-E1a: Fail fast on missing CLI → **Decision 8** (startup probe).

### Unaddressed Use Case Steps
None. Every step in the traceability table is mapped to a decision above.

## Goals / Non-Goals

**Goals:**
- Add a Claude Code agent runner that produces a result envelope shape-compatible with the OpenHands runner.
- Allow per-task selection of runner (`openhands` | `claude_code`) and, for Claude Code, arm (`baseline` | `synergyspec`).
- Reuse `openhands/post_processor.py` verbatim — zero changes to its signature, behavior, or expectations.
- Preserve the existing OpenHands path as the default when `runner` is omitted, so today's `config.json` files keep working.
- Tag result JSON with `runner` and `arm` so downstream diff scripts can pair scores cleanly.

**Non-Goals:**
- Streaming or parsing the `claude` CLI event stream. We treat it as an opaque subprocess.
- Implementing a new SynergySpec adapter for OpenHands. That's a separate, larger effort.
- Adding retries, automatic prompt repair, or any "smartness" beyond a single Claude invocation per task. Reliability comes from the agent itself, not the harness.
- Changing the post-processor, the test data layout, or the Docker image conventions.
- Adding a UI, dashboard, or live progress display beyond what the existing logger emits.

## Decisions

### Decision 1: Extend `config.json` with optional `runner` and `arm` fields
**Addresses**: UC1-S1, UC2-S1, UC4-S1 - Operator authors `config.json` selecting runner and arm.

Each entry in `startPro` may include two new string fields:
- `runner`: one of `"openhands"` (default) or `"claude_code"`.
- `arm`: one of `"baseline"` (default) or `"synergyspec"`. Only meaningful when `runner == "claude_code"`; ignored otherwise.

**Rationale**: Defaults preserve backward compatibility — every existing `config.json` continues to behave identically. Per-entry rather than top-level lets the operator mix runners and arms in one sweep.

**Alternative Considered**: A global `runner` selector at config root — rejected because it prevents mixed batches in a single run, forcing the operator to maintain multiple config files for paired comparisons.

### Decision 2: Dispatch on `runner` in `main.py` before the thread pool
**Addresses**: UC1-S2, UC2-S2, UC4-S2 - Dispatcher routes each task to the configured runner.

`main.py` (or a small dispatcher module it calls) inspects each task entry's `runner` field at config-load time, builds a runner-specific task descriptor, and submits to the existing `ThreadPoolExecutor`. The worker function differs by runner but the pool is shared (so `max_pool_size` still bounds total concurrency).

The dispatch table is a Python dict mapping `runner` strings to a callable that takes a task descriptor and returns the result envelope. Unknown runner strings produce a logged error and a synthetic `status: "error"` envelope without aborting the whole batch.

**Rationale**: Keeps the existing thread-pool and result-aggregation logic intact. Adding runners is a one-line change to the dispatch table.

**Alternative Considered**: Multiple top-level orchestrators per runner — rejected because it duplicates aggregation, result-saving, and pool management.

### Decision 3: Workspace layout with arm suffix
**Addresses**: UC1-S3, UC2-S3 - Runner creates `workspaces/<task>_<arm>/workspace/` and copies `start.md` in.

The Claude Code runner names its workspaces `workspaces/<pro_name>_<arm>/workspace/`. This mirrors the existing OpenHands convention (`workspaces/<pro_name>_bo<n>/workspace/`) so the post-processor finds files in the expected relative location.

Distinct arms write to distinct directories, so a baseline and SynergySpec run of the same task coexist on disk without collision and can be diffed manually.

**Rationale**: The post-processor reads only `workspace/`, not the parent directory name, so any non-colliding naming works. Embedding the arm in the directory name avoids accidental cross-contamination and makes manual inspection self-describing.

**Alternative Considered**: UUID-based directory names — rejected because they make manual inspection painful and break determinism.

### Decision 4: SynergySpec init runs once, in the workspace, only for the treatment arm
**Addresses**: UC1-S4 (init), UC1-E4a (init failure).

Before invoking Claude, the runner shells out to `synergyspec init --tools claude --force` with `cwd = workspace_path`. The `--force` flag suppresses interactive prompts (`synergyspec init` is interactive by default). Init is invoked via:
- `synergyspec` if found on PATH; otherwise
- `node <SYNERGYSPEC_BIN>/synergyspec.js`, where `SYNERGYSPEC_BIN` is configurable (default: lookup heuristic, then env var `SYNERGYSPEC_BIN`).

On non-zero exit, the runner captures stderr, returns `status: "error"` with `error` set to the stderr tail, and does NOT invoke Claude. The orchestrator still writes a result JSON so the failure is visible.

**Rationale**: Init is a precondition for the SynergySpec arm's prompt to make sense — without `.claude/skills/synergyspec-*.md`, the `/synspec:*` slash commands are no-ops. Failing fast here surfaces the problem clearly rather than producing an indistinguishable bad agent run.

**Alternative Considered**: Pre-initializing SynergySpec into a template workspace and copying — rejected because `synergyspec init` is fast and copying invites template drift.

### Decision 5: `claude` CLI as opaque subprocess with timeout
**Addresses**: UC1-S5, UC2-S5 (invocation), UC1-E5a, UC2-E5a (timeout/failure).

The runner launches `claude` with:
- `cwd = workspace_path`
- non-interactive / headless flag (the exact flag to be confirmed against the installed Claude Code version during implementation; e.g., `--print` or equivalent)
- the arm-specific prompt passed via stdin or `-p`/`--prompt` (whichever the CLI supports for non-interactive single-prompt mode)
- model selection respected via the existing `module_name` field on the task descriptor (or whatever Claude Code reads from environment)
- a wall-clock timeout (default 1800 seconds, configurable via `config.json` field `claude_timeout_seconds` at the task entry level)

Stdout and stderr are captured into memory (bounded to the last N KB to avoid runaway logs) and persisted alongside the workspace as `claude_stdout.log` / `claude_stderr.log`. On timeout, the subprocess is terminated (SIGTERM then SIGKILL after a short grace period) and the task is marked `status: "failed"` with a timeout-explaining `error`.

**Rationale**: Treating the agent as opaque avoids brittle coupling to the CLI's internal event format. Persistent logs are essential for debugging agent failures after the fact.

**Alternative Considered**: Streaming and parsing Claude Code events to enrich the result envelope — rejected as over-scoped for an evaluation harness; the post-processor's pass count is the canonical score.

### Decision 6: Prompts live in `claude_code/prompts.py`, one per arm
**Addresses**: UC1-S5, UC2-S5 - Prompt selection by arm.

A small Python module exports two functions: `baseline_prompt(start_md_filename: str) -> str` and `synergyspec_prompt(start_md_filename: str) -> str`. Each returns the prompt text the runner will hand to `claude`.

- **Baseline prompt**: a single instruction equivalent to today's OpenHands prompt — "Read `start.md`. Implement the entire project per the spec so that it can be installed and tested in this directory."
- **SynergySpec prompt**: an instruction that directs the agent to read `start.md`, run `/synspec:propose` (which is the one-shot variant that produces all artifacts), then run `/synspec:apply`. The prompt explicitly notes that `start.md` is the source requirement and that the final implementation files must live at the workspace root (not inside `synergyspec/changes/`).

Centralizing prompts makes A/B prompt iteration trivial and keeps them out of orchestration code.

**Rationale**: A pluggable prompt boundary is the cheapest place to iterate on what we're actually testing. If we later want to add `--arm synergyspec-tdd` or `--arm synergyspec-explore`, it's a new function in this file plus a one-line dispatch.

**Alternative Considered**: Inline prompts as f-strings in the runner — rejected because it conflates prompt design with orchestration and obscures what the experiment is actually measuring.

### Decision 7: Result envelope mirrors `openhands_app.py` and post-processor runs unconditionally
**Addresses**: UC1-S6, UC1-S7, UC1-S8, UC1-E6a, UC1-E7a, UC2-S6.

The Claude Code runner returns a dict with the same keys as `openhands_app.start_app`'s return value (`task_uuid`, `workspace_path`, `module_name`, `pro_name`, `port` — set to a placeholder like 0 for non-port runners — `exit_code`, `status`, `post_process_result`, `test_score`, `score`, `container_id`, `container_name`). It additionally sets `runner: "claude_code"` and `arm: <arm>`.

The runner ALWAYS invokes `post_process_task` after the agent exits (success, failure, or timeout), unless `synergyspec init` itself failed (in which case there's nothing to score). This ensures partial-credit cases (agent produced some files before failing) are still measured.

The orchestrator (in `main.py`) extends its result-save block to write `runner` and `arm` into the result JSON. This is a two-line addition; the existing save logic is otherwise unchanged.

**Rationale**: Shape compatibility means the dispatcher and result-saving code don't fork. Always post-processing matches the OpenHands behavior and avoids silently zeroing partial work.

**Alternative Considered**: Skipping post-processing when the agent fails — rejected because partial scores are useful signal and the post-processor is robust to empty workspaces.

### Decision 8: Startup-time CLI probe
**Addresses**: UC4-E1a - If `claude` CLI is missing, dispatcher fails fast at startup with a clear error.

Before submitting any Claude Code task, the dispatcher runs `claude --version` (or equivalent quick probe) and, if at least one task uses `arm: "synergyspec"`, also probes the SynergySpec CLI. If either required CLI fails the probe, the orchestrator logs an error naming the missing CLI and refuses to submit the affected Claude Code tasks (OpenHands tasks proceed normally).

**Rationale**: Discovering a missing CLI 50 tasks into a sweep wastes hours of wall time. Probing once at startup is cheap insurance.

**Alternative Considered**: Probing inside each worker — rejected because it produces noisy per-task failures instead of one clear startup error.

## Risks / Trade-offs

- **Claude Code CLI non-interactive flag may differ across versions** → Mitigation: probe at startup, document required minimum version in `readme.md`, and isolate the invocation in a single function so the flag is easy to change.
- **`synergyspec init --force` writes files into the workspace that the post-processor doesn't strip** → Mitigation: the `synergyspec/` directory and `.claude/` directory are not package files (not in `post_processor.remove_package_files`'s list) and not source code that would interfere with `pip install -e .`. They are noise in the workspace zip but harmless to scoring. If they cause issues, add them to a runner-side cleanup step before handoff.
- **The treatment arm produces files at `synergyspec/changes/<name>/` instead of at the workspace root** → Mitigation: the prompt explicitly tells the agent that final implementation must live at the workspace root, not inside `synergyspec/`. If agents still misplace files, the prompt is the place to fix it, not the runner.
- **Claude Code rate limits or transient errors will be misattributed to SynergySpec** → Mitigation: log full stderr per task; consider future option to retry once on transient failures. Out of scope for v1.
- **Comparison validity depends on identical agent settings across arms** → Mitigation: both arms invoke `claude` with identical CLI flags and identical model selection; only the workspace contents (presence of `.claude/skills/synergyspec-*.md`) and the prompt differ. This is the experimental contrast we want.
- **Per-task cost is non-trivial (full Claude Code sessions)** → Mitigation: smoke-test on 1 task before scaling; document estimated cost per task in `readme.md`.
- **Thread-pool contention if many concurrent Claude Code invocations hit API rate limits** → Mitigation: keep `max_pool_size` low for Claude Code sweeps (e.g., 2–4), document in `readme.md`.

## Migration Plan

1. Land the new `claude_code/` package and `main.py` dispatch changes behind the default `runner: "openhands"`. Existing configs are unaffected.
2. Smoke-test on one task per arm (baseline and SynergySpec) on `aiofiles` to verify the plumbing end-to-end.
3. Run a small sweep (5–10 tasks) on both arms; compute per-task deltas.
4. If the smoke and small-sweep results look reasonable, run the full 104-task suite.
5. **Rollback**: revert `main.py` and delete the `claude_code/` directory. No data migration needed — all changes are additive.

## Open Questions

- Which `claude` CLI flag enables true headless single-prompt mode in the currently installed version? (To confirm during smoke-test.)
- Should the SynergySpec arm use `/synspec:propose` (one-shot all-artifacts) or `/synspec:ff` (fast-forward through artifacts)? Both reach implementation; one-shot is faster, fast-forward may allow more deliberation. Default to `/synspec:propose` for v1; revisit if treatment scores are surprisingly low.
- Do we want a third arm (`synergyspec-tdd`) using the TDD variant of the apply step? Easy to add later in `prompts.py`. Defer to v1+1.
- Should the runner emit a structured JSON event log for downstream analysis, or is the existing per-task result JSON sufficient? Defer — start with result JSON, add structured logs only if analysis becomes painful.
