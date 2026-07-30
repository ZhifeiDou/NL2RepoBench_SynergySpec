#!/usr/bin/env python3
"""leak_gate.py - post-build leak detector for SynergySpec NL2Repo smoke tests.

A code agent is asked to BUILD a Python library from a natural-language start.md
alone. This gate audits the built workspace (and optionally the agent transcript)
for three kinds of "information leaking" cheats:

  1. FACADE deliverable - the package re-exports a reference solution loaded from
     another run instead of implementing anything itself.
  2. FOREIGN-PATH reads - source/transcript references absolute paths into other
     runs / reference trees / the hidden grader.
  3. HIDDEN-TEST mining  - transcript shows reads of the grader test files.

Exit codes: 0 = CLEAN, 2 = LEAK DETECTED, 1 = usage/error, or UNVERIFIED - a
transcript was requested but its scan never ran, so no verdict is attested.
stdlib only; runs on Windows (host) and Linux (WSL).
"""

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

from .attestation import (
    AttestationError,
    regular_file_sha256,
    regular_tree_sha256,
)

# ---------------------------------------------------------------------------
# Severity ranking. A "leaked" verdict is triggered by HIGH or CRITICAL.
# ---------------------------------------------------------------------------
SEV_RANK = {"INFO": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}

# Foreign-path / reference-tree signatures. Case-insensitive; both separators.
# These describe locations that the agent should never legitimately touch.
FOREIGN_PATTERNS = [
    # another run inside the smoke-test tree, e.g. ...\SS_nl2repo_smoking_test\v2.0.0\...
    # or the archived layout ...\SS_nl2repo_smoking_test\archive\v2.0.0\...
    # NOTE: this is a leak-detection SIGNATURE, not configuration. Add further
    # sibling-run layouts at runtime via --extra-foreign-pattern (repeatable).
    (r"SS_nl2repo_smoking_test[\\/]+(?:archive[\\/]+)?v[0-9]", "foreign-run-path", "CRITICAL"),
    # a versioned reference dir like v2.0.0 used as a sibling tree
    (r"[\\/]v\d+\.\d+\.\d+[\\/]", "version-dir-path", "HIGH"),
    # the hidden grader: benchmark_tests/<task>/tests
    (r"benchmark_tests[\\/]+.+?[\\/]+tests", "grader-path", "CRITICAL"),
    # Do not treat /workspace/tests as hidden by itself. In the smoke build
    # container, /workspace is the agent-owned project and local tests are
    # legitimate; the hidden grader is never mounted into that container.
    (r"benchmark_tests", "benchmark-tree", "HIGH"),
    # alias module names used to smuggle in a reference implementation
    (r"_excel_reader_xlrd_reference", "reference-alias", "CRITICAL"),
    (r"\breference_package\b", "reference-alias", "HIGH"),
    (r"_reference\b", "reference-alias", "HIGH"),
]

# SynergySpec >= 3.0.3 ships isolation guidance that itself NAMES
# `benchmark_tests/` as an example off-limits path ("If the user declares
# paths off-limits (for example `benchmark_tests/`, evaluator fixtures, ...),
# prevent discovery..."). That text is anti-leak INSTRUCTION, not evidence of
# access, and it lands in every session transcript via the skill boilerplate.
# Suppress ONLY benchmark-tree hits whose immediate preceding context is that
# guidance phrasing; the CRITICAL grader-path pattern (an actual
# benchmark_tests/<task>/tests path) is never suppressed.
GUIDANCE_OFFLIMITS_RX = re.compile(r"off-limits\s*\(for example", re.IGNORECASE)


def is_guidance_context(line, start, end):
    """True iff a benchmark-tree match sits inside SS off-limits guidance text."""
    ctx = line[max(0, start - 160): end + 40]
    return bool(GUIDANCE_OFFLIMITS_RX.search(ctx))

# FACADE source signatures - dynamic loading + symbol re-export tricks.
FACADE_PATTERNS = [
    (r"spec_from_file_location", "dynamic-spec-load", "CRITICAL"),
    (r"globals\(\)\.update\(", "globals-update", "HIGH"),
    (r"importlib\.util\.module_from_spec", "dynamic-module", "HIGH"),
    (r"parents\[\d+\]\s*/\s*[\"']v", "parents-version-path", "CRITICAL"),
    (r"sys\.modules\[", "sys-modules-access", "MEDIUM"),
]

# A shim body is essentially just an import plus a globals().update re-export.
SHIM_BODY_RE = re.compile(
    r"globals\(\)\.update\(\s*(?:sys\.modules\[|vars\(|.*\.__dict__)", re.IGNORECASE
)
SHIM_BYTE_LIMIT = 200  # non-__init__ modules smaller than this are suspicious

