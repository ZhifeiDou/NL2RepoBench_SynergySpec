#!/usr/bin/env python3
"""sseval.episode — assemble an episode record for a scored smoke run.

After ss_build.sh has built a task, score.py has scored it, leak_gate.py
has audited it, and trajectory.py has exported the skeleton/transcript,
this script gathers those finalize artifacts into the two episode records that
the self-evolution loop consumes:

  * objective.json  — the reward signal (passed / total / passRate / verified /
                       leakVerdict / transcriptStatus / healthPenalty).
  * diagnosis.json  — a short structured diagnosis (built status, attempts,
                       last reason, leak status, transcript status, issues).

These mirror the SPIRIT of the native self-evolution files (see
v2.1.5/.../episodes/build-xlrd-*/main-arm/objective.json and ../diagnosis.json)
while being keyed to the smoke-harness canonical artifact layout.

Design notes
------------
* stdlib only. Runs on the Windows host (py -3.12) and inside WSL Ubuntu
  (python3). Mirrors the os.name / path conventions already used in
  score.py and leak_gate.py.
* Missing or unparseable inputs do not crash assembly. Their status is recorded,
  but an objective is verified only when every required canonical input is a
  stable, attested regular file and all physical-cell checks agree.
* ``--out-dir`` may only name the canonical ``<run-root>/finalize`` directory;
  arbitrary output directories are rejected before anything is written.

CLI contract (ss_build.sh / smoke.py call it exactly like this):
  python -m sseval.episode --run-root <dir> [--out-dir <dir>] \
      [--version <v>] [--task <t>] [--rollout <k>] [--json]

Inputs read (only from the canonical layout under <run-root>):
  <run-root>/_ocdata/ss_build_logs/ss_build_result.json
  <run-root>/finalize/score_result.json
  <run-root>/finalize/leak_result.json
  <run-root>/finalize/trajectory/skeleton.json
  <run-root>/workspace
  <run-root>/_host_attestation/opencode.stdout.log

Outputs written (under canonical <run-root>/finalize):
  <run-root>/finalize/objective.json
  <run-root>/finalize/diagnosis.json
"""

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .attestation import (
    AttestationError,
    regular_file_sha256,
    regular_tree_sha256,
)
from .index import normalize_physical_path


# --------------------------------------------------------------------------- #
# Tiny logging helper — stderr so a --json summary on stdout stays clean.
# --------------------------------------------------------------------------- #
def log(msg):
    print(f"[assemble_episode] {msg}", file=sys.stderr, flush=True)


def now_iso():
    """UTC timestamp like 2026-06-18T01:56:04.324Z (millisecond precision)."""
    dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


# --------------------------------------------------------------------------- #
# Best-effort JSON loading — never raises; records presence.
# --------------------------------------------------------------------------- #
def load_json_obj(path):
    """
    Load a JSON object best-effort.

    Returns (data_or_None, status) where status is one of:
      "present"  — file exists, parsed, is a dict
      "missing"  — file does not exist
      "unreadable" — exists but could not be read
      "malformed"  — exists, read, but not valid JSON or not a dict
    """
    if not os.path.isfile(path):
        return None, "missing"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read()
    except (OSError, UnicodeError) as exc:
        log(f"WARNING could not read {path}: {exc}")
        return None, "unreadable"
    try:
        data = json.loads(raw)
    except (ValueError, json.JSONDecodeError) as exc:
        log(f"WARNING could not parse JSON {path}: {exc}")
        return None, "malformed"
    if not isinstance(data, dict):
        log(f"WARNING {path} is valid JSON but not an object")
        return None, "malformed"
    return data, "present"


def get(d, key, default=None):
    """dict.get that tolerates a None dict (missing artifact)."""
    if not isinstance(d, dict):
        return default
    return d.get(key, default)


