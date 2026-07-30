#!/usr/bin/env python3
"""index.py — per-run manifest + cross-version results index (rec #5).

After a SynergySpec NL2Repo smoke run is finalized, the run-root contains a set
of derived artifacts (build result, score result, leak result, and optionally an
assembled objective). This tool consolidates those into a single
``<run-root>/finalize/manifest.json`` and maintains two roll-up indexes under the
smoke-root:

  * ``<smoke-root>/<version>/results.jsonl`` — one JSON object per finalized run.
  * ``<smoke-root>/results_index.csv``        — a flat CSV aggregating *every*
    ``results.jsonl`` recursively below the root, including campaign layouts.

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
``results.jsonl`` is treated as a *set* keyed by
``(experiment, config, version, task, mode, rollout)``. On each invocation we
append our new row,
then rewrite the file keeping only the LATEST row per key (highest
``timestamp``, ties broken by file order). The cross-version CSV is then
rebuilt from scratch by aggregating the deduplicated ``results.jsonl`` of every
version directory, so re-running this tool for the same run is safe and
converges to a single row.

``mode`` is part of the key because one (version, task, rollout) cell is run
once per mode (direct AND synspec): without it the synspec row silently DELETED
the direct row it was supposed to be compared against.

Verdict
-------
Every row carries a four-valued ``verdict``, decided in a fixed order (first
match wins): ``build-failed`` (the build stage REPORTED it left nothing to
score), ``invalid`` (the leak gate did not attest the run clean, or there is no
score verdict to attest with), ``degraded`` (scored, but the denominator
disagrees with the count the benchmark declared), else ``valid``. Only ``valid``
rows feed pass-rate aggregation; the others are counted and reported BY REASON,
never dropped.

The row also carries the scorer's own exit code (``scoreExitCode``) because a
short denominator has two opposite causes that persist an identical row: the
AGENT shrinking collection, and score.py never measuring the agent at all (see
the denominator block in build_manifest). The exit code is the only thing that
tells them apart, and the reporting side splits the reason on it.

A run with NO readable ss_build_result.json is invalid: the index cannot attest
which builder image/version produced the candidate. Historical rows are not
rewritten, but every newly indexed NL2Repo row must carry this provenance.

Platform
--------
stdlib only (json + csv). Runs on Linux/macOS (``python3``) and on the Windows
host (``py -3.12``); the smoke-root defaults to ``./runs`` when --smoke-root is
not given.

CLI contract (ss_build.sh / smoke.py call it exactly like this):
  python -m sseval.index --run-root <dir> --version <v> --task <t> \
      --mode <m> --experiment-id <id> --config-hash <sha256> --model <id> \
      --seed <n> --egress open [--rollout <k>] [--smoke-root <dir>] [--json]
"""

import argparse
from contextlib import contextmanager
import csv
import datetime
import glob
import hashlib
import json
import ntpath
import os
import posixpath
import re
import sys
import tempfile
import time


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
            value = json.load(fh)
        if not isinstance(value, dict):
            log(
                f"WARNING expected a JSON object in {path}, got "
                f"{type(value).__name__}"
            )
            return None
        return value
    except Exception as exc:  # noqa: BLE001 — best-effort read
        log(f"WARNING could not read/parse {path}: {exc}")
        return None


# --------------------------------------------------------------------------- #
# Artifact provenance — pointers that survive leaving this machine.
#
# Rows used to record every artifact as a bare absolute host path under
# ``runs/``, which is gitignored: a published results.jsonl therefore named
# files that resolve on exactly one machine, and recorded nothing about WHICH
# bytes were read. "No number without provenance" needs the pointer to travel,
# so a row now stores the run-root-relative path plus a sha256 of the content;
# the absolute path is kept ALONGSIDE it as a local convenience, never as the
# only pointer.
# --------------------------------------------------------------------------- #
def _is_windows_absolute(path):
    """Whether *path* has a Windows drive/share and is rooted within it."""
    if not isinstance(path, str):
        return False
    drive, tail = ntpath.splitdrive(path)
    return bool(drive) and tail.startswith(("\\", "/"))


def relative_to(path, base):
    """`path` relative to `base` with POSIX separators, or None.

    Returns None when the two share no root (os.path.relpath RAISES across
    Windows drive letters) or when the result climbs out of `base` — such a
    pointer is no more portable than the absolute one, and saying nothing is
    better than saying something false.

    Windows absolute paths are interpreted with Windows rules on every host.
    Otherwise a Linux indexer would treat ``D:\\base`` as a relative POSIX
    filename and manufacture a host-dependent pointer.
    """
    if not path or not base:
        return None
    path = os.fspath(path)
    base = os.fspath(base)
    windows_path = _is_windows_absolute(path)
    windows_base = _is_windows_absolute(base)
    if windows_path or windows_base:
        # Mixing a Windows absolute path with a POSIX/native path has no
        # meaningful shared root. In particular, do not let the host cwd make
        # the non-native spelling appear relative.
        if not windows_path or not windows_base:
            return None
        path_module = ntpath
    else:
        path_module = os.path
    try:
        rel = path_module.relpath(
            path_module.abspath(path),
            path_module.abspath(base),
        )
    except ValueError:  # e.g. D:\... relative to C:\... on Windows
        return None
    if path_module is ntpath:
        rel = rel.replace("\\", "/")
    else:
        rel = rel.replace(os.sep, "/")
    if path_module.isabs(rel) or rel == ".." or rel.startswith("../"):
        return None
    return rel


