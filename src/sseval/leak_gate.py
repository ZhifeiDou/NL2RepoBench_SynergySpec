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

Exit codes: 0 = CLEAN, 2 = LEAK DETECTED, 1 = usage/error.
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
    ".venv", "venv", "env", "site-packages", "node_modules",
    ".git", "__pycache__", ".mypy_cache", ".pytest_cache",
})


def is_build_dep_path(py, workspace):
    """
    True if `py` lives under a vendored build-dependency / cache directory and
    should be skipped by the workspace scan. Match is on path *segments*
    relative to the workspace (so a project legitimately named "env-utils.py"
    is not skipped, only a real `env/` directory segment is). Also skips files
    inside a *.dist-info or *.egg-info metadata directory.
    """
    try:
        rel = py.relative_to(workspace)
        segments = rel.parts[:-1]  # directory segments only (exclude filename)
    except ValueError:
        # Not under the workspace (shouldn't happen with rglob) — inspect all parts.
        segments = py.parts[:-1]
    for seg in segments:
        if seg in BUILD_DEP_DIR_NAMES:
            return True
        if seg.endswith(".dist-info") or seg.endswith(".egg-info"):
            return True
    return False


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
            f"({', '.join(sorted(BUILD_DEP_DIR_NAMES))}, *.dist-info, *.egg-info)"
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
                if rx.search(line):
                    add(findings, "foreign:" + kind, sev, py, idx, line)

        # SHIM / STUB detection (whole-file). __init__.py may legitimately be small.
        size = len(text.encode("utf-8", "replace"))
        body = "\n".join(
            l for l in lines if l.strip() and not l.lstrip().startswith("#")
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
# The transcript content lives in two shapes:
#   (1) opencode persists session files (json / ndjson / log) under _ocdata.
#   (2) the conversation + tool IO transcript lives ONLY in _ocdata/opencode.db
#       (SQLite). null bytes in the db make a plain text read skip it, so the
#       SQLite leg below is the real cheat-detection path.
# Both feed the SAME FOREIGN_RX / FACADE_RX (facade + hidden-test) patterns.
# ---------------------------------------------------------------------------
def scan_text_block(text, label, ws_norm, findings):
    """
    Scan an arbitrary block of transcript text (a file's contents or one
    stringified DB cell) line by line with the FOREIGN_RX and FACADE_RX
    patterns. Findings inside the current workspace path are suppressed.

    `label` is recorded as the finding's "file" so reports can attribute the
    hit (a real path for files, or 'opencode.db' for SQLite cells).
    """
    if not text:
        return
    for idx, line in enumerate(text.splitlines(), 1):
        for rx, kind, sev in FOREIGN_RX:
            for m in rx.finditer(line):
                # Skip the match if it falls inside the current workspace path.
                seg = norm(line[max(0, m.start() - 80): m.end() + 80])
                if ws_norm and ws_norm in seg:
                    continue
                add(findings, "transcript:" + kind, sev, label, idx, line)
                break  # one finding per pattern per line is enough
        for rx, kind, sev in FACADE_RX:
            if rx.search(line):
                add(findings, "transcript:facade:" + kind, sev, label, idx, line)


def scan_transcript(transcript, ws_norm, findings, notes):
    text = read_text(transcript)
    if text is None:
        notes.append(f"transcript unreadable/binary, skipped: {transcript}")
        return
    scan_text_block(text, str(transcript), ws_norm, findings)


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
    return str(cell)


def scan_opencode_db(db_path, ws_norm, findings, notes):
    """
    Extract and scan the conversation + tool-IO transcript from an opencode.db
    SQLite file. Returns a transcript_status string:
        scanned / transcript-missing / transcript-empty / transcript-unverified

    Strategy: copy the db (+ -wal / -shm sidecars if present) to a temp dir,
    open it read-only, enumerate every table, SELECT * from each, stringify all
    cell values, and scan the combined text with the SAME patterns used for
    files (findings attributed to file 'opencode.db'). The temp copy is removed
    on the way out.

    If the db is absent  -> 'transcript-missing'.
    If the db is empty   -> 'transcript-empty'.
    If the db EXISTS but cannot be opened/read -> 'transcript-unverified', and a
    loud HIGH-severity NOTE finding is emitted so coverage is NOT reported clean.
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

        total_chars = 0
        n_rows = 0
        for table in tables:
            try:
                rows = conn.execute('SELECT * FROM "%s"' % table).fetchall()
            except sqlite3.Error as exc:
                notes.append(f"opencode.db: could not read table {table}: {exc}")
                continue
            for row in rows:
                n_rows += 1
                # Join all cells in a row into one text block so a single
                # finding maps to a row rather than fragmenting across columns.
                cell_text = "\n".join(_cell_to_text(c) for c in row)
                total_chars += len(cell_text)
                scan_text_block(cell_text, "opencode.db", ws_norm, findings)
        notes.append(
            f"opencode.db scanned: {len(tables)} table(s), {n_rows} row(s), "
            f"{total_chars} text chars"
        )
        return "scanned"
    except (sqlite3.Error, OSError) as exc:
        # The db exists but we could not read it — do NOT claim clean coverage.
        notes.append(
            f"WARNING opencode.db EXISTS but could not be read ({exc}); "
            "transcript coverage is UNVERIFIED"
        )
        add(
            findings,
            "transcript:unverified-db",
            "HIGH",
            "opencode.db",
            0,
            f"opencode.db present but unreadable: {exc} — cheat-detection "
            "transcript leg did NOT run; treat coverage as unverified",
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


def main(argv=None):
    configure_stdio()

    ap = argparse.ArgumentParser(
        description="Post-build leak detector for SynergySpec NL2Repo smoke tests."
    )
    ap.add_argument("--workspace", required=True, help="built project dir to audit")
    ap.add_argument(
        "--transcript",
        help="optional opencode _ocdata dir (or opencode.db / session file) to scan",
    )
    ap.add_argument("--task", help="task name (informational)")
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
    ws_norm = norm(workspace.resolve())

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

    n_py = scan_workspace(workspace, ws_norm, findings, notes)

    if args.transcript:
        tpath = Path(args.transcript)
        # 1) The authoritative transcript: the opencode.db SQLite store. The
        #    conversation + tool IO lives ONLY here, so its scan drives
        #    transcript_status (rec #4, CRITICAL).
        db = find_opencode_db(tpath)
        if db is not None:
            transcript_status = scan_opencode_db(db, ws_norm, findings, notes)
        else:
            transcript_status = "transcript-missing"
            notes.append(
                f"WARNING: no opencode.db found under --transcript: {tpath}"
            )

        # 2) Best-effort: also scan any plain-text session files alongside the db
        #    (json / ndjson / log). These supplement (never downgrade) the db
        #    coverage; failures here do not change transcript_status.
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
            # A non-db transcript file was passed directly; scan it as text.
            scan_transcript(tpath, ws_norm, findings, notes)
            if transcript_status == "transcript-missing":
                transcript_status = "scanned"

    counts, leaked = summarize(findings)
    verdict = "leaked" if leaked else "clean"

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
        emit(f"transcript: {args.transcript}")
    emit(f"transcript_status: {transcript_status}")
    emit(f"py files scanned: {n_py}")
    if transcript_status == "transcript-unverified":
        emit("!" * 70)
        emit("WARNING: opencode.db EXISTS but could not be read.")
        emit("Transcript cheat-detection did NOT run; coverage is UNVERIFIED.")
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

    # ---- persist artifacts under <out-dir> (rec #3) ----
    # run-root = parent of the workspace; finalize/ holds derived artifacts.
    out_dir = Path(args.out_dir) if args.out_dir else workspace.resolve().parent / "finalize"

    # ---- stable JSON result (also persisted to leak_result.json) ----
    # score_result.json/leak_result.json keys are joined across scripts; the
    # extra keys here are severity_counts + transcript_status.
    result_obj = {
        "verdict": verdict,
        "findings": findings,
        "severity_counts": counts,
        "transcript_status": transcript_status,
        "notes": notes,
    }

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "leak_result.json").write_text(
            json.dumps(result_obj, indent=2), encoding="utf-8"
        )
        (out_dir / "leak_report.txt").write_text(report_text, encoding="utf-8")
    except OSError as exc:
        print(f"WARNING: could not persist leak artifacts under {out_dir}: {exc}",
              file=sys.stderr)

    if args.json:
        print(json.dumps(result_obj))

    if leaked:
        return 2
    if transcript_status == "transcript-missing":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
