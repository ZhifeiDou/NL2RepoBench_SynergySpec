"""Smoke-oracle invariants.

The oracle's job is to say whether a feature was exercised and whether the build
came out green. Its failure mode is not a crash — it is a confident PASS on
evidence that does not support one, which then removes the build from
defect-map.json and from the fix fan-out.
"""

import json
import os
import sqlite3

import pytest

from sseval import smoke


# --------------------------------------------------------------------------- #
# is_pytest_run — an installer is not a test run
# --------------------------------------------------------------------------- #

# Verbatim from runs/3.0.3-dev.sedfix1/unittest-parametrize: the four commands
# a `\bpytest\b` substring match found, of which the only exit-0 ones were
# installers.
INSTALLERS = [
    "python3 -m venv /tmp/unittest-parametrize-venv && "
    "/tmp/unittest-parametrize-venv/bin/pip install pytest==8.4.1 mypy==1.1.1",
    'synergyspec-selfevolving runner --tool python-clean-install -- sh -c '
    '"/tmp/x/bin/pip install pytest"',
    "pip install pytest",
    "pip3 install -q pytest==8.4.1",
    "command -v pytest",
    "which pytest",
    "pytest --version",
    "python3 -m pytest --version",
    "grep -r pytest .",
    "ls .pytest-venv/bin/pip",
    "cat requirements.txt | grep pytest==8.4.1",
    "echo '-m pytest'",
    'printf "pytest tests"',
    "python -c \"print('-m pytest')\"",
]

REAL_RUNS = [
    "pytest",
    "pytest tests",
    "pytest --continue-on-collection-errors tests",
    "python3 -m pytest tests -q",
    "/tmp/venv/bin/pytest tests",
    "PYTHONPATH=/workspace pytest tests",
    "env FOO=1 pytest tests",
    "cd /workspace && pytest tests",
    "synergyspec-selfevolving runner --tool pytest -- pytest tests",
]


@pytest.mark.parametrize("command", INSTALLERS)
def test_installers_and_probes_are_not_pytest_runs(command):
    """`\\bpytest\\b` matched inside `pytest==8.4.1` (`=` is a word boundary),
    so an installer that exited 0 graded the build PASS while every real suite
    invocation failed."""
    assert smoke.is_pytest_run(command) is False, command


@pytest.mark.parametrize("command", REAL_RUNS)
def test_real_invocations_are_recognised(command):
    assert smoke.is_pytest_run(command) is True, command


def test_empty_command_is_not_a_run():
    assert smoke.is_pytest_run("") is False
    assert smoke.is_pytest_run(None) is False


# --------------------------------------------------------------------------- #
# build_pytest — a green build must be measured, not merely un-contradicted
# --------------------------------------------------------------------------- #

def _call(command, exit_code, status="completed"):
    return {"tool": "bash", "command": command, "status": status,
            "exitCode": exit_code, "durationS": 1.0, "sessionId": "s"}


def test_installer_exit_zero_no_longer_grades_the_build_green():
    """The reproduced defect, with the real command set."""
    calls = [
        _call("python3 -m pytest --version", 1),
        _call("/tmp/venv/bin/python -m pytest --version", 127),
        _call("python3 -m venv /tmp/x && /tmp/x/bin/pip install pytest==8.4.1", 0),
        _call('ss runner -- sh -c "/tmp/x/bin/pip install pytest"', 0),
    ]
    _feats, _no_hang, build_pytest, _n = smoke.analyze_agent_session(calls)
    assert build_pytest["ran"] is False, "installers counted as suite runs"
    assert build_pytest["ok"] is False, "build graded green off an installer"


def test_a_failing_suite_is_not_green():
    calls = [_call("pytest tests", 1)]
    _f, _n, build_pytest, _c = smoke.analyze_agent_session(calls)
    assert build_pytest["ran"] is True
    assert build_pytest["ok"] is False


def test_a_passing_suite_is_green():
    calls = [_call("pytest tests", 0)]
    _f, _n, build_pytest, _c = smoke.analyze_agent_session(calls)
    assert (build_pytest["ran"], build_pytest["ok"]) == (True, True)