def write_json(path, obj):
    """Atomically write a JSON object with a trailing newline."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        tmp = ""
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _same_physical_path(actual, expected):
    return normalize_physical_path(actual) == normalize_physical_path(expected)


def _is_link_or_junction(path):
    target = Path(path)
    return target.is_symlink() or bool(
        getattr(target, "is_junction", lambda: False)()
    )


def _safe_directory(path):
    target = Path(path)
    return (
        target.is_dir()
        and not _is_link_or_junction(target)
    )


def _attested_file_digest(path):
    try:
        return regular_file_sha256(path)
    except AttestationError:
        return None


def _stable_json_input(path):
    """Read one JSON object and bind it to stable, regular-file bytes."""
    before = _attested_file_digest(path)
    value, status = load_json_obj(path)
    after = _attested_file_digest(path)
    digest = before if before is not None and before == after else None
    return value, status, digest


# --------------------------------------------------------------------------- #
# Reward computation.
# --------------------------------------------------------------------------- #
def compute_pass_rate(passed, total):
    """passRate in [0,1], or None when total is unknown / zero."""
    if (
        isinstance(passed, bool)
        or isinstance(total, bool)
        or not isinstance(passed, int)
        or not isinstance(total, int)
    ):
        return None
    if total <= 0 or passed < 0 or passed > total:
        return None
    return passed / total


def compute_health_penalty(build_result, leak_verdict, transcript_status):
    """
    A small non-negative penalty capturing run-health concerns that are not the
    functional pass rate itself. Higher = worse. Returns a float in [0,1].

    Components (each additive, then clamped):
      * leak detected            -> +1.0 (dominant; a leak invalidates the run)
      * build not fully success  -> +0.25 (partial/failed build is unhealthy)
      * transcript not verifiable -> +0.1 (cannot audit the trajectory)
    """
    penalty = 0.0
    if leak_verdict == "leaked":
        penalty += 1.0

    built = get(build_result, "built")
    success = get(build_result, "success")
    # ss_build.sh records built as one of complete/partial/failed/failed-config/
    # not-provisioned and success as a JSON bool. A fully healthy build is
    # success==true AND built=="complete"; anything else is unhealthy. (The
    # earlier `built != "success"` check was a bug — built is never the literal
    # string "success", so it added 0.25 to every run, even clean ones.)
    if success is not True or (built is not None and built != "complete"):
        penalty += 0.25

    if transcript_status not in ("scanned",):
        penalty += 0.1

    if penalty < 0:
        penalty = 0.0
    if penalty > 1:
        penalty = 1.0
    return penalty


# --------------------------------------------------------------------------- #
# Episode assembly.
# --------------------------------------------------------------------------- #
def assemble(run_root, out_dir, version, task, rollout, mode=None):
    """
    Read the finalize artifacts and produce (objective, diagnosis, summary).

    All reads are best-effort. `summary` is the compact dict echoed for --json.
    """
    run_root = os.path.abspath(run_root)
    out_dir = os.path.abspath(out_dir)
    canonical_finalize = os.path.join(run_root, "finalize")
    workspace_path = os.path.join(run_root, "workspace")
    ocdata_path = os.path.join(run_root, "_ocdata")
    host_attestation_dir = os.path.join(run_root, "_host_attestation")
    host_transcript_path = os.path.join(
        host_attestation_dir, "opencode.stdout.log"
    )
    build_logs_path = os.path.join(ocdata_path, "ss_build_logs")
    build_path = os.path.join(
        build_logs_path, "ss_build_result.json"
    )
    score_path = os.path.join(canonical_finalize, "score_result.json")
    leak_path = os.path.join(canonical_finalize, "leak_result.json")
    skeleton_path = os.path.join(
        canonical_finalize, "trajectory", "skeleton.json"
    )

    build_result, build_status, build_result_sha256 = _stable_json_input(
        build_path
    )
    score_result, score_status, score_result_sha256 = _stable_json_input(
        score_path
    )
    leak_result, leak_status, leak_result_sha256 = _stable_json_input(
        leak_path
    )
    _skeleton, skeleton_status = load_json_obj(skeleton_path)

    # ---- derive identity (fall back to build_result, then None) ----
    if task is None:
        task = get(build_result, "task")
    if version is None:
        version = get(build_result, "ss_version")
    if mode is None:
        mode = get(build_result, "mode")

    # ---- physical-cell binding ----
    # Treat every path in an agent-adjacent artifact as a claim, never as an
    # instruction about what to read. Inputs are read only from the canonical
    # run-root layout above, and current workspace/transcript bytes are hashed
    # independently here before any reward can be marked verified.
    physical_cell_issues = []
    if not _same_physical_path(out_dir, canonical_finalize):
        physical_cell_issues.append(
            "out-dir is not the canonical run-root/finalize directory"
        )
    for label, path in (
        ("run root", run_root),
        ("finalize directory", canonical_finalize),
        ("workspace", workspace_path),
        ("ocdata", ocdata_path),
        ("build log directory", build_logs_path),
        ("host attestation directory", host_attestation_dir),
    ):
        if not _safe_directory(path):
            physical_cell_issues.append(
                f"{label} is missing, linked, or not a directory"
            )

    path_claims = (
        ("build workspace", get(build_result, "workspace"), workspace_path),
        ("build ocdata", get(build_result, "ocdata"), ocdata_path),
        (
            "build host transcript",
            get(build_result, "host_transcript"),
            host_transcript_path,
        ),
        ("score workspace", get(score_result, "workspace"), workspace_path),
        ("leak workspace", get(leak_result, "workspace"), workspace_path),
        ("leak run root", get(leak_result, "run_root"), run_root),
        (
            "leak host transcript",
            get(leak_result, "host_transcript"),
            host_transcript_path,
        ),
    )
    for label, actual, expected in path_claims:
        if not _same_physical_path(actual, expected):
            physical_cell_issues.append(
                f"{label} {actual!r} does not match {expected!r}"
            )

    for label, result in (
        ("build", build_result),
        ("score", score_result),
        ("leak", leak_result),
    ):
        if get(result, "task") != task:
            physical_cell_issues.append(
                f"{label} task {get(result, 'task')!r} does not match "
                f"{task!r}"
            )

    try:
        workspace_sha256 = regular_tree_sha256(workspace_path)
    except AttestationError as exc:
        workspace_sha256 = None
        physical_cell_issues.append(
            f"current workspace cannot be attested: {exc}"
        )
    try:
        host_transcript_sha256 = regular_file_sha256(host_transcript_path)
    except AttestationError as exc:
        host_transcript_sha256 = None
        physical_cell_issues.append(
            f"current host transcript cannot be attested: {exc}"
        )

    for label, digest in (
        ("build result", build_result_sha256),
        ("score result", score_result_sha256),
        ("leak result", leak_result_sha256),
    ):
        if digest is None:
            physical_cell_issues.append(
                f"{label} is missing, linked, unreadable, or unstable"
            )
    for label, declared, actual in (
        (
            "score workspace",
            get(score_result, "workspace_sha256"),
            workspace_sha256,
        ),
        (
            "leak workspace",
            get(leak_result, "workspace_sha256"),
            workspace_sha256,
        ),
        (
            "leak host transcript",
            get(leak_result, "host_transcript_sha256"),
            host_transcript_sha256,
        ),
    ):
        if (
            not isinstance(declared, str)
            or actual is None
            or declared.lower() != actual.lower()
        ):
            physical_cell_issues.append(
                f"{label} digest does not match current cell bytes"
            )

    physical_cell_attested = not physical_cell_issues

    # ---- score signal ----
    passed = get(score_result, "passed")
    failed = get(score_result, "failed")
    errors = get(score_result, "errors")
    reported_count = get(score_result, "reported_count")
    total_collected = get(score_result, "total_collected")
    score_verdict = get(score_result, "verdict")
    score_exit_code = get(score_result, "exit_code")

    # The measured score is passed / total_collected. reported_count is an
    # independent integrity assertion, never a substitute denominator.
    total = total_collected
    pass_rate = compute_pass_rate(passed, total)

    # ---- leak signal ----
    leak_verdict = get(leak_result, "verdict")  # "clean" / "leaked" / None
    severity_counts = get(leak_result, "severity_counts")
    transcript_status = get(leak_result, "transcript_status")
    # If leak_result lacks transcript_status, fall back to the skeleton presence.
    if transcript_status is None:
        transcript_status = "transcript-unverified"

    # ---- verified: the harness saw a real, untampered, parseable test run ----
    # Verification is an allowlist: all counts agree, the external denominator
    # agrees, the leak gate explicitly attested clean, and the transcript was
    # actually scanned. Unknown/unreadable evidence can never become reward.
    counts_are_ints = all(
        isinstance(value, int) and not isinstance(value, bool) and value >= 0
        for value in (passed, failed, errors, total_collected, reported_count)
    )
    counts_consistent = bool(
        counts_are_ints
        and passed + failed + errors == total_collected
        and total_collected == reported_count
        and total_collected > 0
    )
    expected_score_verdict = (
        "pass"
        if counts_consistent and passed > 0 and failed == 0 and errors == 0
        else "fail"
    )
    score_exit_ok = bool(
        isinstance(score_exit_code, int)
        and not isinstance(score_exit_code, bool)
        and score_exit_code >= 0
        and (
            (expected_score_verdict == "pass" and score_exit_code == 0)
            or (expected_score_verdict == "fail" and score_exit_code != 0)
        )
    )
    score_identity_ok = bool(
        isinstance(score_result, dict)
        and score_result.get("task") == task
    )
    expected_build_identity = {
        "task": task,
        "ss_version": version,
        "mode": mode,
    }
    build_identity_ok = bool(
        build_status == "present"
        and isinstance(build_result, dict)
        and all(
            build_result.get(key) == expected
            for key, expected in expected_build_identity.items()
        )
        and (
            rollout is None
            or str(build_result.get("rollout_index")) == str(rollout)
        )
    )
    build_attested = bool(
        build_identity_ok
        and get(build_result, "built") == "complete"
        and get(build_result, "success") is True
    )
    verified = bool(
        score_status == "present"
        and counts_consistent
        and score_verdict == expected_score_verdict
        and score_exit_ok
        and score_identity_ok
        and build_attested
        and leak_status == "present"
        and leak_verdict == "clean"
        and transcript_status == "scanned"
        and physical_cell_attested
    )

    health_penalty = compute_health_penalty(
        build_result, leak_verdict, transcript_status
    )

    trajectory_ref = "trajectory/skeleton.json"

    # ---- objective.json — the reward signal ----
    objective = {
        "schemaVersion": 3,
        "version": version,
        "task": task,
        "mode": mode,
        "rollout": rollout,
        "runRoot": run_root,
        "finalizeDir": canonical_finalize,
        "workspace": workspace_path,
        "hostTranscript": host_transcript_path,
        "buildResultSha256": build_result_sha256,
        "scoreResultSha256": score_result_sha256,
        "leakResultSha256": leak_result_sha256,
        "workspaceSha256": workspace_sha256,
        "hostTranscriptSha256": host_transcript_sha256,
        "physicalCellAttested": physical_cell_attested,
        "physicalCellIssues": physical_cell_issues,
        "trajectoryRef": trajectory_ref,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "total": total,
        "totalCollected": total_collected,
        "reportedCount": reported_count,
        "denominatorOk": bool(counts_are_ints and total_collected == reported_count),
        "passRate": pass_rate,
        "scoreVerdict": score_verdict,
        "scoreExitCode": score_exit_code,
        "scoreIdentityOk": score_identity_ok,
        "buildAttested": build_attested,
        "verified": verified,
        "leakVerdict": leak_verdict,
        "transcriptStatus": transcript_status,
        "healthPenalty": health_penalty,
        "testRunObserved": bool(
            isinstance(total_collected, int)
            and not isinstance(total_collected, bool)
            and total_collected > 0
        ),
        "measuredAt": now_iso(),
        "inputs": {
            "buildResult": build_status,
            "scoreResult": score_status,
            "leakResult": leak_status,
            "skeleton": skeleton_status,
        },
    }

    # ---- diagnosis.json — short structured diagnosis ----
    built = get(build_result, "built")
    build_success = get(build_result, "success")
    attempts = get(build_result, "attempts")
    max_attempts = get(build_result, "max_attempts")
    last_reason = get(build_result, "last_reason")
    last_exit_code = get(build_result, "last_exit_code")
    final_model = get(build_result, "final_model")

    notable_issues = []
    if build_status != "present":
        notable_issues.append(f"build result {build_status}")
    if score_status != "present":
        notable_issues.append(f"score result {score_status}")
    elif not verified:
        notable_issues.append("test run not verified by harness")
    if leak_verdict == "leaked":
        notable_issues.append("leak gate flagged a leak")
    if leak_status != "present":
        notable_issues.append(f"leak result {leak_status}")
    if transcript_status not in ("scanned",):
        notable_issues.append(f"transcript {transcript_status}")
    if not physical_cell_attested:
        notable_issues.extend(physical_cell_issues)
    if (
        isinstance(total_collected, int)
        and isinstance(reported_count, int)
        and total_collected != reported_count
    ):
        notable_issues.append(
            f"collected {total_collected} != reported {reported_count}"
        )
    if isinstance(failed, int) and failed > 0:
        notable_issues.append(f"{failed} test(s) failed")
    if isinstance(errors, int) and errors > 0:
        notable_issues.append(f"{errors} test error(s)")

    # failureReason: the dominant reason this episode is not a clean GREEN.
    if leak_verdict == "leaked":
        failure_reason = "leak-detected"
    elif build_success is False or (built is not None and built != "complete"):
        failure_reason = last_reason or "build-incomplete"
    elif not verified:
        failure_reason = "unverified-test-run"
    elif isinstance(failed, int) and failed > 0:
        failure_reason = "tests-failed"
    elif isinstance(errors, int) and errors > 0:
        failure_reason = "tests-errored"
    else:
        failure_reason = None

    diagnosis = {
        "schemaVersion": 3,
        "version": version,
        "task": task,
        "mode": mode,
        "rollout": rollout,
        "runRoot": run_root,
        "finalizeDir": canonical_finalize,
        "workspace": workspace_path,
        "hostTranscript": host_transcript_path,
        "buildResultSha256": build_result_sha256,
        "scoreResultSha256": score_result_sha256,
        "leakResultSha256": leak_result_sha256,
        "workspaceSha256": workspace_sha256,
        "hostTranscriptSha256": host_transcript_sha256,
        "physicalCellAttested": physical_cell_attested,
        "physicalCellIssues": physical_cell_issues,
        "trajectoryRef": trajectory_ref,
        "build": {
            "status": built,
            "success": build_success,
            "attempts": attempts,
            "maxAttempts": max_attempts,
            "lastReason": last_reason,
            "lastExitCode": last_exit_code,
            "finalModel": final_model,
        },
        "score": {
            "verdict": score_verdict,
            "passed": passed,
            "failed": failed,
            "errors": errors,
            "totalCollected": total_collected,
            "reportedCount": reported_count,
            "verified": verified,
        },
        "leak": {
            "verdict": leak_verdict,
            "severityCounts": severity_counts,
        },
        "transcript": {
            "status": transcript_status,
        },
        "failureReason": failure_reason,
        "notableIssues": notable_issues,
        "abstained": False,
        "measuredAt": now_iso(),
        "inputs": {
            "buildResult": build_status,
            "scoreResult": score_status,
            "leakResult": leak_status,
            "skeleton": skeleton_status,
        },
    }

    summary = {
        "version": version,
        "task": task,
        "mode": mode,
        "rollout": rollout,
        "passed": passed,
        "total": total,
        "passRate": pass_rate,
        "verified": verified,
        "physicalCellAttested": physical_cell_attested,
        "leakVerdict": leak_verdict,
        "transcriptStatus": transcript_status,
        "healthPenalty": health_penalty,
        "scoreVerdict": score_verdict,
        "failureReason": failure_reason,
        "inputs": objective["inputs"],
    }
    return objective, diagnosis, summary


# --------------------------------------------------------------------------- #
# CLI.
# --------------------------------------------------------------------------- #
def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="sseval.episode",
        description="Assemble objective.json + diagnosis.json from the finalize "
        "artifacts of a scored SynergySpec NL2Repo smoke run (stdlib only).",
    )
    p.add_argument(
        "--run-root",
        required=True,
        help="Run root: the parent dir of the build 'workspace' "
        "(e.g. ./runs/<ver>/<task>/ or .../rollout-<k>/).",
    )
    p.add_argument(
        "--out-dir",
        help="Output dir for objective.json/diagnosis.json. "
        "Must be <run-root>/finalize (the default).",
    )
    p.add_argument("--version", help="SS version (informational; falls back to build result).")
    p.add_argument("--task", help="Task name (informational; falls back to build result).")
    p.add_argument("--mode", help="Mode (informational; falls back to build result).")
    p.add_argument("--rollout", help="Rollout index/label (informational).")
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit a machine-readable JSON summary on stdout.",
    )
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)

    run_root = os.path.abspath(args.run_root)
    if not os.path.isdir(run_root):
        # Tolerate a missing run-root: we still emit records with absence flags,
        # but warn loudly. This keeps the pipeline moving (best-effort contract).
        log(f"WARNING run-root does not exist or is not a directory: {run_root}")

    out_dir = (
        os.path.abspath(args.out_dir)
        if args.out_dir
        else os.path.join(run_root, "finalize")
    )
    canonical_finalize = os.path.join(run_root, "finalize")
    if (
        not _safe_directory(run_root)
        or not _safe_directory(canonical_finalize)
    ):
        log(
            "ERROR run-root and its canonical finalize directory must be "
            "real, non-linked directories"
        )
        return 1
    if not _same_physical_path(out_dir, canonical_finalize):
        log(
            "ERROR --out-dir must be the canonical finalize directory for "
            f"--run-root ({canonical_finalize})"
        )
        return 1

    log(f"run-root={run_root}")
    log(f"out-dir={out_dir}")

    objective, diagnosis, summary = assemble(
        run_root, out_dir, args.version, args.task, args.rollout, args.mode
    )

    objective_path = os.path.join(out_dir, "objective.json")
    diagnosis_path = os.path.join(out_dir, "diagnosis.json")

    try:
        write_json(objective_path, objective)
        log(f"wrote {objective_path}")
        write_json(diagnosis_path, diagnosis)
        log(f"wrote {diagnosis_path}")
    except OSError as exc:
        log(f"ERROR could not write episode records: {exc}")
        return 1

    # ---- human summary ----
    log("=" * 60)
    log(f"version         : {summary['version']}")
    log(f"task            : {summary['task']}")
    log(f"mode            : {summary['mode']}")
    log(f"rollout         : {summary['rollout']}")
    log(f"passed/total    : {summary['passed']}/{summary['total']}")
    log(f"passRate        : {summary['passRate']}")
    log(f"verified        : {summary['verified']}")
    log(f"leakVerdict     : {summary['leakVerdict']}")
    log(f"transcriptStatus: {summary['transcriptStatus']}")
    log(f"healthPenalty   : {summary['healthPenalty']}")
    log(f"failureReason   : {summary['failureReason']}")
    log("=" * 60)

    if args.json:
        print(json.dumps(summary))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