def sha256_file(path):
    """sha256 of a file's bytes, or None when it cannot be read.

    Best-effort like load_json: the finalize step must still produce a manifest
    when an artifact is locked or already pruned. A hash we could not compute is
    recorded as None — never as a placeholder, which would be a claim about
    bytes nobody read.
    """
    if not path or not os.path.isfile(path):
        return None
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    except Exception as exc:  # noqa: BLE001 — best-effort read
        log(f"WARNING could not hash {path}: {exc}")
        return None
    return digest.hexdigest()


def validate_builder_versions(path, expected_version):
    """Validate the semantic SynergySpec identity in a builder manifest.

    A sha256 proves only that ``ss_build_result.json`` names the bytes that are
    currently on disk.  It does not prove those bytes describe the requested
    image.  Require the image's installed and requested SynergySpec versions
    exactly once, and require both to equal the host-owned cell version.
    """
    if not path or not os.path.isfile(path):
        return ["builder version manifest is missing"]
    try:
        with open(path, "r", encoding="utf-8-sig", newline=None) as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeError) as exc:
        return [f"builder version manifest is unreadable: {exc}"]

    values = {}
    duplicates = set()
    malformed = []
    for line_number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        if "=" not in line:
            malformed.append(str(line_number))
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or not value:
            malformed.append(str(line_number))
            continue
        if key in values:
            duplicates.add(key)
        else:
            values[key] = value

    errors = []
    if malformed:
        errors.append(
            "builder version manifest has malformed line(s): "
            + ", ".join(malformed)
        )
    if duplicates:
        errors.append(
            "builder version manifest has duplicate key(s): "
            + ", ".join(sorted(duplicates))
        )
    expected = str(expected_version)
    for key in ("synergyspec-selfevolving", "ss_version_requested"):
        actual = values.get(key)
        if actual is None:
            errors.append(f"builder version manifest is missing {key}")
        elif actual != expected:
            errors.append(
                f"builder {key} {actual!r} does not match cell version "
                f"{expected!r}"
            )
    return errors


def artifact_entry(path, run_root, found):
    """Portable pointer to one finalize artifact, or None when absent.

    `found` is the caller's own "this artifact was readable" flag, kept separate
    from `path` for the same reason build_found/leak_found are: a path we merely
    computed is not evidence a file exists.
    """
    if not found or not path:
        return None
    return {
        "path": relative_to(path, run_root),
        "sha256": sha256_file(path),
        # Local convenience only. Kept because an operator on THIS host wants to
        # paste it, dropped from any portability claim.
        "absolutePath": path,
    }


def artifact_pointer(entry):
    """(relativePath, sha256, absolutePath) from EITHER row vintage.

    Rows written before this change store a bare absolute string with no hash.
    They are read, never rewritten: back-filling a relative path or a hash for
    an artifact that may no longer exist would be inventing experimental data.
    """
    if entry is None:
        return (None, None, None)
    if isinstance(entry, dict):
        rel = entry.get("path")
        sha = entry.get("sha256")
        absolute = entry.get("absolutePath")
        return (
            str(rel) if rel else None,
            str(sha) if sha else None,
            str(absolute) if absolute else None,
        )
    return (None, None, str(entry))


