import csv
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path

import pytest

from sseval import index
from sseval.index import (
    CLEAN_LEAK_VERDICTS,
    CSV_COLUMNS,
    SCHEMA_VERSION,
    build_manifest,
    build_ok,
    decide_verdict,
    dedupe_latest,
    jsonl_key,
    normalize_mode,
    rebuild_results_index,
    row_to_csv,
)


def _row(version, task, mode, rollout, timestamp="2026-07-28T00:00:00Z", **extra):
    row = {
        "version": version,
        "task": task,
        "mode": mode,
        "rollout": str(rollout),
        "timestamp": timestamp,
        "passed": 1,
        "total": 2,
        "passRate": 0.5,
        "verdict": "valid",
    }
    row.update(extra)
    return row


def _verdict(build_found=True, built="complete", leak_found=True,
             leak_verdict="clean", score_ok=True, denominator_ok=True,
             transcript_ok=True):
    """decide_verdict with an otherwise-perfect row, so each test flips one knob."""
    return decide_verdict(build_found, built, leak_found, leak_verdict,
                          score_ok, denominator_ok, True, transcript_ok)


def _run_root(
    tmp_path, build=None, score=None, leak="default", version="3.0.3"
):
    """
    Materialize a minimal run-root: _ocdata/ss_build_logs/ss_build_result.json
    plus finalize/{score,leak}_result.json. `leak=None` writes no file at all
    (the "gate never ran" case); pass a dict to write one.
    """
    run_root = tmp_path / "run"
    logs = run_root / "_ocdata" / "ss_build_logs"
    finalize = run_root / "finalize"
    workspace = run_root / "workspace"
    logs.mkdir(parents=True)
    finalize.mkdir(parents=True)
    workspace.mkdir()
    host_transcript = (
        run_root / "_host_attestation" / "opencode.stdout.log"
    )
    if build is not None:
        build = dict(build)
        build.setdefault("workspace", str(workspace))
        build.setdefault("ocdata", str(run_root / "_ocdata"))
        build.setdefault("host_transcript", str(host_transcript))
        if build.get("built") in ("complete", "partial"):
            versions = logs / "builder_versions.txt"
            versions.write_text(
                f"synergyspec-selfevolving={version}\n"
                f"ss_version_requested={version}\n",
                encoding="utf-8",
            )
            build.setdefault("image_id", "sha256:" + "a" * 64)
            build.setdefault(
                "builder_versions_sha256", index.sha256_file(str(versions))
            )
        (logs / "ss_build_result.json").write_text(
            json.dumps(build), encoding="utf-8")
    if score is not None:
        score = dict(score)
        score.setdefault("task", "aiofiles")
        score.setdefault("exit_code", 0 if score.get("verdict") == "pass" else 1)
        score.setdefault("workspace", str(workspace))
        score.setdefault("workspace_sha256", "c" * 64)
        (finalize / "score_result.json").write_text(
            json.dumps(score), encoding="utf-8")
    if leak == "default":
        leak = {
            "task": "aiofiles",
            "workspace": str(workspace),
            "run_root": str(run_root),
            "workspace_sha256": "c" * 64,
            "host_transcript": str(host_transcript),
            "host_transcript_sha256": "d" * 64,
            "verdict": "clean",
            "transcript_status": "scanned",
        }
    if leak is not None:
        (finalize / "leak_result.json").write_text(
            json.dumps(leak), encoding="utf-8")
    return run_root


def _clean_run(tmp_path, version="3.0.3", **score_over):
    """A run-root whose only interesting dimension is the score object."""
    score = {"passed": 211, "failed": 0, "errors": 0, "total_collected": 211,
             "reported_count": 211, "verdict": "pass"}
    score.update(score_over)
    return _run_root(tmp_path, build={"built": "complete", "mode": "synspec"},
                     score=score, version=version)


# ---- Identity key ----

def test_normalize_mode_matches_normalize_rollout_contract():
    assert normalize_mode(None) == ""
    assert normalize_mode("direct") == "direct"
    assert normalize_mode(0) == "0"


def test_jsonl_key_includes_mode():
    direct = _row("3.0.3", "aiofiles", "direct", 0)
    synspec = _row("3.0.3", "aiofiles", "synspec", 0)
    assert jsonl_key(direct) != jsonl_key(synspec)
    assert len(jsonl_key(direct)) == 6
    assert all(isinstance(part, str) for part in jsonl_key(direct))
    assert jsonl_key(direct)[4] == "direct"


def test_jsonl_key_keeps_distinct_experiments_and_configs():
    base = _row("3.0.3", "aiofiles", "synspec", 0)
    first = dict(base, experimentId="campaign-a", configHash="a" * 64)
    renamed = dict(base, experimentId="campaign-b", configHash="a" * 64)
    reconfigured = dict(base, experimentId="campaign-a", configHash="b" * 64)
    assert len({jsonl_key(first), jsonl_key(renamed), jsonl_key(reconfigured)}) == 3


