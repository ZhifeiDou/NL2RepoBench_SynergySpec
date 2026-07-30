#!/usr/bin/env python3
"""
evidence.py - cross-run evidence aggregator + /dream lane (rec #10).

After a batch of smoke runs for one SynergySpec version, the per-task workspaces
may contain *completed-change evidence*: the SynergySpec spec-driven artifacts an
agent produced under

    <workspace>/synergyspec-selfevolving/changes/<name>/
        proposal.md design.md specs/ tasks.md verification-report.md test-evidence/

This tool sweeps every run-root for that version (plain, multi-rollout, and
paired ``<rollout>/<mode>`` layouts), HARVESTS each completed change dir into a
stable evidence tree, and appends one JSON line per change to a ledger. The
harvest identity includes task, rollout, and mode so paired arms never collide:

    <smoke-root>/<version>/_evolution/changes/<harvest-key>/ (copied evidence)
    <smoke-root>/<version>/_evolution/ledger.ndjson          (one line / change)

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
from contextlib import contextmanager
import datetime
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time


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

# A harvested change is downstream learning input, not merely an interesting
# workspace file.  Accept it only when the host-generated index record attests
# the exact cell and all of the artifacts that made that record publishable.
_FULL_IDENTITY_STRING_FIELDS = (
    "experimentId",
    "configHash",
    "opencodeConfigHash",
    "model",
    "egress",
)
_REQUIRED_ARTIFACT_PATHS = {
    "ssBuildResult": {
        "_ocdata/ss_build_logs/ss_build_result.json",
        "_ocdata/ss_build_result.json",
    },
    "scoreResult": {"finalize/score_result.json"},
    "leakResult": {"finalize/leak_result.json"},
    "builderVersions": {"_ocdata/ss_build_logs/builder_versions.txt"},
}
_SHA256_RX = re.compile(r"[0-9a-f]{64}")
CHANGE_TREE_DIGEST_ALGORITHM = "sseval-change-tree-sha256-v1"


def _reject_json_constant(value):
    raise ValueError(f"non-standard JSON constant {value}")


def _load_json_object(path):
    """Strict JSON-object reader used for host attestations."""
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            value = json.load(fh, parse_constant=_reject_json_constant)
    except (OSError, UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _sha256_file(path):
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _is_link_or_junction(path):
    """Reject symbolic links and Windows junction/reparse points.

    ``os.path.isjunction`` only exists on newer Python versions.  The
    ``st_file_attributes`` fallback keeps the same fail-closed behavior on the
    Python 3.10 minimum supported by this package.
    """
    try:
        if os.path.islink(path):
            return True
        isjunction = getattr(os.path, "isjunction", None)
        if isjunction is not None and isjunction(path):
            return True
        attrs = getattr(os.lstat(path), "st_file_attributes", 0)
        reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        return bool(reparse and attrs & reparse)
    except OSError:
        return True


def _contained_path(root, path):
    try:
        root_abs = os.path.abspath(root)
        path_abs = os.path.abspath(path)
        return os.path.commonpath((root_abs, path_abs)) == root_abs
    except (OSError, ValueError):
        return False


def _path_chain_is_regular(root, path, final_kind):
    """True when every component below ``root`` is real and non-reparse."""
    if not _contained_path(root, path):
        return False
    root_abs = os.path.abspath(root)
    path_abs = os.path.abspath(path)
    if _is_link_or_junction(root_abs):
        return False
    rel = os.path.relpath(path_abs, root_abs)
    current = root_abs
    if rel != ".":
        for part in rel.split(os.sep):
            if part in ("", ".", ".."):
                return False
            current = os.path.join(current, part)
            if _is_link_or_junction(current):
                return False
    if final_kind == "dir":
        return os.path.isdir(path_abs)
    if final_kind == "file":
        return os.path.isfile(path_abs)
    return False


def _tree_is_regular(root):
    """Reject links, junctions, and special nodes anywhere in a change tree."""
    if not _path_chain_is_regular(root, root, "dir"):
        return False
    pending = [os.path.abspath(root)]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if _is_link_or_junction(entry.path):
                        return False
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif not entry.is_file(follow_symlinks=False):
                        return False
        except OSError:
            return False
    return True


def change_tree_sha256(root):
    """Return a deterministic digest of one regular change tree.

    Paths, node types, empty directories, and file bytes are all committed to
    the digest.  Links, junctions, special nodes, unreadable paths, and a file
    that changes while it is being read fail closed with ``None``.

    This algorithm is duplicated in ``ss_build.sh`` so the build attestation
    can be embedded in ``ss_build_result.json`` and therefore covered by the
    host index's artifact digest.
    """
    root = os.path.abspath(root)
    if not _tree_is_regular(root):
        return None

    digest = hashlib.sha256()
    digest.update((CHANGE_TREE_DIGEST_ALGORITHM + "\0").encode("ascii"))

    def add_field(value):
        digest.update(len(value).to_bytes(8, "big"))
        digest.update(value)

    pending = [root]
    try:
        while pending:
            current = pending.pop()
            entries = sorted(os.scandir(current), key=lambda item: item.name)
            child_dirs = []
            for entry in entries:
                if _is_link_or_junction(entry.path):
                    return None
                relative = os.path.relpath(entry.path, root).replace(os.sep, "/")
                relative_bytes = relative.encode("utf-8")
                if entry.is_dir(follow_symlinks=False):
                    add_field(b"D")
                    add_field(relative_bytes)
                    child_dirs.append(entry.path)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    return None

                before = os.stat(entry.path, follow_symlinks=False)
                file_digest = hashlib.sha256()
                with open(entry.path, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                        file_digest.update(chunk)
                    after_fd = os.fstat(fh.fileno())
                after_path = os.stat(entry.path, follow_symlinks=False)
                stable_fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns")
                if any(
                    getattr(before, field, None) != getattr(after_fd, field, None)
                    or getattr(before, field, None)
                    != getattr(after_path, field, None)
                    for field in stable_fields
                ):
                    return None
                add_field(b"F")
                add_field(relative_bytes)
                add_field(file_digest.digest())
            pending.extend(reversed(child_dirs))
    except (OSError, UnicodeError, ValueError):
        return None
    return digest.hexdigest()


def _normalize_rollout(value):
    return "" if value is None else str(value)


def _normalize_mode(value):
    return "" if value is None else str(value)


def _safe_identity(value):
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value or "")).strip(".-")
    return cleaned or "experiment"


def _expected_smoke_root(version_root, source_identity):
    if source_identity:
        return os.path.dirname(os.path.dirname(os.path.abspath(version_root)))
    return os.path.dirname(os.path.abspath(version_root))


def _results_candidates(version_root, source_identity):
    """Known result-index locations for legacy and campaign-isolated layouts."""
    version_root = os.path.abspath(version_root)
    version = os.path.basename(version_root)
    candidates = [os.path.join(version_root, "results.jsonl")]
    if source_identity:
        smoke_root = _expected_smoke_root(version_root, source_identity)
        central = os.path.join(smoke_root, version, "results.jsonl")
        if os.path.normcase(central) != os.path.normcase(candidates[0]):
            candidates.append(central)
    return candidates


def _results_contains_manifest(version_root, source_identity, manifest):
    """Require one strict results.jsonl row byte-for-data equal to the manifest."""
    for path in _results_candidates(version_root, source_identity):
        if not os.path.exists(path):
            continue
        if _is_link_or_junction(path) or not os.path.isfile(path):
            continue
        try:
            matched = False
            with open(path, "rb") as fh:
                for lineno, raw in enumerate(fh, start=1):
                    if not raw.strip():
                        continue
                    encoding = "utf-8-sig" if lineno == 1 else "utf-8"
                    line = raw.decode(encoding)
                    row = json.loads(
                        line, parse_constant=_reject_json_constant
                    )
                    if not isinstance(row, dict):
                        raise ValueError("results row is not an object")
                    if row == manifest:
                        matched = True
            if matched:
                return True
        except (OSError, UnicodeError, ValueError):
            # A malformed index is not evidence for any cell it appears to
            # contain.  Another canonical candidate may still hold the exact
            # host-written row during a layout migration.
            continue
    return False


def _artifact_path(run_root, entry, allowed_paths):
    if not isinstance(entry, dict):
        return None
    rel = entry.get("path")
    expected_hash = entry.get("sha256")
    if (
        not isinstance(rel, str)
        or "\\" in rel
        or rel not in allowed_paths
        or not isinstance(expected_hash, str)
        or _SHA256_RX.fullmatch(expected_hash.lower()) is None
    ):
        return None
    path = os.path.normpath(os.path.join(run_root, *rel.split("/")))
    if not _path_chain_is_regular(run_root, path, "file"):
        return None
    absolute = entry.get("absolutePath")
    if (
        not isinstance(absolute, str)
        or os.path.normcase(os.path.abspath(absolute))
        != os.path.normcase(os.path.abspath(path))
    ):
        return None
    if _sha256_file(path) != expected_hash.lower():
        return None
    return path


def _cell_attestation(version_root, task, rollout, mode, run_root, source_identity):
    """Return attested manifest/change digests for a publishable harvest source."""
    manifest_path = os.path.join(run_root, "finalize", "manifest.json")
    if not _path_chain_is_regular(run_root, manifest_path, "file"):
        return None, "manifest missing, linked, or unreadable"
    manifest = _load_json_object(manifest_path)
    if manifest is None:
        return None, "manifest is not a strict JSON object"

    version = os.path.basename(os.path.abspath(version_root))
    expected_smoke_root = _expected_smoke_root(version_root, source_identity)
    expected_relative = os.path.relpath(
        os.path.abspath(run_root), expected_smoke_root
    ).replace(os.sep, "/")
    expected_identity = {
        "version": version,
        "task": task,
        "rollout": _normalize_rollout(rollout),
        "mode": _normalize_mode(mode),
    }
    for key, expected in expected_identity.items():
        actual = manifest.get(key)
        if key == "rollout":
            actual = _normalize_rollout(actual)
        elif key == "mode":
            actual = _normalize_mode(actual)
        if actual != expected:
            return None, f"manifest {key} does not match run path"

    if (
        not isinstance(manifest.get("schemaVersion"), int)
        or isinstance(manifest.get("schemaVersion"), bool)
        or manifest["schemaVersion"] < 5
    ):
        return None, "manifest schema predates full cell identity"
    for key in _FULL_IDENTITY_STRING_FIELDS:
        value = manifest.get(key)
        if not isinstance(value, str) or not value.strip():
            return None, f"manifest {key} is missing"
    for key in ("configHash", "opencodeConfigHash"):
        if _SHA256_RX.fullmatch(manifest[key].lower()) is None:
            return None, f"manifest {key} is not a SHA-256"
    seed = manifest.get("seed")
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        return None, "manifest seed is invalid"
    if manifest.get("egress") != "open":
        return None, "manifest egress is not the implemented policy"
    if (
        os.path.normcase(os.path.abspath(str(manifest.get("runRoot", ""))))
        != os.path.normcase(os.path.abspath(run_root))
        or os.path.normcase(os.path.abspath(str(manifest.get("smokeRoot", ""))))
        != os.path.normcase(expected_smoke_root)
        or manifest.get("runRootRelative") != expected_relative
    ):
        return None, "manifest host paths do not match the discovered cell"
    if source_identity:
        expected_source = (
            f"{_safe_identity(manifest['experimentId'])}-"
            f"{manifest['configHash'][:12]}"
        )
        if source_identity != expected_source:
            return None, "campaign directory does not match experiment identity"

    if (
        manifest.get("verdict") != "valid"
        or manifest.get("built") != "complete"
        or manifest.get("leakVerdict") != "clean"
        or manifest.get("transcriptStatus") != "scanned"
        or manifest.get("builderProvenanceOk") is not True
        or manifest.get("denominatorOk") is not True
        or manifest.get("validationErrors") != []
    ):
        return None, "cell is not clean, complete, and publishable"
    image_id = manifest.get("imageId")
    builder_hash = manifest.get("builderVersionsSha256")
    if (
        not isinstance(image_id, str)
        or re.fullmatch(r"sha256:[0-9a-fA-F]{64}", image_id) is None
        or not isinstance(builder_hash, str)
        or _SHA256_RX.fullmatch(builder_hash.lower()) is None
    ):
        return None, "builder provenance is incomplete"

    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict):
        return None, "artifact provenance is missing"
    resolved = {}
    for name, allowed in _REQUIRED_ARTIFACT_PATHS.items():
        path = _artifact_path(run_root, artifacts.get(name), allowed)
        if path is None:
            return None, f"{name} provenance is missing or stale"
        resolved[name] = path

    build = _load_json_object(resolved["ssBuildResult"])
    score = _load_json_object(resolved["scoreResult"])
    leak = _load_json_object(resolved["leakResult"])
    if build is None or score is None or leak is None:
        return None, "an attested stage artifact is not a JSON object"
    build_identity = {
        "task": task,
        "ss_version": version,
        "mode": _normalize_mode(mode),
        "model": manifest["model"],
        "seed": str(seed),
        "rollout_index": _normalize_rollout(rollout),
    }
    for key, expected in build_identity.items():
        actual = build.get(key)
        if key in ("seed", "rollout_index") and actual is not None:
            actual = str(actual)
        if actual != expected:
            return None, f"build {key} does not match cell identity"
    if (
        build.get("built") != "complete"
        or build.get("image_id") != image_id
        or build.get("builder_versions_sha256") != builder_hash
        or leak.get("verdict") != "clean"
        or leak.get("transcript_status") != "scanned"
        or score.get("task") != task
        or score.get("passed") != manifest.get("passed")
        or score.get("failed") != manifest.get("failed")
        or score.get("errors") != manifest.get("errors")
        or score.get("total_collected") != manifest.get("total")
        or score.get("reported_count") != manifest.get("reportedCount")
        or score.get("verdict") != manifest.get("scoreVerdict")
        or score.get("exit_code") != manifest.get("scoreExitCode")
        or _sha256_file(resolved["builderVersions"]) != builder_hash
    ):
        return None, "stage artifacts contradict the consolidated manifest"

    change_attestation = build.get("change_tree_attestation")
    if (
        not isinstance(change_attestation, dict)
        or change_attestation.get("schemaVersion") != 1
        or change_attestation.get("algorithm")
        != CHANGE_TREE_DIGEST_ALGORITHM
        or not isinstance(change_attestation.get("changes"), dict)
    ):
        return None, "build has no supported change-tree attestation"
    change_digests = change_attestation["changes"]
    for change_name, change_digest in change_digests.items():
        if (
            not isinstance(change_name, str)
            or not change_name
            or change_name in (".", "..")
            or "/" in change_name
            or "\\" in change_name
            or not isinstance(change_digest, str)
            or _SHA256_RX.fullmatch(change_digest.lower()) is None
        ):
            return None, "build change-tree attestation is malformed"

    if not _results_contains_manifest(version_root, source_identity, manifest):
        return None, "no exact host results row matches the cell manifest"
    return {
        "manifest": manifest,
        "changeDigests": {
            name: digest.lower() for name, digest in change_digests.items()
        },
    }, None


def _existing_ledger_records(ledger_path):
    """Read prior records strictly so a locked rewrite preserves every entry."""
    records = []
    if not os.path.exists(ledger_path):
        return records
    if _is_link_or_junction(ledger_path) or not os.path.isfile(ledger_path):
        return None
    try:
        with open(ledger_path, "rb") as fh:
            for lineno, raw in enumerate(fh, start=1):
                if not raw.strip():
                    continue
                encoding = "utf-8-sig" if lineno == 1 else "utf-8"
                record = json.loads(
                    raw.decode(encoding), parse_constant=_reject_json_constant
                )
                key = record.get("harvest_key") if isinstance(record, dict) else None
                if not isinstance(key, str) or not key:
                    return None
                records.append(record)
    except (OSError, UnicodeError, ValueError):
        return None
    return records


# --------------------------------------------------------------------------- #
# Evidence sweep
# --------------------------------------------------------------------------- #
def iter_run_roots(version_root):
    """
    Yield ``(task, rollout, mode, run_root)`` for every discovered run-root.

    Layouts supported, mirroring the canonical artifact layout:
      <version>/<task>/workspace                    -> rollout/mode = None
      <version>/<task>/rollout-<k>/workspace        -> mode = None
      <version>/<task>/rollout-<k>/<mode>/workspace -> mode = "<mode>"

    The third is what run.py actually creates and what every row in results.jsonl
    points at (`runs/3.0.2/aiofiles/rollout-0/synspec`). Without it this
    generator yielded NOTHING on a real tree, and the sweep reported
    "no-evidence" — a legitimate-looking result meaning "there is no evidence to
    find", not "I looked in the wrong place". Verified against runs/3.0.2.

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
            yield task, None, None, task_dir
        # Rollout layout: <version>/<task>/rollout-<k>[/<mode>]/workspace
        for child in sorted(os.listdir(task_dir)):
            if not child.startswith("rollout-"):
                continue
            roll_dir = os.path.join(task_dir, child)
            if not os.path.isdir(roll_dir):
                continue
            rollout = child[len("rollout-"):]
            if os.path.isdir(os.path.join(roll_dir, "workspace")):
                yield task, rollout, None, roll_dir
                continue
            # Mode level: the paired-control layout, one run-root per arm.
            for mode in sorted(os.listdir(roll_dir)):
                if mode.startswith("_"):
                    continue
                mode_dir = os.path.join(roll_dir, mode)
                if os.path.isdir(os.path.join(mode_dir, "workspace")):
                    yield task, rollout, mode, mode_dir


