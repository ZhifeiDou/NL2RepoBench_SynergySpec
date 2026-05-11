# Spec: runner-arm-selection

Generated: 2026-05-10

## Overview
This spec defines the `runner-arm-selection` capability: configuration fields and dispatch logic that allow a single `config.json` to mix OpenHands and Claude Code runners, and to mix baseline and SynergySpec arms within the Claude Code runner. Results are tagged so paired analyses across arms are straightforward downstream.

See `usecases.md` "Use Case Traceability Mapping" for the complete list of use case steps.

## Use Case Traceability
This spec implements the following use case steps:
- UC1-S1, UC2-S1, UC3-S1, UC4-S1: Operator authors `config.json` selecting runner and arm.
- UC1-S2, UC2-S2, UC4-S2: Dispatcher routes each task to the configured runner.
- UC1-S8, UC2-S6, UC4-S3: Result JSON is written with `runner` and `arm` fields.
- UC4-E1a: Startup-time validation when a required CLI is missing.

## ADDED Requirements

### Requirement: Extend config.json with runner and arm fields
**Implements**: UC1-S1, UC2-S1, UC4-S1 - Operator authors `config.json` selecting runner and arm.
The system SHALL accept two new fields on each entry in `startPro`: `runner` (string, one of `"openhands"` or `"claude_code"`) and `arm` (string, one of `"baseline"` or `"synergyspec"`). Both fields SHALL default to `"openhands"` and `"baseline"` respectively when omitted, preserving backward compatibility with the existing single-arm OpenHands config shape.

#### Scenario: Legacy config without new fields
- **WHEN** an entry in `startPro` omits `runner` and `arm`
- **THEN** the dispatcher treats the entry as `runner: "openhands"`, `arm: "baseline"` and behavior is identical to today's OpenHands runner

#### Scenario: Mixed runners and arms
- **WHEN** `startPro` contains entries with different `runner`/`arm` combinations
- **THEN** the dispatcher submits each entry to the thread pool with its own runner and arm

### Requirement: Dispatch on runner selector
**Implements**: UC1-S2, UC2-S2, UC4-S2 - Dispatcher routes each task to the configured runner.
The orchestrator SHALL inspect each task's `runner` field and dispatch to either the OpenHands runner (existing `start_app` flow) or the Claude Code runner (new `claude_code.claude_app.start_app` equivalent) accordingly. The dispatch SHALL be done before submission to the thread pool, not inside the worker, so misconfigured tasks fail at startup rather than at execution time.

#### Scenario: Claude Code runner selected
- **WHEN** a task entry has `runner: "claude_code"`
- **THEN** the dispatcher constructs an `AppData` (or equivalent) and submits it to the Claude Code runner's entry function

#### Scenario: Unknown runner
- **WHEN** a task entry has `runner: "something-else"`
- **THEN** the dispatcher logs an error, marks the task `status: "error"`, and continues with remaining tasks

### Requirement: Annotate result JSON with runner and arm
**Implements**: UC1-S8, UC2-S6, UC4-S3 - Result JSON is written with `runner` and `arm` fields.
The orchestrator SHALL include `runner` and `arm` fields in each `result/<task_uuid>.json` file. Existing fields SHALL be preserved unchanged so downstream tools that already consume result JSON keep working.

#### Scenario: Result JSON shape
- **WHEN** a task completes successfully under any runner/arm combination
- **THEN** `result/<task_uuid>.json` contains the existing fields plus `runner` and `arm` strings matching the configured values

### Requirement: Fail fast on missing CLI prerequisites
**Implements**: UC4-E1a - If `claude` CLI is missing, dispatcher fails fast at startup with a clear error.
Before submitting any Claude Code task to the thread pool, the orchestrator SHALL probe the `claude` CLI invocation (e.g., `claude --version` or equivalent) and the `synergyspec` CLI invocation (only when at least one task uses `arm: "synergyspec"`). If a required CLI is unavailable, the orchestrator SHALL log a startup-level error naming the missing CLI and abort the affected tasks before any worker starts. OpenHands tasks SHALL be unaffected by missing Claude Code prerequisites.

#### Scenario: Claude CLI missing
- **WHEN** any task has `runner: "claude_code"` but `claude` is not on PATH
- **THEN** the orchestrator logs a startup error naming the missing CLI and refuses to submit any Claude Code task to the pool

#### Scenario: SynergySpec CLI missing but no SynergySpec arm requested
- **WHEN** all Claude Code tasks have `arm: "baseline"` and `synergyspec` is not on PATH
- **THEN** the orchestrator does not probe for `synergyspec` and proceeds normally