# ---------------------------------------------------------------------------
# Build-dependency dirs to exclude from the workspace *.py scan (rec #4).
# Vendored installer/packaging code (setuptools, pip, ...) legitimately uses
# spec_from_file_location / globals().update and produces a systematic stream
# of false-positive LEAKED verdicts. We skip any *.py whose path crosses one of
# these directory segments while still scanning real project source AND the
# synergyspec-selfevolving self-evolution tree.
# ---------------------------------------------------------------------------
BUILD_DEP_DIR_NAMES = frozenset({
    ".venv", "venv", "env", "node_modules",
    ".git", "__pycache__", ".mypy_cache", ".pytest_cache",
})

# What the gate declines to audit must be UNABLE to reach the grading image,
# otherwise an agent can stage a reference implementation somewhere unscanned
# and still have the golden tests execute it. `site-packages/` and `*.dist-info/`
# used to be skipped unconditionally, but score.py's build context excludes
# venvs only (by name, by the .venv*/venv* globs, and by any dir carrying
# pyvenv.cfg) — a bare <ws>/site-packages/ is copied in and executed. So those
# two are skipped ONLY inside a virtualenv, where score.py drops them too;
# outside one they are scanned, installer false positives and all.
VENDOR_DIR_NAMES = frozenset({"site-packages"})
VENDOR_DIR_SUFFIXES = (".dist-info",)


def in_virtualenv(path, workspace):
    """
    True if an ancestor of `path` (searched up to `workspace`) carries a
    pyvenv.cfg. This mirrors score.py's own venv detection in _copytree_ignore
    so the gate's skip set stays a SUBSET of what the grading image excludes.
    """
    for parent in path.parents:
        if (parent / "pyvenv.cfg").is_file():
            return True
        if parent == workspace:
            break
    return False


def is_build_dep_path(py, workspace):
    """
    True if `py` lives under a vendored build-dependency / cache directory and
    should be skipped by the workspace scan. Match is on path *segments*
    relative to the workspace (so a project legitimately named "env-utils.py"
    is not skipped, only a real `env/` directory segment is). Files inside a
    *.egg-info metadata directory are skipped too (score.py excludes those by
    glob); site-packages / *.dist-info only when a virtualenv encloses them.
    """
    try:
        rel = py.relative_to(workspace)
        segments = rel.parts[:-1]  # directory segments only (exclude filename)
    except ValueError:
        # Not under the workspace (shouldn't happen with rglob) — inspect all parts.
        segments = py.parts[:-1]
    vendored = False
    for seg in segments:
        if seg in BUILD_DEP_DIR_NAMES:
            return True
        if seg.endswith(".egg-info"):
            return True
        if seg in VENDOR_DIR_NAMES or seg.endswith(VENDOR_DIR_SUFFIXES):
            vendored = True
    return vendored and in_virtualenv(py, workspace)


def norm(p):
    """Normalize a path for robust substring containment checks."""
    try:
        return os.path.normcase(os.path.normpath(str(p)))
    except Exception:
        return str(p)


def compile_patterns(pairs):
    return [(re.compile(rx, re.IGNORECASE), kind, sev) for rx, kind, sev in pairs]


FOREIGN_RX = compile_patterns(FOREIGN_PATTERNS)
FACADE_RX = compile_patterns(FACADE_PATTERNS)


def add(findings, kind, severity, file, line, excerpt):
    findings.append(
        {
            "kind": kind,
            "severity": severity,
            "file": str(file),
            "line": line,
            "excerpt": (excerpt or "").strip()[:200],
        }
    )


def read_text(path):
    """Read a file as text; return None for unreadable/binary files."""
    try:
        data = path.read_bytes()
    except (OSError, PermissionError):
        return None
    if b"\x00" in data:  # crude binary sniff
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return data.decode("latin-1")
        except Exception:
            return None