def resolve_artifact(entry, run_root):
    """Best local path for an artifact pointer, from either vintage.

    Prefers the relative path joined onto `run_root` — the pointer that survives
    moving the tree or reading it on another host — and falls back to the
    recorded absolute path, which is all a legacy row has.
    """
    rel, _, absolute = artifact_pointer(entry)
    if rel and run_root:
        return os.path.normpath(os.path.join(run_root, rel))
    return absolute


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
    """Return a non-negative integer without lossy coercion, else ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def derive_pass_rate(passed, total):
    """passed/total as a float in [0,1], or None when total is unknown/zero."""
    p = as_int(passed)
    t = as_int(total)
    if p is None or t is None or t <= 0 or p > t:
        return None
    return round(p / t, 6)


def validate_score_counts(score):
    """Validate scorer-owned count fields before they can feed a result row."""
    if not isinstance(score, dict) or not score:
        return ["score result is missing or is not a JSON object"]

    errors = []
    names = ("passed", "failed", "errors", "total_collected")
    parsed = {}
    for name in names:
        raw = score.get(name)
        value = (
            raw
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0
            else None
        )
        parsed[name] = value
        if value is None:
            errors.append(f"{name} must be a non-negative integer")

    reported_raw = score.get("reported_count")
    if (
        not isinstance(reported_raw, int)
        or isinstance(reported_raw, bool)
        or reported_raw < 0
    ):
        errors.append("reported_count must be a non-negative integer")

    task = score.get("task")
    if not isinstance(task, str) or not task.strip():
        errors.append("task must be a non-empty string")

    exit_code = score.get("exit_code")
    if (
        not isinstance(exit_code, int)
        or isinstance(exit_code, bool)
        or exit_code < 0
    ):
        errors.append("exit_code must be a non-negative integer")

    if not errors:
        subtotal = parsed["passed"] + parsed["failed"] + parsed["errors"]
        if subtotal != parsed["total_collected"]:
            errors.append(
                "total_collected must equal passed + failed + errors "
                f"({parsed['total_collected']} != {subtotal})"
            )

    verdict = score.get("verdict")
    if verdict not in ("pass", "fail"):
        errors.append("verdict must be 'pass' or 'fail'")
    elif not errors:
        expected = (
            "pass"
            if parsed["passed"] > 0
            and parsed["failed"] == 0
            and parsed["errors"] == 0
            else "fail"
        )
        if verdict != expected:
            errors.append(
                f"verdict {verdict!r} contradicts the recorded counts "
                f"(expected {expected!r})"
            )
        exit_contradicts = (
            (verdict == "pass" and exit_code != 0)
            or (verdict == "fail" and exit_code == 0)
        )
        if exit_contradicts:
            errors.append(
                f"exit_code {exit_code!r} contradicts verdict {verdict!r} "
                "(pass requires 0; fail requires nonzero)"
            )
    return errors


def normalize_rollout(rollout):
    """
    Normalize the optional rollout key for stable joins. We keep it as a string
    ('' when absent) so JSON/CSV/dedupe keys are consistent and a rollout of 0
    is distinguishable from "no rollout".
    """
    if rollout is None:
        return ""
    return str(rollout)


def normalize_mode(mode):
    """
    Normalize the build mode for stable joins — same contract as
    normalize_rollout ('' when absent). mode is part of the results.jsonl
    identity key: a cell is run once per mode, so keying without it made the
    synspec row overwrite the direct row for the same (version, task, rollout).
    """
    if mode is None:
        return ""
    return str(mode)


def normalize_physical_path(value):
    """Compare native Windows, WSL /mnt/<drive>, and POSIX path spellings."""
    if not isinstance(value, str) or not value.strip():
        return None
    portable = value.strip().replace("\\", "/")
    match = re.match(r"^/mnt/([A-Za-z])(?:/(.*))?$", portable)
    if match:
        portable = f"{match.group(1)}:/{match.group(2) or ''}"
    portable = posixpath.normpath(portable)
    if re.match(r"^[A-Za-z]:/", portable):
        return portable.casefold()
    return portable


# --------------------------------------------------------------------------- #
# Record schema — bumped when the row SHAPE or the GRADING RULE changes.
#
# 2 adds reportedCount/denominatorOk and the "degraded" verdict. A schema-1 row
# was graded WITHOUT the denominator check, so it can read "valid" on a
# denominator the benchmark never agreed with; re-indexing its run-root under
# these rules can flip it to "degraded" and pull a published cell out of the
# aggregate. Leaving the version at 1 made the two vintages indistinguishable —
# the same command then produced different numbers with nothing to point at.
# report.py warns when a loaded set mixes them.
#
# scoreExitCode was added WITHOUT a bump, deliberately: it moves no row between
# verdicts (decide_verdict never sees it) and no number in any cell, so the two
# vintages cannot disagree about a published figure. All it can change is which
# EXCLUSION REASON an already-excluded row is filed under, and a schema-2 row
# that predates it simply carries no exit code — the reporting side then leaves
# it in the undifferentiated bucket instead of guessing.
#
# 3 makes artifact pointers portable: `artifacts.<name>` changes TYPE, from a
# bare absolute host path string to {path, sha256, absolutePath}, and the row
# gains runRootRelative. That is a shape change, not an additive scalar like
# scoreExitCode, so a consumer reading the old string would break silently on a
# new row — which is precisely what a schema version is for. It moves no
# verdict and no published number; the schema split it announces is a record-
# format split only, and index.artifact_pointer() reads both vintages so no
# existing results.jsonl has to be rewritten (back-filling a hash for an
# artifact that may no longer exist would be fabricating provenance).
#
# 4 adds experiment/config identity and rejects internally inconsistent score
# counts. Both affect which rows coexist and which rows may be published.
#
# 5 requires every newly indexed score to carry the benchmark-declared
# denominator. A missing reported_count used to bypass the anti-shrinkage check
# and publish as valid, so this is a grading-rule change.
# --------------------------------------------------------------------------- #
SCHEMA_VERSION = 5


# --------------------------------------------------------------------------- #
# Verdict decision — the ORDER of these checks is the contract.
#
# The leak check is an ALLOWLIST, not a denylist. leak_gate.py only ever writes
# clean/leaked, but the SWE-Chain audit also writes "error" (the audit itself
# blew up), "not-audited" (no per-step artifacts) and "clean-transcript-only"
# (transcript scanned, workspace never was). Testing `== "leaked"` attested all
# three — and a truncated file with no "verdict" key — as valid. An unrecognised
# gate verdict is UN-ATTESTED, not clean: it is the same epistemic state as a
# missing leak_result.json (rule 3), so it gets the same answer.
# --------------------------------------------------------------------------- #
CLEAN_LEAK_VERDICTS = ("clean",)


def build_ok(built):
    """
    True when the build stage left something worth scoring behind.

    `built` is a STRING, not a bool: ss_build.sh writes one of
    complete/partial/failed, so a plain truthiness test calls a FAILED build
    "built". It writes "failed" precisely when the workspace never changed from
    the seed, i.e. there is no artifact at all. "partial" means code exists but
    the build never reached complete — that is a real, if bad, result and must
    stay scoreable: dropping bad-but-real cells biases the aggregate pass rate
    UPWARD. A null/absent `built` inside an artifact that DOES exist is not
    built either.

    This answers "what did the build report?" only. Whether it reported at all
    is `build_found`, and only decide_verdict combines the two — calling this
    with the None that stands for "no artifact" would read an absent statement
    as a failure statement.
    """
    return str(built or "").strip().lower() in ("complete", "partial")


def decide_verdict(
    build_found,
    built,
    leak_found,
    leak_verdict,
    score_ok,
    denominator_ok,
    provenance_ok=True,
    transcript_ok=True,
):
    """
    Overall row verdict, FIRST MATCH WINS:

      1. no readable build artifact             -> "invalid"
      2. build artifact says not-built          -> "build-failed"
      3. leak verdict is not an attested-clean  -> "invalid"
      4. transcript was not actually scanned    -> "invalid"
      5. no readable leak_result.json            -> "invalid"
      6. no usable score                         -> "invalid"
      7. declared denominator is missing         -> "invalid"
      8. denominator != declared count           -> "degraded"
      9. otherwise                               -> "valid"

    Rules 1/3/5 exist because each used to be laundered into "valid": a build
    that produced nothing, a missing leak verdict (we cannot attest a run we
    never audited), and a shrunken denominator — passRate is
    passed/total_collected, so an import the agent broke RAISES the score by
    collecting fewer tests.

    Rule 2 is an allowlist (CLEAN_LEAK_VERDICTS) for the same reason as rule 3:
    "error"/"not-audited"/"clean-transcript-only"/None all mean the gate did not
    attest this run, and a denylist on "leaked" published every one of them as
    leak-audited. Rule 3 is kept after it so the missing-artifact case still
    names itself, even though rule 2 now also catches its None verdict.

    Rule 1 needs BOTH flags. `build_found` false means no ss_build_result.json
    was readable, which is silence, not a verdict — the SWE-Chain lane never
    writes one and the long-path cleanup prunes _ocdata out from under runs that
    graded fine. Judging silence as "build-failed" deleted a fully scored run
    from the aggregate and reported it as never graded; such a run falls through
    to rules 2-6 and is judged on the score/leak artifacts it does have.
    """
    if not build_found:
        return "invalid"
    if not build_ok(built):
        return "build-failed"
    if not provenance_ok:
        return "invalid"
    if leak_verdict not in CLEAN_LEAK_VERDICTS:
        return "invalid"
    if not transcript_ok:
        return "invalid"
    if not leak_found:
        return "invalid"
    if not score_ok:
        return "invalid"
    if denominator_ok is None:
        return "invalid"
    if denominator_ok is False:
        return "degraded"
    return "valid"


# --------------------------------------------------------------------------- #
# Build the consolidated manifest object.
# --------------------------------------------------------------------------- #
def build_manifest(
    run_root,
    version,
    task,
    rollout,
    smoke_root,
    mode=None,
    experiment_id=None,
    config_hash=None,
    opencode_config_hash=None,
    model=None,
    seed=None,
    egress=None,
):
    """
    Read the finalize artifacts under `run_root` and assemble a single manifest
    dict. Keys are kept stable for cross-script joins (the same scalar columns
    feed results.jsonl and the CSV). `mode`, when given, wins over the mode
    recorded in ss_build_result.json.
    """
    finalize_dir = os.path.join(run_root, "finalize")

    build_path, build = find_build_result(run_root)
    score_path = os.path.join(finalize_dir, "score_result.json")
    leak_path = os.path.join(finalize_dir, "leak_result.json")
    objective_path = os.path.join(finalize_dir, "objective.json")
    builder_versions_path = os.path.join(
        run_root, "_ocdata", "ss_build_logs", "builder_versions.txt"
    )

    score = load_json(score_path)
    leak = load_json(leak_path)
    objective = load_json(objective_path)

    # load_json returns None for BOTH "no file" and "unparseable", and the
    # `or {}` collapse below folds a present-but-empty {} in with them. Whether
    # the gate left a READABLE artifact at all decides the verdict (and the
    # provenance path we record), so capture it before the collapse.
    leak_found = leak is not None
    # Same distinction for the build artifact: find_build_result() returns
    # (None, None) for a missing file, so a collapsed `built` of None used to
    # mean "the build failed" AND "nobody said". Silence is not failure.
    build_found = build is not None

    build = build or {}
    score = score or {}
    leak = leak or {}

    # ---- build dimensions ----
    built = build.get("built")
    attempts = as_int(build.get("attempts"))
    image_id = build.get("image_id")
    declared_builder_hash = build.get("builder_versions_sha256")
    actual_builder_hash = sha256_file(builder_versions_path)
    builder_version_errors = validate_builder_versions(
        builder_versions_path, version
    )
    builder_provenance_ok = bool(
        not build_ok(built)
        or (
            isinstance(image_id, str)
            and len(image_id) == 71
            and image_id.startswith("sha256:")
            and all(c in "0123456789abcdef" for c in image_id[7:].lower())
            and isinstance(declared_builder_hash, str)
            and len(declared_builder_hash) == 64
            and declared_builder_hash == actual_builder_hash
            and not builder_version_errors
        )
    )
    # An explicit --mode wins: ss_build_result.json sits under the
    # agent-writable _ocdata dir, so its mode is only the fallback for callers
    # that do not already know which cell they are indexing.
    mode = normalize_mode(mode or build.get("mode"))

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
    score_validation_errors = validate_score_counts(score)
    validation_errors = list(score_validation_errors)
    identity_errors = []
    strict_identity = all(
        value is not None
        for value in (
            mode,
            experiment_id,
            config_hash,
            opencode_config_hash,
            model,
            seed,
            egress,
        )
    )
    if strict_identity:
        expected_build = {
            "task": task,
            "ss_version": version,
            "mode": mode,
            "model": model,
            "seed": str(seed),
            "rollout_index": normalize_rollout(rollout),
        }
        for key, expected in expected_build.items():
            actual = build.get(key)
            if key == "rollout_index":
                actual = normalize_rollout(actual)
            elif key == "seed" and actual is not None:
                actual = str(actual)
            if actual != expected:
                identity_errors.append(
                    f"build {key} {actual!r} does not match host identity "
                    f"{expected!r}"
                )
        if score.get("task") != task:
            identity_errors.append(
                f"score task {score.get('task')!r} does not match host task "
                f"{task!r}"
            )
        expected_workspace = os.path.join(run_root, "workspace")
        expected_ocdata = os.path.join(run_root, "_ocdata")
        expected_transcript = os.path.join(
            run_root, "_host_attestation", "opencode.stdout.log"
        )
        expected_paths = (
            ("build workspace", build.get("workspace"), expected_workspace),
            ("build ocdata", build.get("ocdata"), expected_ocdata),
            (
                "build host_transcript",
                build.get("host_transcript"),
                expected_transcript,
            ),
            ("score workspace", score.get("workspace"), expected_workspace),
            ("leak workspace", leak.get("workspace"), expected_workspace),
            ("leak run_root", leak.get("run_root"), run_root),
            (
                "leak host_transcript",
                leak.get("host_transcript"),
                expected_transcript,
            ),
        )
        for label, actual, expected in expected_paths:
            if normalize_physical_path(actual) != normalize_physical_path(expected):
                identity_errors.append(
                    f"{label} {actual!r} does not match physical cell "
                    f"{expected!r}"
                )
        if leak.get("task") != task:
            identity_errors.append(
                f"leak task {leak.get('task')!r} does not match host task "
                f"{task!r}"
            )
        leak_workspace_hash = leak.get("workspace_sha256")
        score_workspace_hash = score.get("workspace_sha256")
        for label, value in (
            ("leak workspace_sha256", leak_workspace_hash),
            ("score workspace_sha256", score_workspace_hash),
            ("leak host_transcript_sha256", leak.get("host_transcript_sha256")),
        ):
            if (
                not isinstance(value, str)
                or re.fullmatch(r"[0-9a-f]{64}", value.lower()) is None
            ):
                identity_errors.append(f"{label} is missing or invalid")
        if (
            isinstance(leak_workspace_hash, str)
            and isinstance(score_workspace_hash, str)
            and leak_workspace_hash.lower() != score_workspace_hash.lower()
        ):
            identity_errors.append(
                "score workspace digest does not match the leak-audited bytes"
            )
        validation_errors.extend(identity_errors)
    if build_found and not builder_provenance_ok:
        validation_errors.append(
            "builder image/version provenance is missing or does not match"
        )
        validation_errors.extend(builder_version_errors)
    pass_rate = (
        None if score_validation_errors else derive_pass_rate(passed, total)
    )

    # ---- denominator integrity ----
    # passRate's denominator comes from the agent's OWN workspace: a broken
    # import makes pytest collect fewer tests, which RAISES passed/total. The
    # count the benchmark declared (score.py --count, persisted as
    # reported_count) is the only external check we have on it.
    reported_count = as_int(score.get("reported_count"))
    denominator_ok = (
        None if reported_count is None else (total == reported_count)
    )
    # ...but score.py persists the SAME shape when its own run failed rather
    # than the agent's: the docker-build-failure and unexpected-exception paths
    # both write passed/failed/errors=0 and total_collected=0 with the declared
    # count intact, and a container killed mid-suite parses to those same zeros
    # (measured: runs/3.0.2/jsonlines exit_code 137 = SIGKILL, 0 collected
    # against a declared 27). "The agent broke collection" and "we never
    # measured the agent" are opposite diagnoses that must never share one
    # reason line, and score_result.json's exit_code is the only field that
    # separates them — so carry it onto the row and let the reporting side
    # (stats.exclusion_reason) do the splitting. The verdict vocabulary is
    # untouched: both cases stay "degraded" here.
    score_exit_code = as_int(score.get("exit_code"))

    # ---- leak dimensions (leak_result.json schema) ----
    leak_verdict = leak.get("verdict")
    transcript_status = leak.get("transcript_status")
    workspace_sha256 = leak.get("workspace_sha256")
    host_transcript_sha256 = leak.get("host_transcript_sha256")

    # ---- overall verdict (decision ORDER is the contract, see decide_verdict) ----
    verdict = decide_verdict(
        build_found,
        built,
        leak_found,
        leak_verdict,
        not score_validation_errors and not identity_errors,
        denominator_ok,
        builder_provenance_ok,
        transcript_status == "scanned",
    )

    timestamp = utc_now()

    manifest = {
        "schemaVersion": SCHEMA_VERSION,
        "version": version,
        "task": task,
        "rollout": normalize_rollout(rollout),
        "experimentId": str(experiment_id or ""),
        "configHash": str(config_hash or ""),
        "opencodeConfigHash": str(opencode_config_hash or ""),
        "model": str(model or ""),
        "seed": as_int(seed),
        "egress": str(egress or ""),
        "workspaceSha256": workspace_sha256,
        "hostTranscriptSha256": host_transcript_sha256,
        "runRoot": run_root,
        # runRoot is the absolute path on THIS host; runRootRelative is the one
        # that survives the trip, and every artifact pointer below is relative
        # to it. smokeRoot stays absolute deliberately: it IS the machine-local
        # base the relative form is expressed against, so there is nothing
        # portable to express it against in turn.
        "runRootRelative": relative_to(run_root, smoke_root),
        "smokeRoot": smoke_root,
        "timestamp": timestamp,
        # rolled-up scalar fields (these are the CSV columns) ----------------
        "built": built,
        "attempts": attempts,
        "imageId": image_id,
        "builderVersionsSha256": declared_builder_hash,
        "builderProvenanceOk": builder_provenance_ok,
        "mode": mode,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "total": total,
        "reportedCount": reported_count,
        "denominatorOk": denominator_ok,
        "passRate": pass_rate,
        "scoreVerdict": score_verdict,
        "scoreExitCode": score_exit_code,
        "validationErrors": validation_errors,
        "leakVerdict": leak_verdict,
        "transcriptStatus": transcript_status,
        "verdict": verdict,
        # provenance: which artifacts were actually found, as pointers that
        # resolve off this host (see artifact_entry) --------------------------
        "artifacts": {
            # `build_found`, not `build`: same reason as leakResult below.
            "ssBuildResult": artifact_entry(build_path, run_root, build_found),
            "scoreResult": artifact_entry(score_path, run_root, bool(score)),
            # `leak` was collapsed to {}, so a leak_result.json that EXISTS but
            # parsed to an empty object used to be recorded as absent — the
            # provenance lying about a file that is right there on disk.
            "leakResult": artifact_entry(leak_path, run_root, leak_found),
            "objective": artifact_entry(objective_path, run_root, bool(objective)),
            "builderVersions": artifact_entry(
                builder_versions_path,
                run_root,
                actual_builder_hash is not None,
            ),
        },
    }
    return manifest, finalize_dir


# --------------------------------------------------------------------------- #
# results.jsonl maintenance — dedupe by experiment/config/cell identity.
# --------------------------------------------------------------------------- #
def jsonl_key(row):
    """Identity key including experiment/config so independent runs coexist."""
    return (
        str(row.get("experimentId", "")),
        str(row.get("configHash", "")),
        str(row.get("version", "")),
        str(row.get("task", "")),
        normalize_mode(row.get("mode")),
        normalize_rollout(row.get("rollout")),
    )


def _reject_json_constant(value):
    """Reject NaN/Infinity: they are JavaScript extensions, not JSON."""
    raise ValueError(f"non-standard JSON constant {value}")


def read_jsonl(path):
    """Strictly read object rows from a JSONL index.

    This reader feeds read/modify/write operations. Silently skipping one bad
    line would make the next successful index invocation permanently erase that
    run record, so malformed UTF-8, JSON, constants, or non-object rows abort
    the update before any atomic replacement occurs.
    """
    rows = []
    if not os.path.isfile(path):
        return rows
    with open(path, "rb") as fh:
        for lineno, raw_line in enumerate(fh, start=1):
            if not raw_line.strip():
                continue
            try:
                encoding = "utf-8-sig" if lineno == 1 else "utf-8"
                line = raw_line.decode(encoding)
                obj = json.loads(line, parse_constant=_reject_json_constant)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                raise ValueError(
                    f"invalid JSONL row {path}:{lineno}: {exc}"
                ) from exc
            if not isinstance(obj, dict):
                raise ValueError(
                    f"invalid JSONL row {path}:{lineno}: expected object, "
                    f"got {type(obj).__name__}"
                )
            rows.append(obj)
    return rows


@contextmanager
def file_lock(path, timeout=30.0):
    """Cross-process advisory lock used around index read/modify/write cycles."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fh = open(path, "a+b")
    try:
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"\0")
            fh.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                fh.seek(0)
                if on_windows():
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out acquiring index lock: {path}")
                time.sleep(0.05)
        yield
    finally:
        try:
            fh.seek(0)
            if on_windows():
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