def test_dedupe_keeps_both_modes_of_one_cell():
    """The reproduced regression: the synspec row DELETED the direct row it was
    supposed to be the comparison for."""
    rows = [
        _row("3.0.3", "aiofiles", "direct", 0),
        _row("3.0.3", "aiofiles", "synspec", 0),
    ]
    kept = dedupe_latest(rows)
    assert len(kept) == 2
    assert sorted(r["mode"] for r in kept) == ["direct", "synspec"]


def test_dedupe_still_collapses_same_mode_by_timestamp():
    rows = [
        _row("3.0.3", "aiofiles", "synspec", 0, timestamp="2026-07-01T00:00:00Z",
             passed=1),
        _row("3.0.3", "aiofiles", "synspec", 0, timestamp="2026-07-02T00:00:00Z",
             passed=2),
    ]
    kept = dedupe_latest(rows)
    assert len(kept) == 1
    assert kept[0]["passed"] == 2


# ---- Verdict decision order ----

def test_verdict_build_failed_when_artifact_records_no_build():
    """The artifact IS there and attests nothing built — that is a failure."""
    assert _verdict(built=None) == "build-failed"
    assert _verdict(built="") == "build-failed"


def test_verdict_build_failed_when_built_is_failed_string():
    assert _verdict(built="failed") == "build-failed"


def test_absent_build_artifact_is_invalid_not_build_failed():
    """Silence is not proof of failure, but it cannot attest provenance."""
    assert _verdict(build_found=False, built=None) == "invalid"
    assert _verdict(build_found=False, built=None,
                    denominator_ok=False) == "invalid"
    assert _verdict(build_found=False, built=None, score_ok=False) == "invalid"
    assert _verdict(build_found=False, built=None,
                    leak_verdict="leaked") == "invalid"


def test_partial_build_stays_scoreable():
    """Excluding bad-but-real cells biases the aggregate pass rate UPWARD."""
    assert build_ok("complete") and build_ok("partial")
    assert not build_ok("failed") and not build_ok(None)
    assert _verdict(built="partial") == "valid"


def test_verdict_invalid_when_leaked():
    assert _verdict(leak_verdict="leaked") == "invalid"
    # Order check: a leak outranks a denominator shortfall.
    assert _verdict(leak_verdict="leaked", denominator_ok=False) == "invalid"
    # ...but a failed build outranks the leak.
    assert _verdict(built="failed", leak_verdict="leaked") == "build-failed"


def test_verdict_invalid_on_unattested_leak_verdicts():
    """The gate saying "I could not audit this" is not the gate saying "clean".

    A denylist on "leaked" published every one of these as leak-audited: the
    SWE-Chain audit writes "error" when audit_step() blows up internally,
    "not-audited" when a chain has no per-step artifacts, and
    "clean-transcript-only" when it scanned the transcript but never the
    workspace. None covers a truncated leak_result.json that parses but has no
    "verdict" key.
    """
    for leak_verdict in ("error", "not-audited", "clean-transcript-only",
                         None, "", "unknown"):
        assert _verdict(leak_verdict=leak_verdict) == "invalid", leak_verdict
    # Same precedence as a real leak: the build still outranks it.
    assert _verdict(build_found=True, built="failed",
                    leak_verdict="error") == "build-failed"


def test_clean_leak_vocabulary_is_pinned():
    """Widening this set widens what gets published as leak-audited, so the
    accepted vocabulary is pinned rather than left to whatever the gate emits."""
    assert CLEAN_LEAK_VERDICTS == ("clean",)
    assert "leaked" not in CLEAN_LEAK_VERDICTS
    assert _verdict(leak_verdict="clean") == "valid"


def test_verdict_invalid_when_leak_result_missing():
    """We cannot attest a run we never audited."""
    assert _verdict(leak_found=False, leak_verdict=None) == "invalid"
    assert _verdict(leak_found=False, leak_verdict=None,
                    denominator_ok=False) == "invalid"


def test_verdict_invalid_when_transcript_was_not_scanned():
    assert _verdict(transcript_ok=False) == "invalid"


def test_verdict_invalid_without_usable_score():
    assert _verdict(score_ok=False) == "invalid"
    assert _verdict(score_ok=False, denominator_ok=False) == "invalid"


def test_verdict_degraded_on_denominator_shortfall():
    assert _verdict(denominator_ok=False) == "degraded"


def test_verdict_valid_when_everything_agrees():
    assert _verdict() == "valid"
    # No declared denominator means the anti-shrinkage check did not run.
    assert _verdict(denominator_ok=None) == "invalid"


# ---- build_manifest wiring ----