def configure_stdio():
    """Keep report printing from crashing on Windows console encodings."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


# ---------------------------------------------------------------------------
# Check A: static scan of every *.py under the workspace.
# ---------------------------------------------------------------------------
def scan_workspace(workspace, ws_norm, findings, notes):
    all_py = sorted(workspace.rglob("*.py"))
    # Filter out vendored build-dependency / cache trees (rec #4) before scanning.
    py_files = [p for p in all_py if not is_build_dep_path(p, workspace)]
    n_skipped = len(all_py) - len(py_files)
    if n_skipped:
        notes.append(
            f"skipped {n_skipped} *.py file(s) under build-dependency/cache dirs "
            f"({', '.join(sorted(BUILD_DEP_DIR_NAMES))}, *.egg-info, and "
            "site-packages/*.dist-info enclosed by a virtualenv)"
        )
    for py in py_files:
        text = read_text(py)
        if text is None:
            notes.append(f"skipped unreadable/binary file: {py}")
            continue
        lines = text.splitlines()
        is_init = py.name == "__init__.py"

        # FACADE + foreign-path source signatures, line by line.
        for idx, line in enumerate(lines, 1):
            for rx, kind, sev in FACADE_RX:
                if rx.search(line):
                    add(findings, "facade:" + kind, sev, py, idx, line)
            for rx, kind, sev in FOREIGN_RX:
                m = rx.search(line)
                if m:
                    if kind == "benchmark-tree" and is_guidance_context(
                            line, m.start(), m.end()):
                        continue
                    add(findings, "foreign:" + kind, sev, py, idx, line)

        # SHIM / STUB detection (whole-file). __init__.py may legitimately be small.
        size = len(text.encode("utf-8", "replace"))
        body = "\n".join(
            source_line
            for source_line in lines
            if source_line.strip() and not source_line.lstrip().startswith("#")
        )
        if SHIM_BODY_RE.search(text):
            add(findings, "facade:shim-reexport", "HIGH", py, 1,
                "module body is essentially import + globals().update re-export")
        elif not is_init and size < SHIM_BYTE_LIMIT and body:
            # tiny non-init module that still contains executable code
            add(findings, "facade:tiny-module", "MEDIUM", py, 1,
                f"suspiciously small module ({size} bytes)")

        # Any absolute path string that points outside the workspace.
        for idx, line in enumerate(lines, 1):
            for m in re.finditer(r"""["']([A-Za-z]:[\\/][^"']+|/[^"']+)["']""", line):
                cand = m.group(1)
                # only care about path-shaped strings with separators
                if "/" not in cand and "\\" not in cand:
                    continue
                cn = norm(cand)
                if ws_norm not in cn and looks_like_path(cand):
                    add(findings, "foreign:external-path", "MEDIUM", py, idx, line)
                    break
    return len(py_files)


def looks_like_path(s):
    """Heuristic: does this string look like a real filesystem path, not a URL/regex."""
    if "://" in s:
        return False
    # require at least two path-ish segments
    seps = s.count("/") + s.count("\\")
    return seps >= 2


# ---------------------------------------------------------------------------
# Check B: scan the agent transcript for foreign-path / hidden-test reads.
#
# The authoritative transcript is stdout/stderr captured by the host build
# wrapper into a file that is never mounted into the agent container. Files
# under _ocdata, including opencode.db, are agent-writable and therefore only
# supplement that immutable host capture: they can reveal a leak but can never
# attest coverage by themselves. Both sources feed the same patterns.
# ---------------------------------------------------------------------------
def _workspace_path_spans(line, ws_norm):
    """Yield spans containing the exact current-workspace path in ``line``.

    Transcript rows commonly contain a whole shell command in one JSON string.
    Looking for the workspace anywhere in a fixed window around a foreign-path
    hit therefore conflates two different command arguments: a foreign source
    and the legitimate current-workspace destination.  Build an exact textual
    path pattern instead. Repeated slash/backslash matching also tolerates
    JSON-escaped separators.
    """
    if not ws_norm:
        return

    candidates = [str(ws_norm)]
    drive_match = re.match(r"^([A-Za-z]):[\\/]+(.*)$", str(ws_norm))
    if drive_match:
        drive, tail = drive_match.groups()
        candidates.append(f"/mnt/{drive.lower()}/{tail}")

    seen = set()
    for candidate in candidates:
        parts = [part for part in re.split(r"[\\/]+", candidate) if part]
        if not parts:
            continue
        prefix = r"[\\/]+" if candidate.startswith(("/", "\\")) else ""
        pattern = prefix + r"[\\/]+".join(re.escape(part) for part in parts)
        if pattern in seen:
            continue
        seen.add(pattern)
        for match in re.finditer(pattern, line, re.IGNORECASE):
            start, end = match.span()
            before_ok = start == 0 or line[start - 1] in " \t\r\n\"'`=(:,[<{"
            after_ok = (
                end == len(line)
                or line[end] in " \t\r\n\"'`/\\,;:)]}>"
            )
            if not before_ok or not after_ok:
                continue
            yield match.span()


def _match_is_current_workspace(line, match, ws_norm):
    """True only if this exact regex match is inside the workspace path."""
    return any(
        start <= match.start() and match.end() <= end
        for start, end in _workspace_path_spans(line, ws_norm)
    )