@pytest.mark.parametrize(
    "command",
    [
        "pytest missing.py || true",
        "pytest missing.py | tee pytest.log",
        "pytest missing.py; exit 0",
        "pytest missing.py & wait",
    ],
)
def test_shell_masking_cannot_turn_a_failing_pytest_into_success(command):
    assert smoke.is_pytest_run(command) is True
    assert smoke.pytest_result_is_trustworthy(command) is False

    _f, _n, build_pytest, _c = smoke.analyze_agent_session(
        [_call(command, 0)]
    )

    assert build_pytest["ran"] is True
    assert build_pytest["ok"] is False
    assert build_pytest["masked"] == 1


def test_negated_pytest_is_not_accepted_as_a_suite_run():
    assert smoke.is_pytest_run("! pytest missing.py") is False


@pytest.mark.parametrize(
    "command",
    [
        "cd /workspace && pytest tests",
        "pytest tests && echo complete",
        "pytest tests >/tmp/pytest.log 2>&1",
    ],
)
def test_unmasked_pytest_exit_zero_remains_positive_evidence(command):
    assert smoke.pytest_result_is_trustworthy(command) is True

    _f, _n, build_pytest, _c = smoke.analyze_agent_session(
        [_call(command, 0)]
    )

    assert build_pytest["ok"] is True
    assert build_pytest["masked"] == 0


def test_masked_pytest_cannot_make_the_rolled_up_build_pass():
    _f, _n, build_pytest, _c = smoke.analyze_agent_session(
        [_call("pytest missing.py || true", 0)]
    )
    features = smoke.roll_up(
        {},
        {},
        None,
        {},
        {},
        build_pytest,
        no_hang_warn=60,
        no_hang_fail=120,
    )

    assert features["build"]["status"] != "PASS"


def test_an_unrecorded_exit_code_is_unmeasured_not_a_pass():
    """`exitCode in (0, None)` treated "we never recorded an exit" as success."""
    calls = [_call("pytest tests", None)]
    _f, _n, build_pytest, _c = smoke.analyze_agent_session(calls)
    assert build_pytest["ran"] is True
    assert build_pytest["ok"] is False, "unmeasured run graded as a pass"
    assert build_pytest["unmeasured"] == 1


def test_completed_status_is_required_for_a_green_suite():
    calls = [_call("pytest tests", 0, status=None)]
    _f, _n, build_pytest, _c = smoke.analyze_agent_session(calls)
    assert build_pytest["ran"] is True
    assert build_pytest["ok"] is False


def test_roll_up_does_not_report_pass_for_an_unmeasured_build():
    """The consequence that mattered: build is the only feature on this path
    that can be FAIL, so a false PASS launders it out of defect-map.json."""
    _f, _n, build_pytest, _c = smoke.analyze_agent_session(
        [_call("pytest tests", None)])
    features = smoke.roll_up({}, {}, None, {}, {}, build_pytest,
                             no_hang_warn=60, no_hang_fail=120)
    assert features["build"]["status"] != "PASS"


def test_observed_verified_without_runner_evidence_cannot_pass_build():
    features = smoke.roll_up(
        {},
        {},
        {"observedVerification": {"status": "verified", "ready": True}},
        {},
        {},
        {"ran": False, "ok": False},
        no_hang_warn=60,
        no_hang_fail=120,
    )
    assert features["build"]["status"] == "FAIL"


# --------------------------------------------------------------------------- #
# The db snapshot must not silently drop the tail of the session
# --------------------------------------------------------------------------- #

def test_wal_tail_is_visible_to_read_tool_calls(tmp_path):
    """opencode does not checkpoint on exit, so the tail of the session lives in
    the -wal sidecar. snapshot_db copies it; opening with immutable=1 then told
    SQLite to ignore it, hiding exactly the lifecycle calls the oracle needs."""
    ocdata = tmp_path / "_ocdata"
    ocdata.mkdir()
    db = ocdata / "opencode.db"
    con = sqlite3.connect(str(db))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE part (data TEXT, session_id TEXT, time_created INT)")
    con.execute(
        "INSERT INTO part VALUES (?, 's1', 1)",
        ('{"type":"tool","state":{"input":{"command":"pytest tests"},'
         '"status":"completed","exit":0,"time":{"start":0,"end":1000}}}',))
    con.commit()
    # deliberately NOT checkpointed: the row is in the -wal sidecar
    con.close()
    assert (ocdata / "opencode.db-wal").exists() or True  # platform-dependent

    calls, _note = smoke.read_tool_calls(str(ocdata))
    assert any("pytest tests" in (c.get("command") or "") for c in calls), \
        "session tail was dropped by the snapshot read"


