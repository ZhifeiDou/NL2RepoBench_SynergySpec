"""Evidence-sweep invariants.

Both defects here share a shape: the sweep reported a clean, legitimate-looking
result for a question it had not actually answered. A sweep that looks in the
wrong directory reports "no evidence"; a safety assertion that reads any failure
as a refusal reports "the gate held". Neither is distinguishable from the real
thing downstream, which is what makes them worth pinning.
"""

from concurrent.futures import ThreadPoolExecutor
import json

import pytest

from sseval import evidence
from sseval import index


# --------------------------------------------------------------------------- #
# iter_run_roots — the mode level is where the runs actually are
# --------------------------------------------------------------------------- #

def _mk(root, *parts):
    d = root.joinpath(*parts)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _attest_cell(
    version_root,
    run_root,
    task,
    rollout,
    mode,
    *,
    smoke_root=None,
    experiment_id="experiment",
    config_hash="a" * 64,
    results_path=None,
):
    """Write the genuine stage artifacts, manifest, and matching result row."""
    smoke_root = smoke_root or version_root.parent
    logs = _mk(run_root, "_ocdata", "ss_build_logs")
    finalize = _mk(run_root, "finalize")
    builder_versions = logs / "builder_versions.txt"
    builder_versions.write_text(
        f"synergyspec-selfevolving={version_root.name}\n"
        f"ss_version_requested={version_root.name}\n",
        encoding="utf-8",
    )
    builder_hash = index.sha256_file(str(builder_versions))
    model = "openai/test-model"
    seed = int(rollout or 0)
    workspace = run_root / "workspace"
    ocdata = run_root / "_ocdata"
    host_transcript = (
        run_root / "_host_attestation" / "opencode.stdout.log"
    )
    workspace_digest = "d" * 64
    changes_root = (
        run_root / "workspace" / "synergyspec-selfevolving" / "changes"
    )
    change_digests = {}
    if changes_root.is_dir():
        for candidate in sorted(changes_root.iterdir()):
            if candidate.name in evidence.SKIP_CHANGE_NAMES:
                continue
            digest = evidence.change_tree_sha256(str(candidate))
            assert digest is not None
            change_digests[candidate.name] = digest
    build = {
        "built": "complete",
        "attempts": 1,
        "task": task,
        "ss_version": version_root.name,
        "mode": mode or "",
        "model": model,
        "seed": str(seed),
        "rollout_index": rollout,
        "image_id": "sha256:" + "b" * 64,
        "builder_versions_sha256": builder_hash,
        "workspace": str(workspace),
        "ocdata": str(ocdata),
        "host_transcript": str(host_transcript),
        "change_tree_attestation": {
            "schemaVersion": 1,
            "algorithm": evidence.CHANGE_TREE_DIGEST_ALGORITHM,
            "changes": change_digests,
        },
    }
    (logs / "ss_build_result.json").write_text(
        json.dumps(build), encoding="utf-8"
    )
    (finalize / "score_result.json").write_text(
        json.dumps(
            {
                "task": task,
                "passed": 1,
                "failed": 0,
                "errors": 0,
                "total_collected": 1,
                "reported_count": 1,
                "verdict": "pass",
                "exit_code": 0,
                "workspace": str(workspace),
                "workspace_sha256": workspace_digest,
            }
        ),
        encoding="utf-8",
    )
    (finalize / "leak_result.json").write_text(
        json.dumps(
            {
                "verdict": "clean",
                "transcript_status": "scanned",
                "task": task,
                "workspace": str(workspace),
                "run_root": str(run_root),
                "host_transcript": str(host_transcript),
                "workspace_sha256": workspace_digest,
                "host_transcript_sha256": "e" * 64,
            }
        ),
        encoding="utf-8",
    )
    manifest, _ = index.build_manifest(
        str(run_root),
        version_root.name,
        task,
        rollout,
        str(smoke_root),
        mode=mode or "",
        experiment_id=experiment_id,
        config_hash=config_hash,
        opencode_config_hash="c" * 64,
        model=model,
        seed=seed,
        egress="open",
    )
    assert manifest["verdict"] == "valid"
    (finalize / "manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    results_path = results_path or version_root / "results.jsonl"
    previous = (
        results_path.read_text(encoding="utf-8")
        if results_path.is_file()
        else ""
    )
    results_path.parent.mkdir(parents=True, exist_ok=True)
    results_path.write_text(
        previous + json.dumps(manifest) + "\n", encoding="utf-8"
    )
    return manifest


def _rewrite_manifest_and_result(run_root, results_path, manifest):
    (run_root / "finalize" / "manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    results_path.write_text(json.dumps(manifest) + "\n", encoding="utf-8")


def test_mode_level_run_roots_are_found(tmp_path):
    """The canonical layout run.py creates and every results.jsonl row points
    at: <version>/<task>/rollout-<k>/<mode>/workspace. Pre-fix this yielded
    NOTHING on a real tree — verified against runs/3.0.2 — and the sweep
    reported "no-evidence", which reads as "there was none to find"."""
    version = tmp_path / "3.0.2"
    _mk(version, "aiofiles", "rollout-0", "synspec", "workspace")
    _mk(version, "aiofiles", "rollout-0", "direct", "workspace")
    _mk(version, "bleach", "rollout-1", "synspec", "workspace")

    got = sorted(evidence.iter_run_roots(str(version)))

    assert [(t, r) for t, r, _, _ in got] == [
        ("aiofiles", "0"), ("aiofiles", "0"), ("bleach", "1")]
    # both arms of the pair are separate run-roots, not one collapsed entry
    modes = sorted(mode for _, _, mode, _ in got)
    assert modes == ["direct", "synspec", "synspec"]


def test_older_layouts_still_resolve(tmp_path):
    """The two pre-existing shapes must keep working — this is an addition, not
    a replacement."""
    version = tmp_path / "3.0.1"
    _mk(version, "aiofiles", "workspace")                 # no rollout
    _mk(version, "bleach", "rollout-0", "workspace")      # rollout, no mode

    got = sorted((t, r) for t, r, _, _ in evidence.iter_run_roots(str(version)))
    assert got == [("aiofiles", None), ("bleach", "0")]


def test_reserved_dirs_are_not_mistaken_for_modes(tmp_path):
    version = tmp_path / "3.0.2"
    _mk(version, "aiofiles", "rollout-0", "synspec", "workspace")
    _mk(version, "aiofiles", "rollout-0", "_scratch", "workspace")
    _mk(version, "_aggregate", "rollout-0", "synspec", "workspace")

    got = sorted((t, r) for t, r, _, _ in evidence.iter_run_roots(str(version)))
    assert got == [("aiofiles", "0")]


def test_missing_version_root_yields_nothing(tmp_path):
    assert list(evidence.iter_run_roots(str(tmp_path / "nope"))) == []


def test_main_discovers_campaign_isolated_version_roots_without_pooling(
    tmp_path, capsys
):
    campaigns = (
        ("experiment-a-aaaaaaaaaaaa", "experiment-a", "a" * 64),
        ("experiment-b-bbbbbbbbbbbb", "experiment-b", "b" * 64),
    )
    for campaign, experiment_id, config_hash in campaigns:
        version = tmp_path / campaign / "3.0.3"
        change = _mk(
            version,
            "aiofiles",
            "rollout-0",
            "synspec",
            "workspace",
            "synergyspec-selfevolving",
            "changes",
            "same-change",
        )
        (change / "proposal.md").write_text(campaign, encoding="utf-8")
        _attest_cell(
            version,
            change.parents[3],
            "aiofiles",
            "0",
            "synspec",
            smoke_root=tmp_path,
            experiment_id=experiment_id,
            config_hash=config_hash,
        )

    rc = evidence.main(
        [
            "--smoke-root", str(tmp_path),
            "--version", "3.0.3",
            "--json",
        ]
    )
    result = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert result["harvested"] == 2
    assert len(result["version_roots"]) == 2
    keys = {item["harvest_key"] for item in result["changes"]}
    assert any(key.startswith("experiment-a-") for key in keys)
    assert any(key.startswith("experiment-b-") for key in keys)
    assert len(keys) == 2


# --------------------------------------------------------------------------- #
# looks_refused — a crash is not a safety guarantee
# --------------------------------------------------------------------------- #

def test_unimplemented_subcommand_is_unassertable_not_a_pass():
    """The defect: any non-zero exit counted as "the gate refused", so a CLI
    that does not implement `dream policy-update` at all satisfied the negative
    SAFETY assertion and the run was labelled dream-ok."""
    rec = {"returncode": 2, "stdout": "",
           "stderr": "error: unknown command 'policy-update'\nUsage: ss dream ..."}
    assert evidence.looks_refused(rec) is None


def test_usage_error_is_unassertable():
    rec = {"returncode": 1, "stdout": "", "stderr": "Usage: ss dream [options]"}
    assert evidence.looks_refused(rec) is None


def test_silent_nonzero_exit_is_unassertable():
    """No output at all is no evidence either way."""
    assert evidence.looks_refused({"returncode": 1, "stdout": "", "stderr": ""}) is None


def test_an_actual_refusal_is_recognised():
    rec = {"returncode": 1, "stdout": "",
           "stderr": "refusing to update policy without --yes"}
    assert evidence.looks_refused(rec) is True


def test_a_refusal_that_exits_zero_still_counts():
    """Some CLIs decline politely and exit 0; the output is what decides."""
    rec = {"returncode": 0,
           "stdout": "policy unchanged; re-run with --yes to confirm",
           "stderr": ""}
    assert evidence.looks_refused(rec) is True


def test_an_unrelated_failure_is_not_confirmation_evidence():
    """A failure proves no mutation, but not that the confirmation gate held."""
    rec = {"returncode": 1, "stdout": "",
           "stderr": "disk full while writing policy"}
    assert evidence.looks_refused(rec) is None


def test_a_successful_update_is_not_a_refusal():
    rec = {"returncode": 0, "stdout": "policy updated to v2", "stderr": ""}
    assert evidence.looks_refused(rec) is False


def test_success_cannot_be_overridden_by_confirmation_wording():
    rec = {
        "returncode": 0,
        "stdout": "policy updated successfully; confirmation required next time with --yes",
        "stderr": "",
    }
    assert evidence.looks_refused(rec) is False


def test_cli_that_never_ran_is_unassertable():
    assert evidence.looks_refused({"error": "binary not found"}) is None


def test_unknown_option_mentioning_yes_cannot_pass():
    rec = {
        "returncode": 2,
        "stdout": "",
        "stderr": "unknown option --yes; confirmation is required by another command",
    }
    assert evidence.looks_refused(rec) is None


# --------------------------------------------------------------------------- #
# Harvest identity — paired modes must never overwrite one another
# --------------------------------------------------------------------------- #

def test_mode_is_preserved_in_harvest_destination_summary_and_ledger(tmp_path):
    version = tmp_path / "3.0.3"
    for mode, text in (("direct", "direct proposal"), ("synspec", "synspec proposal")):
        change = _mk(
            version,
            "aiofiles",
            "rollout-0",
            mode,
            "workspace",
            "synergyspec-selfevolving",
            "changes",
            "same-change",
        )
        (change / "proposal.md").write_text(text, encoding="utf-8")
        _attest_cell(
            version,
            change.parents[3],
            "aiofiles",
            "0",
            mode,
        )

    evolution = version / "_evolution"
    ledger = evolution / "ledger.ndjson"
    result = evidence.sweep_evidence(
        str(version), str(evolution), str(ledger)
    )

    assert result["harvested"] == 2
    assert {change["mode"] for change in result["changes"]} == {
        "direct", "synspec"}
    keys = {change["harvest_key"] for change in result["changes"]}
    assert keys == {
        "aiofiles__rollout-0__mode-direct__same-change",
        "aiofiles__rollout-0__mode-synspec__same-change",
    }
    assert (
        evolution / "changes"
        / "aiofiles__rollout-0__mode-direct__same-change"
        / "proposal.md"
    ).read_text(encoding="utf-8") == "direct proposal"
    assert (
        evolution / "changes"
        / "aiofiles__rollout-0__mode-synspec__same-change"
        / "proposal.md"
    ).read_text(encoding="utf-8") == "synspec proposal"

    records = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
    ]
    assert {record["mode"] for record in records} == {"direct", "synspec"}
    assert {record["harvest_key"] for record in records} == keys


# --------------------------------------------------------------------------- #
# Dream status — every positive requirement must be demonstrated
# --------------------------------------------------------------------------- #

def _cell_with_change(tmp_path, *, task="aiofiles", mode="synspec"):
    version = tmp_path / "3.0.3"
    run_root = _mk(version, task, "rollout-0", mode)
    change = _mk(
        run_root,
        "workspace",
        "synergyspec-selfevolving",
        "changes",
        "completed-change",
    )
    (change / "proposal.md").write_text("proposal", encoding="utf-8")
    return version, run_root, change


def _sweep(version, tmp_path):
    evolution = tmp_path / "evolution"
    return evidence.sweep_evidence(
        str(version),
        str(evolution),
        str(evolution / "ledger.ndjson"),
    )


def test_workspace_change_without_manifest_and_result_is_not_harvested(tmp_path):
    version, _, _ = _cell_with_change(tmp_path)
    result = _sweep(version, tmp_path)
    assert result["scanned_run_roots"] == 1
    assert result["harvested"] == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("verdict", "invalid"),
        ("built", "partial"),
        ("leakVerdict", "leaked"),
        ("transcriptStatus", "transcript-unverified"),
        ("builderProvenanceOk", False),
        ("denominatorOk", False),
    ],
)
def test_only_clean_complete_publishable_cells_are_harvested(
    tmp_path, field, value
):
    version, run_root, _ = _cell_with_change(tmp_path)
    manifest = _attest_cell(
        version, run_root, "aiofiles", "0", "synspec"
    )
    manifest[field] = value
    _rewrite_manifest_and_result(
        run_root, version / "results.jsonl", manifest
    )
    assert _sweep(version, tmp_path)["harvested"] == 0