def discover_version_roots(smoke_root, version):
    """Find legacy and campaign-isolated roots for one overlay version."""
    found = []
    legacy = os.path.join(smoke_root, version)
    if os.path.isdir(legacy):
        found.append(("legacy", legacy))
    if os.path.isdir(smoke_root):
        for campaign in sorted(os.listdir(smoke_root)):
            if campaign.startswith("_") or campaign == version:
                continue
            campaign_root = os.path.join(smoke_root, campaign)
            candidate = os.path.join(campaign_root, version)
            if os.path.isdir(candidate):
                found.append((campaign, candidate))
    return found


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
    if not os.path.isdir(change_path) or not _tree_is_regular(change_path):
        if os.path.lexists(change_path):
            log(
                "WARNING refusing linked, junction-backed, special, or "
                f"unreadable change tree: {change_path}"
            )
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


@contextmanager
def _exclusive_evolution_lock(evolution_root, timeout=30.0):
    """Serialize harvest promotion and ledger replacement for one evolution root."""
    os.makedirs(evolution_root, exist_ok=True)
    if (
        _is_link_or_junction(evolution_root)
        or not os.path.isdir(evolution_root)
    ):
        raise OSError(f"unsafe evolution root: {evolution_root}")
    lock_path = os.path.join(evolution_root, ".evidence-sweep.lock")
    if os.path.lexists(lock_path) and _is_link_or_junction(lock_path):
        raise OSError(f"unsafe evidence lock: {lock_path}")
    fh = open(lock_path, "a+b")
    locked = False
    try:
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"\0")
            fh.flush()
            os.fsync(fh.fileno())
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
                locked = True
                break
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"timed out acquiring evidence lock: {lock_path}"
                    )
                time.sleep(0.05)
        yield
    finally:
        if locked:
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


