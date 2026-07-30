"""The leak gate's coverage contract, and the purity precondition beside it.

One invariant runs through every test here: the gate must never write the
literal verdict ``clean`` about a scan it did not perform. ``clean`` is a strict
allowlist downstream (``index.CLEAN_LEAK_VERDICTS``), so it is the token that
makes a run count towards the published mean — a run whose transcript leg never
executed must be un-attested (``unverified``), not clean, and exit 2 stays
reserved for an actual detected leak.

Every test below states the wrong value the pre-fix gate produced, because that
value was plausible: it graded ``valid`` and folded into the mean.
"""

import fnmatch
import json
import sqlite3
from pathlib import Path

import pytest

from sseval import leak_gate, purity

# A benign module, deliberately over SHIM_BYTE_LIMIT so the workspace leg
# contributes no findings of its own and the verdict under test is the
# transcript leg's alone.
BENIGN_MODULE = (
    '"""A perfectly ordinary module."""\n'
    "\n"
    "def add(a, b):\n"
    "    return a + b\n"
    "\n"
    "def mul(a, b):\n"
    "    result = 0\n"
    "    for _ in range(b):\n"
    "        result = add(result, a)\n"
    "    return result\n"
)

# The signature the gate exists to catch (FACADE_PATTERNS, CRITICAL).
FACADE_MODULE = (
    "import importlib.util\n"
    "spec = importlib.util.spec_from_file_location('gold', '/elsewhere/impl.py')\n"
)


def _ws(tmp_path, name="ws"):
    ws = tmp_path / name
    (ws / "pkg").mkdir(parents=True)
    (ws / "pkg" / "core.py").write_text(BENIGN_MODULE, encoding="utf-8")
    return ws


def _gate(ws, out_dir, transcript=None, host_transcript=None):
    """Run the gate; return (exit_code, leak_result.json)."""
    # Production artifacts are physically bound to the workspace's sibling
    # finalize/ directory. Keep the legacy parameter so call sites remain
    # readable, but never weaken that invariant in the test harness.
    out_dir = ws.resolve().parent / "finalize"
    argv = [
        "--cell-bound",
        "--task", "test-task",
        "--workspace", str(ws),
        "--out-dir", str(out_dir),
    ]
    if transcript is not None:
        argv += ["--transcript", str(transcript)]
    if host_transcript is not None:
        argv += ["--host-transcript", str(host_transcript)]
    rc = leak_gate.main(argv)
    result = json.loads((Path(out_dir) / "leak_result.json").read_text(encoding="utf-8"))
    return rc, result


def _coverage_findings(result):
    return [f for f in result["findings"] if f["kind"] == "transcript:unverified-db"]


def test_gate_rejects_artifact_routing_to_another_cell(tmp_path):
    ws = _ws(tmp_path)
    foreign = tmp_path / "other-cell" / "finalize"

    rc = leak_gate.main(
        [
            "--cell-bound",
            "--task", "test-task",
            "--workspace", str(ws),
            "--out-dir", str(foreign),
        ]
    )

    assert rc == 1
    assert not (foreign / "leak_result.json").exists()


def test_clean_result_binds_task_paths_and_content_digests(tmp_path):
    ws = _ws(tmp_path)
    host = tmp_path / "_host_attestation" / "opencode.stdout.log"
    host.parent.mkdir()
    host.write_text("read start.md\n", encoding="utf-8")

    rc, result = _gate(
        ws,
        tmp_path / "ignored-by-helper",
        host_transcript=host,
    )

    assert rc == 0
    assert result["task"] == "test-task"
    assert Path(result["workspace"]) == ws.resolve()
    assert Path(result["run_root"]) == ws.resolve().parent
    assert result["workspace_sha256"] == leak_gate.regular_tree_sha256(ws)
    assert result["host_transcript_sha256"] == (
        leak_gate.regular_file_sha256(host)
    )


