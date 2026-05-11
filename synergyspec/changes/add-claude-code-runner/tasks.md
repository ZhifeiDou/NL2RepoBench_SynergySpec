## Implementation Overview
This task list implements the `add-claude-code-runner` change.
See `usecases.md` "Use Case Traceability Mapping" section for the complete list of use case steps.
Each task below indicates which use case step(s) it implements.

## 1. Scaffolding and configuration schema

- [x] 1.1 Create the `claude_code/` package with `__init__.py` so it imports as a sibling of `openhands/`. (Addresses: UC1-S2, UC4-S2)
- [x] 1.2 Extend `config.json` (and a documented sample in `readme.md`) with optional per-`startPro` fields `runner` and `arm`, defaulting to `"openhands"` and `"baseline"`. (Addresses: UC1-S1, UC2-S1, UC4-S1)
- [x] 1.3 Document the supported `runner` and `arm` values, defaults, and backward-compatibility behavior in `readme.md`. (Addresses: UC1-S1, UC2-S1)

## 2. Prompts module

- [x] 2.1 Create `claude_code/prompts.py` with `baseline_prompt(start_md_filename)` returning a single-shot implementation instruction equivalent to today's OpenHands prompt. (Addresses: UC2-S5)
- [x] 2.2 Add `synergyspec_prompt(start_md_filename)` directing the agent to run `/synspec:propose` then `/synspec:apply` against `start.md`, with an explicit instruction that implementation files must live at the workspace root, not inside `synergyspec/changes/`. (Addresses: UC1-S5)

## 3. Claude Code runner

- [x] 3.1 Create `claude_code/claude_app.py` exporting `start_app(app_data)` returning a result dict shape-compatible with `openhands.openhands_app.start_app`. (Addresses: UC1-S6, UC2-S6)
- [x] 3.2 Implement workspace prep: create `workspaces/<pro_name>_<arm>/workspace/`, copy `test_files/<pro_name>/start.md` into it, and surface a clean error envelope if `start.md` is missing. (Addresses: UC1-S3, UC2-S3)
- [x] 3.3 Implement `synergyspec init --tools claude --force` invocation (preferring PATH, falling back to `node $SYNERGYSPEC_BIN/synergyspec.js`) only when `arm == "synergyspec"`; skip entirely for baseline. (Addresses: UC1-S4)
- [x] 3.4 Detect non-zero exit from `synergyspec init`, capture stderr, return `status: "error"` with `error` populated, and skip Claude invocation for that task. (Addresses: UC1-E4a)
- [x] 3.5 Implement `claude` CLI subprocess invocation with arm-specific prompt, `cwd` set to the workspace, configurable wall-clock timeout (default 1800s), and persistent `claude_stdout.log` / `claude_stderr.log` under the task workspace directory. (Addresses: UC1-S5, UC2-S5)
- [x] 3.6 Handle non-zero exit and timeout: terminate subprocess on timeout, mark `status: "failed"` with timeout/exit message, but still proceed to post-processing. (Addresses: UC1-E5a, UC2-E5a)
- [x] 3.7 Always invoke `openhands.post_processor.post_process_task` after the agent step (unless `synergyspec init` itself failed), so partial credit and empty-workspace cases both produce a real `pytest_results` block. (Addresses: UC1-S7, UC1-E6a)
- [x] 3.8 Propagate `post_process_task` errors into the result envelope without rewriting them; set envelope `status` to `"failed"` when the post-processor returns `status: "error"`. (Addresses: UC1-E7a)
- [x] 3.9 Populate the returned dict with all keys the OpenHands runner returns (`task_uuid`, `workspace_path`, `module_name`, `pro_name`, `port`, `exit_code`, `status`, `post_process_result`, `test_score`, `score`, `container_id`, `container_name`) plus new `runner: "claude_code"` and `arm` fields. Use placeholder values for fields that don't apply (e.g., `port: 0`, `container_id: ""`). (Addresses: UC1-S6, UC2-S6)

## 4. Orchestrator dispatch

- [x] 4.1 In `main.py` (or a thin `dispatcher.py` it imports), build a dispatch table mapping `runner` strings to a callable that takes a task descriptor and submits to the existing `ThreadPoolExecutor`. (Addresses: UC1-S2, UC2-S2, UC4-S2)
- [x] 4.2 Update the existing `start_openhands` flow (or split into `start_batch`) so the per-entry `runner` field selects the dispatch target; entries with unknown `runner` produce a logged error and a synthetic error envelope without aborting the batch. (Addresses: UC4-S2)
- [x] 4.3 Persist `runner` and `arm` into `result/<task_uuid>.json` by extending the existing save block. Preserve all current fields. (Addresses: UC1-S8, UC2-S6, UC4-S3)
- [x] 4.4 Add a startup-time CLI probe: when any task has `runner: "claude_code"`, run `claude --version` (or equivalent); when any task additionally has `arm: "synergyspec"`, also probe the SynergySpec CLI. If a required CLI fails, log an error naming it and refuse to submit the affected tasks. OpenHands tasks proceed unaffected. (Addresses: UC4-E1a)

## 5. Smoke testing and validation

- [x] 5.1 Run the runner end-to-end against `aiofiles` with `runner: "claude_code"` and `arm: "baseline"`; confirm `result/aiofiles_baseline.json` is written with non-error `pytest_results`. (Addresses: UC3-S1, UC3-S2, UC3-S3, UC3-S4) — Result: 210 passed / 1 failed / 8 skipped on 202 expected; capped success_rate 100%.
- [x] 5.2 Run the same task with `arm: "synergyspec"`; confirm `result/aiofiles_synergyspec.json` is produced and the workspace shows `.claude/skills/` plus implementation files at the workspace root. (Addresses: UC1-S3, UC1-S4, UC1-S5, UC1-S6, UC1-S7, UC1-S8) — Result: 206 passed / 5 failed / 8 skipped on 202 expected; all 5 SynergySpec artifacts present; source code at workspace root in `src/aiofiles/`.
- [x] 5.3 Force a failure scenario (e.g., make `synergyspec` CLI unavailable for a SynergySpec arm task) and verify the result JSON shows the init error with `status: "error"`. (Addresses: UC1-E4a) — Bogus `synergyspec_bin` produced `status: "error"`, `error: "synergyspec init failed: synergyspec CLI not found"`, no Claude invocation. Bonus: caught a real bug — resolver was silently falling back to PATH when explicit override didn't resolve; fixed to make explicit overrides sticky.
- [x] 5.4 Force a timeout (configure a very low `claude_timeout_seconds` for a single task) and verify the runner terminates the subprocess, marks `status: "failed"`, and still runs post-processing. (Addresses: UC1-E5a) — 5s timeout terminated subprocess at 5.0s, `status: "failed"`, `error: "claude CLI timed out after 5s"`, post-processor still produced a `pytest_results` block.

## 6. Documentation

- [x] 6.1 Update `readme.md` with a "Claude Code Runner" section: required CLIs, `config.json` schema additions, sample baseline/SynergySpec config snippets, and rough cost guidance. (Addresses: UC1-S1, UC2-S1)
- [x] 6.2 Note in `readme.md` that `synergyspec init` writes `synergyspec/` and `.claude/` into the workspace, which is harmless to scoring but appears in the zip archive. (Addresses: UC1-S4)