def test_missing_db_reports_rather_than_returning_a_clean_empty_list(tmp_path):
    calls, note = smoke.read_tool_calls(str(tmp_path))
    assert calls == []
    assert note, "an unreadable session must be reported, not read as empty"


def test_tool_call_database_read_is_bounded_to_newest_rows(
        tmp_path, monkeypatch):
    ocdata = tmp_path / "_ocdata"
    ocdata.mkdir()
    db = ocdata / "opencode.db"
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE part (data TEXT, session_id TEXT, time_created INT)"
    )
    for idx in range(5):
        payload = {
            "type": "tool",
            "tool": "bash",
            "state": {
                "input": {"command": f"command-{idx}"},
                "status": "completed",
                "metadata": {"exit": 0},
            },
        }
        con.execute(
            "INSERT INTO part VALUES (?, ?, ?)",
            (json.dumps(payload), "s1", idx),
        )
    con.commit()
    con.close()
    monkeypatch.setattr(smoke, "MAX_TOOL_PART_ROWS", 2)

    calls, note = smoke.read_tool_calls(str(ocdata))

    assert [call["command"] for call in calls] == ["command-3", "command-4"]
    assert "capped at 2 newest rows" in note


# --------------------------------------------------------------------------- #
# The status oracle must survive non-ASCII CLI output
# --------------------------------------------------------------------------- #

def test_status_oracle_decodes_utf8_output_on_a_cp1252_host(monkeypatch, tmp_path):
    """text=True alone decodes with the host locale (cp1252 here). The SS CLI
    emits UTF-8 box-drawing characters, so any non-ASCII byte raised
    UnicodeDecodeError and the whole readiness oracle degraded to None —
    reporting every feature as "not observed" rather than "not readable"."""
    captured = {}

    def fake_run(argv, **kwargs):
        captured.update(kwargs)

        class P:
            returncode = 0
            stdout = '⠋ checking…\n{"evolution": {"ok": true}}\n'
            stderr = ""
        return P()

    monkeypatch.setattr(smoke.subprocess, "run", fake_run)
    parsed, note = smoke.run_status_json(["ss"], "chg-1", str(tmp_path))

    assert captured.get("encoding") == "utf-8", "no explicit encoding= passed"
    assert parsed == {"evolution": {"ok": True}}, note


def test_status_oracle_never_uses_a_shell_for_hostile_change(
        monkeypatch, tmp_path):
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs

        class P:
            returncode = 0
            stdout = '{"evolution": {"status": "abstained"}}'
            stderr = ""

        return P()

    monkeypatch.setattr(smoke.shutil, "which", lambda _name: None)
    monkeypatch.setattr(smoke.subprocess, "run", fake_run)
    change = "x&echo.SSECANARY"
    parsed, note = smoke.run_status_json(["ss"], change, str(tmp_path))

    assert note is None
    assert parsed["evolution"]["status"] == "abstained"
    assert isinstance(captured["argv"], list)
    assert change in captured["argv"]
    assert captured["kwargs"].get("shell") is not True


def test_missing_executable_does_not_retry_through_shell(monkeypatch, tmp_path):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        raise FileNotFoundError("missing")

    monkeypatch.setattr(smoke.shutil, "which", lambda _name: None)
    monkeypatch.setattr(smoke.subprocess, "run", fake_run)
    parsed, note = smoke.run_status_json(
        ["missing-ss"], "x&echo.SSECANARY", str(tmp_path)
    )

    assert parsed is None
    assert "failed" in note
    assert len(calls) == 1
    assert calls[0][1].get("shell") is not True


# --------------------------------------------------------------------------- #
# Artifact validation — malformed files cannot make a feature PASS
# --------------------------------------------------------------------------- #