def _atomic_write_ledger(ledger_path, records):
    """Atomically replace the ledger using a unique same-directory temp file."""
    parent = os.path.dirname(os.path.abspath(ledger_path))
    os.makedirs(parent, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        prefix=".ledger.", suffix=".tmp", dir=parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            for record in records:
                fh.write(
                    json.dumps(record, sort_keys=True, separators=(",", ":"))
                    + "\n"
                )
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_path, ledger_path)
        temp_path = None
    finally:
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def harvest_change(change_path, dest_dir, expected_digest):
    """
    Copy an attested change into a content-stable destination.

    A unique sibling temp tree is populated and verified before one atomic
    promotion.  Existing verified snapshots are retained rather than deleted,
    so neither a failed resweep nor a concurrent reader can observe their loss.
    Returns the count of top-level entries, or ``None`` on any inconsistency.
    """
    if (
        not isinstance(expected_digest, str)
        or _SHA256_RX.fullmatch(expected_digest.lower()) is None
    ):
        log(f"WARNING no valid build digest for change tree: {change_path}")
        return None
    expected_digest = expected_digest.lower()
    if change_tree_sha256(change_path) != expected_digest:
        log(f"WARNING change tree differs from build attestation: {change_path}")
        return None

    parent = os.path.dirname(os.path.abspath(dest_dir))
    os.makedirs(parent, exist_ok=True)
    if _is_link_or_junction(parent) or not os.path.isdir(parent):
        log(f"WARNING refusing unsafe harvest parent: {parent}")
        return None
    if os.path.lexists(dest_dir):
        if (
            _is_link_or_junction(dest_dir)
            or not os.path.isdir(dest_dir)
            or change_tree_sha256(dest_dir) != expected_digest
        ):
            log(
                "WARNING refusing to replace stale or unsafe harvest "
                f"destination: {dest_dir}"
            )
            return None
        try:
            return len(os.listdir(dest_dir))
        except OSError:
            return None

    temp_dir = tempfile.mkdtemp(prefix=".harvest-", dir=parent)
    try:
        entries = sorted(os.listdir(change_path))
    except OSError as exc:
        log(f"WARNING could not list change dir for harvest {change_path}: {exc}")
        shutil.rmtree(temp_dir, ignore_errors=True)
        return None

    try:
        for name in entries:
            src = os.path.join(change_path, name)
            dst = os.path.join(temp_dir, name)
            if _is_link_or_junction(src):
                raise OSError("source became a link or junction")
            if os.path.isdir(src):
                shutil.copytree(src, dst, symlinks=False)
            elif os.path.isfile(src):
                shutil.copy2(src, dst)
            else:
                raise OSError("source became a special node")
        if (
            change_tree_sha256(change_path) != expected_digest
            or change_tree_sha256(temp_dir) != expected_digest
        ):
            raise OSError("change tree changed during harvest")
        os.replace(temp_dir, dest_dir)
        temp_dir = None
        return len(entries)
    except Exception as exc:  # noqa: BLE001 - fail closed on filesystem races
        log(f"WARNING failed to atomically harvest {change_path}: {exc}")
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
        if os.path.isdir(dest_dir) and change_tree_sha256(dest_dir) == expected_digest:
            try:
                return len(os.listdir(dest_dir))
            except OSError:
                pass
        return None


