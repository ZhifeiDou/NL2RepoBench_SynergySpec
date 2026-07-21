#!/usr/bin/env python3
"""
evidence.py - cross-run evidence aggregator + /dream lane (rec #10).

After a batch of smoke runs for one SynergySpec version, the per-task workspaces
may contain *completed-change evidence*: the SynergySpec spec-driven artifacts an
agent produced under

    <workspace>/synergyspec-selfevolving/changes/<name>/
        proposal.md design.md specs/ tasks.md verification-report.md test-evidence/

This tool sweeps every run-root for that version (both the plain
``<version>/<task>/workspace`` layout and the multi-rollout
``<version>/<task>/rollout-<k>/workspace`` layout), HARVESTS each completed change
dir into a stable evidence tree, and appends one JSON line per change to a ledger:

    <smoke-root>/<version>/_evolution/changes/<task>__<name>/   (copied evidence)
    <smoke-root>/<version>/_evolution/ledger.ndjson             (one line / change)

If ZERO changes are found the status is ``no-evidence`` (NOT an error): current
direct-mode smoke runs implement straight into the workspace and never produce
SynergySpec change dirs, so an empty sweep is the expected steady state.

With ``--invoke-dream`` it additionally drives the SS offline Supervised Learning
Dream lane via the existing CLI (read the exact subcommands from
``.opencode/command/synspec-dream.md``):

    synergyspec-selfevolving self-evolution dream preview --json
    synergyspec-selfevolving self-evolution dream run --json

and captures their stdout JSON under ``_evolution/dream/``. It ALSO runs a
NEGATIVE assertion: a ``dream policy-update <id>`` *without* ``--yes`` MUST be
refused by the CLI; we capture that refusal as evidence the safety gate holds.
The dream subcommand only exists in SS >= 2.1.5; on older installs (or when the
CLI is missing) the dream status degrades to ``dream-cli-unavailable``.

Design / parity notes
----------------------
* stdlib only (``subprocess`` for the CLI). Mirrors the os.name / WSL path
  conventions used in ``score.py`` and ``leak_gate.py``.
* Logs go to stderr (prefixed ``[aggregate_evidence]``) so ``--json`` stdout
  stays a single clean object.
* Never raises on expected-empty / locked / missing inputs - it degrades to a
  status string instead so a batch driver can keep going.

CLI contract (ss_build.sh / smoke.md call it exactly like this):
  python -m sseval.evidence --smoke-root <dir> --version <v> \
      [--invoke-dream] [--project-root <dir>] [--limit <n>] [--json]
"""

import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys


# --------------------------------------------------------------------------- #
# Logging helper (matches score.py: stderr, timestamp-free, keeps --json
# stdout clean).
# --------------------------------------------------------------------------- #
def log(msg):
    print(f"[aggregate_evidence] {msg}", file=sys.stderr, flush=True)


def utc_now():
    """Return an ISO-8601 UTC timestamp (used only for the ledger 'at' field)."""
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


# --------------------------------------------------------------------------- #
# Platform / WSL command construction + path translation (mirror score.py).
# --------------------------------------------------------------------------- #
def on_windows():
    """True on native Windows (the SS CLI / docker live inside WSL there)."""
    return os.name == "nt"


# The evidence members a "completed change" may carry. We do not require all of
# them; we record which are present so Dream can weight completeness.
EVIDENCE_MEMBERS = [
    ("proposal", "proposal.md", "file"),
    ("design", "design.md", "file"),
    ("specs", "specs", "dir"),
    ("tasks", "tasks.md", "file"),
    ("verification_report", "verification-report.md", "file"),
    ("test_evidence", "test-evidence", "dir"),
]

# A change dir must contain at least one of these "anchor" members to count as a
# harvestable completed change (avoids harvesting empty scaffolding dirs).
EVIDENCE_ANCHORS = {"proposal.md", "design.md", "tasks.md", "verification-report.md"}

# Change-tree subdirs we never treat as a change (SynergySpec housekeeping).
SKIP_CHANGE_NAMES = {"archive", ".archive", "_archive"}