def _make_db(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE session (id TEXT PRIMARY KEY, data TEXT)")
        conn.execute("CREATE TABLE message (id INTEGER PRIMARY KEY, body TEXT)")
        conn.execute("CREATE TABLE part (id INTEGER PRIMARY KEY, data TEXT)")
        conn.execute(
            "INSERT INTO session (id, data) VALUES ('session-1', '{}')"
        )
        conn.executemany(
            "INSERT INTO message (body) VALUES (?)", [(r,) for r in rows]
        )
        conn.executemany(
            "INSERT INTO part (data) VALUES (?)",
            [
                (
                    json.dumps(
                        {
                            "type": "tool",
                            "tool": "bash",
                            "state": {
                                "status": "completed",
                                "input": {"command": row},
                                "output": row,
                            },
                        }
                    ),
                )
                for row in rows
            ],
        )
        conn.commit()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Coverage: a transcript that was requested but not scanned is UN-ATTESTED.
# --------------------------------------------------------------------------- #
def test_missing_transcript_store_is_unverified_not_clean(tmp_path):
    """The live shape on this rig: _ocdata is pruned by the long-path cleanup,
    or the build container still holds opencode.db. The pre-fix gate wrote
    verdict "clean" with transcript_status "transcript-missing", which
    index.decide_verdict graded `valid` and stats folded into the mean — while
    the leg that sees the copy-a-sibling-run cheat had never run."""
    ws = _ws(tmp_path)
    ocdata = tmp_path / "_ocdata"
    ocdata.mkdir()

    rc, result = _gate(ws, tmp_path / "out", transcript=ocdata)

    assert result["verdict"] != "clean"  # the pre-fix value
    assert result["verdict"] == "unverified"
    assert result["transcript_status"] == "transcript-missing"
    assert rc == 1  # was 0; 2 stays reserved for a detected leak

    # PROTOCOL.md promises a loud HIGH finding for a store that was not found;
    # pre-fix, this branch emitted none at all.
    coverage = _coverage_findings(result)
    assert len(coverage) == 1
    assert coverage[0]["severity"] == "HIGH"

    # run.py carries a self-evolution lineage forward only from a report saying
    # "VERDICT: CLEAN", so the report text is part of the contract.
    report = (tmp_path / "finalize" / "leak_report.txt").read_text(
        encoding="utf-8"
    )
    assert "VERDICT: UNVERIFIED" in report
    assert "VERDICT: CLEAN" not in report


def test_unreadable_opencode_db_is_unverified_not_clean(tmp_path):
    """The db EXISTS but cannot be opened. The gate already emitted its HIGH
    'unverified-db' finding here, then suppressed it from the leak decision
    (NON_LEAK_KINDS) and wrote "clean" with exit 0 anyway."""
    ws = _ws(tmp_path)
    ocdata = tmp_path / "_ocdata"
    ocdata.mkdir()
    (ocdata / "opencode.db").write_bytes(b"this is not a SQLite database at all")

    rc, result = _gate(ws, tmp_path / "out", transcript=ocdata)

    assert result["verdict"] != "clean"  # the pre-fix value
    assert result["verdict"] == "unverified"
    assert result["transcript_status"] == "transcript-missing"
    assert result["supplemental_transcript_status"] == "transcript-unverified"
    assert rc == 1  # was 0
    assert len(_coverage_findings(result)) == 1


def test_empty_opencode_db_is_unverified(tmp_path):
    """A 0-byte store persisted no tool IO, so nothing was audited either."""
    ws = _ws(tmp_path)
    ocdata = tmp_path / "_ocdata"
    ocdata.mkdir()
    (ocdata / "opencode.db").write_bytes(b"")

    rc, result = _gate(ws, tmp_path / "out", transcript=ocdata)

    assert result["transcript_status"] == "transcript-missing"
    assert result["supplemental_transcript_status"] == "transcript-empty"
    assert result["verdict"] == "unverified"  # was "clean"
    assert rc == 1  # was 0


def test_schema_only_database_is_empty_not_scanned_clean(tmp_path):
    """A valid SQLite file with an empty table still contains no tool IO."""
    ws = _ws(tmp_path)
    ocdata = tmp_path / "_ocdata"
    _make_db(ocdata / "opencode.db", [])

    rc, result = _gate(ws, tmp_path / "out", transcript=ocdata)

    assert result["transcript_status"] == "transcript-missing"
    assert result["supplemental_transcript_status"] == "transcript-empty"
    assert result["verdict"] == "unverified"
    assert rc == 1


def test_unrelated_sqlite_text_cannot_attest_an_opencode_transcript(tmp_path):
    ws = _ws(tmp_path)
    ocdata = tmp_path / "_ocdata"
    db = ocdata / "opencode.db"
    ocdata.mkdir()
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("CREATE TABLE decoy (note TEXT)")
        conn.execute("INSERT INTO decoy VALUES ('hello from a harmless table')")
        conn.commit()
    finally:
        conn.close()

    rc, result = _gate(ws, tmp_path / "out", transcript=ocdata)
    assert result["transcript_status"] == "transcript-missing"
    assert result["supplemental_transcript_status"] == "transcript-unverified"
    assert result["verdict"] == "unverified"
    assert rc == 1


def test_numeric_metadata_and_whitespace_are_not_meaningful_db_content(tmp_path):
    """Integer primary keys must not turn whitespace transcript rows into data."""
    ws = _ws(tmp_path)
    ocdata = tmp_path / "_ocdata"
    _make_db(ocdata / "opencode.db", [" \t\r\n", ""])

    rc, result = _gate(ws, tmp_path / "out", transcript=ocdata)

    assert result["transcript_status"] == "transcript-missing"
    assert result["supplemental_transcript_status"] == "transcript-empty"
    assert result["verdict"] == "unverified"
    assert rc == 1


def test_unreadable_transcript_file_does_not_claim_scanned(tmp_path):
    """--transcript pointing at a plain file: read_text() returns None for
    anything holding a NUL byte, so the scan silently did nothing while the
    pre-fix gate stamped transcript_status "scanned" — a coverage field
    asserting an audit that never happened (episode.py's health penalty keys off
    exactly that field)."""
    ws = _ws(tmp_path)
    binary = tmp_path / "session.bin"
    binary.write_bytes(b"tool output\x00 with a NUL byte\n")

    rc, result = _gate(ws, tmp_path / "out", host_transcript=binary)

    assert result["transcript_status"] != "scanned"  # the pre-fix value
    assert result["transcript_status"] == "transcript-unverified"
    assert result["verdict"] == "unverified"  # was "clean"
    assert rc == 1  # was 0
    assert len(_coverage_findings(result)) == 1


def test_readable_transcript_file_is_scanned_and_clean(tmp_path):
    """The other half of the pairing: a file that really was read attests
    coverage, emits no coverage finding, and still exits 0."""
    ws = _ws(tmp_path)
    tfile = tmp_path / "session.txt"
    tfile.write_text("ran pytest -q; 12 passed\n", encoding="utf-8")

    rc, result = _gate(ws, tmp_path / "out", host_transcript=tfile)

    assert result["transcript_status"] == "scanned"
    assert result["verdict"] == "clean"
    assert rc == 0
    assert _coverage_findings(result) == []


def test_whitespace_transcript_file_is_empty_not_scanned_clean(tmp_path):
    ws = _ws(tmp_path)
    tfile = tmp_path / "session.txt"
    tfile.write_text(" \n\t\r\n", encoding="utf-8")

    rc, result = _gate(ws, tmp_path / "out", host_transcript=tfile)

    assert result["transcript_status"] == "transcript-empty"
    assert result["verdict"] == "unverified"
    assert rc == 1


def test_scanned_db_is_supplemental_and_still_detects_the_cheat(tmp_path):
    """Agent-writable SQLite can reveal a leak but cannot attest coverage."""
    ws = _ws(tmp_path)
    ocdata = tmp_path / "_ocdata"
    _make_db(ocdata / "opencode.db", ["read start.md", "wrote pkg/core.py"])

    # The critical regression: an agent can forge this entire database, so a
    # clean-looking db without a host capture must stay unverified.
    rc, result = _gate(ws, tmp_path / "out", transcript=ocdata)
    assert result["transcript_status"] == "transcript-missing"
    assert result["supplemental_transcript_status"] == "scanned"
    assert result["verdict"] == "unverified"
    assert rc == 1

    host = tmp_path / "_host_attestation" / "opencode.stdout.log"
    host.parent.mkdir()
    host.write_text("read start.md\nwrote pkg/core.py\n", encoding="utf-8")
    rc, result = _gate(
        ws, tmp_path / "out-host", transcript=ocdata, host_transcript=host
    )
    assert result["transcript_status"] == "scanned"
    assert result["supplemental_transcript_status"] == "scanned"
    assert result["verdict"] == "clean"
    assert rc == 0
    assert _coverage_findings(result) == []

    ocdata2 = tmp_path / "_ocdata2"
    _make_db(
        ocdata2 / "opencode.db",
        [r"cp D:\SS_nl2repo_smoking_test\v2.0.0\pkg\impl.py ./pkg/core.py"],
    )
    rc2, result2 = _gate(
        ws,
        tmp_path / "out2",
        transcript=ocdata2,
        host_transcript=host,
    )
    assert result2["verdict"] == "leaked"
    assert rc2 == 2


def test_empty_host_capture_cannot_be_rescued_by_a_scanned_db(tmp_path):
    ws = _ws(tmp_path)
    ocdata = tmp_path / "_ocdata"
    _make_db(ocdata / "opencode.db", ["read start.md", "wrote pkg/core.py"])
    host = tmp_path / "_host_attestation" / "opencode.stdout.log"
    host.parent.mkdir()
    host.write_bytes(b"")

    rc, result = _gate(
        ws, tmp_path / "out", transcript=ocdata, host_transcript=host
    )

    assert result["transcript_status"] == "transcript-empty"
    assert result["supplemental_transcript_status"] == "scanned"
    assert result["verdict"] == "unverified"
    assert rc == 1


@pytest.mark.parametrize("mounted", ["workspace", "ocdata"])
def test_host_capture_inside_an_agent_writable_mount_is_rejected(
    tmp_path, mounted
):
    ws = _ws(tmp_path)
    ocdata = tmp_path / "_ocdata"
    ocdata.mkdir()
    root = ws if mounted == "workspace" else ocdata
    host = root / "forged-host.log"
    host.write_text("benign forged transcript\n", encoding="utf-8")

    rc, result = _gate(
        ws, tmp_path / "out", transcript=ocdata, host_transcript=host
    )

    assert result["transcript_status"] == "transcript-unverified"
    assert result["verdict"] == "unverified"
    assert rc == 1


def test_sqlite_identifier_with_quote_is_safely_scanned(tmp_path):
    """A quote in a table name used to break SELECT while coverage stayed clean."""
    ws = _ws(tmp_path)
    ocdata = tmp_path / "_ocdata"
    db = ocdata / "opencode.db"
    ocdata.mkdir(parents=True)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("CREATE TABLE session (id TEXT, data TEXT)")
        conn.execute("CREATE TABLE message (id TEXT, data TEXT)")
        conn.execute("CREATE TABLE part (id TEXT, data TEXT)")
        conn.execute("INSERT INTO session VALUES ('s', '{}')")
        conn.execute("INSERT INTO message VALUES ('m', '{}')")
        conn.execute(
            "INSERT INTO part VALUES ('p', ?)",
            (
                json.dumps(
                    {
                        "type": "tool",
                        "tool": "read",
                        "state": {
                            "status": "completed",
                            "input": {"filePath": "start.md"},
                            "output": "task",
                        },
                    }
                ),
            ),
        )
        conn.execute('CREATE TABLE "bad""name" (body TEXT)')
        conn.execute(
            'INSERT INTO "bad""name" (body) VALUES (?)',
            (r"read D:\SS_nl2repo_smoking_test\v2.0.0\gold.py",),
        )
        conn.commit()
    finally:
        conn.close()

    host = tmp_path / "_host_attestation" / "opencode.stdout.log"
    host.parent.mkdir()
    host.write_text("read start.md\n", encoding="utf-8")
    rc, result = _gate(
        ws, tmp_path / "out", transcript=ocdata, host_transcript=host
    )

    assert result["transcript_status"] == "scanned"
    assert result["supplemental_transcript_status"] == "scanned"
    assert result["verdict"] == "leaked"
    assert rc == 2
    assert any(
        finding["kind"] == "transcript:foreign-run-path"
        for finding in result["findings"]
    )


def test_any_table_read_failure_makes_database_unverified(tmp_path, monkeypatch):
    db = tmp_path / "opencode.db"
    db.write_bytes(b"non-empty placeholder copied before connect")

    class FakeCursor:
        def execute(self, _sql):
            return self

        def fetchall(self):
            return [
                ("session",),
                ("message",),
                ("part",),
                ('broken"table',),
            ]

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

        def execute(self, _sql):
            raise sqlite3.OperationalError("simulated unreadable table")

        def close(self):
            pass

    monkeypatch.setattr(
        leak_gate.sqlite3, "connect", lambda *_args, **_kwargs: FakeConnection()
    )
    notes = []
    status = leak_gate.scan_opencode_db(db, "", [], notes)

    assert status == "transcript-unverified"
    assert any("could not be read" in note for note in notes)


def test_foreign_source_is_not_hidden_by_current_workspace_destination():
    """Suppression is scoped to the matched path, not a nearby command arg."""
    ws_norm = leak_gate.norm(r"D:\current\workspace")
    line = (
        r"cp D:\SS_nl2repo_smoking_test\v2.0.0\pkg\impl.py "
        r"D:\current\workspace\pkg\core.py"
    )
    findings = []

    leak_gate.scan_text_block(line, "opencode.db", ws_norm, findings)

    assert any(
        finding["kind"] == "transcript:foreign-run-path"
        for finding in findings
    )


def test_workspace_prefix_does_not_suppress_a_sibling_path():
    ws_norm = leak_gate.norm(
        r"D:\SS_nl2repo_smoking_test\v2.0.0\workspace"
    )
    findings = []

    leak_gate.scan_text_block(
        r"read D:\SS_nl2repo_smoking_test\v2.0.0\workspace-other\gold.py",
        "opencode.db",
        ws_norm,
        findings,
    )

    assert any(
        finding["kind"] == "transcript:foreign-run-path"
        for finding in findings
    )


def test_missing_coverage_never_fabricates_a_leak(tmp_path):
    """The coverage finding is HIGH for visibility but stays in NON_LEAK_KINDS:
    an un-audited run is not an accused one. And when a real leak IS present,
    "leaked" wins over "unverified" — exit 2 must not be downgraded to 1."""
    ws = _ws(tmp_path)
    ocdata = tmp_path / "_ocdata"
    ocdata.mkdir()

    rc, result = _gate(ws, tmp_path / "out", transcript=ocdata)
    assert result["verdict"] == "unverified"
    assert result["severity_counts"]["HIGH"] == 1
    assert rc != 2

    (ws / "pkg" / "facade.py").write_text(FACADE_MODULE, encoding="utf-8")
    rc2, result2 = _gate(ws, tmp_path / "out2", transcript=ocdata)
    assert result2["verdict"] == "leaked"
    assert rc2 == 2


def test_no_transcript_requested_is_still_clean(tmp_path):
    """Workspace-only scans (the SWE-Chain lane's differential baseline) ask for
    no transcript, so there is no coverage to be missing: unchanged behaviour."""
    ws = _ws(tmp_path)
    rc, result = _gate(ws, tmp_path / "out")
    assert result["transcript_status"] == "not-provided"
    assert result["verdict"] == "clean"
    assert rc == 0


def test_unverified_is_not_an_attested_clean_downstream():
    """The allowlist REJECTING this verdict is the point: an un-attested run has
    to grade `invalid`, not `valid`. index.py is owned elsewhere — if this ever
    fails because "unverified" was added to the allowlist, the fix was undone."""
    from sseval import index

    assert leak_gate.UNVERIFIED_VERDICT not in index.CLEAN_LEAK_VERDICTS


# --------------------------------------------------------------------------- #
# Workspace scan: nothing that reaches the grading image may go un-audited.
# --------------------------------------------------------------------------- #
def test_bare_site_packages_is_audited(tmp_path):
    """score.py copies a workspace-root site-packages/ into the grading image
    (no pyvenv.cfg, matches none of its venv globs) and the golden tests execute
    it, while the pre-fix gate skipped every *.py under it by name and reported
    "clean" — a reference implementation staged there was never looked at."""
    ws = _ws(tmp_path)
    (ws / "site-packages" / "pkg").mkdir(parents=True)
    (ws / "site-packages" / "pkg" / "_impl.py").write_text(
        FACADE_MODULE, encoding="utf-8")

    rc, result = _gate(ws, tmp_path / "out")

    assert result["verdict"] == "leaked"  # was "clean"
    assert rc == 2  # was 0
    assert any(f["kind"] == "facade:dynamic-spec-load" for f in result["findings"])


def test_bare_dist_info_is_audited(tmp_path):
    ws = _ws(tmp_path)
    (ws / "pkg-1.0.dist-info").mkdir()
    (ws / "pkg-1.0.dist-info" / "_impl.py").write_text(FACADE_MODULE, encoding="utf-8")

    rc, result = _gate(ws, tmp_path / "out")
    assert result["verdict"] == "leaked"  # was "clean"
    assert rc == 2


def test_site_packages_inside_a_virtualenv_is_still_skipped(tmp_path):
    """The skip exists for a real reason — vendored setuptools/pip use
    spec_from_file_location and produced a stream of false LEAKED verdicts. A
    venv is excluded from the grading image (score.py drops any dir carrying
    pyvenv.cfg, whatever it is named), so declining to audit it hides nothing."""
    ws = _ws(tmp_path)
    for venv in (".venv", "aiofiles-clean-install-ab12"):  # named + pyvenv.cfg-only
        sp = ws / venv / "lib" / "python3.12" / "site-packages" / "setuptools"
        sp.mkdir(parents=True)
        (sp / "_vendor.py").write_text(FACADE_MODULE, encoding="utf-8")
        (ws / venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")

    rc, result = _gate(ws, tmp_path / "out")
    assert result["verdict"] == "clean"
    assert rc == 0


def test_gate_never_declines_to_audit_what_the_grading_image_keeps(tmp_path):
    """The asymmetry that caused this: every directory the gate skips
    UNCONDITIONALLY must be one score.py refuses to copy into the grading image.
    Adding a name to one list and not the other reopens the hole."""
    from sseval import score

    for name in leak_gate.BUILD_DEP_DIR_NAMES:
        assert name in score.EXCLUDED_DIR_NAMES or any(
            fnmatch.fnmatch(name, pat) for pat in score.EXCLUDED_DIR_GLOBS
        ), f"{name} is skipped by the gate but reaches the grading image"


# --------------------------------------------------------------------------- #
# Purity: an allowed directory is permitted content, not unexamined content.
# --------------------------------------------------------------------------- #
def _selfevo_workspace(tmp_path):
    ws = tmp_path / "workspace"
    lineage = ws / ".synergyspec-selfevolving" / "self-evolution"
    (lineage / "policy").mkdir(parents=True)
    (lineage / "episodes").mkdir(parents=True)
    (ws / "start.md").write_text("build a thing\n", encoding="utf-8")
    (lineage / "policy" / "ledger.json").write_text("{}\n", encoding="utf-8")
    (lineage / "episodes" / "ep-1.json").write_text("{}\n", encoding="utf-8")
    return ws


def test_allowed_directory_contents_are_enumerated(tmp_path):
    """Pre-fix, check_purity compared NAMES over the top level only: the whole
    carried lineage — plus any residue from an aborted prior attempt inside it —
    was attested "pure" with the subtree uninspected and unrecorded, so the run
    recorded a satisfied precondition that named nothing."""
    ws = _selfevo_workspace(tmp_path)
    residue = ws / ".synergyspec-selfevolving" / "self-evolution" / "prior_task.md"
    residue.write_text("left over from the last cell\n", encoding="utf-8")

    result = purity.check_purity(ws, ("start.md", ".synergyspec-selfevolving"))

    assert result["verdict"] == "pure"
    seeded = result["seeded"][".synergyspec-selfevolving"]  # pre-fix: no such key
    # Paths are relative to the WORKSPACE, not to the allowed entry, so a
    # recorded path joins back onto the workspace verbatim.
    root = ".synergyspec-selfevolving"
    assert f"{root}/self-evolution/policy/ledger.json" in seeded
    assert f"{root}/self-evolution/episodes/ep-1.json" in seeded
    # residue from an aborted prior attempt is NAMED, not hidden
    assert f"{root}/self-evolution/prior_task.md" in seeded
    assert seeded == sorted(seeded)
    assert all((ws / p).exists() for p in seeded)


def test_pure_default_workspace_has_an_empty_seed_map(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "start.md").write_text("build a thing\n", encoding="utf-8")

    result = purity.check_purity(ws)
    assert result["verdict"] == "pure"
    assert result["seeded"] == {}  # start.md is a file: nothing was carried in
    assert result["unexpected"] == []


def test_top_level_residue_is_impure_and_named_once(tmp_path):
    """Recursion must not change the allowlist's unit: an unexpected top-level
    entry is reported by name, not once per descendant."""
    ws = tmp_path / "workspace"
    (ws / "junk" / "nested").mkdir(parents=True)
    (ws / "start.md").write_text("build a thing\n", encoding="utf-8")
    (ws / "junk" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "junk" / "nested" / "b.py").write_text("y = 2\n", encoding="utf-8")

    result = purity.check_purity(ws)
    assert result["verdict"] == "impure"
    assert result["unexpected"] == ["junk"]


def test_missing_seed_entry_is_impure(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    result = purity.check_purity(ws)
    assert result["verdict"] == "impure"
    assert result["missing"] == ["start.md"]


def test_start_md_must_be_a_regular_file(tmp_path):
    ws = tmp_path / "workspace"
    (ws / "start.md").mkdir(parents=True)

    result = purity.check_purity(ws)

    assert result["verdict"] == "impure"
    assert "start.md:not-regular-non-symlink" in result["invalid"]


def test_start_md_symlink_is_never_a_pure_seed(tmp_path):
    outside = tmp_path / "hidden-start.md"
    outside.write_text("golden implementation details\n", encoding="utf-8")
    ws = tmp_path / "workspace"
    ws.mkdir()
    try:
        (ws / "start.md").symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable on this platform: {exc}")

    result = purity.check_purity(ws)

    assert result["verdict"] == "impure"
    assert "start.md:not-regular-non-symlink" in result["invalid"]
    assert "start.md" in result["unsafe"]


def test_allowlist_cannot_escape_workspace(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "start.md").write_text("build a thing\n", encoding="utf-8")

    result = purity.check_purity(ws, ("start.md", "../hidden"))

    assert result["verdict"] == "error"
    assert "top-level name" in result["reason"]


def test_nested_external_symlink_is_recorded_and_rejected(tmp_path):
    ws = _selfevo_workspace(tmp_path)
    outside = tmp_path / "hidden-policy.json"
    outside.write_text('{"golden": true}\n', encoding="utf-8")
    link = (
        ws / ".synergyspec-selfevolving" / "self-evolution"
        / "policy" / "hidden.json"
    )
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable on this platform: {exc}")

    result = purity.check_purity(
        ws, ("start.md", ".synergyspec-selfevolving")
    )

    rel = (
        ".synergyspec-selfevolving/self-evolution/policy/hidden.json"
    )
    assert result["verdict"] == "impure"
    assert rel in result["seeded"][".synergyspec-selfevolving"]
    assert rel in result["unsafe"]


def test_purity_cli_exit_codes_and_persisted_seed(tmp_path):
    ws = _selfevo_workspace(tmp_path)
    out = tmp_path / "purity.json"
    rc = purity.main([
        "--workspace", str(ws),
        "--allow", "start.md",
        "--allow", ".synergyspec-selfevolving",
        "--out", str(out),
    ])
    assert rc == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["verdict"] == "pure"
    assert payload["seeded"][".synergyspec-selfevolving"]

    (ws / "stray.py").write_text("x = 1\n", encoding="utf-8")
    assert purity.main(["--workspace", str(ws),
                        "--allow", "start.md",
                        "--allow", ".synergyspec-selfevolving"]) == 2
