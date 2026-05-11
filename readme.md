# Nl2RepoBench

## Project Overview

NL2Repo is a benchmark designed to evaluate the performance of Large Language Models (LLMs) and coding agents on **long-horizon tasks** that require generating a **complete, runnable code repository from scratch (0-to-1)**. The benchmark consists of **104 distinct tasks**, each paired with its own testing environment.

## Running the Code

The current setup runs OpenHands in **headless batch mode**. Model behavior is controlled via the `config.toml` file. If you need to change the model configuration, please modify `config.toml` **before** starting the run.

The system currently uses a **file-to-file** execution workflow and manages Docker containers via **python-on-whales**. At the moment, **only local execution is supported**.

> **Note:** When running in headless mode across multiple machines, you must set up shared file management (e.g., NFS) or manually transfer files to the target machines in advance.

### Prerequisites

Before starting, ensure that Docker is installed locally and that the following images are available:

- `docker.all-hands.dev/all-hands-ai/openhands:0.56`
- `docker.all-hands.dev/all-hands-ai/runtime:0.56-nikolaik`

The runtime image can be customized. The default image is sufficient for running Python-based tasks and comes with **Python 3.12** preinstalled. If you need to support other languages, you can build your own runtime image and update the corresponding configuration in `openhands/openhands_app.py` (line 176).

## Data Layout

1. The `test_files` directory contains all repository-related task data, including:
   - A `.txt` file specifying the number of test cases
   - The repository documentation in `.md` format
   - Two `.json` files used for testing

2. All Docker volume mounts used for headless execution are stored in the `workspaces` directory. Each task is assigned a **unique UUID directory**. The task-specific configuration file is copied from a template and modified accordingly (mainly to mount the workspace directory into the runtime container).

3. Final results are saved in the `result` directory. Each task produces a single aggregated `.json` file, named using the task’s randomly generated UUID.

4. The project is launched using a `config.json` file. A sample configuration is shown below:

```json
{
  "startPro": [
    {
      "moduleName": "",
      "baseUrl": "",
      "sk": "",
      "proNameList": [
        "math-verify"
      ]
    }
  ],
  "max_pool_size": 20
}
```

### Configuration Fields

- **startPro**: A list of task nodes.
  - Each node corresponds to a single model configuration.
  - **proNameList**: A list of task names, which must match the subdirectory names under `test_files`.

- **max_pool_size**: The maximum number of concurrent threads. Once this limit is reached, additional tasks will be queued until resources become available.

- **runner** (optional, per-`startPro` entry): selects the agent backbone. One of:
  - `"openhands"` (default) — drives OpenHands in Docker, identical to the legacy path.
  - `"claude_code"` — drives the local `claude` CLI in headless mode (see "Claude Code Runner" below).

- **arm** (optional, per-`startPro` entry): selects the experimental arm for the Claude Code runner. Ignored when `runner` is `"openhands"`. One of:
  - `"baseline"` (default) — single-shot implementation prompt; no SynergySpec workflow.
  - `"synergyspec"` — runs `synergyspec init --tools claude --force` in the task workspace before invoking `claude`, and prompts the agent to drive `/synspec:propose` then `/synspec:apply`.

Entries that omit `runner` and `arm` behave exactly like the legacy OpenHands flow, so existing `config.json` files keep working.

## Claude Code Runner

The Claude Code runner is a parallel orchestrator (`claude_code/claude_app.py`) that mirrors the OpenHands runner's interface but uses the local `claude` CLI instead of Docker.

### Prerequisites

- Node.js ≥ 20.19.0 (required by SynergySpec).
- The `claude` CLI installed and reachable on `PATH`. The runner uses `claude -p --dangerously-skip-permissions`; `--dangerously-skip-permissions` is reasonable here because each task runs in an isolated `workspaces/<task>_<arm>/workspace/` directory.
- An `ANTHROPIC_API_KEY` available — either as an environment variable on the host, or provided per-entry via the `sk` field (which the runner exports as `ANTHROPIC_API_KEY` before invoking `claude`).
- For the SynergySpec arm only: the `synergyspec` CLI on `PATH`, or the `SYNERGYSPEC_BIN` environment variable pointing at either the CLI executable or the SynergySpec source directory.

### Sample config — Claude Code, baseline arm

```json
{
  "startPro": [
    {
      "moduleName": "claude-opus-4-7",
      "baseUrl": "",
      "sk": "",
      "runner": "claude_code",
      "arm": "baseline",
      "claude_timeout_seconds": 1800,
      "proNameList": ["aiofiles"]
    }
  ],
  "max_pool_size": 2
}
```

### Sample config — Claude Code, SynergySpec arm

```json
{
  "startPro": [
    {
      "moduleName": "claude-opus-4-7",
      "baseUrl": "",
      "sk": "",
      "runner": "claude_code",
      "arm": "synergyspec",
      "claude_timeout_seconds": 1800,
      "synergyspec_bin": "C:/path/to/SynergySpec/bin/synergyspec.js",
      "proNameList": ["aiofiles"]
    }
  ],
  "max_pool_size": 2
}
```

### Optional per-entry fields

- **claude_timeout_seconds** (default `1800`): wall-clock timeout for the `claude` subprocess. On timeout the process is terminated and the workspace is still post-processed.
- **claude_bin**: explicit path to the `claude` executable (otherwise resolved via `PATH`).
- **claude_extra_args**: extra arguments appended to the `claude` argv (advanced).
- **synergyspec_bin**: explicit path to the `synergyspec` executable or `synergyspec.js` (only used for `arm: "synergyspec"`).

### Workspace layout and side effects

Each task gets its own workspace directory:

```
workspaces/
  <pro_name>_<arm>/
    workspace/           # what the agent edits; what the post-processor zips and scores
    claude_stdout.log    # captured agent stdout
    claude_stderr.log    # captured agent stderr
```

For the SynergySpec arm, the runner executes `synergyspec init --tools claude --force` inside `workspace/`. This writes `synergyspec/` (config and templates) and `.claude/skills/` (slash-command skill files) into the workspace. These files are not stripped by the post-processor's package-file cleanup, so they appear in the per-task `workspace.zip`. They are harmless to scoring — the test image's `pip install -e .` and `pytest` only touch the implementation source.

### Result JSON

Each `result/<task_uuid>.json` gains two new fields: `runner` (e.g. `"claude_code"`) and `arm` (e.g. `"synergyspec"`). Existing fields are unchanged. Task UUIDs for the Claude Code runner are `<pro_name>_<arm>` so paired baseline/SynergySpec scores can be diffed by `pro_name`.

### Rough cost guidance

The Claude Code runner makes one full Claude session per task. Per-task token consumption depends on task difficulty; budget several US dollars per task at current Opus pricing for a full end-to-end run. Start with `"max_pool_size": 2` and a single task to validate before scaling. The SynergySpec arm typically uses more tokens than the baseline arm because the agent first writes proposal/specs/design/tasks artifacts before implementing.

### Prereq probing

When any task uses `runner: "claude_code"`, the dispatcher probes `claude --version` at startup before submitting work to the thread pool. When any task additionally uses `arm: "synergyspec"`, it also probes `synergyspec --version`. A missing CLI aborts only the affected Claude Code tasks (with a synthetic `status: "error"` result JSON) — OpenHands tasks in the same batch are unaffected.