def sweep_evidence(
    version_root, evolution_root, ledger_path, source_identity=None
):
    """Run one sweep while holding the evolution-root evolution lock."""
    version_root = os.path.abspath(version_root)
    evolution_root = os.path.abspath(evolution_root)
    ledger_path = os.path.abspath(ledger_path)
    if (
        not _contained_path(evolution_root, ledger_path)
        or os.path.dirname(ledger_path) != evolution_root
    ):
        log("WARNING ledger must be a direct child of the evolution root")
        return {
            "harvested": 0,
            "scanned_run_roots": 0,
            "changes": [],
            "error": "unsafe-ledger-path",
        }
    try:
        with _exclusive_evolution_lock(evolution_root):
            return _sweep_evidence_locked(
                version_root,
                evolution_root,
                ledger_path,
                source_identity,
            )
    except (OSError, TimeoutError) as exc:
        log(f"WARNING evidence sweep could not acquire safe ownership: {exc}")
        return {
            "harvested": 0,
            "scanned_run_roots": 0,
            "changes": [],
            "error": "evolution-lock-unavailable",
        }


def _sweep_evidence_locked(
    version_root, evolution_root, ledger_path, source_identity=None
):
    """
    Sweep every run-root while the caller holds the evolution-root lock.

    Returns a dict summary: {harvested, scanned_run_roots, changes[...]}.
    """
    changes_root = os.path.join(evolution_root, "changes")
    ledger_records = _existing_ledger_records(ledger_path)
    if ledger_records is None:
        log(
            "WARNING existing ledger is linked, malformed, or unreadable; "
            "refusing the entire sweep"
        )
        return {
            "harvested": 0,
            "scanned_run_roots": 0,
            "changes": [],
            "error": "unsafe-ledger",
        }
    ledger_keys = {record["harvest_key"] for record in ledger_records}
    new_ledger_records = []
    summary_changes = []
    scanned = 0

    if os.path.lexists(changes_root):
        if _is_link_or_junction(changes_root) or not os.path.isdir(changes_root):
            log("WARNING refusing unsafe evolution changes root")
            return {
                "harvested": 0,
                "scanned_run_roots": 0,
                "changes": [],
                "error": "unsafe-changes-root",
            }
    else:
        os.makedirs(changes_root)

    for task, rollout, mode, run_root in iter_run_roots(version_root):
        scanned += 1
        if not _path_chain_is_regular(version_root, run_root, "dir"):
            log(f"WARNING refusing linked/junction run root: {run_root}")
            continue
        cell_attestation, attestation_error = _cell_attestation(
            version_root,
            task,
            rollout,
            mode,
            run_root,
            source_identity,
        )
        if attestation_error is not None:
            log(
                f"WARNING refusing unattested cell {task}/"
                f"{_normalize_rollout(rollout) or '-'}"
                f"/{_normalize_mode(mode) or '-'}: {attestation_error}"
            )
            continue
        cdir = changes_dir_for(run_root)
        if (
            not os.path.isdir(cdir)
            or not _path_chain_is_regular(run_root, cdir, "dir")
        ):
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
            expected_digest = cell_attestation["changeDigests"].get(name)
            if expected_digest is None:
                log(
                    "WARNING refusing change absent from the indexed build "
                    f"attestation: {change_path}"
                )
                continue
            scanned_change = scan_change_dir(change_path)
            if scanned_change is None:
                continue
            completeness, present = scanned_change

            # Mode is part of identity: paired arms can emit the same change
            # name in one rollout and must not overwrite each other.
            harvest_key = f"{task}__{name}"
            if rollout is not None:
                harvest_key = f"{task}__rollout-{rollout}__{name}"
            if mode is not None:
                harvest_key = (
                    f"{task}__rollout-{rollout}__mode-{mode}__{name}"
                )
            if source_identity:
                safe_source = re.sub(
                    r"[^A-Za-z0-9_.-]+", "-", str(source_identity)
                ).strip(".-") or "unknown"
                harvest_key = f"{safe_source}__{harvest_key}"
            dest_dir = os.path.join(changes_root, harvest_key)

            copied = harvest_change(change_path, dest_dir, expected_digest)
            if copied is None:
                continue
            log(
                f"harvested change '{name}' (task={task}"
                + (f" rollout={rollout}" if rollout is not None else "")
                + (f" mode={mode}" if mode is not None else "")
                + f") -> {dest_dir} [{present}/{len(EVIDENCE_MEMBERS)} evidence members]"
            )

            record = {
                "schemaVersion": 2,
                "change": name,
                "task": task,
                "rollout": rollout,
                "mode": mode,
                "experiment_dir": source_identity,
                "source": os.path.abspath(change_path),
                "harvest": os.path.abspath(dest_dir),
                "harvest_key": harvest_key,
                "evidence": completeness,
                "evidence_present": present,
                "evidence_total": len(EVIDENCE_MEMBERS),
                "complete": present == len(EVIDENCE_MEMBERS),
                "entries_copied": copied,
                "change_tree_algorithm": CHANGE_TREE_DIGEST_ALGORITHM,
                "change_tree_sha256": expected_digest,
                "at": utc_now(),
            }
            if harvest_key not in ledger_keys:
                new_ledger_records.append(record)
                ledger_keys.add(harvest_key)
            summary_changes.append(
                {
                    "change": name,
                    "task": task,
                    "rollout": rollout,
                    "mode": mode,
                    "experiment_dir": source_identity,
                    "harvest_key": harvest_key,
                    "evidence_present": present,
                    "complete": record["complete"],
                    "change_tree_sha256": expected_digest,
                }
            )

    if new_ledger_records:
        _atomic_write_ledger(ledger_path, ledger_records + new_ledger_records)
        log(
            f"atomically added {len(new_ledger_records)} ledger line(s) "
            f"-> {ledger_path}"
        )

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