def test_build_manifest_prefers_explicit_mode(tmp_path):
    run_root = _clean_run(tmp_path)
    explicit, _ = build_manifest(str(run_root), "3.0.3", "aiofiles", 0,
                                 str(tmp_path), mode="direct")
    assert explicit["mode"] == "direct"
    fallback, _ = build_manifest(str(run_root), "3.0.3", "aiofiles", 0,
                                 str(tmp_path))
    assert fallback["mode"] == "synspec"


def test_build_manifest_mode_empty_when_nothing_knows_it(tmp_path):
    run_root = _run_root(tmp_path, build={"built": "complete"},
                         score={"verdict": "pass"})
    manifest, _ = build_manifest(str(run_root), "3.0.3", "aiofiles", 0,
                                 str(tmp_path))
    assert manifest["mode"] == ""


def test_build_manifest_denominator_fields(tmp_path):
    manifest, _ = build_manifest(str(_clean_run(tmp_path)), "3.0.3", "aiofiles",
                                 0, str(tmp_path))
    assert manifest["reportedCount"] == 211
    assert manifest["denominatorOk"] is True
    assert manifest["verdict"] == "valid"


def test_build_manifest_denominator_shortfall_is_degraded(tmp_path):
    """The build-failed-then-zero-scored shape score.py persists: total 0 against
    a declared 211, which today was recorded 'valid' with passRate null."""
    run_root = _clean_run(tmp_path, passed=0, failed=0, errors=0,
                          total_collected=0, verdict="fail")
    manifest, _ = build_manifest(str(run_root), "3.0.3", "aiofiles", 0,
                                 str(tmp_path))
    assert manifest["denominatorOk"] is False
    assert manifest["verdict"] == "degraded"


def test_build_manifest_no_reported_count_is_invalid(tmp_path):
    run_root = _run_root(tmp_path, build={"built": "complete"},
                         score={"passed": 1, "failed": 1, "errors": 0,
                                "total_collected": 2, "verdict": "fail"})
    manifest, _ = build_manifest(str(run_root), "3.0.3", "aiofiles", 0,
                                 str(tmp_path))
    assert manifest["reportedCount"] is None
    assert manifest["denominatorOk"] is None
    assert manifest["verdict"] == "invalid"
    assert manifest["passRate"] is None
    assert any(
        "reported_count" in error for error in manifest["validationErrors"]
    )


# ---- Score exit code — the agent's shortfall vs the harness's ----

def test_build_manifest_carries_the_score_exit_code(tmp_path):
    """A short denominator has two OPPOSITE causes that persist an identical
    row, and score_result.json's exit_code is the only field separating them —
    so the row has to carry it forward or the report cannot tell them apart."""
    run_root = _clean_run(tmp_path, version="3.0.2",
                          passed=180, failed=6, errors=0,
                          total_collected=186, reported_count=448,
                          exit_code=1, verdict="fail")
    manifest, _ = build_manifest(str(run_root), "3.0.2", "bleach", 0,
                                 str(tmp_path))
    assert manifest["scoreExitCode"] == 1
    assert manifest["denominatorOk"] is False


def test_build_manifest_carries_a_container_level_exit_code(tmp_path):
    """The measured shape of runs/3.0.2/jsonlines: the grading container was
    SIGKILLed, so score.py persisted 0 collected against a declared 27."""
    run_root = _clean_run(tmp_path, version="3.0.2",
                          passed=0, failed=0, errors=0,
                          total_collected=0, reported_count=27,
                          exit_code=137, verdict="fail")
    manifest, _ = build_manifest(str(run_root), "3.0.2", "jsonlines", 0,
                                 str(tmp_path))
    assert manifest["scoreExitCode"] == 137
    assert manifest["total"] == 0
    assert manifest["denominatorOk"] is False


def test_score_exit_code_never_moves_the_verdict(tmp_path):
    """Why SCHEMA_VERSION is not bumped for the new field: it is evidence for
    the reporting side only. Two runs differing ONLY in exit_code must grade
    the same, so the field can never move a published number."""
    verdicts = set()
    for exit_code in (1, 137):
        run_root = _run_root(tmp_path / str(exit_code),
                             build={"built": "complete", "mode": "synspec"},
                             score={"passed": 0, "failed": 0, "errors": 0,
                                    "total_collected": 0, "reported_count": 27,
                                    "exit_code": exit_code, "verdict": "fail"},
                             version="3.0.2")
        manifest, _ = build_manifest(str(run_root), "3.0.2", "jsonlines", 0,
                                     str(tmp_path))
        verdicts.add(manifest["verdict"])
    assert verdicts == {"degraded"}