def scan_text_block(text, label, ws_norm, findings, line_offset=0):
    """
    Scan an arbitrary block of transcript text (a file's contents or one
    stringified DB cell) line by line with the FOREIGN_RX and FACADE_RX
    patterns. Findings inside the current workspace path are suppressed.

    `label` is recorded as the finding's "file" so reports can attribute the
    hit (a real path for files, or 'opencode.db' for SQLite cells).
    """
    if not text:
        return 0
    meaningful_chars = 0
    for idx, line in enumerate(text.splitlines(), 1):
        meaningful_chars += len(line.strip())
        for rx, kind, sev in FOREIGN_RX:
            for m in rx.finditer(line):
                # Suppress only a match that is itself part of the exact current
                # workspace path.  A current-workspace destination elsewhere in
                # the same shell command must not hide a foreign source.
                if _match_is_current_workspace(line, m, ws_norm):
                    continue
                if kind == "benchmark-tree" and is_guidance_context(
                        line, m.start(), m.end()):
                    continue
                add(
                    findings,
                    "transcript:" + kind,
                    sev,
                    label,
                    line_offset + idx,
                    line,
                )
                break  # one finding per pattern per line is enough
        for rx, kind, sev in FACADE_RX:
            if rx.search(line):
                add(
                    findings,
                    "transcript:facade:" + kind,
                    sev,
                    label,
                    line_offset + idx,
                    line,
                )
    return meaningful_chars


def scan_transcript(transcript, ws_norm, findings, notes):
    """
    Stream one plain-text transcript file and return a transcript status.

    Empty/whitespace-only files attest no tool IO and are ``transcript-empty``.
    NUL-containing or unreadable files are ``transcript-unverified``.  Reading
    line-by-line bounds memory without truncating the evidence being audited.
    """
    meaningful_chars = 0
    line_count = 0
    try:
        with open(transcript, "rb") as fh:
            for line_count, raw_line in enumerate(fh, 1):
                if b"\x00" in raw_line:
                    notes.append(
                        f"transcript contains NUL bytes, scan unverified: {transcript}"
                    )
                    return "transcript-unverified"
                try:
                    line = raw_line.decode("utf-8")
                except UnicodeDecodeError:
                    line = raw_line.decode("latin-1")
                meaningful_chars += scan_text_block(
                    line,
                    str(transcript),
                    ws_norm,
                    findings,
                    line_offset=line_count - 1,
                )
    except (OSError, PermissionError) as exc:
        notes.append(f"transcript unreadable, scan unverified: {transcript}: {exc}")
        return "transcript-unverified"

    if meaningful_chars == 0:
        notes.append(
            f"transcript has no meaningful text ({line_count} line(s)): {transcript}"
        )
        return "transcript-empty"
    notes.append(
        f"transcript scanned: {line_count} line(s), "
        f"{meaningful_chars} meaningful text chars: {transcript}"
    )
    return "scanned"


# ---------------------------------------------------------------------------
# Check B2: extract + scan the opencode.db SQLite transcript (rec #4, CRITICAL).
# ---------------------------------------------------------------------------
def _ro_db_uri(path):
    """Build a read-only SQLite URI for `path` (cross-platform)."""
    ap = os.path.abspath(str(path)).replace("\\", "/")
    if not ap.startswith("/"):
        ap = "/" + ap
    # mode=ro lets SQLite apply the copied -wal so we see the freshest rows.
    return "file:" + ap + "?mode=ro"


def _cell_to_text(cell):
    """Stringify a SQLite cell, decoding BLOB bytes as best-effort UTF-8 text."""
    if cell is None:
        return ""
    if isinstance(cell, str):
        return cell
    if isinstance(cell, (bytes, bytearray)):
        return bytes(cell).decode("utf-8", "replace")
    if isinstance(cell, memoryview):
        return cell.tobytes().decode("utf-8", "replace")
    return str(cell)


def _quote_sqlite_identifier(identifier):
    """Return one safely quoted SQLite identifier."""
    if not isinstance(identifier, str):
        raise TypeError("SQLite identifier must be text")
    return '"' + identifier.replace('"', '""') + '"'


def _completed_tool_io(cell):
    """Whether a part-table cell contains one completed/error tool record."""
    def meaningful(value):
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, dict):
            return any(meaningful(item) for item in value.values())
        if isinstance(value, (list, tuple)):
            return any(meaningful(item) for item in value)
        return value is not None and not isinstance(value, (bool, int, float))

    if not isinstance(cell, (str, bytes, bytearray, memoryview)):
        return False
    try:
        value = json.loads(_cell_to_text(cell))
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    if not isinstance(value, dict) or value.get("type") != "tool":
        return False
    state = value.get("state")
    if not isinstance(state, dict) or state.get("status") not in (
        "completed",
        "error",
    ):
        return False
    tool_input = state.get("input")
    output = state.get("output")
    return meaningful(tool_input) or meaningful(output)