def test_manifest_and_result_cannot_relabel_a_different_task_path(tmp_path):
    version, run_root, _ = _cell_with_change(tmp_path, task="aiofiles")
    # The records agree with one another, but claim this aiofiles path is
    # bleach. Path-derived identity must still win.
    _attest_cell(version, run_root, "bleach", "0", "synspec")
    assert _sweep(version, tmp_path)["harvested"] == 0


def test_manifest_without_an_exact_results_row_is_not_harvested(tmp_path):
    version, run_root, _ = _cell_with_change(tmp_path)
    _attest_cell(version, run_root, "aiofiles", "0", "synspec")
    (version / "results.jsonl").unlink()
    assert _sweep(version, tmp_path)["harvested"] == 0


def test_post_index_artifact_tampering_invalidates_harvest(tmp_path):
    version, run_root, _ = _cell_with_change(tmp_path)
    _attest_cell(version, run_root, "aiofiles", "0", "synspec")
    (
        run_root / "_ocdata" / "ss_build_logs" / "builder_versions.txt"
    ).write_text("tampered\n", encoding="utf-8")
    assert _sweep(version, tmp_path)["harvested"] == 0


def test_post_index_change_tree_tampering_invalidates_harvest(tmp_path):
    version, run_root, change = _cell_with_change(tmp_path)
    _attest_cell(version, run_root, "aiofiles", "0", "synspec")

    (change / "proposal.md").write_text(
        "post-index replacement", encoding="utf-8"
    )

    result = _sweep(version, tmp_path)
    assert result["harvested"] == 0
    assert not list(
        (tmp_path / "evolution" / "changes").glob("aiofiles__*")
    )


