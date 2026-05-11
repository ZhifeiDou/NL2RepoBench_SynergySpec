# Spec: claude-code-runner

Generated: 2026-05-10

## Overview
This spec defines the `claude-code-runner` capability: a per-task orchestration module that prepares a workspace, optionally initializes SynergySpec, invokes the `claude` CLI in headless mode, and returns a result envelope shaped identically to the existing OpenHands runner so the unchanged post-processor can score its output.

See `usecases.md` "Use Case Traceability Mapping" for the complete list of use case steps.

## Use Case Traceability
This spec implements the following use case steps:
- UC1-S3, UC2-S3: Prepare workspace directory and copy `start.md`.
- UC1-S4: Initialize SynergySpec inside the workspace (treatment arm only).
- UC1-S5, UC2-S5: Invoke the `claude` CLI in headless mode.
- UC1-S6, UC2-S6: Capture exit code and logs; return result envelope.
- UC1-S7: Hand off to the existing `post_process_task` unchanged.
- UC1-E4a: Handle `synergyspec init` failure.
- UC1-E5a, UC2-E5a: Handle `claude` CLI non-zero exit or timeout.
- UC1-E6a: Tolerate empty workspace output without crashing.
- UC1-E7a: Propagate `post_process_task` errors.

## ADDED Requirements

### Requirement: Prepare workspace before agent invocation
**Implements**: UC1-S3, UC2-S3 - Runner creates `workspaces/<task>_<arm>/workspace/` and copies `start.md` in.
The Claude Code runner SHALL create a per-task workspace at `workspaces/<task>_<arm>/workspace/` and copy the task's `start.md` into it before any agent invocation. The arm suffix MUST distinguish baseline from SynergySpec runs so they do not collide on disk.

#### Scenario: Workspace created for SynergySpec arm
- **WHEN** the runner is invoked with task `aiofiles` and `arm: "synergyspec"`
- **THEN** the directory `workspaces/aiofiles_synergyspec/workspace/` exists and contains `start.md` identical to `test_files/aiofiles/start.md`

#### Scenario: Workspace created for baseline arm
- **WHEN** the runner is invoked with task `aiofiles` and `arm: "baseline"`
- **THEN** the directory `workspaces/aiofiles_baseline/workspace/` exists and contains `start.md`, and does not share state with the SynergySpec workspace

#### Scenario: Missing start.md
- **WHEN** the task's `start.md` does not exist or is not readable
- **THEN** the runner logs the error, returns `status: "error"` with `error` set to the failure message, and does not invoke the `claude` CLI

### Requirement: Initialize SynergySpec for the treatment arm
**Implements**: UC1-S4 - Runner executes `synergyspec init --tools claude --force` inside the workspace.
The Claude Code runner SHALL run `synergyspec init --tools claude --force` inside the workspace directory exactly once per task when `arm` equals `synergyspec`, and SHALL NOT run it when `arm` equals `baseline`.

#### Scenario: SynergySpec arm initializes scaffolding
- **WHEN** the runner processes a task with `arm: "synergyspec"`
- **THEN** after the init step, the workspace contains `.claude/skills/synergyspec-propose.md` (or its equivalent skill files) and `synergyspec/config.yaml`

#### Scenario: Baseline arm skips init
- **WHEN** the runner processes a task with `arm: "baseline"`
- **THEN** the workspace does not contain any `.claude/skills/` directory or `synergyspec/` directory created by the runner

### Requirement: Handle SynergySpec init failure
**Implements**: UC1-E4a - If `synergyspec init` fails, runner marks task `error` and skips Claude invocation.
The runner SHALL detect non-zero exit from `synergyspec init`, log stderr, mark the task `status: "error"` with `error` set to the init failure message, and SHALL NOT invoke the `claude` CLI for that task.

#### Scenario: init fails because CLI is missing
- **WHEN** `synergyspec init` cannot be located on PATH or the configured invocation
- **THEN** the runner returns an envelope with `status: "error"`, `error` containing the init failure, and `pytest_results` absent or zeroed

### Requirement: Invoke Claude CLI in headless mode
**Implements**: UC1-S5, UC2-S5 - Runner invokes `claude` CLI with an arm-appropriate prompt.
The runner SHALL invoke the `claude` CLI as a subprocess with stdin/stdout piped, `cwd` set to the workspace, a non-interactive flag set, and a prompt loaded from `claude_code/prompts.py` selected by `arm`. The baseline prompt SHALL instruct the agent to implement the project directly from `start.md`. The SynergySpec prompt SHALL instruct the agent to run `/synspec:propose` (or `/synspec:ff`) followed by `/synspec:apply`, both referencing `start.md` as the source requirement.

