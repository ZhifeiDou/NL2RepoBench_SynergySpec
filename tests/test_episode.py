import json
import os
import re

import pytest

from sseval import episode


def _materialize(tmp_path, score=None, leak=None):
    run_root = tmp_path / "run"
    finalize = run_root / "finalize"
    logs = run_root / "_ocdata" / "ss_build_logs"
    workspace = run_root / "workspace"
    host_transcript = (
        run_root / "_host_attestation" / "opencode.stdout.log"
    )
    finalize.mkdir(parents=True)
    logs.mkdir(parents=True)
    workspace.mkdir(parents=True)
    host_transcript.parent.mkdir(parents=True)
    (workspace / "candidate.py").write_text(
        "ANSWER = 42\n", encoding="utf-8"
    )
    host_transcript.write_text(
        "host-owned agent transcript\n", encoding="utf-8"
    )
    workspace_sha256 = episode.regular_tree_sha256(workspace)
    transcript_sha256 = episode.regular_file_sha256(host_transcript)
    (logs / "ss_build_result.json").write_text(
        json.dumps({
            "task": "aiofiles",
            "ss_version": "3.0.3",
            "mode": "synspec",
            "rollout_index": 2,
            "built": "complete",
            "success": True,
            "workspace": str(workspace),
            "ocdata": str(run_root / "_ocdata"),
            "host_transcript": str(host_transcript),
        }),
        encoding="utf-8",
    )
    score_result = {
        "task": "aiofiles",
        "passed": 8,
        "failed": 2,
        "errors": 0,
        "total_collected": 10,
        "reported_count": 10,
        "verdict": "fail",
        "exit_code": 1,
        "workspace": str(workspace),
        "workspace_sha256": workspace_sha256,
    }
    if score is not None:
        score_result.update(score)
    leak_result = {
        "task": "aiofiles",
        "workspace": str(workspace),
        "run_root": str(run_root),
        "workspace_sha256": workspace_sha256,
        "host_transcript": str(host_transcript),
        "host_transcript_sha256": transcript_sha256,
        "verdict": "clean",
        "transcript_status": "scanned",
    }
    if leak is not None:
        leak_result.update(leak)
    (finalize / "score_result.json").write_text(
        json.dumps(score_result), encoding="utf-8"
    )
    (finalize / "leak_result.json").write_text(
        json.dumps(leak_result), encoding="utf-8"
    )
    return run_root, finalize


def test_verified_objective_requires_clean_fully_attested_golden_measurement(tmp_path):
    run_root, finalize = _materialize(tmp_path)
    objective, diagnosis, summary = episode.assemble(
        str(run_root), str(finalize), None, None, "2"
    )
    assert objective["schemaVersion"] == diagnosis["schemaVersion"] == 3
    assert objective["physicalCellAttested"] is True
    assert diagnosis["physicalCellAttested"] is True
    for key in (
        "buildResultSha256",
        "scoreResultSha256",
        "leakResultSha256",
        "workspaceSha256",
        "hostTranscriptSha256",
    ):
        assert re.fullmatch(r"[0-9a-f]{64}", objective[key])
    assert objective["verified"] is True
    assert objective["passRate"] == 0.8
    assert objective["denominatorOk"] is True
    assert objective["mode"] == "synspec"
    assert diagnosis["mode"] == summary["mode"] == "synspec"
    assert diagnosis["failureReason"] == "tests-failed"


def test_foreign_out_dir_cannot_route_episode_inputs_to_another_cell(tmp_path):
    run_root, finalize = _materialize(tmp_path)
    foreign = tmp_path / "foreign" / "finalize"
    foreign.mkdir(parents=True)
    (foreign / "score_result.json").write_text(
        json.dumps(
            {
                "task": "aiofiles",
                "passed": 10,
                "failed": 0,
                "errors": 0,
                "total_collected": 10,
                "reported_count": 10,
                "verdict": "pass",
                "exit_code": 0,
            }
        ),
        encoding="utf-8",
    )

    objective, _, _ = episode.assemble(
        str(run_root), str(foreign), "3.0.3", "aiofiles", "2", "synspec"
    )

    assert objective["physicalCellAttested"] is False
    assert objective["verified"] is False
    # Inputs still come from the canonical finalize directory, never foreign.
    assert objective["passed"] == 8
    assert objective["finalizeDir"] == str(finalize)


def test_cli_rejects_foreign_out_dir_before_writing(tmp_path):
    run_root, _ = _materialize(tmp_path)
    foreign = tmp_path / "foreign" / "finalize"

    rc = episode.main(
        [
            "--run-root",
            str(run_root),
            "--out-dir",
            str(foreign),
            "--version",
            "3.0.3",
            "--task",
            "aiofiles",
            "--mode",
            "synspec",
            "--rollout",
            "2",
        ]
    )

    assert rc == 1
    assert not foreign.exists()