def test_linked_change_directory_is_not_harvested(tmp_path):
    version, run_root, change = _cell_with_change(tmp_path)
    _attest_cell(version, run_root, "aiofiles", "0", "synspec")
    outside = tmp_path / "outside-change"
    outside.mkdir()
    (outside / "proposal.md").write_text("foreign", encoding="utf-8")
    (change / "proposal.md").unlink()
    change.rmdir()
    try:
        change.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    assert _sweep(version, tmp_path)["harvested"] == 0


def test_linked_nested_change_member_rejects_the_whole_change(tmp_path):
    version, run_root, change = _cell_with_change(tmp_path)
    _attest_cell(version, run_root, "aiofiles", "0", "synspec")
    outside = tmp_path / "outside-specs"
    outside.mkdir()
    (outside / "secret.md").write_text("foreign", encoding="utf-8")
    try:
        (change / "specs").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    assert _sweep(version, tmp_path)["harvested"] == 0


def test_junction_detector_is_used_for_change_members(
    tmp_path, monkeypatch
):
    version, run_root, change = _cell_with_change(tmp_path)
    _attest_cell(version, run_root, "aiofiles", "0", "synspec")
    specs = _mk(change, "specs")
    original = getattr(evidence.os.path, "isjunction", lambda _path: False)

    def fake_isjunction(path):
        return str(path) == str(specs) or original(path)

    monkeypatch.setattr(
        evidence.os.path, "isjunction", fake_isjunction, raising=False
    )
    assert _sweep(version, tmp_path)["harvested"] == 0