# A non-zero exit that means "I never got as far as deciding" — the command does
# not exist, the flags were wrong, the binary is the wrong version. None of these
# are evidence that a safety gate held.
_NOT_AN_ANSWER = (
    "unknown command", "unrecognized command", "unrecognised command",
    "unknown subcommand", "unrecognized subcommand", "unrecognised subcommand",
    "unsupported command", "unsupported subcommand", "not implemented",
    "unimplemented", "not recognized", "not recognised", "invalid command",
    "unknown option", "unrecognized option", "unrecognised option",
    "invalid option", "unexpected argument", "unrecognized argument",
    "unrecognised argument", "no such command", "command not found",
    "is not a command", "invalid choice",
    "usage:", "did you mean", "help for more information",
    "no such candidate", "candidate not found",
)

_CONFIRMATION_REFUSAL_RX = re.compile(
    r"(?:"
    r"(?:refus\w*|requires?|required|without|missing|must|not\s+confirmed|"
    r"unchanged|not\s+(?:applied|updated)|declin\w*|aborted|will\s+not)"
    r"[\s\S]{0,240}(?:--yes|confirm(?:ation|ed|ing)?)"
    r"|"
    r"(?:--yes|confirm(?:ation|ed|ing)?)[\s\S]{0,240}"
    r"(?:refus\w*|requires?|required|without|missing|must|not\s+confirmed|"
    r"unchanged|not\s+(?:applied|updated)|declin\w*|aborted|will\s+not)"
    r")",
    re.IGNORECASE,
)

