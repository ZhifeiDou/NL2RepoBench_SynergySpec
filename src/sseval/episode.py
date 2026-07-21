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
* Every input read is best-effort: a missing or unparseable file never crashes
  the run. Presence is recorded via "*Present" flags so downstream consumers
  can tell signal from absence.

CLI contract (ss_build.sh / smoke.py call it exactly like this):
  python -m sseval.episode --run-root <dir> [--out-dir <dir>] \
      [--version <v>] [--task <t>] [--rollout <k>] [--json]

Inputs read (all best-effort, under <run-root> / <out-dir>):
  <run-root>/_ocdata/ss_build_logs/ss_build_result.json
  <out-dir>/score_result.json
  <out-dir>/leak_result.json
  <out-dir>/trajectory/skeleton.json

Outputs written (under <out-dir>, default <run-root>/finalize):
  <out-dir>/objective.json
  <out-dir>/diagnosis.json
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone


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
    except (OSError, PermissionError) as exc:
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
    """Write a JSON object with a trailing newline (utf-8). Best-effort dir create."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


# --------------------------------------------------------------------------- #
# Reward computation.
# --------------------------------------------------------------------------- #
def compute_pass_rate(passed, total):
    """passRate in [0,1], or None when total is unknown / zero."""
    if not isinstance(passed, int) or not isinstance(total, int):
        return None
    if total <= 0:
        return None
    rate = passed / total
    # clamp to [0,1] defensively (collected can exceed reported count)
    if rate < 0:
        return 0.0
    if rate > 1:
        return 1.0
    return rate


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
def assemble(run_root, out_dir, version, task, rollout):
    """
    Read the finalize artifacts and produce (objective, diagnosis, summary).

    All reads are best-effort. `summary` is the compact dict echoed for --json.
    """
    build_path = os.path.join(
        run_root, "_ocdata", "ss_build_logs", "ss_build_result.json"
    )
    score_path = os.path.join(out_dir, "score_result.json")
    leak_path = os.path.join(out_dir, "leak_result.json")
    skeleton_path = os.path.join(out_dir, "trajectory", "skeleton.json")

    build_result, build_status = load_json_obj(build_path)
    score_result, score_status = load_json_obj(score_path)
    leak_result, leak_status = load_json_obj(leak_path)
    skeleton, skeleton_status = load_json_obj(skeleton_path)

    # ---- derive identity (fall back to build_result, then None) ----
    if task is None:
        task = get(build_result, "task")
    if version is None:
        version = get(build_result, "ss_version")

    # ---- score signal ----
    passed = get(score_result, "passed")
    failed = get(score_result, "failed")
    errors = get(score_result, "errors")
    reported_count = get(score_result, "reported_count")
    total_collected = get(score_result, "total_collected")
    score_verdict = get(score_result, "verdict")

    # total prefers the reported count (the objective's denominator); fall back
    # to collected total when the reported count is absent.
    total = reported_count if isinstance(reported_count, int) else total_collected
    pass_rate = compute_pass_rate(passed, total)

    # ---- leak signal ----
    leak_verdict = get(leak_result, "verdict")  # "clean" / "leaked" / None
    severity_counts = get(leak_result, "severity_counts")
    transcript_status = get(leak_result, "transcript_status")
    # If leak_result lacks transcript_status, fall back to the skeleton presence.
    if transcript_status is None:
        transcript_status = "transcript-unverified"

    # ---- verified: the harness saw a real, untampered, parseable test run ----
    # We consider the objective "verified" only when:
    #   * the score artifact was present and parsed,
    #   * a positive number of tests was collected, and
    #   * the leak gate did not flag a leak (a leak invalidates the signal).
    verified = bool(
        score_status == "present"
        and isinstance(total_collected, int)
        and total_collected > 0
        and leak_verdict != "leaked"
    )

    health_penalty = compute_health_penalty(
        build_result, leak_verdict, transcript_status
    )

    trajectory_ref = os.path.join(out_dir, "trajectory", "skeleton.json")

    # ---- objective.json — the reward signal ----
    objective = {
        "schemaVersion": 1,
        "version": version,
        "task": task,
        "rollout": rollout,
        "trajectoryRef": trajectory_ref,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "total": total,
        "totalCollected": total_collected,
        "passRate": pass_rate,
        "scoreVerdict": score_verdict,
        "verified": verified,
        "leakVerdict": leak_verdict,
        "transcriptStatus": transcript_status,
        "healthPenalty": health_penalty,
        "testRunObserved": isinstance(total_collected, int) and total_collected > 0,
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
        "schemaVersion": 1,
        "version": version,
        "task": task,
        "rollout": rollout,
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
        "rollout": rollout,
        "passed": passed,
        "total": total,
        "passRate": pass_rate,
        "verified": verified,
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
        "Default: <run-root>/finalize.",
    )
    p.add_argument("--version", help="SS version (informational; falls back to build result).")
    p.add_argument("--task", help="Task name (informational; falls back to build result).")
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

    log(f"run-root={run_root}")
    log(f"out-dir={out_dir}")

    objective, diagnosis, summary = assemble(
        run_root, out_dir, args.version, args.task, args.rollout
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
