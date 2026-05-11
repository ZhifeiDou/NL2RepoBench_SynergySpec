## Why

The benchmark currently has only one agent runner (`openhands/openhands_app.py`), which drives OpenHands inside Docker with a one-shot prompt. To evaluate whether SynergySpec's spec-driven workflow improves repo-from-scratch generation, we need an agent backbone that SynergySpec actually supports — OpenHands is not on its supported-tools list, so the only honest comparison is to run a SynergySpec-supported agent both with and without `synergyspec init`. Claude Code is the most mature integration target.

## What Changes

- Add a new runner package `claude_code/` alongside `openhands/`, with `claude_app.py` as the orchestration entry point (mirrors `openhands/openhands_app.py`'s public shape).
- Add a per-task workflow that: copies `start.md` into `workspaces/<task>_<arm>/workspace/`, optionally runs `synergyspec init --tools claude --force` in that workspace, then invokes the `claude` CLI in headless mode pointed at the workspace.
- Support two execution arms via configuration: a **baseline arm** (no SynergySpec init, single implementation prompt) and a **treatment arm** (SynergySpec initialized, prompt drives the `/synspec:propose` → `/synspec:apply` flow).
- Extend `config.json` with a `runner` selector (`openhands` | `claude_code`) and an `arm` selector (`baseline` | `synergyspec`) so the existing OpenHands path stays untouched and selectable.
- Reuse the existing `post_processor.post_process_task` unchanged — the post-processor only cares about files in `workspace/`, so it scores both runners and both arms identically.
- Tag result JSON in `result/` with `runner` and `arm` fields so paired scores can be diffed downstream.

## Capabilities

### New Capabilities
- `claude-code-runner`: drives the Claude Code CLI in headless mode against a benchmark task workspace and returns a result envelope compatible with the existing post-processor.
- `runner-arm-selection`: configuration-driven selection of baseline vs SynergySpec arm for a given task, and a runner selector in `config.json` so OpenHands and Claude Code runners can both be invoked from the same entry point.

### Modified Capabilities
<!-- None — the OpenHands path and the post-processor are not changing requirements. -->

## Impact

- **New code**: `claude_code/claude_app.py`, `claude_code/__init__.py`, `claude_code/prompts.py` (prompt templates per arm).
- **Modified code**: `main.py` (dispatch on `runner` field in config), `config.json` template (new `runner` and `arm` fields), `readme.md` (document the new runner).
- **External dependencies**: the host machine must have the `claude` CLI installed and `ANTHROPIC_API_KEY` set; the SynergySpec arm additionally requires the `synergyspec` CLI (or a checked-out source tree to invoke via `node`).
- **Untouched**: `openhands/`, `docker_self/`, `test_files/`, `template/config.template.toml`, and `post_processor.py` — all preserved as-is.
- **Result schema**: `result/<task_uuid>.json` gains two fields (`runner`, `arm`). Downstream consumers must tolerate but don't have to use them.