#### Scenario: Baseline arm prompt
- **WHEN** the runner invokes `claude` for `arm: "baseline"`
- **THEN** the prompt directs the agent to implement the project per `start.md` without referencing SynergySpec workflows

#### Scenario: SynergySpec arm prompt
- **WHEN** the runner invokes `claude` for `arm: "synergyspec"`
- **THEN** the prompt directs the agent to execute the SynergySpec spec-driven flow ending in implementation, leaving generated source files in the workspace

### Requirement: Capture agent execution outcome
**Implements**: UC1-S6, UC2-S6 - Runner waits for completion, captures exit code and logs, returns result envelope.
The runner SHALL wait for the `claude` subprocess to exit, capture exit code and the tail of combined stdout/stderr, and return a Python dict containing at minimum: `task_uuid`, `workspace_path`, `module_name`, `pro_name`, `port` (may be 0 for non-port runners), `exit_code`, `status`, and `runner: "claude_code"`. The result dict SHALL be shape-compatible with the OpenHands runner's return value so the existing dispatch in `main.py` can write it through unchanged.

#### Scenario: Successful exit
- **WHEN** the `claude` CLI exits with code 0
- **THEN** the runner returns `status: "completed"`, populated with `exit_code: 0` and the workspace path

#### Scenario: Non-zero exit
- **WHEN** the `claude` CLI exits with a non-zero code
- **THEN** the runner returns `status: "failed"` with the exit code and tail of logs, and still proceeds to call the post-processor

### Requirement: Enforce per-task timeout
**Implements**: UC1-E5a, UC2-E5a - If `claude` exits non-zero or times out, runner marks task `failed` but still post-processes.
The runner SHALL enforce a per-task timeout (configurable, default 1800 seconds). On timeout, the subprocess SHALL be terminated, the task marked `status: "failed"`, `error` set to a timeout message, and the workspace post-processed against whatever files exist.

#### Scenario: Timeout reached
- **WHEN** the agent runs longer than the configured timeout
- **THEN** the subprocess is terminated, the result envelope has `status: "failed"` and `error` mentioning the timeout, and post-processing still runs

### Requirement: Hand off to existing post-processor
**Implements**: UC1-S7 - Orchestrator calls `post_process_task` unchanged against the workspace.
The runner SHALL invoke `openhands.post_processor.post_process_task(task_uuid, workspace_path, test_data, logger)` after the agent completes (or fails). The runner SHALL NOT modify the post-processor's signature, the contents of `workspace_path` before handoff (other than what the agent produced), or the `TestData` shape.

#### Scenario: Successful agent run
- **WHEN** the agent completes and the post-processor returns `status: "success"`
- **THEN** the result envelope's `post_process_result` field is the dict returned by `post_process_task`, and `test_score` equals `pytest_results.passed`

#### Scenario: Agent failed but workspace has partial files
- **WHEN** the agent exits non-zero but `workspace/` contains source files
- **THEN** the post-processor still runs and any partial pass count is recorded

### Requirement: Tolerate empty workspace output
**Implements**: UC1-E6a - If no workspace files are produced, post-processor proceeds and pass count ends at zero.
The runner SHALL NOT short-circuit post-processing when the workspace contains only `start.md`. It SHALL hand the workspace off to the post-processor and let the resulting zero pass count be recorded normally.

#### Scenario: Empty implementation
- **WHEN** the agent produces no files beyond `start.md`
- **THEN** the post-processor proceeds, the Docker test image build fails or pytest collects zero tests, and `pytest_results.passed` is recorded as 0 in the result JSON

### Requirement: Propagate post-processor errors
**Implements**: UC1-E7a - If Docker or the canonical test image is unavailable, `post_process_task` returns `error` and runner propagates it.
The runner SHALL propagate `post_process_task` errors into the result envelope's `post_process_result` field without rewriting them, and set the envelope's `status` to `"failed"` when the post-processor reports `status: "error"`.

#### Scenario: Docker unavailable
- **WHEN** the post-processor returns `status: "error"` because Docker is not reachable
- **THEN** the runner's envelope `status` is `"failed"`, `post_process_result.error` is preserved verbatim, and the result JSON is written so the operator can see what failed