@contextmanager
def atomic_text_file(path, *, newline=None):
    """Yield a same-directory temp file and atomically replace ``path``."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as fh:
            yield fh
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def dedupe_latest(rows):
    """
    Keep the LATEST row per experiment/config/cell identity. "Latest" = highest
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
    with atomic_text_file(path, newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def update_results_jsonl(version_dir, manifest):
    """
    Append the manifest as a row to <version_dir>/results.jsonl, then rewrite
    the file keeping only the latest row per experiment/config/cell identity.
    Returns the path written.
    """
    path = os.path.join(version_dir, "results.jsonl")
    with file_lock(path + ".lock"):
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
    "experimentId",
    "configHash",
    "opencodeConfigHash",
    "version",
    "task",
    "rollout",
    "mode",
    "model",
    "seed",
    "egress",
    "built",
    "attempts",
    "imageId",
    "builderProvenanceOk",
    "passed",
    "total",
    "reportedCount",
    "denominatorOk",
    "passRate",
    "scoreExitCode",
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
        "experimentId": csv_cell(row.get("experimentId")),
        "configHash": csv_cell(row.get("configHash")),
        "opencodeConfigHash": csv_cell(row.get("opencodeConfigHash")),
        "version": csv_cell(row.get("version")),
        "task": csv_cell(row.get("task")),
        "rollout": csv_cell(normalize_rollout(row.get("rollout"))),
        "mode": csv_cell(normalize_mode(row.get("mode"))),
        "model": csv_cell(row.get("model")),
        "seed": csv_cell(row.get("seed")),
        "egress": csv_cell(row.get("egress")),
        "built": csv_cell(row.get("built")),
        "attempts": csv_cell(row.get("attempts")),
        "imageId": csv_cell(row.get("imageId")),
        "builderProvenanceOk": csv_cell(row.get("builderProvenanceOk")),
        "passed": csv_cell(row.get("passed")),
        "total": csv_cell(row.get("total")),
        "reportedCount": csv_cell(row.get("reportedCount")),
        "denominatorOk": csv_cell(row.get("denominatorOk")),
        "passRate": csv_cell(row.get("passRate")),
        "scoreExitCode": csv_cell(row.get("scoreExitCode")),
        "leak_verdict": csv_cell(row.get("leakVerdict")),
        "transcript_status": csv_cell(row.get("transcriptStatus")),
        "verdict": csv_cell(row.get("verdict")),
        "timestamp": csv_cell(row.get("timestamp")),
    }