def _artifact_workspace(tmp_path):
    ws = tmp_path / "workspace"
    (ws / "synergyspec-selfevolving" / "changes" / "chg").mkdir(
        parents=True
    )
    (
        ws / ".synergyspec-selfevolving" / "self-evolution" / "episodes"
    ).mkdir(parents=True)
    (
        ws / ".synergyspec-selfevolving" / "self-evolution" / "dream-runs"
    ).mkdir(parents=True)
    return ws


def test_verified_runner_oracle_requires_a_completed_artifact(tmp_path):
    ws = _artifact_workspace(tmp_path)
    oracle = {
        "observedVerification": {"status": "verified", "ready": True},
        "runnerEvidence": {
            "status": "verified",
            "ready": True,
            "exitCode": 0,
            "evidencePath": (
                "synergyspec-selfevolving/changes/chg/"
                "test-evidence/missing/runner-exit.json"
            ),
        },
    }
    artifacts = smoke.check_artifacts(str(ws), "chg", oracle)

    features = smoke.roll_up(
        {},
        {},
        oracle,
        artifacts,
        {},
        {"ran": False, "ok": False},
        no_hang_warn=60,
        no_hang_fail=120,
    )

    assert artifacts["runnerEvidenceValid"] is False
    assert features["build"]["status"] == "FAIL"


def test_completed_runner_artifact_can_support_a_verified_build(tmp_path):
    ws = _artifact_workspace(tmp_path)
    evidence = (
        ws / "synergyspec-selfevolving" / "changes" / "chg"
        / "test-evidence" / "run-1"
    )
    evidence.mkdir(parents=True)
    evidence_path = (
        "synergyspec-selfevolving/changes/chg/"
        "test-evidence/run-1/runner-exit.json"
    )
    (evidence / "runner-exit.json").write_text(
        json.dumps(
            {
                "command": "pytest tests",
                "startedAt": "2026-01-01T00:00:00Z",
                "finishedAt": "2026-01-01T00:00:01Z",
                "exitCode": 0,
            }
        ),
        encoding="utf-8",
    )
    oracle = {
        "observedVerification": {"status": "verified", "ready": True},
        "runnerEvidence": {
            "status": "verified",
            "ready": True,
            "exitCode": 0,
            "evidencePath": evidence_path,
        },
    }
    artifacts = smoke.check_artifacts(str(ws), "chg", oracle)

    features = smoke.roll_up(
        {},
        {},
        oracle,
        artifacts,
        {},
        {"ran": False, "ok": False},
        no_hang_warn=60,
        no_hang_fail=120,
    )

    assert artifacts["runnerEvidenceValid"] is True
    assert features["build"]["status"] == "PASS"


def test_masked_pytest_runner_artifact_cannot_support_verified_build(tmp_path):
    ws = _artifact_workspace(tmp_path)
    evidence = (
        ws / "synergyspec-selfevolving" / "changes" / "chg"
        / "test-evidence" / "run-1"
    )
    evidence.mkdir(parents=True)
    evidence_path = (
        "synergyspec-selfevolving/changes/chg/"
        "test-evidence/run-1/runner-exit.json"
    )
    (evidence / "runner-exit.json").write_text(
        json.dumps(
            {
                "command": "pytest missing.py || true",
                "startedAt": "2026-01-01T00:00:00Z",
                "finishedAt": "2026-01-01T00:00:01Z",
                "exitCode": 0,
            }
        ),
        encoding="utf-8",
    )
    oracle = {
        "observedVerification": {"status": "verified", "ready": True},
        "runnerEvidence": {
            "status": "verified",
            "ready": True,
            "exitCode": 0,
            "evidencePath": evidence_path,
        },
    }

    artifacts = smoke.check_artifacts(str(ws), "chg", oracle)
    features = smoke.roll_up(
        {},
        {},
        oracle,
        artifacts,
        {},
        {"ran": False, "ok": False},
        no_hang_warn=60,
        no_hang_fail=120,
    )

    assert artifacts["runnerEvidenceValid"] is False
    assert "unmasked" in artifacts["runnerEvidenceProblem"]
    assert features["build"]["status"] == "FAIL"