def test_build_manifest_score_exit_code_absent_stays_none(tmp_path):
    """An unrecorded exit code must read as unrecorded, not as 0 (success)."""
    run_root = _clean_run(tmp_path)
    score_path = run_root / "finalize" / "score_result.json"
    score = json.loads(score_path.read_text(encoding="utf-8"))
    score.pop("exit_code")
    score_path.write_text(json.dumps(score), encoding="utf-8")
    manifest, _ = build_manifest(
        str(run_root), "3.0.3", "aiofiles", 0, str(tmp_path)
    )
    assert manifest["scoreExitCode"] is None
    assert manifest["verdict"] == "invalid"


def test_build_manifest_missing_leak_result_is_invalid(tmp_path):
    run_root = _run_root(tmp_path, build={"built": "complete", "mode": "direct"},
                         score={"verdict": "pass", "passed": 1,
                                "total_collected": 1, "reported_count": 1},
                         leak=None)
    manifest, _ = build_manifest(str(run_root), "3.0.3", "aiofiles", 0,
                                 str(tmp_path))
    assert manifest["verdict"] == "invalid"
    assert manifest["artifacts"]["leakResult"] is None


def test_build_manifest_present_but_empty_leak_result_is_recorded(tmp_path):
    """Genuinely-absent vs present-but-empty: the provenance must not claim a
    file that is right there on disk was never written."""
    run_root = _run_root(tmp_path, build={"built": "complete", "mode": "direct"},
                         score={"verdict": "pass", "passed": 1,
                                "total_collected": 1, "reported_count": 1},
                         leak={})
    manifest, _ = build_manifest(str(run_root), "3.0.3", "aiofiles", 0,
                                 str(tmp_path))
    entry = manifest["artifacts"]["leakResult"]
    assert entry is not None
    assert entry["path"] == "finalize/leak_result.json"
    assert entry["absolutePath"].endswith("leak_result.json")
    # An empty file still has bytes to attest, so the hash is real, not a
    # placeholder — that is the difference from the genuinely-absent case above.
    assert len(entry["sha256"]) == 64


def test_build_manifest_failed_build_is_build_failed(tmp_path):
    run_root = _run_root(tmp_path, build={"built": "failed", "mode": "synspec"},
                         score={"verdict": "fail", "passed": 0,
                                "total_collected": 0, "reported_count": 0})
    manifest, _ = build_manifest(str(run_root), "3.0.3", "aiofiles", 0,
                                 str(tmp_path))
    assert manifest["verdict"] == "build-failed"


def test_build_manifest_absent_build_result_is_invalid(tmp_path):
    """A score without builder provenance is data, but not publishable data."""
    run_root = _run_root(tmp_path, build=None,
                         score={"verdict": "fail", "passed": 200, "failed": 11,
                                "errors": 0, "total_collected": 211,
                                "reported_count": 211})
    manifest, _ = build_manifest(str(run_root), "3.0.3", "aiofiles", 0,
                                 str(tmp_path), mode="synspec")
    assert manifest["verdict"] == "invalid"
    assert manifest["passRate"] == 0.947867
    assert manifest["built"] is None
    assert manifest["artifacts"]["ssBuildResult"] is None


def test_build_manifest_requires_a_scanned_transcript(tmp_path):
    run_root = _clean_run(tmp_path)
    (run_root / "finalize" / "leak_result.json").write_text(
        json.dumps(
            {"verdict": "clean", "transcript_status": "transcript-unverified"}
        ),
        encoding="utf-8",
    )
    manifest, _ = build_manifest(
        str(run_root), "3.0.3", "aiofiles", 0, str(tmp_path)
    )
    assert manifest["verdict"] == "invalid"


def test_build_manifest_present_but_empty_build_result_is_build_failed(tmp_path):
    """The other side of the split: the artifact exists and attests nothing, so
    it IS a failed build — and the provenance records the file that is there."""
    run_root = _run_root(tmp_path, build={},
                         score={"verdict": "pass", "passed": 1,
                                "total_collected": 1, "reported_count": 1})
    manifest, _ = build_manifest(str(run_root), "3.0.3", "aiofiles", 0,
                                 str(tmp_path))
    assert manifest["verdict"] == "build-failed"
    entry = manifest["artifacts"]["ssBuildResult"]
    assert entry is not None
    assert entry["path"].endswith("ss_build_result.json")
    assert not os.path.isabs(entry["path"])
    assert len(entry["sha256"]) == 64


def test_completed_build_requires_matching_immutable_environment_provenance(tmp_path):
    run_root = _clean_run(tmp_path)
    versions = run_root / "_ocdata" / "ss_build_logs" / "builder_versions.txt"
    versions.write_text("tampered-after-build\n", encoding="utf-8")

    manifest, _ = build_manifest(
        str(run_root), "3.0.3", "aiofiles", 0, str(tmp_path)
    )

    assert manifest["builderProvenanceOk"] is False
    assert manifest["verdict"] == "invalid"
    assert any("provenance" in error for error in manifest["validationErrors"])


