# Use Cases: add-claude-code-runner

Generated: 2026-05-10

## Overview

This document captures the use cases for the `add-claude-code-runner` change. The primary motivation is to enable evaluation of the SynergySpec workflow on NL2RepoBench by introducing a Claude Code–based agent runner with two configurable execution arms (baseline and SynergySpec-driven). Use cases describe how a benchmark operator orchestrates evaluation runs end-to-end, and how the runner interacts with the existing post-processor.

## Actor-Goal List

| Actor | Goal |
|-------|------|
| Benchmark Operator | Evaluate SynergySpec's contribution against a no-spec baseline on the same agent backbone |
| Benchmark Operator | Run a single task end-to-end as a smoke test before committing to a full sweep |
| Benchmark Operator | Reuse the existing post-processor without modification to score runner output |
| Claude Code Runner (internal actor) | Drive the `claude` CLI in headless mode against a prepared workspace and surface a result envelope to the orchestrator |

## Use Cases

### Use Case: Run a benchmark task with the SynergySpec arm
**Primary Actor**: Benchmark Operator
**Goal**: Score a single benchmark task using Claude Code driven through SynergySpec's spec-driven workflow.

#### Stakeholders & Interests
- Benchmark Operator: wants a reproducible, scriptable command that produces a numeric pass-rate score and saved artifacts.
- Claude Code Runner: needs the workspace prepared with `start.md` and SynergySpec initialized before invoking the agent.
- Post-Processor: needs implementation files in `workspace/` and a populated `TestData` object to compute the pytest pass count.

#### Preconditions
- The host machine has `claude` CLI installed and authenticated, plus Docker available for post-processing.
- The `synergyspec` CLI is reachable (installed globally or via `node <path>/bin/synergyspec.js`).
- `test_files/<task>/` contains `start.md`, `test_case_count.txt`, `test_commands.json`, and `test_files.json`.

#### Trigger
The operator launches `python main.py` with a `config.json` that selects `runner: "claude_code"` and `arm: "synergyspec"` for one or more `proNameList` entries.

#### Main Success Scenario
1. Operator runs `python main.py` with the configured `config.json`.
2. The runner dispatcher inspects the `runner` field and routes the task to the Claude Code runner.
3. The Claude Code runner creates `workspaces/<task>_synergyspec/workspace/` and copies the task's `start.md` into it.
4. The runner executes `synergyspec init --tools claude --force` inside the workspace, materializing `.claude/skills/` and `synergyspec/` scaffolding.
5. The runner invokes the `claude` CLI in headless mode with a prompt that directs it to read `start.md`, run `/synspec:propose`, then `/synspec:apply`, leaving generated implementation files in the workspace.
6. The runner waits for the CLI to exit, captures stdout/stderr and exit code, and surfaces a result envelope mirroring the OpenHands runner's shape.
7. The orchestrator calls `post_process_task(task_uuid, workspace_path, test_data, logger)` unchanged, which strips package files, applies the canonical test image, and reports `pytest_results`.
8. The orchestrator writes `result/<task_uuid>.json` annotated with `runner: "claude_code"` and `arm: "synergyspec"`.

#### Extensions
4a. `synergyspec init` fails (e.g., CLI not on PATH or write error).
  4a1. The runner logs the failure with stderr, marks the task `status: "error"`, sets `error` to the init message, and returns without invoking Claude. No post-processing runs.
5a. The `claude` CLI exits non-zero or times out.
  5a1. The runner records exit code and tail of logs, marks the task `status: "failed"`, and still calls the post-processor against whatever files exist so partial credit can be recorded.
6a. The agent produces no `workspace/` files at all.
  6a1. The post-processor proceeds, the test image build or pytest run fails, and `pytest_results.passed` ends up zero — the operator sees a legitimate zero rather than a crash.
7a. Docker is unavailable or the canonical test image cannot be pulled.
  7a1. `post_process_task` already returns `status: "error"`; the orchestrator propagates that into the result JSON.

#### Postconditions
- A `result/<task_uuid>.json` file exists with `runner`, `arm`, `pytest_results`, and the standard envelope fields.
- The workspace directory, log file, and zip archive are preserved on disk for inspection.

---

### Use Case: Run a benchmark task with the baseline arm
**Primary Actor**: Benchmark Operator
**Goal**: Produce a comparable Claude Code score on the same task without SynergySpec, so the operator can compute a paired delta.

#### Stakeholders & Interests
- Benchmark Operator: wants the baseline arm to differ from the SynergySpec arm only in the absence of `synergyspec init` and a corresponding prompt change — every other variable held fixed.

#### Preconditions
- Same as the SynergySpec arm minus the SynergySpec CLI requirement.

#### Trigger
The operator runs `python main.py` with `runner: "claude_code"` and `arm: "baseline"`.

#### Main Success Scenario
1. Operator runs `python main.py`.
2. The dispatcher routes the task to the Claude Code runner.
3. The runner creates `workspaces/<task>_baseline/workspace/` and copies `start.md` in.
4. The runner skips `synergyspec init`.
5. The runner invokes `claude` in headless mode with a single-shot prompt: "Implement the entire project per `start.md`."
6. The runner returns the result envelope; the orchestrator post-processes and writes `result/<task_uuid>.json` with `arm: "baseline"`.

#### Extensions
5a. The `claude` CLI exits non-zero or times out — same handling as the SynergySpec arm (step 5a).

#### Postconditions
- A baseline-arm result JSON exists for the same task name; subtracting from the SynergySpec score yields the per-task delta.

---