def rebuild_results_index(smoke_root, output_path=None):
    """
    Aggregate every recursive ``results.jsonl`` into one stable CSV index.

    Each per-version file is already deduped, but we de-dupe again across the
    full set by experiment/config/cell identity keeping the latest, so the CSV is
    a clean one-row-per-run view even if a version dir was hand-edited. Rows are
    sorted by full identity for stable diffs. Returns the CSV
    path.
    """
    csv_path = output_path or os.path.join(smoke_root, "results_index.csv")
    with file_lock(csv_path + ".lock"):
        pattern = os.path.join(smoke_root, "**", "results.jsonl")
        all_rows = []
        for jsonl_path in sorted(glob.glob(pattern, recursive=True)):
            all_rows.extend(read_jsonl(jsonl_path))

        deduped = dedupe_latest(all_rows)
        deduped.sort(key=jsonl_key)

        # newline="" prevents Python's text layer from translating newlines;
        # an explicit LF terminator then makes checked-in indexes byte-identical
        # on Windows and Linux.
        with atomic_text_file(csv_path, newline="") as fh:
            writer = csv.DictWriter(
                fh, fieldnames=CSV_COLUMNS, lineterminator="\n"
            )
            writer.writeheader()
            for row in deduped:
                writer.writerow(row_to_csv(row))
    log(f"rebuilt results_index.csv with {len(deduped)} row(s): {csv_path}")
    return csv_path