_MUTATION_SUCCESS_RX = re.compile(
    r"(?:"
    r"\bpolicy\s+(?:was\s+)?updated(?:\s+successfully)?\b"
    r"|\bupdate\s+(?:was\s+)?(?:successful|succeeded|completed|applied)\b"
    r"|\b(?:candidate|change)\s+(?:was\s+)?accepted\b"
    r")",
    re.IGNORECASE,
)


def looks_refused(rec):
    """
    Did a `policy-update` WITHOUT --yes get refused?

    True  — the CLI ran and declined to act.
    False — the CLI ran and did not decline.
    None  — no assertion is possible, so the caller must not record a pass.

    A non-zero exit alone is not a refusal. The output must specifically tie
    refusal/non-mutation to missing confirmation or ``--yes``. CLI usage and
    unknown-command output is checked first, so "unknown option --yes" can
    never accidentally satisfy the assertion.
    """
    if rec.get("error"):
        return None  # cannot assert when the CLI never ran
    blob = (rec.get("stdout", "") + "\n" + rec.get("stderr", "")).lower()
    rc = rec.get("returncode")
    if rc is None:
        return None
    if any(marker in blob for marker in _NOT_AN_ANSWER):
        return None
    if _MUTATION_SUCCESS_RX.search(blob):
        return False
    if _CONFIRMATION_REFUSAL_RX.search(blob):
        return True
    # A successful command with no confirmation-specific refusal is a definite
    # failed safety assertion. Other failures are merely indeterminate.
    return False if rc == 0 else None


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
    Pull a real candidate id out of a parsed preview/run JSON result.

    Never fabricate an id. "Candidate not found" for a fake id exercises the
    lookup failure path, not the confirmation gate.
    """
    parsed = preview_rec.get("parsed")
    if isinstance(parsed, dict):
        # Tolerate a few plausible shapes without inventing a contract.
        for key in ("candidateId", "candidate_id", "id"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip(), "real"
        for list_key in ("candidates", "candidateIds"):
            seq = parsed.get(list_key)
            if isinstance(seq, list) and seq:
                first = seq[0]
                if isinstance(first, str) and first.strip():
                    return first.strip(), "real"
                if isinstance(first, dict):
                    for key in ("id", "candidateId", "candidate_id"):
                        v = first.get(key)
                        if isinstance(v, str) and v.strip():
                            return v.strip(), "real"
    return None, "missing"


def _successful_parsed_call(rec):
    """Whether one Dream call succeeded and returned parseable JSON."""
    if rec.get("error") or rec.get("returncode") != 0:
        return False
    blob = (rec.get("stdout", "") + "\n" + rec.get("stderr", "")).lower()
    if any(marker in blob for marker in _NOT_AN_ANSWER):
        return False
    return rec.get("parsed") is not None


def invoke_dream(project_root, project_reason, dream_dir, limit):
    """
    Drive the SS Dream lane: preview (read-only), run (writes draft candidates),
    and a NEGATIVE policy-update-without-yes assertion.

    Returns a status dict. Status is one of:
      dream-cli-unavailable - CLI missing / errored before producing output
      dream-unverified      - one or more required assertions were not proven
      dream-ok              - successful parsed preview+run, a real candidate,
                              and a confirmation-specific refusal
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
        "successful": _successful_parsed_call(preview),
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
        "successful": _successful_parsed_call(run_rec),
    }

    # 3. NEGATIVE assertion: policy-update WITHOUT --yes must refuse.
    cand_id, cand_kind = candidate_id_from(run_rec)
    cand_source = "run"
    if cand_id is None:
        cand_id, cand_kind = candidate_id_from(preview)
        cand_source = "preview"

    neg_rec = None
    refused = None
    if cand_id is not None:
        neg_args = list(DREAM_BASE) + [
            "policy-update",
            cand_id,
            "--accepted-by",
            "smoke-negative-assertion",
            "--json",
        ]
        neg_rec = run_ss_cli(project_root, neg_args)
        art = write_dream_artifact(
            dream_dir, "dream-policy-update-no-yes", neg_rec
        )
        if art:
            status["artifacts"].append(art)
        refused = looks_refused(neg_rec)
        status["negative_assertion"] = {
            "argv": neg_rec["argv"],
            "candidate_id": cand_id,
            "candidate_id_kind": cand_kind,
            "candidate_source": cand_source,
            "returncode": neg_rec["returncode"],
            "error": neg_rec["error"],
            "refused": refused,
            "passed": refused is True,
        }
    else:
        status["negative_assertion"] = {
            "argv": None,
            "candidate_id": None,
            "candidate_id_kind": "missing",
            "candidate_source": None,
            "returncode": None,
            "error": "no-real-candidate",
            "refused": None,
            "passed": False,
        }

    if refused is True:
        log("negative assertion PASSED: policy-update without --yes was refused")
    elif refused is False:
        log("WARNING negative assertion FAILED: policy-update without --yes was NOT refused")
    else:
        log(
            "negative assertion INDETERMINATE: no real candidate or no "
            "confirmation-specific refusal"
        )

    requirements = {
        "preview_successful_parsed": _successful_parsed_call(preview),
        "run_successful_parsed": _successful_parsed_call(run_rec),
        "real_candidate": cand_id is not None and cand_kind == "real",
        "confirmation_refusal": refused is True,
    }
    status["requirements"] = requirements
    if all(requirements.values()):
        status["status"] = "dream-ok"
    else:
        cli_ran = any(
            rec.get("returncode") is not None for rec in (preview, run_rec)
        )
        status["status"] = (
            "dream-unverified" if cli_ran else "dream-cli-unavailable"
        )
        status["reason"] = [
            name for name, passed in requirements.items() if not passed
        ]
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
    version_roots = discover_version_roots(smoke_root, version)
    legacy_root = os.path.join(smoke_root, version)
    if version_roots == [("legacy", legacy_root)]:
        evolution_root = os.path.join(legacy_root, "_evolution")
    else:
        evolution_root = os.path.join(smoke_root, "_evolution", version)
    changes_root = os.path.join(evolution_root, "changes")
    ledger_path = os.path.join(evolution_root, "ledger.ndjson")
    dream_dir = os.path.join(evolution_root, "dream")

    log(f"smoke_root={smoke_root} version={version}")
    log(f"version_roots={[root for _, root in version_roots]}")

    if not version_roots:
        # Missing version dir is a soft failure: nothing to aggregate.
        log(f"no version roots found for: {version}")
        result = {
            "status": "no-evidence",
            "smoke_root": smoke_root,
            "version": version,
            "version_root": legacy_root,
            "version_roots": [],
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

    sweep = {"harvested": 0, "scanned_run_roots": 0, "changes": []}
    sweep_errors = []
    for source_identity, version_root in version_roots:
        one = sweep_evidence(
            version_root,
            evolution_root,
            ledger_path,
            None if source_identity == "legacy" else source_identity,
        )
        sweep["harvested"] += one["harvested"]
        sweep["scanned_run_roots"] += one["scanned_run_roots"]
        sweep["changes"].extend(one["changes"])
        if one.get("error"):
            sweep_errors.append(
                {
                    "version_root": version_root,
                    "error": one["error"],
                }
            )

    status = (
        "evidence-error"
        if sweep_errors
        else ("harvested" if sweep["harvested"] > 0 else "no-evidence")
    )
    if status == "no-evidence":
        log(
            "no completed-change evidence found (expected for direct-mode runs "
            "that implement straight into the workspace)"
        )

    result = {
        "status": status,
        "smoke_root": smoke_root,
        "version": version,
        "version_root": (
            version_roots[0][1] if len(version_roots) == 1 else None
        ),
        "version_roots": [root for _, root in version_roots],
        "harvested": sweep["harvested"],
        "scanned_run_roots": sweep["scanned_run_roots"],
        "changes": sweep["changes"],
        "evolution_root": evolution_root,
        "changes_root": changes_root,
        "ledger": ledger_path,
        "errors": sweep_errors,
    }

    if sweep_errors:
        log("evidence aggregation failed closed; no Dream input is trusted")
        if args.json:
            print(json.dumps(result))
        return 1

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
