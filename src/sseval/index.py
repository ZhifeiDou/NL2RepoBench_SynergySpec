#!/usr/bin/env python3
"""index.py — per-run manifest + cross-version results index (rec #5).

After a SynergySpec NL2Repo smoke run is finalized, the run-root contains a set
of derived artifacts (build result, score result, leak result, and optionally an
assembled objective). This tool consolidates those into a single
``<run-root>/finalize/manifest.json`` and maintains two roll-up indexes under the
smoke-root:

  * ``<smoke-root>/<version>/results.jsonl`` — one JSON object per finalized run.
  * ``<smoke-root>/results_index.csv``        — a flat CSV aggregating *every*
    ``<smoke-root>/*/results.jsonl`` so versions can be compared at a glance.

It reads the canonical finalize artifacts (see CANONICAL ARTIFACT LAYOUT):

  * ``<run-root>/_ocdata/ss_build_logs/ss_build_result.json``  (ss_build.sh)
    — also tolerated at the legacy ``<run-root>/_ocdata/ss_build_result.json``.
  * ``<run-root>/finalize/score_result.json``                 (score.py)
  * ``<run-root>/finalize/leak_result.json``                  (leak_gate.py)
  * ``<run-root>/finalize/objective.json``  (episode.py, if present)

All four are read defensively: a missing or unparseable file degrades the
corresponding manifest fields to ``None``/defaults rather than failing the run.

Idempotency
-----------
``results.jsonl`` is treated as a *set* keyed by ``(version, task, rollout)``.
On each invocation we append our new row, then rewrite the file keeping only the
LATEST row per key (highest ``timestamp``, ties broken by file order). The
cross-version CSV is then rebuilt from scratch by aggregating the deduplicated
``results.jsonl`` of every version directory, so re-running this tool for the
same run is safe and converges to a single row.

Platform
--------
stdlib only (json + csv). Runs on Linux/macOS (``python3``) and on the Windows
host (``py -3.12``); the smoke-root defaults to ``./runs`` when --smoke-root is
not given.

CLI contract (ss_build.sh / smoke.py call it exactly like this):
  python -m sseval.index --run-root <dir> --version <v> --task <t> \
      [--rollout <k>] [--smoke-root <dir>] [--json]
"""

import argparse
import csv
import datetime
import glob
import json
import os
import sys