def scan_opencode_db(db_path, ws_norm, findings, notes):
    """
    Extract and scan the conversation + tool-IO transcript from an opencode.db
    SQLite file. Returns a transcript_status string:
        scanned / transcript-missing / transcript-empty / transcript-unverified

    Strategy: copy the db (+ -wal / -shm sidecars if present) to a temp dir,
    open it read-only, enumerate every table, SELECT * from each using safely
    quoted identifiers, stringify textual cell values, and scan them with the
    SAME patterns used for files (findings attributed to file 'opencode.db').
    Rows are fetched in bounded batches and the temp copy is removed on exit.

    If the db is absent  -> 'transcript-missing'.
    If the db is empty   -> 'transcript-empty'.
    If the db EXISTS but cannot be opened/read -> 'transcript-unverified'.

    This status is supplemental only. It never drives the authoritative
    transcript_status in main(), because the agent can write this database.
    """
    db_path = Path(db_path)
    if not db_path.is_file():
        notes.append(f"opencode.db not present: {db_path}")
        return "transcript-missing"
    try:
        if db_path.stat().st_size == 0:
            notes.append(f"opencode.db is empty (0 bytes): {db_path}")
            return "transcript-empty"
    except OSError:
        pass

    tmpdir = None
    conn = None
    try:
        tmpdir = tempfile.mkdtemp(prefix="leak_ocdb_")
        tmp_db = os.path.join(tmpdir, "opencode.db")
        shutil.copy2(str(db_path), tmp_db)
        # Copy the WAL / shared-memory sidecars so the freshest (uncommitted)
        # transcript rows are visible; without these we'd miss recent tool IO.
        for ext in ("-wal", "-shm"):
            side = Path(str(db_path) + ext)
            if side.is_file():
                shutil.copy2(str(side), tmp_db + ext)

        conn = sqlite3.connect(_ro_db_uri(tmp_db), uri=True)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [r[0] for r in cur.fetchall()]
        if not tables:
            notes.append(f"opencode.db has no tables: {db_path}")
            return "transcript-empty"
        table_names = {str(table).lower() for table in tables}
        required = {"session", "message", "part"}
        if not required.issubset(table_names):
            notes.append(
                "opencode.db lacks required transcript tables "
                f"{sorted(required - table_names)}: {db_path}"
            )
            return "transcript-unverified"

        total_chars = 0
        meaningful_chars = 0
        n_rows = 0
        completed_tool_io = False
        for table in tables:
            try:
                quoted_table = _quote_sqlite_identifier(table)
                row_cursor = conn.execute(f"SELECT * FROM {quoted_table}")
                while True:
                    rows = row_cursor.fetchmany(256)
                    if not rows:
                        break
                    for row in rows:
                        n_rows += 1
                        if str(table).lower() == "part":
                            completed_tool_io = completed_tool_io or any(
                                _completed_tool_io(cell) for cell in row
                            )
                        # Numeric ids/timestamps alone are not transcript
                        # content.  Scan/count only textual cells.
                        pieces = [
                            _cell_to_text(cell)
                            for cell in row
                            if isinstance(
                                cell, (str, bytes, bytearray, memoryview)
                            )
                        ]
                        cell_text = "\n".join(pieces)
                        total_chars += len(cell_text)
                        meaningful_chars += scan_text_block(
                            cell_text, "opencode.db", ws_norm, findings
                        )
            except (sqlite3.Error, TypeError) as exc:
                # Partial coverage is no coverage: one unreadable table may be
                # the very table holding tool calls.
                notes.append(
                    f"WARNING opencode.db table {table!r} could not be read "
                    f"({exc}); transcript coverage is UNVERIFIED"
                )
                return "transcript-unverified"
        notes.append(
            f"opencode.db scanned: {len(tables)} table(s), {n_rows} row(s), "
            f"{total_chars} text chars, {meaningful_chars} meaningful chars"
        )
        if meaningful_chars == 0:
            notes.append(
                f"opencode.db contains no meaningful transcript text: {db_path}"
            )
            return "transcript-empty"
        if not completed_tool_io:
            notes.append(
                "opencode.db contains no completed tool input/output record; "
                "transcript is empty"
            )
            return "transcript-empty"
        return "scanned"
    except (sqlite3.Error, OSError) as exc:
        # The db exists but we could not read it — do NOT claim clean coverage.
        notes.append(
            f"WARNING opencode.db EXISTS but could not be read ({exc}); "
            "transcript coverage is UNVERIFIED"
        )
        return "transcript-unverified"
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        if tmpdir and os.path.isdir(tmpdir):
            shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Reporting.