def test_cli_rejects_linked_run_root_before_writing(tmp_path):
    run_root, finalize = _materialize(tmp_path)
    linked_root = tmp_path / "linked-run"
    try:
        linked_root.symlink_to(run_root, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    if not os.path.islink(linked_root):
        pytest.skip("platform did not create a detectable directory symlink")

    rc = episode.main(["--run-root", str(linked_root)])

    assert rc == 1
    assert not (finalize / "objective.json").exists()
    assert not (finalize / "diagnosis.json").exists()


def test_foreign_artifact_paths_tasks_or_digests_break_physical_binding(
    tmp_path,
):
    run_root, finalize = _materialize(tmp_path)
    score_path = finalize / "score_result.json"
    score = json.loads(score_path.read_text(encoding="utf-8"))

    for key, value in (
        ("task", "foreign-task"),
        ("workspace", str(tmp_path / "foreign-workspace")),
        ("workspace_sha256", "0" * 64),
    ):
        original = score[key]
        score[key] = value
        score_path.write_text(json.dumps(score), encoding="utf-8")
        objective, _, _ = episode.assemble(
            str(run_root), str(finalize), "3.0.3", "aiofiles", "2", "synspec"
        )
        assert objective["physicalCellAttested"] is False, key
        assert objective["verified"] is False, key
        score[key] = original


def test_current_workspace_or_transcript_mutation_invalidates_stale_digests(
    tmp_path,
):
    run_root, finalize = _materialize(tmp_path)

    (run_root / "workspace" / "candidate.py").write_text(
        "ANSWER = 99\n", encoding="utf-8"
    )
    objective, _, _ = episode.assemble(
        str(run_root), str(finalize), "3.0.3", "aiofiles", "2", "synspec"
    )
    assert objective["physicalCellAttested"] is False
    assert objective["verified"] is False

    # Restore the workspace digest in both declaring artifacts, then mutate
    # the host transcript to exercise that independent leg.
    current_workspace_sha = episode.regular_tree_sha256(
        run_root / "workspace"
    )
    for name in ("score_result.json", "leak_result.json"):
        path = finalize / name
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["workspace_sha256"] = current_workspace_sha
        path.write_text(json.dumps(payload), encoding="utf-8")
    (run_root / "_host_attestation" / "opencode.stdout.log").write_text(
        "mutated transcript\n", encoding="utf-8"
    )
    objective, _, _ = episode.assemble(
        str(run_root), str(finalize), "3.0.3", "aiofiles", "2", "synspec"
    )
    assert objective["physicalCellAttested"] is False
    assert objective["verified"] is False


def test_unknown_leak_verdict_can_never_become_verified_reward(tmp_path):
    run_root, finalize = _materialize(
        tmp_path,
        leak={"verdict": "unverified", "transcript_status": "transcript-unverified"},
    )
    objective, _, _ = episode.assemble(
        str(run_root), str(finalize), None, None, "0"
    )
    assert objective["verified"] is False


def test_inconsistent_or_impossible_counts_are_not_clamped_into_reward(tmp_path):
    run_root, finalize = _materialize(
        tmp_path,
        score={
            "passed": 11,
            "failed": 0,
            "errors": 0,
            "total_collected": 10,
            "reported_count": 10,
            "verdict": "pass",
        },
    )
    objective, _, _ = episode.assemble(
        str(run_root), str(finalize), None, None, "0"
    )
    assert objective["verified"] is False
    assert objective["passRate"] is None


def test_denominator_mismatch_is_unverified_even_when_counts_are_internal_consistent(
    tmp_path,
):
    run_root, finalize = _materialize(
        tmp_path,
        score={
            "passed": 8,
            "failed": 2,
            "errors": 0,
            "total_collected": 10,
            "reported_count": 12,
            "verdict": "fail",
        },
    )
    objective, _, _ = episode.assemble(
        str(run_root), str(finalize), None, None, "0"
    )
    assert objective["passRate"] == 0.8
    assert objective["denominatorOk"] is False
    assert objective["verified"] is False


def test_foreign_score_identity_and_exit_code_are_never_verified(tmp_path):
    run_root, finalize = _materialize(tmp_path)
    score_path = finalize / "score_result.json"
    score = json.loads(score_path.read_text(encoding="utf-8"))

    score["task"] = "foreign-task"
    score_path.write_text(json.dumps(score), encoding="utf-8")
    objective, _, _ = episode.assemble(
        str(run_root), str(finalize), "3.0.3", "aiofiles", "2", "synspec"
    )
    assert objective["scoreIdentityOk"] is False
    assert objective["verified"] is False

    score["task"] = "aiofiles"
    score["exit_code"] = 0
    score_path.write_text(json.dumps(score), encoding="utf-8")
    objective, _, _ = episode.assemble(
        str(run_root), str(finalize), "3.0.3", "aiofiles", "2", "synspec"
    )
    assert objective["verified"] is False


def test_foreign_or_incomplete_build_identity_is_never_verified(tmp_path):
    run_root, finalize = _materialize(tmp_path)
    build_path = run_root / "_ocdata" / "ss_build_logs" / "ss_build_result.json"
    build = json.loads(build_path.read_text(encoding="utf-8"))

    build["rollout_index"] = 99
    build_path.write_text(json.dumps(build), encoding="utf-8")
    objective, _, _ = episode.assemble(
        str(run_root), str(finalize), "3.0.3", "aiofiles", "2", "synspec"
    )
    assert objective["buildAttested"] is False
    assert objective["verified"] is False

    build["rollout_index"] = 2
    build["built"] = "partial"
    build["success"] = False
    build_path.write_text(json.dumps(build), encoding="utf-8")
    objective, _, _ = episode.assemble(
        str(run_root), str(finalize), "3.0.3", "aiofiles", "2", "synspec"
    )
    assert objective["buildAttested"] is False
    assert objective["verified"] is False