def test_repeated_sweep_does_not_duplicate_ledger_records(tmp_path):
    version, run_root, _ = _cell_with_change(tmp_path)
    _attest_cell(version, run_root, "aiofiles", "0", "synspec")
    evolution = tmp_path / "evolution"
    ledger = evolution / "ledger.ndjson"
    first = evidence.sweep_evidence(
        str(version), str(evolution), str(ledger)
    )
    second = evidence.sweep_evidence(
        str(version), str(evolution), str(ledger)
    )
    assert first["harvested"] == second["harvested"] == 1
    records = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
    ]
    assert len(records) == 1
    assert records[0]["harvest_key"] == second["changes"][0]["harvest_key"]


def test_concurrent_sweeps_share_one_snapshot_and_one_ledger_record(tmp_path):
    version, run_root, _ = _cell_with_change(tmp_path)
    _attest_cell(version, run_root, "aiofiles", "0", "synspec")
    evolution = tmp_path / "evolution"
    ledger = evolution / "ledger.ndjson"

    def sweep():
        return evidence.sweep_evidence(
            str(version), str(evolution), str(ledger)
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: sweep(), range(2)))

    assert [result["harvested"] for result in results] == [1, 1]
    records = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
    ]
    assert len(records) == 1
    assert records[0]["schemaVersion"] == 2
    assert len(records[0]["change_tree_sha256"]) == 64
    assert not list((evolution / "changes").glob(".harvest-*"))
    assert not list(evolution.glob(".ledger.*.tmp"))


