"""Resource and persistence invariants for trajectory export."""

import json
import os
import sqlite3

from sseval import trajectory


def test_fetch_rows_quotes_identifiers_and_bounds_newest_rows(
    monkeypatch,
):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute('CREATE TABLE "part""odd" (data TEXT, time_created INT)')
    for idx in range(3):
        con.execute(
            'INSERT INTO "part""odd" VALUES (?, ?)',
            ("x" * (20 if idx == 2 else 2), idx),
        )
    monkeypatch.setattr(trajectory, "MAX_DB_ROWS_PER_TABLE", 2)
    monkeypatch.setattr(trajectory, "MAX_DB_CELL_CHARS", 10)

    rows, info = trajectory.fetch_rows(con, 'part"odd')

    assert [row["time_created"] for row in rows] == [1, 2]
    assert rows[-1]["data"] == "x" * 10
    assert info["rowLimit"] is True
    assert info["cellLimit"] is True
    assert info["truncated"] is True


def test_build_log_reads_are_bounded(tmp_path, monkeypatch):
    log_dir = tmp_path / "ss_build_logs"
    log_dir.mkdir()
    (log_dir / "a.log").write_text("old\n" * 20, encoding="utf-8")
    (log_dir / "b.log").write_text("new\n" * 20, encoding="utf-8")
    monkeypatch.setattr(trajectory, "MAX_BUILD_LOG_FILES", 1)
    monkeypatch.setattr(trajectory, "MAX_BUILD_LOG_BYTES", 24)
    monkeypatch.setattr(trajectory, "MAX_BUILD_LOG_TOTAL_BYTES", 24)

    logs, notes, truncated = trajectory.read_build_logs(str(tmp_path))

    assert [name for name, _text in logs] == ["b.log"]
    assert logs[0][1].startswith("[...bounded log tail...]")
    assert truncated is True
    assert any("capped at 1 file" in note for note in notes)
    assert any("truncated to newest 24 bytes" in note for note in notes)


def test_main_marks_bounded_database_export_partial(tmp_path, monkeypatch):
    ocdata = tmp_path / "_ocdata"
    ocdata.mkdir()
    db = ocdata / "opencode.db"
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE message (id TEXT, data TEXT, time_created INT)"
    )
    con.execute(
        "CREATE TABLE part "
        "(id TEXT, message_id TEXT, session_id TEXT, data TEXT, "
        "time_created INT)"
    )
    for idx in range(2):
        con.execute(
            "INSERT INTO message VALUES (?, ?, ?)",
            (f"m{idx}", '{"role":"assistant"}', idx),
        )
        con.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?)",
            (
                f"p{idx}",
                f"m{idx}",
                "s1",
                json.dumps({"type": "text", "text": f"event-{idx}"}),
                idx,
            ),
        )
    con.commit()
    con.close()
    monkeypatch.setattr(trajectory, "MAX_DB_ROWS_PER_TABLE", 1)
    out_dir = tmp_path / "trajectory"

    rc = trajectory.main(
        ["--ocdata", str(ocdata), "--out-dir", str(out_dir)]
    )

    assert rc == 0
    skeleton = json.loads(
        (out_dir / "skeleton.json").read_text(encoding="utf-8")
    )
    assert skeleton["status"] == "exported-partial"
    assert skeleton["truncated"] is True
    assert {"message", "part"} <= set(
        skeleton["stats"]["truncatedTables"]
    )
    assert [event["text"] for event in skeleton["events"]] == ["event-1"]


def test_copy_db_reports_sidecar_copy_failure(tmp_path, monkeypatch):
    db = tmp_path / "opencode.db"
    db.write_bytes(b"db")
    (tmp_path / "opencode.db-wal").write_bytes(b"wal")
    dest_dir = tmp_path / "copy"
    dest_dir.mkdir()
    real_copy = trajectory.shutil.copy2

    def fail_wal(src, dst):
        if str(src).endswith("-wal"):
            raise OSError("simulated WAL copy failure")
        return real_copy(src, dst)

    monkeypatch.setattr(trajectory.shutil, "copy2", fail_wal)

    copied, errors = trajectory.copy_db(str(db), str(dest_dir))

    assert copied == str(dest_dir / "opencode.db")
    assert len(errors) == 1
    assert "opencode.db-wal" in errors[0]


def test_trajectory_persistence_failure_returns_nonzero(
    tmp_path, monkeypatch,
):
    ocdata = tmp_path / "_ocdata"
    ocdata.mkdir()
    out_dir = tmp_path / "trajectory"
    real_replace = os.replace

    def fail_transcript_replace(src, dst):
        if str(dst).endswith("transcript.md"):
            raise OSError("simulated persistence failure")
        return real_replace(src, dst)

    monkeypatch.setattr(trajectory.os, "replace", fail_transcript_replace)

    rc = trajectory.main(
        ["--ocdata", str(ocdata), "--out-dir", str(out_dir)]
    )

    assert rc == 1