### Use Case: Smoke-test the runner on a single task
**Primary Actor**: Benchmark Operator
**Goal**: Verify every joint of the new runner (workspace prep → agent invocation → post-processing → score) before running the full 104-task suite.

#### Preconditions
- The Claude Code runner is implemented and importable.

#### Trigger
The operator points `config.json` at a single small task (e.g., `aiofiles`) with `max_pool_size: 1`.

#### Main Success Scenario
1. Operator edits `config.json` to a single entry (`proNameList: ["aiofiles"]`) and `runner: "claude_code"`.
2. Operator runs `python main.py`.
3. The runner completes the task end-to-end and writes a result JSON.
4. Operator inspects `result/<uuid>.json`, the workspace directory, and the log file to confirm files were generated, the test image built, and a non-error `pytest_results` block was produced.

#### Extensions
3a. Any step fails — the failure is visible in the result JSON and log, and the operator iterates on configuration before scaling.

#### Postconditions
- The operator has empirical evidence that the runner works end-to-end, including against the existing post-processor.

---

### Use Case: Dispatch multiple tasks across runners and arms in one config
**Primary Actor**: Benchmark Operator
**Goal**: Run a mixed batch (OpenHands and Claude Code; baseline and SynergySpec arms) from a single `config.json`.

#### Preconditions
- The dispatcher in `main.py` honors per-`startPro` `runner` and `arm` selectors.

#### Main Success Scenario
1. Operator authors `config.json` with multiple `startPro` entries, each specifying its own `runner` and `arm`.
2. The orchestrator iterates entries; for each, it constructs a runner-appropriate task descriptor and submits to the thread pool.
3. Each task writes its result JSON with `runner` and `arm` populated.
4. Operator post-processes the result directory to compute per-arm pass rates and deltas.

#### Extensions
1a. An entry specifies `runner: "claude_code"` but the `claude` CLI is not installed.
  1a1. The dispatcher fails fast at startup with a clear error rather than per-task during execution.

#### Postconditions
- All entries either produce a result JSON or surface a startup error; no silent skips.

---

## Notes
- The runner intentionally treats `claude` CLI as an opaque subprocess; we do not couple to its internal event stream.
- The post-processor's contract is preserved: it only reads the workspace directory and the `TestData` object.
- The two arms must produce result JSON objects of identical shape so downstream diff scripts can pair them by `pro_name`.

## Use Case Traceability Mapping
This section provides a centralized mapping of all use case steps for reference by specs, design, and tasks.

| Use Case Step | Description |
|---------------|-------------|
| UC1-S1 | Operator runs `python main.py` with a config selecting Claude Code runner and SynergySpec arm. |
| UC1-S2 | Dispatcher inspects `runner` field and routes the task to the Claude Code runner. |
| UC1-S3 | Runner creates `workspaces/<task>_synergyspec/workspace/` and copies `start.md` in. |
| UC1-S4 | Runner executes `synergyspec init --tools claude --force` inside the workspace. |
| UC1-S5 | Runner invokes `claude` CLI in headless mode with a SynergySpec-driving prompt. |
| UC1-S6 | Runner waits for completion, captures exit code and logs, returns result envelope. |
| UC1-S7 | Orchestrator calls `post_process_task` unchanged against the workspace. |
| UC1-S8 | Orchestrator writes `result/<task_uuid>.json` with `runner` and `arm` fields. |
| UC1-E4a | If `synergyspec init` fails, runner marks task `error` and skips Claude invocation. |
| UC1-E5a | If `claude` exits non-zero or times out, runner marks task `failed` but still post-processes. |
| UC1-E6a | If no workspace files are produced, post-processor proceeds and pass count ends at zero. |
| UC1-E7a | If Docker or the canonical test image is unavailable, `post_process_task` returns `error` and runner propagates it. |
| UC2-S1 | Operator runs `python main.py` with Claude Code runner and baseline arm. |
| UC2-S2 | Dispatcher routes the task to the Claude Code runner. |
| UC2-S3 | Runner creates `workspaces/<task>_baseline/workspace/` and copies `start.md`. |
| UC2-S4 | Runner skips `synergyspec init`. |
| UC2-S5 | Runner invokes `claude` with a single-shot implementation prompt. |
| UC2-S6 | Orchestrator post-processes and writes result JSON tagged `arm: "baseline"`. |
| UC2-E5a | Same Claude CLI failure handling as UC1-E5a. |
| UC3-S1 | Operator configures `config.json` for one task and `max_pool_size: 1`. |
| UC3-S2 | Operator runs `python main.py`. |
| UC3-S3 | Runner completes the task end-to-end and writes a result JSON. |
| UC3-S4 | Operator inspects result JSON, workspace, and log to validate plumbing. |
| UC3-E3a | If any step fails, the failure is visible in the result JSON for iteration. |
| UC4-S1 | Operator authors `config.json` with multiple `startPro` entries, each with its own `runner` and `arm`. |
| UC4-S2 | Orchestrator iterates entries and submits each to the thread pool. |
| UC4-S3 | Each task writes its result JSON with `runner` and `arm` populated. |
| UC4-S4 | Operator post-processes the result directory to compute per-arm pass rates. |
| UC4-E1a | If `claude` CLI is missing, dispatcher fails fast at startup with a clear error. |

### Mapping Guidelines for Downstream Artifacts:
- **Specs**: Reference steps using "**Implements**: UC1-S1 - [description]"
- **Design**: Reference steps using "**Addresses**: UC1-S1 - [description]"
- **Tasks**: Reference steps using "(Addresses: UC1-S1)" or "(Addresses: UC1-S1, UC1-S2)"