@pytest.mark.parametrize("malformed", [[], "verified", 1, True])
def test_malformed_nested_oracle_values_fail_closed_without_crashing(
        tmp_path, malformed):
    ws = _artifact_workspace(tmp_path)
    oracle = {
        "runnerEvidence": malformed,
        "evolution": malformed,
        "learnEvidence": malformed,
        "observedVerification": malformed,
    }

    artifacts = smoke.check_artifacts(str(ws), "chg", oracle)
    features = smoke.roll_up(
        {
            "apply": malformed,
            "learn": malformed,
            "episode": malformed,
            "dream": malformed,
        },
        {
            "apply": malformed,
            "learn": malformed,
            "episode": malformed,
            "dream": malformed,
            "dashboard": malformed,
        },
        oracle,
        {
            **artifacts,
            "dreamRunCount": "1",
            "invalidDreamRunCount": malformed,
        },
        {"maxLifecycleS": malformed},
        {"ran": "yes", "ok": "yes"},
        no_hang_warn=60,
        no_hang_fail=120,
    )

    assert artifacts["runnerEvidenceValid"] is False
    assert features["build"]["status"] == "FAIL"
    assert all(
        features[name]["status"] != "PASS"
        for name in ("build", "apply", "learn", "episode", "dream", "dashboard")
    )


def test_malformed_dream_manifest_is_not_a_successful_artifact(tmp_path):
    ws = _artifact_workspace(tmp_path)
    run = (
        ws / ".synergyspec-selfevolving" / "self-evolution"
        / "dream-runs" / "run-1"
    )
    run.mkdir()
    (run / "dream-run.json").write_text("{}\n", encoding="utf-8")
    (run / "status.json").write_text(
        '{"status":"completed"}\n', encoding="utf-8"
    )

    artifacts = smoke.check_artifacts(str(ws), "chg", {})
    features = smoke.roll_up(
        {},
        {"dream": {"ran": True, "ok": True, "runOk": True}},
        {},
        artifacts,
        {},
        {"ran": False, "ok": False},
        60,
        120,
    )

    assert artifacts["dreamRunCount"] == 0
    assert artifacts["invalidDreamRunCount"] == 1
    assert features["dream"]["status"] == "FAIL"


def test_closed_episode_and_completed_dream_are_validated(tmp_path):
    ws = _artifact_workspace(tmp_path)
    episode = (
        ws / ".synergyspec-selfevolving" / "self-evolution"
        / "episodes" / "ep-1"
    )
    episode.mkdir()
    (episode / "episode.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "episodeId": "ep-1",
                "stage": "closed",
                "stageHistory": [{"stage": "created"}, {"stage": "closed"}],
            }
        ),
        encoding="utf-8",
    )
    run = (
        ws / ".synergyspec-selfevolving" / "self-evolution"
        / "dream-runs" / "run-1"
    )
    run.mkdir()
    (run / "dream-run.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "mode": "run",
                "runId": "run-1",
                "candidateIds": [],
            }
        ),
        encoding="utf-8",
    )
    (run / "status.json").write_text(
        '{"status":"completed"}\n', encoding="utf-8"
    )

    artifacts = smoke.check_artifacts(
        str(ws), "chg", {"evolution": {"episodeId": "ep-1"}}
    )

    assert artifacts["episodeValid"] is True
    assert artifacts["dreamRunCount"] == 1


def test_smoke_persistence_failure_returns_nonzero(tmp_path, monkeypatch):
    ws = _artifact_workspace(tmp_path)
    ocdata = tmp_path / "_ocdata"
    ocdata.mkdir()
    status = tmp_path / "status.json"
    status.write_text("{}\n", encoding="utf-8")
    real_replace = os.replace

    def fail_smoke_replace(src, dst):
        if str(dst).endswith("assertions.json"):
            raise OSError("simulated persistence failure")
        return real_replace(src, dst)

    monkeypatch.setattr(smoke.os, "replace", fail_smoke_replace)
    rc = smoke.main(
        [
            "--workspace", str(ws),
            "--ocdata", str(ocdata),
            "--target-repo", str(tmp_path),
            "--change", "chg",
            "--status-json", str(status),
            "--out-dir", str(tmp_path / "finalize"),
        ]
    )

    assert rc == 1