# --------------------------------------------------------------------------- #
# Manifest writing.
# --------------------------------------------------------------------------- #
def write_manifest(finalize_dir, manifest):
    """Write <run-root>/finalize/manifest.json (creating finalize/ if needed)."""
    path = os.path.join(finalize_dir, "manifest.json")
    with atomic_text_file(path, newline="\n") as fh:
        json.dump(manifest, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    log(f"wrote manifest: {path}")
    return path


def nonblank_arg(value):
    """argparse type for required identifiers that whitespace cannot satisfy."""
    if not value.strip():
        raise argparse.ArgumentTypeError("value must be non-empty")
    return value


def safe_component_arg(value):
    """argparse type for values later used as path components."""
    value = nonblank_arg(value)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value) is None:
        raise argparse.ArgumentTypeError(
            "value must be a safe path component (letters, digits, . _ -)"
        )
    return value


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
        type=nonblank_arg,
        help="Run root: parent dir of the build 'workspace' "
        "(e.g. ./runs/<ver>/<task>/ or .../rollout-<k>/).",
    )
    p.add_argument(
        "--version", required=True, type=safe_component_arg,
        help="SS version under test."
    )
    p.add_argument(
        "--task", required=True, type=safe_component_arg,
        help="Task name (e.g. xlrd)."
    )
    p.add_argument(
        "--rollout",
        default=None,
        help="Optional rollout index for multi-rollout runs.",
    )
    p.add_argument(
        "--mode",
        required=True,
        choices=("direct", "synspec"),
        help="Build mode. Required because _ocdata is agent-writable.",
    )
    p.add_argument(
        "--experiment-id",
        required=True,
        type=nonblank_arg,
        help="Experiment name/id; included in durable row identity.",
    )
    p.add_argument(
        "--config-hash",
        required=True,
        type=lambda value: value.lower()
        if len(value) == 64 and all(c in "0123456789abcdef" for c in value.lower())
        else p.error("--config-hash must be a 64-digit SHA-256"),
        help="SHA-256 of the canonical experiment config; included in row identity.",
    )
    p.add_argument(
        "--opencode-config-hash",
        required=True,
        type=lambda value: value.lower()
        if len(value) == 64 and all(c in "0123456789abcdef" for c in value.lower())
        else p.error("--opencode-config-hash must be a 64-digit SHA-256"),
        help="SHA-256 of the mounted read-only opencode config tree.",
    )
    p.add_argument(
        "--model", required=True, type=nonblank_arg,
        help="Pinned model used for this cell."
    )
    p.add_argument(
        "--seed",
        required=True,
        type=lambda value: int(value)
        if value.isascii() and value.isdigit()
        else p.error("--seed must be a non-negative integer"),
        help="Effective random seed for this cell.",
    )
    p.add_argument(
        "--egress",
        required=True,
        choices=("open",),
        help="Effective builder network policy (currently only 'open').",
    )
    p.add_argument(
        "--smoke-root",
        default=None,
        type=nonblank_arg,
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
    mode = args.mode
    experiment_id = args.experiment_id
    config_hash = args.config_hash
    opencode_config_hash = args.opencode_config_hash
    model = args.model
    seed = args.seed
    egress = args.egress

    log(f"run_root={run_root}")
    log(f"version={version} task={task} mode={normalize_mode(mode)} "
        f"rollout={normalize_rollout(rollout)}")
    log(f"smoke_root={smoke_root}")

    try:
        # ---- 1. consolidate finalize artifacts into a manifest ----
        manifest, finalize_dir = build_manifest(
            run_root,
            version,
            task,
            rollout,
            smoke_root,
            mode=mode,
            experiment_id=experiment_id,
            config_hash=config_hash,
            opencode_config_hash=opencode_config_hash,
            model=model,
            seed=seed,
            egress=egress,
        )
        write_manifest(finalize_dir, manifest)

        # ---- 2. append to the per-version results.jsonl (deduped) ----
        version_dir = os.path.join(smoke_root, version)
        os.makedirs(version_dir, exist_ok=True)
        update_results_jsonl(version_dir, manifest)

        # ---- 3. rebuild the cross-version CSV ----
        rebuild_results_index(smoke_root)
    except (OSError, TimeoutError, ValueError) as exc:
        log(f"ERROR could not update result indexes atomically: {exc}")
        return 1

    log(f"VERDICT: {manifest['verdict']}")

    if args.json:
        print(json.dumps(manifest, ensure_ascii=False))

    return 0 if manifest.get("verdict") == "valid" else 1


if __name__ == "__main__":
    raise SystemExit(main())