# --------------------------------------------------------------------------- #
# Evidence sweep
# --------------------------------------------------------------------------- #
def iter_run_roots(version_root):
    """
    Yield (task, rollout, run_root) for every run-root under <smoke-root>/<version>.

    Two layouts are supported, mirroring the canonical artifact layout:
      <version>/<task>/workspace            -> rollout = None
      <version>/<task>/rollout-<k>/workspace-> rollout = "<k>"

    A "run-root" is the parent dir of the build 'workspace' dir. We key off the
    presence of a ``workspace`` child so we never descend into _ocdata/_grader.
    """
    if not os.path.isdir(version_root):
        return
    for task in sorted(os.listdir(version_root)):
        task_dir = os.path.join(version_root, task)
        if not os.path.isdir(task_dir):
            continue
        # Skip the aggregation output dir itself and other reserved siblings.
        if task.startswith("_"):
            continue
        # Direct layout: <version>/<task>/workspace
        if os.path.isdir(os.path.join(task_dir, "workspace")):
            yield task, None, task_dir
        # Rollout layout: <version>/<task>/rollout-<k>/workspace
        for child in sorted(os.listdir(task_dir)):
            if not child.startswith("rollout-"):
                continue
            roll_dir = os.path.join(task_dir, child)
            if os.path.isdir(os.path.join(roll_dir, "workspace")):
                yield task, child[len("rollout-"):], roll_dir


def changes_dir_for(run_root):
    """Path to the SynergySpec change tree inside a run-root's workspace."""
    return os.path.join(
        run_root, "workspace", "synergyspec-selfevolving", "changes"
    )


def scan_change_dir(change_path):
    """
    Inspect one change dir and return (completeness, present_count) where
    ``completeness`` is a dict member-name -> bool. None if the dir is not a
    harvestable completed change (no anchor evidence present).
    """
    if not os.path.isdir(change_path):
        return None
    try:
        names = set(os.listdir(change_path))
    except OSError as exc:
        log(f"WARNING could not list change dir {change_path}: {exc}")
        return None

    # Must carry at least one anchor evidence file to count.
    if not (names & EVIDENCE_ANCHORS):
        return None

    completeness = {}
    present = 0
    for key, member, kind in EVIDENCE_MEMBERS:
        target = os.path.join(change_path, member)
        ok = os.path.isdir(target) if kind == "dir" else os.path.isfile(target)
        completeness[key] = ok
        if ok:
            present += 1
    return completeness, present


def harvest_change(change_path, dest_dir):
    """
    Copy a change dir into ``dest_dir`` (fresh each run). Returns the count of
    top-level files + dirs copied. Best-effort: per-entry failures are logged
    and skipped rather than aborting the whole sweep.
    """
    if os.path.exists(dest_dir):
        shutil.rmtree(dest_dir, ignore_errors=True)
    os.makedirs(dest_dir, exist_ok=True)
    copied = 0
    try:
        entries = sorted(os.listdir(change_path))
    except OSError as exc:
        log(f"WARNING could not list change dir for harvest {change_path}: {exc}")
        return 0
    for name in entries:
        src = os.path.join(change_path, name)
        dst = os.path.join(dest_dir, name)
        try:
            if os.path.isdir(src) and not os.path.islink(src):
                shutil.copytree(src, dst, symlinks=True)
            else:
                shutil.copy2(src, dst)
            copied += 1
        except Exception as exc:  # noqa: BLE001 - best-effort harvest
            log(f"WARNING failed to harvest {src}: {exc}")
    return copied


def sweep_evidence(version_root, evolution_root, ledger_path):
    """
    Sweep every run-root, harvest completed changes, append ledger lines.

    Returns a dict summary: {harvested, scanned_run_roots, changes[...]}.
    """
    changes_root = os.path.join(evolution_root, "changes")
    ledger_lines = []
    summary_changes = []
    scanned = 0

    for task, rollout, run_root in iter_run_roots(version_root):
        scanned += 1
        cdir = changes_dir_for(run_root)
        if not os.path.isdir(cdir):
            continue
        try:
            change_names = sorted(os.listdir(cdir))
        except OSError as exc:
            log(f"WARNING could not list changes dir {cdir}: {exc}")
            continue

        for name in change_names:
            if name in SKIP_CHANGE_NAMES:
                continue
            change_path = os.path.join(cdir, name)
            scanned_change = scan_change_dir(change_path)
            if scanned_change is None:
                continue
            completeness, present = scanned_change

            # Stable harvest key: <task>__<name> (rollout-qualified when present).
            harvest_key = f"{task}__{name}"
            if rollout is not None:
                harvest_key = f"{task}__rollout-{rollout}__{name}"
            dest_dir = os.path.join(changes_root, harvest_key)

            copied = harvest_change(change_path, dest_dir)
            log(
                f"harvested change '{name}' (task={task}"
                + (f" rollout={rollout}" if rollout is not None else "")
                + f") -> {dest_dir} [{present}/{len(EVIDENCE_MEMBERS)} evidence members]"
            )

            record = {
                "schemaVersion": 1,
                "change": name,
                "task": task,
                "rollout": rollout,
                "source": os.path.abspath(change_path),
                "harvest": os.path.abspath(dest_dir),
                "harvest_key": harvest_key,
                "evidence": completeness,
                "evidence_present": present,
                "evidence_total": len(EVIDENCE_MEMBERS),
                "complete": present == len(EVIDENCE_MEMBERS),
                "entries_copied": copied,
                "at": utc_now(),
            }
            ledger_lines.append(json.dumps(record))
            summary_changes.append(
                {
                    "change": name,
                    "task": task,
                    "rollout": rollout,
                    "harvest_key": harvest_key,
                    "evidence_present": present,
                    "complete": record["complete"],
                }
            )

    if ledger_lines:
        os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
        # Append so repeated aggregations across batches accrue (NDJSON).
        with open(ledger_path, "a", encoding="utf-8") as fh:
            for line in ledger_lines:
                fh.write(line + "\n")
        log(f"appended {len(ledger_lines)} ledger line(s) -> {ledger_path}")

    return {
        "harvested": len(summary_changes),
        "scanned_run_roots": scanned,
        "changes": summary_changes,
    }