@pytest.mark.parametrize(
    "versions_text",
    [
        (
            "synergyspec-selfevolving=3.0.2\n"
            "ss_version_requested=3.0.3\n"
        ),
        (
            "synergyspec-selfevolving=3.0.3\n"
            "ss_version_requested=3.0.2\n"
        ),
        "synergyspec-selfevolving=3.0.3\n",
        "ss_version_requested=3.0.3\n",
    ],
)
def test_completed_build_rejects_semantically_mislabeled_builder_manifest(
    tmp_path, versions_text
):
    run_root = _clean_run(tmp_path)
    versions = run_root / "_ocdata" / "ss_build_logs" / "builder_versions.txt"
    versions.write_text(versions_text, encoding="utf-8")
    build_path = (
        run_root / "_ocdata" / "ss_build_logs" / "ss_build_result.json"
    )
    build = json.loads(build_path.read_text(encoding="utf-8"))
    # Keep the cryptographic pointer internally consistent: this regression is
    # specifically that a hash of a stale/mislabeled manifest was accepted.
    build["builder_versions_sha256"] = index.sha256_file(str(versions))
    build_path.write_text(json.dumps(build), encoding="utf-8")

    manifest, _ = build_manifest(
        str(run_root), "3.0.3", "aiofiles", 0, str(tmp_path)
    )

    assert manifest["builderProvenanceOk"] is False
    assert manifest["verdict"] == "invalid"
    assert any(
        "does not match cell version" in error
        or "is missing" in error
        for error in manifest["validationErrors"]
    )


def test_completed_build_records_image_and_version_manifest(tmp_path):
    manifest, _ = build_manifest(
        str(_clean_run(tmp_path)), "3.0.3", "aiofiles", 0, str(tmp_path)
    )
    assert manifest["builderProvenanceOk"] is True
    assert manifest["imageId"].startswith("sha256:")
    assert manifest["artifacts"]["builderVersions"]["path"].endswith(
        "builder_versions.txt"
    )


# ---- Record schema version ----

def test_manifest_carries_the_bumped_schema_version(tmp_path):
    """Rows graded with the denominator check must be TELLABLE from the ones on
    disk that were not: same schemaVersion for both shapes meant a re-index
    could move a published cell with nothing in the record to point at.

    3 announces the artifact-pointer TYPE change (bare absolute string ->
    {path, sha256, absolutePath}). Unlike the scalar added at 2, a consumer
    reading the old string would break silently on a new row, so the bump is
    not optional.
    """
    manifest, _ = build_manifest(str(_clean_run(tmp_path)), "3.0.3", "aiofiles",
                                 0, str(tmp_path))
    assert SCHEMA_VERSION == 5
    assert manifest["schemaVersion"] == SCHEMA_VERSION
    assert manifest["schemaVersion"] != _legacy_row()["schemaVersion"]


# ---- Artifact pointers must survive leaving this machine (H3) ----

def test_artifact_pointers_are_relative_and_hashed(tmp_path):
    """The published results.jsonl recorded `D:\\SS_nl2repo_smoking_test\\runs\\...`
    for every artifact — paths under a gitignored tree that resolve on exactly
    one host. A pointer has to travel, and has to say which bytes were read."""
    run_root = _clean_run(tmp_path)
    manifest, _ = build_manifest(str(run_root), "3.0.3", "aiofiles", 0,
                                 str(tmp_path))
    present = [e for e in manifest["artifacts"].values() if e is not None]
    assert present, "no artifacts recorded at all"
    for entry in present:
        assert not os.path.isabs(entry["path"]), entry
        assert ":" not in entry["path"], f"drive letter leaked into {entry}"
        assert len(entry["sha256"]) == 64, entry
        # and the relative pointer actually resolves against the run root
        assert os.path.isfile(os.path.join(str(run_root), entry["path"])), entry


def test_artifact_pointer_reads_both_row_vintages():
    """Legacy rows store a bare absolute string with no hash. They are read,
    never rewritten — back-filling a hash for an artifact that may no longer
    exist would be inventing experimental data."""
    legacy = index.artifact_pointer("D:\\gone\\runs\\x\\finalize\\score_result.json")
    assert legacy == (None, None, "D:\\gone\\runs\\x\\finalize\\score_result.json")

    current = index.artifact_pointer({"path": "finalize/score_result.json",
                                      "sha256": "a" * 64,
                                      "absolutePath": "D:\\here\\finalize\\score_result.json"})
    assert current == ("finalize/score_result.json", "a" * 64,
                       "D:\\here\\finalize\\score_result.json")

    assert index.artifact_pointer(None) == (None, None, None)