# --------------------------------------------------------------------------- #
# Logging helper (stderr so --json on stdout stays clean) — mirrors score.py.
# --------------------------------------------------------------------------- #
def log(msg):
    """Print a log line to stderr so --json output on stdout stays clean."""
    print(f"[index_results] {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# Platform — mirror the os.name pattern from score.py / leak_gate.py.
# --------------------------------------------------------------------------- #
def on_windows():
    """True when running on native Windows."""
    return os.name == "nt"


def default_smoke_root():
    """smoke-root default: ./runs relative to the current working directory."""
    return os.path.join(".", "runs")


def utc_now():
    """UTC timestamp matching ss_build.sh's `date -u +%Y-%m-%dT%H:%M:%SZ`."""
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


# --------------------------------------------------------------------------- #
# Defensive JSON loading: missing / unparseable -> None (never fatal).
# --------------------------------------------------------------------------- #
def load_json(path):
    """
    Load a JSON object from `path`. Returns the parsed object, or None if the
    file is absent, locked, or unparseable. We never raise — index_results must
    finalize a manifest even when an upstream artifact is missing.
    """
    if not path or not os.path.isfile(path):
        return None
    try:
        # utf-8-sig transparently strips a leading BOM (artifacts written by
        # PowerShell on the Windows host can carry one) and is otherwise
        # identical to utf-8 for BOM-free files.
        with open(path, "r", encoding="utf-8-sig") as fh:
            return json.load(fh)
    except Exception as exc:  # noqa: BLE001 — best-effort read
        log(f"WARNING could not read/parse {path}: {exc}")
        return None


def find_build_result(run_root):
    """
    Locate ss_build_result.json. The canonical location is
    <run-root>/_ocdata/ss_build_logs/ss_build_result.json (written via trap),
    but ss_build.sh historically wrote it to <run-root>/_ocdata/. Prefer the
    canonical path, fall back to the legacy one. Returns (path_or_None, obj).
    """
    canonical = os.path.join(
        run_root, "_ocdata", "ss_build_logs", "ss_build_result.json"
    )
    legacy = os.path.join(run_root, "_ocdata", "ss_build_result.json")
    for path in (canonical, legacy):
        if os.path.isfile(path):
            return path, load_json(path)
    return None, None


# --------------------------------------------------------------------------- #
# Field extraction helpers — tolerate missing keys / None objects.
# --------------------------------------------------------------------------- #
def as_int(value):
    """Coerce to int when possible, else None."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def derive_pass_rate(passed, total):
    """passed/total as a float in [0,1], or None when total is unknown/zero."""
    p = as_int(passed)
    t = as_int(total)
    if p is None or t is None or t <= 0:
        return None
    return round(p / t, 6)


def normalize_rollout(rollout):
    """
    Normalize the optional rollout key for stable joins. We keep it as a string
    ('' when absent) so JSON/CSV/dedupe keys are consistent and a rollout of 0
    is distinguishable from "no rollout".
    """
    if rollout is None:
        return ""
    return str(rollout)


# --------------------------------------------------------------------------- #
# Build the consolidated manifest object.
# --------------------------------------------------------------------------- #
def build_manifest(run_root, version, task, rollout, smoke_root):
    """
    Read the finalize artifacts under `run_root` and assemble a single manifest
    dict. Keys are kept stable for cross-script joins (the same scalar columns
    feed results.jsonl and the CSV).
    """
    finalize_dir = os.path.join(run_root, "finalize")

    build_path, build = find_build_result(run_root)
    score_path = os.path.join(finalize_dir, "score_result.json")
    leak_path = os.path.join(finalize_dir, "leak_result.json")
    objective_path = os.path.join(finalize_dir, "objective.json")

    score = load_json(score_path)
    leak = load_json(leak_path)
    objective = load_json(objective_path)

    build = build or {}
    score = score or {}
    leak = leak or {}

    # ---- build dimensions ----
    built = build.get("built")
    attempts = as_int(build.get("attempts"))
    mode = build.get("mode")

    # ---- score dimensions (score_result.json schema) ----
    passed = as_int(score.get("passed"))
    failed = as_int(score.get("failed"))
    errors = as_int(score.get("errors"))
    # Prefer total_collected (added to the stable schema); fall back to summing
    # passed+failed+errors, then to reported_count.
    total = as_int(score.get("total_collected"))
    if total is None:
        parts = [v for v in (passed, failed, errors) if v is not None]
        total = sum(parts) if parts else as_int(score.get("reported_count"))
    score_verdict = score.get("verdict")
    pass_rate = derive_pass_rate(passed, total)

    # ---- leak dimensions (leak_result.json schema) ----
    leak_verdict = leak.get("verdict")
    transcript_status = leak.get("transcript_status")

    # ---- overall verdict (mirrors smoke.py verdict rules) ----
    # valid only when the build was scoreable, the scorer ran, and leak passed.
    if leak_verdict == "leaked":
        verdict = "invalid"
    elif not score:
        verdict = "invalid"
    elif score_verdict in ("pass", "fail"):
        verdict = "valid"
    else:
        verdict = "invalid"

    timestamp = utc_now()

    manifest = {
        "schemaVersion": 1,
        "version": version,
        "task": task,
        "rollout": normalize_rollout(rollout),
        "runRoot": run_root,
        "smokeRoot": smoke_root,
        "timestamp": timestamp,
        # rolled-up scalar fields (these are the CSV columns) ----------------
        "built": built,
        "attempts": attempts,
        "mode": mode,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "total": total,
        "passRate": pass_rate,
        "scoreVerdict": score_verdict,
        "leakVerdict": leak_verdict,
        "transcriptStatus": transcript_status,
        "verdict": verdict,
        # provenance: which artifacts were actually found ------------------
        "artifacts": {
            "ssBuildResult": build_path if build else None,
            "scoreResult": score_path if score else None,
            "leakResult": leak_path if leak else None,
            "objective": objective_path if objective else None,
        },
    }
    return manifest, finalize_dir


# --------------------------------------------------------------------------- #
# results.jsonl maintenance — dedupe by (version, task, rollout), keep latest.
# --------------------------------------------------------------------------- #
def jsonl_key(row):
    """Identity key for dedupe: (version, task, rollout)."""
    return (
        str(row.get("version", "")),
        str(row.get("task", "")),
        normalize_rollout(row.get("rollout")),
    )


def read_jsonl(path):
    """Read a .jsonl file into a list of dicts; skip blank/garbled lines."""
    rows = []
    if not os.path.isfile(path):
        return rows
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    log(f"WARNING skipping unparseable jsonl line in {path}")
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING could not read {path}: {exc}")
    return rows


def dedupe_latest(rows):
    """
    Keep the LATEST row per (version, task, rollout). "Latest" = highest
    timestamp; ties (or missing timestamps) are broken by later file order, so
    the most recently appended row wins. Returns rows in first-seen key order.
    """
    best = {}
    order = []
    for idx, row in enumerate(rows):
        key = jsonl_key(row)
        ts = str(row.get("timestamp", ""))
        if key not in best:
            order.append(key)
            best[key] = (ts, idx, row)
        else:
            prev_ts, prev_idx, _ = best[key]
            if (ts, idx) >= (prev_ts, prev_idx):
                best[key] = (ts, idx, row)
    return [best[key][2] for key in order]


def write_jsonl(path, rows):
    """Atomically rewrite a .jsonl file from `rows`."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def update_results_jsonl(version_dir, manifest):
    """
    Append the manifest as a row to <version_dir>/results.jsonl, then rewrite
    the file keeping only the latest row per (version, task, rollout).
    Returns the path written.
    """
    path = os.path.join(version_dir, "results.jsonl")
    rows = read_jsonl(path)
    rows.append(manifest)
    deduped = dedupe_latest(rows)
    write_jsonl(path, deduped)
    log(f"results.jsonl now holds {len(deduped)} distinct run(s): {path}")
    return path


# --------------------------------------------------------------------------- #
# results_index.csv — rebuilt from every <smoke-root>/*/results.jsonl.
# --------------------------------------------------------------------------- #
CSV_COLUMNS = [
    "version",
    "task",
    "rollout",
    "built",
    "attempts",
    "passed",
    "total",
    "passRate",
    "leak_verdict",
    "transcript_status",
    "verdict",
    "timestamp",
]


def csv_cell(value):
    """Render a value for CSV: None -> '' ; everything else -> str(value)."""
    if value is None:
        return ""
    return str(value)


def row_to_csv(row):
    """Project a results.jsonl row onto the stable CSV column set."""
    return {
        "version": csv_cell(row.get("version")),
        "task": csv_cell(row.get("task")),
        "rollout": csv_cell(normalize_rollout(row.get("rollout"))),
        "built": csv_cell(row.get("built")),
        "attempts": csv_cell(row.get("attempts")),
        "passed": csv_cell(row.get("passed")),
        "total": csv_cell(row.get("total")),
        "passRate": csv_cell(row.get("passRate")),
        "leak_verdict": csv_cell(row.get("leakVerdict")),
        "transcript_status": csv_cell(row.get("transcriptStatus")),
        "verdict": csv_cell(row.get("verdict")),
        "timestamp": csv_cell(row.get("timestamp")),
    }


def rebuild_results_index(smoke_root):
    """
    Aggregate every <smoke-root>/*/results.jsonl into <smoke-root>/results_index.csv.

    Each per-version file is already deduped, but we de-dupe again across the
    full set by (version, task, rollout) keeping the latest, so the CSV is a
    clean one-row-per-run view even if a version dir was hand-edited. Rows are
    sorted by (version, task, rollout) for stable diffs. Returns the CSV path.
    """
    pattern = os.path.join(smoke_root, "*", "results.jsonl")
    all_rows = []
    for jsonl_path in sorted(glob.glob(pattern)):
        all_rows.extend(read_jsonl(jsonl_path))

    deduped = dedupe_latest(all_rows)
    deduped.sort(key=jsonl_key)

    csv_path = os.path.join(smoke_root, "results_index.csv")
    os.makedirs(smoke_root, exist_ok=True)
    tmp = csv_path + ".tmp"
    # newline="" per the csv module docs to avoid blank lines on Windows.
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for row in deduped:
            writer.writerow(row_to_csv(row))
    os.replace(tmp, csv_path)
    log(f"rebuilt results_index.csv with {len(deduped)} row(s): {csv_path}")
    return csv_path


# --------------------------------------------------------------------------- #
# Manifest writing.
# --------------------------------------------------------------------------- #
def write_manifest(finalize_dir, manifest):
    """Write <run-root>/finalize/manifest.json (creating finalize/ if needed)."""
    os.makedirs(finalize_dir, exist_ok=True)
    path = os.path.join(finalize_dir, "manifest.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)
    log(f"wrote manifest: {path}")
    return path


# --------------------------------------------------------------------------- #
# CLI.
# --------------------------------------------------------------------------- #
def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="index.py",
        description="Consolidate a smoke run's finalize artifacts into a "
        "manifest.json, append a row to the per-version results.jsonl, and "
        "rebuild the cross-version results_index.csv (stdlib json+csv only).",
    )
    p.add_argument(
        "--run-root",
        required=True,
        help="Run root: parent dir of the build 'workspace' "
        "(e.g. ./runs/<ver>/<task>/ or .../rollout-<k>/).",
    )
    p.add_argument("--version", required=True, help="SS version under test.")
    p.add_argument("--task", required=True, help="Task name (e.g. xlrd).")
    p.add_argument(
        "--rollout",
        default=None,
        help="Optional rollout index for multi-rollout runs.",
    )
    p.add_argument(
        "--smoke-root",
        default=None,
        help="Smoke root holding <version>/ dirs (default: ./runs).",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit the manifest object as JSON on stdout.",
    )
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)

    run_root = os.path.abspath(args.run_root)
    if not os.path.isdir(run_root):
        log(f"ERROR run-root does not exist or is not a directory: {run_root}")
        return 1

    smoke_root = args.smoke_root or default_smoke_root()
    smoke_root = os.path.abspath(smoke_root)
    version = args.version
    task = args.task
    rollout = args.rollout

    log(f"run_root={run_root}")
    log(f"version={version} task={task} rollout={normalize_rollout(rollout)}")
    log(f"smoke_root={smoke_root}")

    # ---- 1. consolidate finalize artifacts into a manifest ----
    manifest, finalize_dir = build_manifest(
        run_root, version, task, rollout, smoke_root
    )
    write_manifest(finalize_dir, manifest)

    # ---- 2. append to the per-version results.jsonl (deduped) ----
    version_dir = os.path.join(smoke_root, version)
    os.makedirs(version_dir, exist_ok=True)
    update_results_jsonl(version_dir, manifest)

    # ---- 3. rebuild the cross-version CSV ----
    rebuild_results_index(smoke_root)

    log(f"VERDICT: {manifest['verdict']}")

    if args.json:
        print(json.dumps(manifest, ensure_ascii=False))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