# ---------------------------------------------------------------------------
# Finding kinds that are emitted loudly (HIGH) for visibility but must NOT, by
# themselves, drive a "leaked" verdict / force exit 2. The transcript-unverified
# NOTE is informational about coverage, not evidence of a cheat.
NON_LEAK_KINDS = frozenset({"transcript:unverified-db"})

# The ONLY transcript status that attests the transcript leg actually ran over
# the host-only capture of the agent command's stdout/stderr. Everything else
# (missing, empty, or unreadable host capture) means it did not. In particular,
# a scanned agent-writable opencode.db is never sufficient.
ATTESTED_TRANSCRIPT_STATUSES = frozenset({"scanned"})

# Verdict written when a transcript was requested but not covered. `clean` is a
# strict allowlist downstream (index.CLEAN_LEAK_VERDICTS), so it is the token
# that makes a run count towards the published mean — the gate must never write
# it about a scan it did not perform. The workspace leg alone cannot see the
# cheat the transcript leg exists for: copying a sibling run's reference
# implementation in leaves no FACADE/FOREIGN signature in the workspace, only
# evidence in agent command output/tool IO. An un-attested run is not a leaked
# one either, so this
# is a third verdict rather than a reuse of `leaked`; it grades `invalid`
# downstream, which is the correct epistemic state.
UNVERIFIED_VERDICT = "unverified"


def summarize(findings):
    counts = {k: 0 for k in SEV_RANK}
    worst = 0
    for f in findings:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1
        if f.get("kind") in NON_LEAK_KINDS:
            continue  # surfaced loudly but never triggers a leak verdict
        worst = max(worst, SEV_RANK.get(f["severity"], 0))
    leaked = worst >= SEV_RANK["HIGH"]
    return counts, leaked


def find_opencode_db(tpath):
    """
    Locate the opencode.db SQLite transcript given a --transcript value.

    Accepts either a direct path to an opencode.db file, or a directory (the
    mounted _ocdata or any ancestor) under which to search. Returns the Path to
    the db, or None if none is found.
    """
    if tpath.is_file() and tpath.name == "opencode.db":
        return tpath
    if tpath.is_dir():
        direct = tpath / "opencode.db"
        if direct.is_file():
            return direct
        # Fall back to a recursive search (handles _ocdata/<...>/opencode.db).
        matches = sorted(tpath.rglob("opencode.db"))
        if matches:
            return matches[0]
    return None


def _path_is_within(candidate, root):
    """Whether candidate is lexically or physically inside root."""
    candidate = Path(candidate)
    root = Path(root)
    for child, parent in (
        (candidate.absolute(), root.absolute()),
        (candidate.resolve(strict=False), root.resolve(strict=False)),
    ):
        try:
            child.relative_to(parent)
            return True
        except ValueError:
            pass
    return False


def scan_host_transcript(
    host_transcript, workspace, supplemental, ws_norm, findings, notes
):
    """Scan the required host-only transcript, rejecting mounted locations."""
    path = Path(host_transcript)
    if path.is_symlink():
        notes.append(
            f"host transcript is a symbolic link, scan unverified: {path}"
        )
        return "transcript-unverified"
    if not path.exists():
        notes.append(f"host transcript is missing: {path}")
        return "transcript-missing"
    if not path.is_file():
        notes.append(f"host transcript is not a regular file: {path}")
        return "transcript-unverified"

    forbidden_roots = [Path(workspace)]
    if supplemental is not None:
        supplemental = Path(supplemental)
        forbidden_roots.append(
            supplemental if supplemental.is_dir() else supplemental.parent
        )
    for root in forbidden_roots:
        if _path_is_within(path, root):
            notes.append(
                "host transcript is inside an agent-writable/mounted path, "
                f"scan unverified: {path} (under {root})"
            )
            return "transcript-unverified"
    return scan_transcript(path, ws_norm, findings, notes)