def test_resolve_artifact_prefers_the_portable_pointer(tmp_path):
    """A moved tree must still resolve: the relative path wins over the absolute
    one recorded on whatever host wrote the row."""
    entry = {"path": "finalize/score_result.json", "sha256": "b" * 64,
             "absolutePath": "D:\\somewhere\\else\\finalize\\score_result.json"}
    got = index.resolve_artifact(entry, str(tmp_path))
    assert got == os.path.normpath(
        os.path.join(str(tmp_path), "finalize/score_result.json"))
    # A legacy row has only the absolute path, so that is what comes back.
    assert index.resolve_artifact("D:\\old\\f.json", str(tmp_path)) == "D:\\old\\f.json"


def test_relative_to_refuses_to_invent_a_portable_path():
    """Across drive letters relpath RAISES, and a `../` escape is no more
    portable than the absolute path. Saying nothing beats saying something
    false."""
    assert index.relative_to("", "D:\\base") is None
    assert index.relative_to("E:\\base\\f.json", "D:\\base") is None
    assert index.relative_to("D:\\base\\..\\outside\\f.json", "D:\\base") is None
    assert index.relative_to("/base/a/f.json", "D:\\base") is None
    assert index.relative_to("D:\\base\\a\\f.json", "D:\\base") == "a/f.json"


def test_schema_version_is_bumped_even_without_a_reported_count(tmp_path):
    """No reported_count still means the check RAN and found nothing to check
    against — recording that row as schema 1 would claim it was graded by the
    old rules."""
    run_root = _run_root(tmp_path, build={"built": "complete"},
                         score={"passed": 1, "failed": 1, "verdict": "pass"})
    manifest, _ = build_manifest(str(run_root), "3.0.3", "aiofiles", 0,
                                 str(tmp_path))
    assert manifest["denominatorOk"] is None
    assert manifest["schemaVersion"] == SCHEMA_VERSION


def test_non_object_artifacts_degrade_without_crashing(tmp_path):
    run_root = _run_root(
        tmp_path,
        build={"built": "complete"},
        score={"passed": 1, "failed": 0, "errors": 0,
               "total_collected": 1, "reported_count": 1, "verdict": "pass"},
    )
    (run_root / "finalize" / "score_result.json").write_text(
        "[1, 2, 3]\n", encoding="utf-8"
    )
    manifest, _ = build_manifest(
        str(run_root), "3.0.3", "aiofiles", 0, str(tmp_path)
    )
    assert manifest["verdict"] == "invalid"
    assert manifest["passRate"] is None
    assert manifest["validationErrors"]


def test_impossible_score_counts_are_never_publishable(tmp_path):
    for name, score in {
        "passed-over-total": {
            "passed": 11, "failed": 0, "errors": 0,
            "total_collected": 10, "reported_count": 10, "verdict": "pass",
        },
        "negative": {
            "passed": -1, "failed": 1, "errors": 0,
            "total_collected": 0, "reported_count": 0, "verdict": "fail",
        },
        "fractional": {
            "passed": 1.5, "failed": 0, "errors": 0,
            "total_collected": 1, "reported_count": 1, "verdict": "pass",
        },
    }.items():
        run_root = _run_root(
            tmp_path / name, build={"built": "complete"}, score=score
        )
        manifest, _ = build_manifest(
            str(run_root), "3.0.3", "aiofiles", 0, str(tmp_path)
        )
        assert manifest["verdict"] == "invalid", name
        assert manifest["passRate"] is None, name
        assert manifest["validationErrors"], name


def test_string_counts_and_contradictory_exit_are_never_publishable(tmp_path):
    for name, score in {
        "string-counts": {
            "passed": "1", "failed": "0", "errors": "0",
            "total_collected": "1", "reported_count": "1",
            "verdict": "pass", "exit_code": 0, "task": "aiofiles",
        },
        "pass-exit-one": {
            "passed": 1, "failed": 0, "errors": 0,
            "total_collected": 1, "reported_count": 1,
            "verdict": "pass", "exit_code": 1, "task": "aiofiles",
        },
    }.items():
        run_root = _run_root(
            tmp_path / name, build={"built": "complete"}, score=score
        )
        manifest, _ = build_manifest(
            str(run_root), "3.0.3", "aiofiles", 0, str(tmp_path)
        )
        assert manifest["verdict"] == "invalid", name
        assert manifest["validationErrors"], name