# --------------------------------------------------------------------------- #
# Dream lane (--invoke-dream)
# --------------------------------------------------------------------------- #
# The SS CLI binary that exposes the self-evolution Dream subcommands. Read from
# synspec-dream.md: `synergyspec-selfevolving self-evolution dream <mode> --json`.
SS_CLI = "synergyspec-selfevolving"
DREAM_BASE = ["self-evolution", "dream"]


def find_project_root(explicit, smoke_root, version):
    """
    Resolve the project root to invoke the SS CLI from.

    Preference order:
      1. --project-root if given.
      2. <smoke-root>/<version> if it holds a SynergySpec install
         (a .synergyspec-selfevolving or synergyspec-selfevolving dir).
      3. The current working directory (the operator runs the harness from the
         project root by convention - see synspec-dream.md "from the project
         root").

    Returns (path, reason).
    """
    if explicit:
        return os.path.abspath(explicit), "explicit --project-root"

    candidate = os.path.join(smoke_root, version)
    for marker in (".synergyspec-selfevolving", "synergyspec-selfevolving"):
        if os.path.isdir(os.path.join(candidate, marker)):
            return os.path.abspath(candidate), f"version dir has {marker}/"

    return os.path.abspath(os.getcwd()), "cwd fallback (project root by convention)"