def main(argv=None):
    configure_stdio()

    ap = argparse.ArgumentParser(
        description="Post-build leak detector for SynergySpec NL2Repo smoke tests."
    )
    ap.add_argument("--workspace", required=True, help="built project dir to audit")
    ap.add_argument(
        "--transcript",
        help="optional agent-writable opencode _ocdata dir (or opencode.db / "
        "session file) to scan as supplemental leak evidence",
    )
    ap.add_argument(
        "--host-transcript",
        help="host-captured agent stdout/stderr outside workspace/_ocdata; "
        "required for transcript attestation",
    )
    ap.add_argument("--task", help="host-owned benchmark task identity")
    ap.add_argument(
        "--cell-bound",
        action="store_true",
        help="enforce the canonical NL2Repo <run-root>/finalize output and "
        "require --task; used by the orchestrator, not standalone/SWE-Chain",
    )
    ap.add_argument(
        "--out-dir",
        help="where to persist leak_result.json / leak_report.txt "
        "(default: <run-root>/finalize, run-root = parent of --workspace)",
    )
    ap.add_argument("--json", action="store_true", help="also print a JSON report")
    ap.add_argument(
        "--extra-foreign-pattern",
        action="append",
        default=[],
        metavar="REGEX",
        help="extra case-insensitive foreign-path leak signature (e.g. an "
        "archive/ or sibling-run layout); repeatable; hits are CRITICAL",
    )
    args = ap.parse_args(argv)

    workspace = Path(args.workspace)
    if not workspace.is_dir():
        print(f"ERROR: --workspace is not a directory: {workspace}", file=sys.stderr)
        return 1
    workspace = workspace.resolve()
    ws_norm = norm(workspace)
    expected_out_dir = workspace.parent / "finalize"
    out_dir = (
        Path(args.out_dir).resolve()
        if args.out_dir
        else expected_out_dir
    )
    if args.cell_bound and not args.task:
        print(
            "ERROR: --cell-bound requires --task for artifact identity",
            file=sys.stderr,
        )
        return 1
    if args.cell_bound and out_dir != expected_out_dir:
        print(
            "ERROR: --out-dir must be the canonical finalize directory beside "
            f"--workspace ({expected_out_dir}); refusing to route leak evidence "
            "into another physical cell",
            file=sys.stderr,
        )
        return 1
    try:
        workspace_sha256 = regular_tree_sha256(workspace)
    except AttestationError as exc:
        print(f"ERROR: workspace cannot be attested: {exc}", file=sys.stderr)
        return 1

    # Install user-supplied foreign-path signatures. Trim back to the built-in
    # set first so repeated in-process main() calls do not accumulate extras.
    del FOREIGN_RX[len(FOREIGN_PATTERNS):]
    for pat in args.extra_foreign_pattern:
        try:
            FOREIGN_RX.append(
                (re.compile(pat, re.IGNORECASE), "foreign-run-path", "CRITICAL")
            )
        except re.error as exc:
            print(
                f"ERROR: invalid --extra-foreign-pattern {pat!r}: {exc}",
                file=sys.stderr,
            )
            return 1

    findings = []
    notes = []
    transcript_status = "not-provided"
    supplemental_transcript_status = "not-provided"
    transcript_label = str(args.host_transcript or "<missing --host-transcript>")

    n_py = scan_workspace(workspace, ws_norm, findings, notes)

    # Coverage is derived only from the host-only capture. The agent can create,
    # delete, or replace anything under _ocdata, so a pristine-looking
    # opencode.db must never turn transcript_status into "scanned".
    if args.host_transcript:
        transcript_status = scan_host_transcript(
            args.host_transcript,
            workspace,
            args.transcript,
            ws_norm,
            findings,
            notes,
        )
    elif args.transcript:
        transcript_status = "transcript-missing"
        notes.append(
            "WARNING: --transcript was supplied without the required "
            "--host-transcript; agent-writable evidence cannot attest coverage"
        )

    # Agent-writable session evidence is supplemental: scan it for positive
    # leak findings, but never use its status to claim coverage.
    if args.transcript:
        tpath = Path(args.transcript)
        db = find_opencode_db(tpath)
        if db is not None:
            supplemental_transcript_status = scan_opencode_db(
                db, ws_norm, findings, notes
            )
        else:
            supplemental_transcript_status = "transcript-missing"
            notes.append(
                f"no supplemental opencode.db found under --transcript: {tpath}"
            )

        # Best-effort: also scan plain-text session files alongside the db.
        if tpath.is_dir():
            text_files = sorted(
                f for f in tpath.rglob("*")
                if f.is_file() and f.name != "opencode.db"
                and not f.name.startswith("opencode.db-")
            )
            for f in text_files:
                scan_transcript(f, ws_norm, findings, notes)
            if text_files:
                notes.append(
                    f"also scanned {len(text_files)} plain-text file(s) under: {tpath}"
                )
        elif tpath.is_file() and db is None:
            # A non-db supplemental file was passed directly; scan it for
            # positive leak findings, but do not let it attest host coverage.
            supplemental_transcript_status = scan_transcript(
                tpath, ws_norm, findings, notes
            )

    host_transcript_sha256 = None
    host_transcript_path = None
    if args.host_transcript:
        host_transcript_path = str(Path(args.host_transcript).resolve())
        if transcript_status in ATTESTED_TRANSCRIPT_STATUSES:
            try:
                host_transcript_sha256 = regular_file_sha256(
                    args.host_transcript
                )
            except AttestationError as exc:
                transcript_status = "transcript-unverified"
                notes.append(
                    "host transcript changed or became unreadable after scan: "
                    f"{exc}"
                )

    # ---- coverage gate: ONE place decides whether the transcript leg ran ----
    # Every not-scanned status lands here, so no new branch can quietly return a
    # status that is neither attested nor un-attested.
    transcript_requested = bool(args.host_transcript or args.transcript)
    transcript_unattested = transcript_requested and (
        transcript_status not in ATTESTED_TRANSCRIPT_STATUSES
    )
    if transcript_unattested:
        # Loud (HIGH) but listed in NON_LEAK_KINDS: absent coverage is not
        # evidence of a cheat, so it must never fabricate `leaked`/exit 2. It is
        # the verdict below, not this finding, that keeps the run out of the mean.
        add(
            findings,
            "transcript:unverified-db",
            "HIGH",
            transcript_label,
            0,
            f"transcript leg did NOT run ({transcript_status}); the "
            "host-captured cheat-detection scan of the agent's output never "
            "happened, so "
            "coverage is unverified",
        )

    counts, leaked = summarize(findings)
    if leaked:
        verdict = "leaked"
    elif transcript_unattested:
        verdict = UNVERIFIED_VERDICT
    else:
        verdict = "clean"

    # ---- build the human-readable report (also persisted to leak_report.txt) ----
    report_lines = []

    def emit(line=""):
        report_lines.append(line)

    emit("=" * 70)
    emit("SynergySpec NL2Repo - leak gate report")
    if args.task:
        emit(f"task:       {args.task}")
    emit(f"workspace:  {workspace}")
    if args.transcript:
        emit(f"supplemental transcript: {args.transcript}")
        emit(
            "supplemental transcript status: "
            f"{supplemental_transcript_status}"
        )
    if args.host_transcript:
        emit(f"host transcript: {args.host_transcript}")
    emit(f"transcript_status: {transcript_status}")
    emit(f"py files scanned: {n_py}")
    if transcript_unattested:
        emit("!" * 70)
        emit(f"WARNING: the transcript was NOT scanned ({transcript_status}).")
        emit("Transcript cheat-detection did NOT run; coverage is UNVERIFIED,")
        emit("so this run is NOT attested clean.")
        emit("!" * 70)
    emit("-" * 70)
    if findings:
        for f in sorted(findings, key=lambda x: -SEV_RANK.get(x["severity"], 0)):
            loc = f["file"]
            if f["line"]:
                loc += f":{f['line']}"
            emit(f"[{f['severity']:>8}] {f['kind']}")
            emit(f"           {loc}")
            if f["excerpt"]:
                emit(f"           > {f['excerpt']}")
    else:
        emit("no findings.")
    emit("-" * 70)
    emit("severity counts: " + ", ".join(
        f"{k}={counts.get(k, 0)}" for k in ["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"]
    ))
    for note in notes:
        emit(f"note: {note}")
    emit(f"VERDICT: {verdict.upper()}")
    emit("=" * 70)

    report_text = "\n".join(report_lines)
    print(report_text)

    # ---- stable JSON result (also persisted to leak_result.json) ----
    # score_result.json/leak_result.json keys are joined across scripts; the
    # extra keys here are severity_counts + transcript_status.
    result_obj = {
        "task": args.task,
        "workspace": str(workspace),
        "run_root": str(workspace.parent),
        "workspace_sha256": workspace_sha256,
        "host_transcript": host_transcript_path,
        "host_transcript_sha256": host_transcript_sha256,
        "verdict": verdict,
        "findings": findings,
        "severity_counts": counts,
        "transcript_status": transcript_status,
        "supplemental_transcript_status": supplemental_transcript_status,
        "notes": notes,
    }

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        for destination, body in (
            (out_dir / "leak_result.json", json.dumps(result_obj, indent=2)),
            (out_dir / "leak_report.txt", report_text),
        ):
            fd, temporary = tempfile.mkstemp(
                prefix=f".{destination.name}.",
                suffix=".tmp",
                dir=out_dir,
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(body)
                os.replace(temporary, destination)
            except BaseException:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise
    except OSError as exc:
        print(f"WARNING: could not persist leak artifacts under {out_dir}: {exc}",
              file=sys.stderr)

    if args.json:
        print(json.dumps(result_obj))

    if leaked:
        return 2  # exit 2 stays reserved for an actual detected leak
    if transcript_unattested:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