def test_host_identity_mismatch_invalidates_new_rows(tmp_path):
    run_root = _clean_run(tmp_path)
    build_path = (
        run_root / "_ocdata" / "ss_build_logs" / "ss_build_result.json"
    )
    build = json.loads(build_path.read_text(encoding="utf-8"))
    build.update(
        {
            "task": "wrong-task",
            "ss_version": "3.0.3",
            "mode": "synspec",
            "model": "provider/model",
            "seed": "7",
            "rollout_index": 0,
        }
    )
    build_path.write_text(json.dumps(build), encoding="utf-8")
    manifest, _ = build_manifest(
        str(run_root),
        "3.0.3",
        "aiofiles",
        0,
        str(tmp_path),
        mode="synspec",
        experiment_id="campaign",
        config_hash="a" * 64,
        opencode_config_hash="b" * 64,
        model="provider/model",
        seed=7,
        egress="open",
    )
    assert manifest["verdict"] == "invalid"
    assert any(
        "build task" in error for error in manifest["validationErrors"]
    )


def test_foreign_physical_cell_artifacts_are_never_publishable(tmp_path):
    run_root = _clean_run(tmp_path)
    build_path = (
        run_root / "_ocdata" / "ss_build_logs" / "ss_build_result.json"
    )
    build = json.loads(build_path.read_text(encoding="utf-8"))
    build.update(
        {
            "task": "aiofiles",
            "ss_version": "3.0.3",
            "mode": "synspec",
            "model": "provider/model",
            "seed": "7",
            "rollout_index": 0,
        }
    )
    build_path.write_text(json.dumps(build), encoding="utf-8")
    score_path = run_root / "finalize" / "score_result.json"
    score = json.loads(score_path.read_text(encoding="utf-8"))
    score["workspace"] = str(tmp_path / "other-cell" / "workspace")
    score_path.write_text(json.dumps(score), encoding="utf-8")

    manifest, _ = build_manifest(
        str(run_root),
        "3.0.3",
        "aiofiles",
        0,
        str(tmp_path),
        mode="synspec",
        experiment_id="campaign",
        config_hash="a" * 64,
        opencode_config_hash="b" * 64,
        model="provider/model",
        seed=7,
        egress="open",
    )

    assert manifest["verdict"] == "invalid"
    assert any(
        "score workspace" in error and "physical cell" in error
        for error in manifest["validationErrors"]
    )


# ---- Legacy rows must degrade, never crash ----

def _legacy_row():
    """A row shaped like the ones already on disk under runs/, minus the fields
    this change introduced."""
    return {
        "schemaVersion": 1,
        "version": "3.0.2",
        "task": "aiofiles",
        "rollout": "0",
        "timestamp": "2026-07-20T00:00:00Z",
        "built": "complete",
        "passed": 1,
        "total": 2,
        "passRate": 0.5,
        "verdict": "valid",
    }


def test_legacy_row_without_mode_or_reported_count_survives():
    rows = [_legacy_row(), _row("3.0.3", "aiofiles", "synspec", 0)]
    assert len(dedupe_latest(rows)) == 2
    assert len(sorted(rows, key=jsonl_key)) == 2

    cells = row_to_csv(_legacy_row())
    assert set(cells) == set(CSV_COLUMNS)
    assert cells["mode"] == ""
    assert cells["reportedCount"] == ""
    assert cells["denominatorOk"] == ""
    assert cells["scoreExitCode"] == ""
    assert cells["experimentId"] == ""
    assert cells["configHash"] == ""


def test_legacy_row_with_null_mode_keys_like_a_missing_one():
    assert jsonl_key(dict(_legacy_row(), mode=None)) == jsonl_key(_legacy_row())


def test_row_to_csv_renders_the_new_columns():
    cells = row_to_csv(_row("3.0.3", "aiofiles", "direct", 0, reportedCount=211,
                            denominatorOk=False, scoreExitCode=137))
    assert cells["mode"] == "direct"
    assert cells["reportedCount"] == "211"
    assert cells["denominatorOk"] == "False"
    assert cells["scoreExitCode"] == "137"


def test_score_exit_code_zero_is_not_rendered_as_missing():
    """'' means unrecorded in this CSV, and exit 0 is a recorded success."""
    cells = row_to_csv(_row("3.0.3", "aiofiles", "direct", 0, scoreExitCode=0))
    assert cells["scoreExitCode"] == "0"


def test_rebuild_results_index_writes_new_columns(tmp_path):
    for version, row in (("3.0.2", _legacy_row()),
                         ("3.0.3", _row("3.0.3", "aiofiles", "synspec", 0,
                                        reportedCount=2, denominatorOk=True))):
        version_dir = tmp_path / version
        version_dir.mkdir()
        (version_dir / "results.jsonl").write_text(
            json.dumps(row) + "\n", encoding="utf-8")

    csv_path = rebuild_results_index(str(tmp_path))
    with open(csv_path, encoding="utf-8", newline="") as fh:
        written = list(csv.DictReader(fh))
        fh.seek(0)
        header = next(csv.reader(fh))

    assert header == CSV_COLUMNS
    assert header.index("mode") == header.index("rollout") + 1
    assert len(written) == 2
    assert [r["version"] for r in written] == ["3.0.2", "3.0.3"]
    assert [r["mode"] for r in written] == ["", "synspec"]
    raw = Path(csv_path).read_bytes()
    assert b"\r\n" not in raw
    assert raw.endswith(b"\n")