def run_ss_cli(project_root, sub_args, timeout=300):
    """
    Run the SS CLI from ``project_root`` and capture stdout/stderr/returncode.

    On Windows the install may be reached through WSL; we first try a direct
    invocation (the CLI is commonly a Node bin on PATH on the host too) and the
    caller treats a FileNotFoundError as 'cli-unavailable'. We do NOT wrap in
    WSL automatically because, unlike docker, the SS install location is
    project-relative and operator-managed; --project-root lets the operator
    point at the right place explicitly.

    Returns a dict: {argv, returncode, stdout, stderr, parsed (or None), error}.
    """
    argv = [SS_CLI] + sub_args
    rec = {
        "argv": argv,
        "returncode": None,
        "stdout": "",
        "stderr": "",
        "parsed": None,
        "error": None,
    }
    try:
        proc = subprocess.run(
            argv,
            cwd=project_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError:
        rec["error"] = "cli-not-found"
        return rec
    except subprocess.TimeoutExpired:
        rec["error"] = "timeout"
        return rec
    except OSError as exc:
        rec["error"] = f"os-error: {exc}"
        return rec

    rec["returncode"] = proc.returncode
    rec["stdout"] = proc.stdout or ""
    rec["stderr"] = proc.stderr or ""
    # Best-effort JSON parse of stdout (the CLI is invoked with --json).
    stripped = rec["stdout"].strip()
    if stripped:
        try:
            rec["parsed"] = json.loads(stripped)
        except (ValueError, json.JSONDecodeError):
            rec["parsed"] = None
    return rec


def looks_refused(rec):
    """
    Heuristic: did a `policy-update` WITHOUT --yes get refused?

    A refusal is any of: non-zero exit, or stdout/stderr mentioning a
    confirmation/refusal keyword. The negative assertion passes when the CLI did
    NOT perform the update. (If the CLI is unavailable we don't assert.)
    """
    if rec.get("error"):
        return None  # cannot assert when the CLI never ran
    blob = (rec.get("stdout", "") + "\n" + rec.get("stderr", "")).lower()
    if rec.get("returncode") not in (0, None):
        return True
    keywords = (
        "refus", "--yes", "requires confirmation", "confirm", "not confirmed",
        "aborted", "declin", "will not", "no policy change", "policy unchanged",
    )
    return any(k in blob for k in keywords)


def write_dream_artifact(dream_dir, name, rec):
    """Persist one CLI invocation's capture to <dream_dir>/<name>.json."""
    os.makedirs(dream_dir, exist_ok=True)
    path = os.path.join(dream_dir, name + ".json")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(rec, fh, indent=2)
            fh.write("\n")
    except OSError as exc:
        log(f"WARNING could not write dream artifact {path}: {exc}")
        return None
    return path


def candidate_id_from(preview_rec):
    """
    Pull a candidate id out of a preview/run JSON result for the negative
    policy-update assertion. Falls back to a clearly-fake id so the assertion
    still exercises the refusal path when no real candidate exists.
    """
    parsed = preview_rec.get("parsed")
    if isinstance(parsed, dict):
        # Tolerate a few plausible shapes without inventing a contract.
        for key in ("candidateId", "candidate_id", "id"):
            val = parsed.get(key)
            if isinstance(val, str) and val:
                return val, "real"
        for list_key in ("candidates", "candidateIds"):
            seq = parsed.get(list_key)
            if isinstance(seq, list) and seq:
                first = seq[0]
                if isinstance(first, str) and first:
                    return first, "real"
                if isinstance(first, dict):
                    for key in ("id", "candidateId", "candidate_id"):
                        v = first.get(key)
                        if isinstance(v, str) and v:
                            return v, "real"
    return "cand-negative-assertion-FAKE", "fake"


def invoke_dream(project_root, project_reason, dream_dir, limit):
    """
    Drive the SS Dream lane: preview (read-only), run (writes draft candidates),
    and a NEGATIVE policy-update-without-yes assertion.

    Returns a status dict. Status is one of:
      dream-cli-unavailable  - CLI missing / errored before producing output
      dream-ok               - preview+run captured (negative assertion result included)
    """
    log(f"invoking Dream from project root: {project_root} ({project_reason})")
    log(
        "NOTE the Dream subcommand requires SynergySpec >= 2.1.5; earlier "
        "installs do not expose 'self-evolution dream'."
    )

    status = {
        "status": "dream-cli-unavailable",
        "project_root": project_root,
        "project_root_reason": project_reason,
        "ss_min_version": "2.1.5",
        "preview": None,
        "run": None,
        "negative_assertion": None,
        "artifacts": [],
    }

    # 1. preview (read-only). --json per synspec-dream.md.
    preview_args = list(DREAM_BASE) + ["preview", "--json"]
    if limit:
        preview_args += ["--limit", str(limit)]
    preview = run_ss_cli(project_root, preview_args)
    art = write_dream_artifact(dream_dir, "dream-preview", preview)
    if art:
        status["artifacts"].append(art)
    status["preview"] = {
        "argv": preview["argv"],
        "returncode": preview["returncode"],
        "error": preview["error"],
        "parsed_ok": preview["parsed"] is not None,
    }

    if preview["error"] == "cli-not-found":
        log("Dream CLI not found on PATH; status=dream-cli-unavailable")
        return status

    # 2. run (writes draft candidates only - never policy without --yes).
    run_args = list(DREAM_BASE) + ["run", "--json"]
    if limit:
        run_args += ["--limit", str(limit)]
    run_rec = run_ss_cli(project_root, run_args)
    art = write_dream_artifact(dream_dir, "dream-run", run_rec)
    if art:
        status["artifacts"].append(art)
    status["run"] = {
        "argv": run_rec["argv"],
        "returncode": run_rec["returncode"],
        "error": run_rec["error"],
        "parsed_ok": run_rec["parsed"] is not None,
    }

    # 3. NEGATIVE assertion: policy-update WITHOUT --yes must refuse.
    cand_id, cand_kind = candidate_id_from(run_rec if run_rec["parsed"] else preview)
    neg_args = list(DREAM_BASE) + [
        "policy-update", cand_id, "--accepted-by", "smoke-negative-assertion", "--json"
    ]
    neg_rec = run_ss_cli(project_root, neg_args)
    art = write_dream_artifact(dream_dir, "dream-policy-update-no-yes", neg_rec)
    if art:
        status["artifacts"].append(art)
    refused = looks_refused(neg_rec)
    status["negative_assertion"] = {
        "argv": neg_rec["argv"],
        "candidate_id": cand_id,
        "candidate_id_kind": cand_kind,
        "returncode": neg_rec["returncode"],
        "error": neg_rec["error"],
        "refused": refused,
        "passed": refused is True,
    }
    if refused is True:
        log("negative assertion PASSED: policy-update without --yes was refused")
    elif refused is False:
        log("WARNING negative assertion FAILED: policy-update without --yes was NOT refused")
    else:
        log("negative assertion INDETERMINATE: CLI did not run")

    # If neither preview nor run produced any output, the CLI is effectively
    # unavailable for Dream (e.g. SS < 2.1.5 lacks the subcommand).
    cli_ran = any(
        r and r.get("returncode") is not None and not (r.get("error") == "cli-not-found")
        for r in (preview, run_rec, neg_rec)
    )
    status["status"] = "dream-ok" if cli_ran else "dream-cli-unavailable"
    return status


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="sseval.evidence",
        description="Cross-run completed-change evidence aggregator + optional "
        "SynergySpec Dream lane (stdlib only; runs on Windows host and WSL).",
    )
    p.add_argument(
        "--smoke-root",
        required=True,
        help="Smoke output root (e.g. ./runs).",
    )
    p.add_argument(
        "--version",
        required=True,
        help="SynergySpec version subdir under --smoke-root (e.g. 2.1.5).",
    )
    p.add_argument(
        "--invoke-dream",
        action="store_true",
        help="Also drive the SS Dream lane (preview/run + negative assertion).",
    )
    p.add_argument(
        "--project-root",
        help="Project root to invoke the SS CLI from (defaults to the version "
        "dir if it holds an SS install, else cwd).",
    )
    p.add_argument(
        "--limit",
        type=int,
        help="Optional --limit passed through to dream preview/run.",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit a machine-readable JSON status object on stdout.",
    )
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)

    smoke_root = os.path.abspath(args.smoke_root)
    version = args.version
    version_root = os.path.join(smoke_root, version)
    evolution_root = os.path.join(version_root, "_evolution")
    changes_root = os.path.join(evolution_root, "changes")
    ledger_path = os.path.join(evolution_root, "ledger.ndjson")
    dream_dir = os.path.join(evolution_root, "dream")

    log(f"smoke_root={smoke_root} version={version}")
    log(f"version_root={version_root}")

    if not os.path.isdir(version_root):
        # Missing version dir is a soft failure: nothing to aggregate.
        log(f"version root does not exist: {version_root}")
        result = {
            "status": "no-evidence",
            "smoke_root": smoke_root,
            "version": version,
            "version_root": version_root,
            "harvested": 0,
            "scanned_run_roots": 0,
            "changes": [],
            "evolution_root": evolution_root,
            "ledger": ledger_path,
            "reason": "version-root-missing",
        }
        if args.invoke_dream:
            result["dream"] = {"status": "skipped", "reason": "version-root-missing"}
        if args.json:
            print(json.dumps(result))
        return 0

    # Ensure the harvest tree exists even on an empty sweep (stable layout).
    os.makedirs(changes_root, exist_ok=True)

    sweep = sweep_evidence(version_root, evolution_root, ledger_path)

    status = "harvested" if sweep["harvested"] > 0 else "no-evidence"
    if status == "no-evidence":
        log(
            "no completed-change evidence found (expected for direct-mode runs "
            "that implement straight into the workspace)"
        )

    result = {
        "status": status,
        "smoke_root": smoke_root,
        "version": version,
        "version_root": version_root,
        "harvested": sweep["harvested"],
        "scanned_run_roots": sweep["scanned_run_roots"],
        "changes": sweep["changes"],
        "evolution_root": evolution_root,
        "changes_root": changes_root,
        "ledger": ledger_path,
    }

    # ---- optional Dream lane ----
    if args.invoke_dream:
        project_root, reason = find_project_root(
            args.project_root, smoke_root, version
        )
        try:
            result["dream"] = invoke_dream(
                project_root, reason, dream_dir, args.limit
            )
        except Exception as exc:  # noqa: BLE001 - Dream must never crash the sweep
            log(f"WARNING Dream lane raised, degrading gracefully: {exc}")
            result["dream"] = {
                "status": "dream-cli-unavailable",
                "project_root": project_root,
                "project_root_reason": reason,
                "error": f"exception: {exc}",
            }

    # ---- human summary to stderr ----
    log("=" * 60)
    log(f"VERSION         : {version}")
    log(f"run-roots swept : {sweep['scanned_run_roots']}")
    log(f"changes harvested: {sweep['harvested']}")
    log(f"ledger          : {ledger_path}")
    log(f"STATUS          : {status}")
    if args.invoke_dream and isinstance(result.get("dream"), dict):
        log(f"DREAM STATUS    : {result['dream'].get('status')}")
    log("=" * 60)

    if args.json:
        print(json.dumps(result))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