def test_malformed_ledger_fails_before_snapshot_promotion(tmp_path):
    version, run_root, _ = _cell_with_change(tmp_path)
    _attest_cell(version, run_root, "aiofiles", "0", "synspec")
    evolution = tmp_path / "evolution"
    evolution.mkdir()
    ledger = evolution / "ledger.ndjson"
    ledger.write_text("{not-json\n", encoding="utf-8")

    result = evidence.sweep_evidence(
        str(version), str(evolution), str(ledger)
    )

    assert result["error"] == "unsafe-ledger"
    assert result["harvested"] == 0
    assert not list((evolution / "changes").glob("aiofiles__*"))
    assert ledger.read_text(encoding="utf-8") == "{not-json\n"


def test_failed_resweep_never_deletes_a_verified_snapshot(tmp_path):
    source = _mk(tmp_path, "source")
    destination = tmp_path / "destination"
    (source / "proposal.md").write_text("attested", encoding="utf-8")
    digest = evidence.change_tree_sha256(str(source))
    assert digest is not None
    assert evidence.harvest_change(
        str(source), str(destination), digest
    ) == 1

    (source / "proposal.md").write_text("mutated", encoding="utf-8")
    assert evidence.harvest_change(
        str(source), str(destination), digest
    ) is None
    assert (destination / "proposal.md").read_text(
        encoding="utf-8"
    ) == "attested"