def test_rebuild_results_index_supports_curated_nested_layout_and_output(tmp_path):
    campaign = tmp_path / "campaign-a"
    campaign.mkdir()
    (campaign / "results.jsonl").write_text(
        json.dumps(_row("3.0.3", "aiofiles", "synspec", 0)) + "\n",
        encoding="utf-8",
    )
    output = tmp_path / "generated.csv"
    assert rebuild_results_index(str(tmp_path), str(output)) == str(output)
    with open(output, encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    assert rows[0]["task"] == "aiofiles"


def test_concurrent_jsonl_updates_do_not_lose_rows(tmp_path):
    version_dir = tmp_path / "3.0.3"
    version_dir.mkdir()
    rows = [
        _row("3.0.3", f"task-{i}", "synspec", 0,
             experimentId="campaign", configHash="c" * 64)
        for i in range(12)
    ]
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda row: index.update_results_jsonl(str(version_dir), row), rows))
    written = index.read_jsonl(str(version_dir / "results.jsonl"))
    assert {row["task"] for row in written} == {row["task"] for row in rows}


@pytest.mark.parametrize(
    "bad_line",
    [
        "{not-json}\n",
        "[1, 2, 3]\n",
        '{"verdict":"valid","passRate":NaN}\n',
        b'{"task":"ok"}\n\xff\n',
    ],
)
def test_jsonl_update_aborts_without_erasing_malformed_rows(tmp_path, bad_line):
    version_dir = tmp_path / "3.0.3"
    version_dir.mkdir()
    path = version_dir / "results.jsonl"
    prefix = (json.dumps(_row("3.0.3", "old", "synspec", 0)) + "\n").encode()
    suffix = bad_line if isinstance(bad_line, bytes) else bad_line.encode()
    original = prefix + suffix
    path.write_bytes(original)

    with pytest.raises(ValueError, match="invalid JSONL row"):
        index.update_results_jsonl(
            str(version_dir), _row("3.0.3", "new", "synspec", 0)
        )
    assert path.read_bytes() == original


def test_index_cli_requires_full_host_owned_identity(tmp_path):
    run_root = _clean_run(tmp_path)
    with pytest.raises(SystemExit) as exc:
        index.main([
            "--run-root", str(run_root),
            "--version", "3.0.3",
            "--task", "aiofiles",
        ])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--experiment-id", ""),
        ("--model", "   "),
        ("--version", "../escape"),
        ("--task", "a/b"),
    ],
)
def test_index_cli_rejects_blank_or_unsafe_identity(
    tmp_path, flag, value
):
    run_root = _clean_run(tmp_path)
    args = [
        "--run-root", str(run_root),
        "--version", "3.0.3",
        "--task", "aiofiles",
        "--mode", "synspec",
        "--experiment-id", "campaign",
        "--config-hash", "a" * 64,
        "--opencode-config-hash", "b" * 64,
        "--model", "provider/model",
        "--seed", "0",
        "--egress", "open",
    ]
    args[args.index(flag) + 1] = value
    with pytest.raises(SystemExit) as exc:
        index.parse_args(args)
    assert exc.value.code == 2


def test_index_cli_persists_full_identity_and_environment(tmp_path):
    run_root = _clean_run(tmp_path)
    build_path = (
        run_root / "_ocdata" / "ss_build_logs" / "ss_build_result.json"
    )
    build = json.loads(build_path.read_text(encoding="utf-8"))
    build.update(
        {
            "task": "aiofiles",
            "ss_version": "3.0.3",
            "mode": "synspec",
            "model": "provider/model",
            "seed": "7",
            "rollout_index": 0,
        }
    )
    build_path.write_text(json.dumps(build), encoding="utf-8")
    smoke_root = tmp_path / "results"
    rc = index.main([
        "--run-root", str(run_root),
        "--version", "3.0.3",
        "--task", "aiofiles",
        "--mode", "synspec",
        "--rollout", "0",
        "--experiment-id", "campaign",
        "--config-hash", "A" * 64,
        "--opencode-config-hash", "B" * 64,
        "--model", "provider/model",
        "--seed", "7",
        "--egress", "open",
        "--smoke-root", str(smoke_root),
    ])
    assert rc == 0
    row = index.read_jsonl(str(smoke_root / "3.0.3" / "results.jsonl"))[0]
    assert row["experimentId"] == "campaign"
    assert row["configHash"] == "a" * 64
    assert row["opencodeConfigHash"] == "b" * 64
    assert row["model"] == "provider/model"
    assert row["seed"] == 7
    assert row["egress"] == "open"
    assert row["verdict"] == "valid"