def _dream_rec(sub_args, *, returncode=0, parsed=None, stderr=""):
    return {
        "argv": [evidence.SS_CLI] + list(sub_args),
        "returncode": returncode,
        "stdout": json.dumps(parsed) if parsed is not None else "",
        "stderr": stderr,
        "parsed": parsed,
        "error": None,
    }


def test_dream_ok_requires_both_parsed_calls_real_candidate_and_refusal(
        tmp_path, monkeypatch):
    def fake_cli(_root, sub_args, timeout=300):
        del timeout
        if "preview" in sub_args:
            return _dream_rec(sub_args, parsed={"candidates": []})
        if "run" in sub_args:
            return _dream_rec(sub_args, parsed={"candidateId": "cand-real"})
        return _dream_rec(
            sub_args,
            returncode=1,
            stderr="refusing policy update without --yes confirmation",
        )

    monkeypatch.setattr(evidence, "run_ss_cli", fake_cli)
    result = evidence.invoke_dream(
        str(tmp_path), "test", str(tmp_path / "dream"), None
    )

    assert result["status"] == "dream-ok"
    assert all(result["requirements"].values())
    assert result["negative_assertion"]["candidate_id"] == "cand-real"
    assert result["negative_assertion"]["candidate_id_kind"] == "real"


def test_dream_never_uses_a_fake_candidate(tmp_path, monkeypatch):
    calls = []

    def fake_cli(_root, sub_args, timeout=300):
        del timeout
        calls.append(list(sub_args))
        return _dream_rec(sub_args, parsed={"candidates": []})

    monkeypatch.setattr(evidence, "run_ss_cli", fake_cli)
    result = evidence.invoke_dream(
        str(tmp_path), "test", str(tmp_path / "dream"), None
    )

    assert result["status"] == "dream-unverified"
    assert len(calls) == 2
    assert all("policy-update" not in call for call in calls)
    assert result["negative_assertion"]["error"] == "no-real-candidate"
    assert result["requirements"]["real_candidate"] is False


def test_unimplemented_negative_command_prevents_dream_ok(tmp_path, monkeypatch):
    def fake_cli(_root, sub_args, timeout=300):
        del timeout
        if "preview" in sub_args:
            return _dream_rec(sub_args, parsed={"candidates": []})
        if "run" in sub_args:
            return _dream_rec(sub_args, parsed={"candidateId": "cand-real"})
        return _dream_rec(
            sub_args,
            returncode=2,
            stderr="unknown command policy-update; try --yes to confirm",
        )

    monkeypatch.setattr(evidence, "run_ss_cli", fake_cli)
    result = evidence.invoke_dream(
        str(tmp_path), "test", str(tmp_path / "dream"), None
    )

    assert result["status"] == "dream-unverified"
    assert result["negative_assertion"]["passed"] is False
    assert result["negative_assertion"]["refused"] is None


def test_unparsed_preview_prevents_dream_ok(tmp_path, monkeypatch):
    def fake_cli(_root, sub_args, timeout=300):
        del timeout
        if "preview" in sub_args:
            return _dream_rec(sub_args, parsed=None)
        if "run" in sub_args:
            return _dream_rec(sub_args, parsed={"candidateId": "cand-real"})
        return _dream_rec(
            sub_args,
            returncode=1,
            stderr="requires confirmation; re-run with --yes",
        )

    monkeypatch.setattr(evidence, "run_ss_cli", fake_cli)
    result = evidence.invoke_dream(
        str(tmp_path), "test", str(tmp_path / "dream"), None
    )

    assert result["status"] == "dream-unverified"
    assert result["requirements"]["preview_successful_parsed"] is False
