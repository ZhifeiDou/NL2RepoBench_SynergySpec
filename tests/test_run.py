import json
import os
import re
import shlex
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from sseval import cli as cli_stage
from sseval import episode as episode_stage
from sseval import run as run_stage
from sseval import stage_config
from sseval.purity import check_purity

# A task that ships in the repo: run_cell reads its start.md and
# test_case_count.txt even under --dry-run, so the cell must name a real one.
TASK = "aiofiles"

CONFIG = """\
experiment:
  name: stage-order-test
  seed: 0
  rollouts: 1
  modes: {modes}
agent:
  ss_version: "0.0.0-test"
  model: test-model
paths:
  run_root: {run_root}
benchmark:
  tasks: [{task}]
"""

# Runner.sh() prints "  [<label>] <shlex-quoted command>"; the seed/purity lines
# of the dry-run branch use the same shape.
STAGE_LINE = re.compile(r"^\s*\[([a-z-]+)\] (.*)$")


def test_runtime_assets_fall_back_to_installed_wheel_data(tmp_path):
    source_root = tmp_path / "source-without-assets"
    source_root.mkdir()
    installed_root = tmp_path / "prefix" / "share" / "sseval"
    (installed_root / "benchmarks" / "nl2repo" / "tasks").mkdir(parents=True)
    script = installed_root / "scripts" / "ss_build.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/usr/bin/env bash\n", encoding="utf-8")

    assert run_stage.resolve_runtime_root(
        source_root=source_root,
        installed_data_root=installed_root,
    ) == installed_root.resolve()


def test_regular_tree_attestation_changes_with_candidate_bytes(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "pkg").mkdir(parents=True)
    source = workspace / "pkg" / "core.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")

    first = run_stage.regular_tree_sha256(workspace)
    assert first == run_stage.regular_tree_sha256(workspace)
    source.write_text("VALUE = 2\n", encoding="utf-8")
    assert run_stage.regular_tree_sha256(workspace) != first


def _dry_run(tmp_path, monkeypatch, capsys, modes="[synspec]", agent_extra=""):
    """Drive the real run.main() with --dry-run in-process; return its stdout.

    --dry-run prints every stage command and executes none of them, and the
    workspace/copy/purity block is skipped wholesale, so this touches nothing
    outside tmp_path (it only READS the benchmark task's seed files). The bash
    wrapper is pinned to empty so the printed build command is the same on the
    Windows host as in CI instead of gaining a `wsl -d Ubuntu --` prefix.
    """
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    cfg = tmp_path / "experiment.yaml"
    occonfig = tmp_path / "occonfig"
    occonfig.mkdir(exist_ok=True)
    (occonfig / "opencode.json").write_text("{}\n", encoding="utf-8")
    text = CONFIG.format(
        modes=modes, run_root=(tmp_path / "runs").as_posix(), task=TASK
    )
    if agent_extra:
        text = text.replace(
            "  model: test-model\n",
            "  model: test-model\n" + agent_extra,
        )
    cfg.write_text(text, encoding="utf-8")
    rc = run_stage.main([
        "--config", str(cfg),
        "--opencode-config-dir", str(occonfig),
        "--dry-run",
    ])
    out = capsys.readouterr().out
    assert rc == 0, out
    return out


def _stages(out):
    """[(label, command), ...] in printed order."""
    matched = (STAGE_LINE.match(line) for line in out.splitlines())
    return [(m.group(1), m.group(2)) for m in matched if m]


def _labels(out):
    return [label for label, _ in _stages(out)]


def _command(out, label):
    """The single command printed for `label` (fails loudly on 0 or 2+)."""
    hits = [cmd for lbl, cmd in _stages(out) if lbl == label]
    assert len(hits) == 1, f"expected one {label} stage, got {len(hits)}"
    return hits[0]


def _flag(command, name):
    """Value passed to `--name` in a printed stage command."""
    argv = shlex.split(command)
    assert name in argv, f"{name} missing from: {command}"
    return argv[argv.index(name) + 1]


def _cell_blocks(out):
    """stdout split into one chunk per '== cell' header, header line included."""
    blocks = []
    for line in out.splitlines():
        if line.startswith("== cell "):
            blocks.append([])
        if blocks:
            blocks[-1].append(line)
    return ["\n".join(b) for b in blocks]


# ---- Stage order (the leak-gate-before-score invariant) ----

def test_leak_gate_runs_before_score(tmp_path, monkeypatch, capsys):
    """The completed candidate must be attested before any grading/normalizing
    stage can attach a score to it."""
    labels = _labels(_dry_run(tmp_path, monkeypatch, capsys))
    assert labels.index("leak-gate") < labels.index("score")


def test_dry_run_prints_the_documented_pipeline_order(tmp_path, monkeypatch, capsys):
    """docs/PROTOCOL.md publishes this sequence; pin it so the doc and the
    runner cannot drift apart again."""
    assert _labels(_dry_run(tmp_path, monkeypatch, capsys)) == [
        "seed",
        "purity",
        "build",
        "trajectory",
        "leak-gate",
        "score",
        "episode",
        "index",
    ]


def test_leak_gate_and_score_audit_the_same_workspace(tmp_path, monkeypatch, capsys):
    """The gate and scorer must identify the same candidate workspace."""
    out = _dry_run(tmp_path, monkeypatch, capsys)
    gate_ws = _flag(_command(out, "leak-gate"), "--workspace")
    score_ws = _flag(_command(out, "score"), "--workspace")
    assert gate_ws == score_ws
    assert _flag(_command(out, "build"), "--workspace").endswith("workspace")


def test_build_and_gate_share_a_host_only_transcript_path(
    tmp_path, monkeypatch, capsys
):
    out = _dry_run(tmp_path, monkeypatch, capsys)
    build = _command(out, "build")
    gate = _command(out, "leak-gate")

    host = _flag(build, "--host-transcript")
    assert _flag(gate, "--host-transcript") == host
    assert "_host_attestation" in host
    assert host != _flag(build, "--workspace")
    assert host != _flag(build, "--ocdata")
    assert _flag(gate, "--transcript") == _flag(build, "--ocdata")


def test_stage_order_holds_for_every_cell(tmp_path, monkeypatch, capsys):
    """One cell proves the sequence exists; every cell proves it is not an
    artifact of the first iteration."""
    out = _dry_run(tmp_path, monkeypatch, capsys, modes="[direct, synspec]")
    blocks = _cell_blocks(out)
    assert len(blocks) == 2
    for block in blocks:
        labels = _labels(block)
        assert labels.index("leak-gate") < labels.index("score")


# ---- The published diagram must agree with the runner, not just the test above ----

PROTOCOL_MD = Path(__file__).resolve().parents[1] / "docs" / "PROTOCOL.md"

# The markdown is hand-edited (and concurrently, by other agents), so every
# pattern here is deliberately loose: fences may carry an info string, the
# heading may be reworded around the word "Pipeline", arrows may be "->", "-->"
# or "→", stages wrap across lines, and each stage may trail a parenthetical
# aside like "(Docker, 3 mounts)". None of that may break the guard, and none of
# it may let a REORDERED or RENAMED stage through.
_FENCE = re.compile(r"^\s*(?:```|~~~)")
_PIPELINE_HEADING = re.compile(r"^\s*#{1,6}\s*pipeline\b", re.IGNORECASE)
_ARROW = re.compile(r"-+>|=+>|→|⇒")
_ASIDE = re.compile(r"\([^()]*\)")
_WORD = re.compile(r"[a-z0-9]+")


def _fenced_blocks(text):
    """[(line index of the opening fence, block body), ...] for every fence."""
    blocks, open_at, body = [], None, []
    for i, line in enumerate(text.splitlines()):
        if _FENCE.match(line):
            if open_at is None:
                open_at, body = i, []
            else:
                blocks.append((open_at, "\n".join(body)))
                open_at = None
        elif open_at is not None:
            body.append(line)
    return blocks


def _pipeline_block(text):
    """The fenced pipeline diagram, located by marker rather than by position.

    Preference order: the first arrow-bearing fenced block after a
    "## Pipeline"-ish heading, else the file's only arrow-bearing block. Failing
    to find it RAISES with what was seen — a guard that skips when it cannot
    find its subject is not a guard, it is a green test protecting nothing.
    """
    lines = text.splitlines()
    headings = [i for i, line in enumerate(lines) if _PIPELINE_HEADING.match(line)]
    arrowed = [(i, b) for i, b in _fenced_blocks(text) if _ARROW.search(b)]
    if not arrowed:
        raise AssertionError(
            f"{PROTOCOL_MD}: found no fenced block containing a `->` pipeline "
            f"({len(_fenced_blocks(text))} fenced block(s) in the file). This "
            "test guards that diagram against drifting from run.py; if the "
            "diagram moved, repoint this parser — do not delete or skip it."
        )
    if headings:
        after = [b for i, b in arrowed if i > headings[0]]
        if after:
            return after[0]
    if len(arrowed) == 1:
        return arrowed[0][1]
    raise AssertionError(
        f"{PROTOCOL_MD}: {len(arrowed)} fenced blocks contain arrows and none "
        "of them follows a `## Pipeline` heading, so the pipeline diagram "
        "cannot be identified unambiguously."
    )


def _documented_stages():
    """Stage phrases parsed out of PROTOCOL.md's pipeline diagram, in order.

    Each phrase is a token list ("leak gate" -> ["leak", "gate"]) so the
    comparison never depends on the doc's spacing, casing or hyphenation.
    """
    if not PROTOCOL_MD.exists():
        raise AssertionError(
            f"{PROTOCOL_MD} is missing; the pipeline order it publishes is "
            "unguarded until it is restored."
        )
    prose = " ".join(_pipeline_block(PROTOCOL_MD.read_text(encoding="utf-8")).split())
    for _ in range(5):  # bounded: strips nested asides without looping forever
        stripped = _ASIDE.sub(" ", prose)
        if stripped == prose:
            break
        prose = stripped
    phrases = [_WORD.findall(part.lower()) for part in _ARROW.split(prose)]
    phrases = [p for p in phrases if p]
    if len(phrases) < 2:
        raise AssertionError(
            f"{PROTOCOL_MD}: the pipeline block parsed to {len(phrases)} "
            f"stage(s), which cannot be a pipeline. Block was:\n{prose}"
        )
    return phrases


def _as_runner_label(phrase, labels):
    """Map a documented phrase onto the runner label it names, or echo it back.

    Match is "the label's words start the phrase", so prose that names a stage
    and then elaborates ("trajectory export", "episode records") still resolves,
    while a phrase naming no stage the runner emits comes back unchanged and
    fails the comparison loudly instead of being dropped.
    """
    for label in sorted(labels, key=lambda item: -len(_WORD.findall(item))):
        want = _WORD.findall(label.lower())
        if phrase[: len(want)] == want:
            return label
    return " ".join(phrase)


def test_protocol_diagram_matches_the_stages_the_runner_emits(
    tmp_path, monkeypatch, capsys
):
    """test_dry_run_prints_the_documented_pipeline_order pins run.py against a
    list hardcoded HERE, so docs/PROTOCOL.md's published diagram could be
    reordered, renamed or truncated with the suite staying green — and that
    diagram is what a reader reproduces from. Parse it and compare it to what
    --dry-run actually prints."""
    labels = _labels(_dry_run(tmp_path, monkeypatch, capsys))
    documented = [_as_runner_label(p, labels) for p in _documented_stages()]
    assert documented == labels, (
        "docs/PROTOCOL.md's pipeline diagram disagrees with the stages "
        f"`sseval run --dry-run` emits.\n  documented: {documented}\n  "
        f"runner:     {labels}"
    )


def test_the_protocol_guard_fails_loudly_when_the_diagram_is_unparseable():
    """A guard that degrades to a skip when the markdown changes shape protects
    nothing; pin the failure mode itself."""
    for text in ("", "# Experiment protocol\n\nNo diagram here.\n",
                 "## Pipeline\n\n```\nseed then purity then score\n```\n"):
        try:
            _pipeline_block(text)
        except AssertionError as exc:
            assert "PROTOCOL.md" in str(exc)
        else:
            raise AssertionError(f"unparseable input parsed silently: {text!r}")


# ---- Explicit --mode into the index stage ----

def test_index_stage_receives_mode(tmp_path, monkeypatch, capsys):
    """index's fallback reads mode out of ss_build_result.json, which sits in
    the agent-writable _ocdata dir; the cell loop already knows which mode built
    this run_root, and mode is part of the results.jsonl identity key — a wrong
    one makes the synspec row overwrite its own direct control."""
    out = _dry_run(tmp_path, monkeypatch, capsys)
    assert _flag(_command(out, "index"), "--mode") == "synspec"


def test_index_mode_matches_the_cell_it_indexes(tmp_path, monkeypatch, capsys):
    """A hardcoded --mode would pass the test above; this pins it to the cell."""
    out = _dry_run(tmp_path, monkeypatch, capsys, modes="[direct, synspec]")
    modes = []
    for block in _cell_blocks(out):
        cell_mode = re.search(r"mode=(\S+)", block).group(1)
        modes.append((cell_mode, _flag(_command(block, "index"), "--mode")))
    assert modes == [("direct", "direct"), ("synspec", "synspec")]


def test_index_stage_receives_the_full_identity_key(tmp_path, monkeypatch, capsys):
    """Cell labels plus experiment/config identity must reach the index."""
    cmd = _command(_dry_run(tmp_path, monkeypatch, capsys), "index")
    assert _flag(cmd, "--version") == "0.0.0-test"
    assert _flag(cmd, "--task") == TASK
    assert _flag(cmd, "--mode") == "synspec"
    assert _flag(cmd, "--rollout") == "0"
    assert _flag(cmd, "--experiment-id") == "stage-order-test"
    assert len(_flag(cmd, "--config-hash")) == 64
    assert _flag(cmd, "--model") == "test-model"
    assert _flag(cmd, "--seed") == "0"
    assert _flag(cmd, "--egress") == "open"


def test_learning_runs_only_after_golden_objective_is_assembled(
    tmp_path, monkeypatch, capsys
):
    out = _dry_run(
        tmp_path,
        monkeypatch,
        capsys,
        agent_extra="  with_learn: true\n  sequential_lineage: true\n",
    )
    labels = _labels(out)
    assert labels.index("score") < labels.index("episode") < labels.index("learn")
    assert labels.index("learn") < labels.index("index")
    learn = _command(out, "learn")
    assert "--learn-only" in shlex.split(learn)
    assert _flag(learn, "--golden-objective").endswith("objective.json")
    assert "--with-learn" in shlex.split(_command(out, "build"))


def test_build_script_has_no_pre_score_learning_call_and_stages_golden_evidence():
    script = (
        Path(__file__).resolve().parents[1] / "scripts" / "ss_build.sh"
    ).read_text(encoding="utf-8")
    executable_lines = [
        line.strip()
        for line in script.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert "maybe_learn" not in executable_lines
    assert "maybe_learn() {" not in script
    assert "maybe_learn_post_score() {" in script
    assert 'learn_outcome="deferred-to-post-score"' in script
    assert "golden_objective_is_verified" in script
    assert '"$rollout_index" "$model" "$seed" "$workspace"' in script
    assert 'obj.get("physicalCellAttested") is not True' in script
    assert (
        "learner_workspace_sha256 = stable_tree_digest("
        "learner_workspace_path)"
        in script
    )
    assert (
        "current learning workspace bytes do not match scored workspace"
        in script
    )
    assert (
        "learning workspace must be a distinct real .learning-* child"
        in script
    )
    assert "def assert_safe_parents(path):" in script
    assert 'getattr(info, "st_file_attributes", 0)' in script
    assert 'getattr(os, "O_NOFOLLOW", 0)' in script
    assert "descriptor_before = os.fstat(fd)" in script
    assert "descriptor_after = os.fstat(fd)" in script
    assert 'cp -f "$golden_objective" "$golden_dir/objective.json"' in script
    assert "test-evidence/sseval-golden/objective.json" in script
    assert '"${golden_objective}:${golden_mount_target}:ro"' in script


def test_golden_validator_rejects_a_different_learning_workspace(tmp_path):
    script = (
        Path(__file__).resolve().parents[1] / "scripts" / "ss_build.sh"
    ).read_text(encoding="utf-8")
    lines = script.splitlines()
    start = next(
        index + 1
        for index, line in enumerate(lines)
        if '"$rollout_index" "$model" "$seed" "$workspace" <<\'PY\''
        in line
    )
    end = lines.index("PY", start)
    validator = "\n".join(lines[start:end])

    run_root = tmp_path / "run"
    finalize = run_root / "finalize"
    workspace = run_root / "workspace"
    learner = run_root / ".learning-test"
    logs = run_root / "_ocdata" / "ss_build_logs"
    transcript = (
        run_root / "_host_attestation" / "opencode.stdout.log"
    )
    for directory in (
        finalize,
        workspace,
        learner,
        logs,
        transcript.parent,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    for directory in (workspace, learner):
        (directory / "candidate.py").write_text(
            "ANSWER = 42\n", encoding="utf-8"
        )
    transcript.write_text("agent output\n", encoding="utf-8")

    build_path = logs / "ss_build_result.json"
    score_path = finalize / "score_result.json"
    leak_path = finalize / "leak_result.json"
    workspace_sha = run_stage.regular_tree_sha256(workspace)
    transcript_sha = run_stage.regular_file_sha256(transcript)
    build_path.write_text(
        json.dumps(
            {
                "task": TASK,
                "ss_version": "3.0.3",
                "mode": "synspec",
                "rollout_index": 0,
                "model": "test-model",
                "seed": "0",
                "built": "complete",
                "success": True,
                "workspace": str(workspace),
                "ocdata": str(run_root / "_ocdata"),
                "host_transcript": str(transcript),
            }
        ),
        encoding="utf-8",
    )
    score_path.write_text(
        json.dumps(
            {
                "task": TASK,
                "workspace": str(workspace),
                "workspace_sha256": workspace_sha,
            }
        ),
        encoding="utf-8",
    )
    leak_path.write_text(
        json.dumps(
            {
                "task": TASK,
                "workspace": str(workspace),
                "run_root": str(run_root),
                "host_transcript": str(transcript),
                "workspace_sha256": workspace_sha,
                "host_transcript_sha256": transcript_sha,
            }
        ),
        encoding="utf-8",
    )
    objective_path = finalize / "objective.json"
    objective_path.write_text(
        json.dumps(
            {
                "schemaVersion": 3,
                "physicalCellAttested": True,
                "runRoot": str(run_root),
                "finalizeDir": str(finalize),
                "workspace": str(workspace),
                "hostTranscript": str(transcript),
                "buildResultSha256": run_stage.regular_file_sha256(
                    build_path
                ),
                "scoreResultSha256": run_stage.regular_file_sha256(
                    score_path
                ),
                "leakResultSha256": run_stage.regular_file_sha256(leak_path),
                "workspaceSha256": workspace_sha,
                "hostTranscriptSha256": transcript_sha,
                "task": TASK,
                "version": "3.0.3",
                "mode": "synspec",
                "rollout": "0",
                "passed": 1,
                "failed": 0,
                "errors": 0,
                "totalCollected": 1,
                "reportedCount": 1,
                "denominatorOk": True,
                "passRate": 1.0,
                "scoreVerdict": "pass",
                "scoreExitCode": 0,
                "scoreIdentityOk": True,
                "buildAttested": True,
                "verified": True,
                "leakVerdict": "clean",
                "transcriptStatus": "scanned",
            }
        ),
        encoding="utf-8",
    )
    command = [
        sys.executable,
        "-c",
        validator,
        str(objective_path),
        str(build_path),
        TASK,
        "3.0.3",
        "synspec",
        "0",
        "test-model",
        "0",
        str(learner),
    ]

    valid = subprocess.run(
        command, text=True, capture_output=True, timeout=30
    )
    assert valid.returncode == 0, valid.stderr

    source_workspace = subprocess.run(
        [*command[:-1], str(workspace)],
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert source_workspace.returncode != 0
    assert (
        "learning workspace must be a distinct real .learning-* child"
        in source_workspace.stderr
    )

    learner_file = learner / "candidate.py"
    learner_file.unlink()
    try:
        os.link(workspace / "candidate.py", learner_file)
    except (OSError, NotImplementedError):
        learner_file.write_text("ANSWER = 42\n", encoding="utf-8")
    else:
        hardlinked = subprocess.run(
            command, text=True, capture_output=True, timeout=30
        )
        assert hardlinked.returncode != 0
        learner_file.unlink()
        learner_file.write_text("ANSWER = 42\n", encoding="utf-8")

    (learner / "candidate.py").write_text(
        "DIFFERENT = True\n", encoding="utf-8"
    )
    foreign = subprocess.run(
        command, text=True, capture_output=True, timeout=30
    )
    assert foreign.returncode != 0
    assert (
        "current learning workspace bytes do not match scored workspace"
        in foreign.stderr
    )


def test_build_wrapper_uses_owned_immutable_container_id_for_lifecycle():
    script = (
        Path(__file__).resolve().parents[1] / "scripts" / "ss_build.sh"
    ).read_text(encoding="utf-8")

    assert '--label "${container_owner_label}=${container_owner_token}"' in script
    assert "secrets.token_hex(32)" in script
    assert '--cidfile "$container_cidfile"' in script
    assert 'container_cidfile="${shell_lock_dir}/container.cid"' in script
    assert 'cid_id="$(read_container_cidfile 2>/dev/null || true)"' in script
    assert 'recover_owned_container_id()' in script
    assert '--filter "label=${container_owner_label}=${container_owner_token}"' in script
    start = script[script.index("start_fresh_container() {"):]
    potential_live_at = start.index("container_started=1")
    assert potential_live_at < start.index('out="$("${docker_run[@]}"')
    assert potential_live_at < start.index('cid_id="$(read_container_cidfile')
    assert '"$container_id" 2>/dev/null' in script
    assert 'docker rm -f "$owned_id"' in script
    assert 'docker rm -f "$container_name"' not in script
    assert "docker inspect -f '{{.Id}}' \"$container_name\"" not in script
    assert '    "$container_id"\n  )' in script


def test_build_wrapper_confirms_cleanup_before_any_trusted_persistence():
    script = (
        Path(__file__).resolve().parents[1] / "scripts" / "ss_build.sh"
    ).read_text(encoding="utf-8")

    cleanup = script[
        script.index("cleanup_container() {"):script.index("exit_by_policy() {")
    ]
    assert 'if ! docker rm -f "$owned_id"' in cleanup
    assert "docker info >/dev/null" in cleanup
    assert "docker ps -a --no-trunc" in cleanup
    assert "clear_confirmed_container_state" in cleanup

    write_result = script[
        script.index("write_result() {"):script.index("write_learn_result() {")
    ]
    assert write_result.index("trusted_persistence_allowed") < write_result.index(
        "render_change_tree_attestation"
    )

    finish = script[script.index("finish() {"):script.index("on_signal() {")]
    cleanup_at = finish.index("if ! cleanup_container")
    for operation in (
        "workspace_changed_since_init",
        "seal_host_transcript",
        "write_result",
        "release_shell_lock",
    ):
        assert cleanup_at < finish.index(operation)

    learn = script[
        script.index("maybe_learn_post_score() {"):
        script.index('direct_first_prompt="')
    ]
    episode_at = learn.index('"post-score self-evolution episode"')
    cleanup_at = learn.index("if ! cleanup_container", episode_at)
    for operation in (
        'copied_hash="$(sha256sum',
        'cmp -s "$result_file"',
        "write_learn_result",
    ):
        assert cleanup_at < learn.index(operation, cleanup_at)

    assert "cleanup_unconfirmed_exit=70" in script
    assert "leaving workspace lock in place" in script


def test_build_wrapper_runtime_failure_persists_parseable_result(tmp_path):
    """Execute the early failure path so heredoc/function-boundary regressions
    cannot pass merely because ``bash -n`` accepts the file."""
    config = tmp_path / "config"
    ocdata = tmp_path / "ocdata"
    config.mkdir()
    ocdata.mkdir()
    script = Path(__file__).resolve().parents[1] / "scripts" / "ss_build.sh"
    proc = subprocess.run(
        [
            "bash",
            run_stage.win_to_wsl(script),
            "--ss-version", "0.0.0-test",
            "--task", TASK,
            "--workspace", run_stage.win_to_wsl(tmp_path / "missing"),
            "--ocdata", run_stage.win_to_wsl(ocdata),
            "--host-transcript",
            run_stage.win_to_wsl(tmp_path / "host" / "opencode.stdout.log"),
            "--config", run_stage.win_to_wsl(config),
            "--model", "test-model",
            "--fallback-model", "test-model",
            "--strict-exit",
        ],
        text=True,
        capture_output=True,
        timeout=30,
    )
    result_path = ocdata / "ss_build_logs" / "ss_build_result.json"

    assert proc.returncode == 1, proc.stderr
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["built"] == "failed"
    assert result["success"] is False
    assert result["last_reason"] == "workspace directory not found: " + str(
        run_stage.win_to_wsl(tmp_path / "missing")
    )
    assert result["change_tree_attestation"] == {
        "schemaVersion": 1,
        "algorithm": "sseval-change-tree-sha256-v1",
        "changes": {},
    }
    assert not (tmp_path / "missing.ss-build-lock").exists()


def test_build_wrapper_seals_change_tree_digest_before_index(tmp_path):
    config = tmp_path / "config"
    ocdata = tmp_path / "ocdata"
    workspace = tmp_path / "workspace"
    change = (
        workspace
        / "synergyspec-selfevolving"
        / "changes"
        / "completed-change"
    )
    for path in (config, ocdata, change):
        path.mkdir(parents=True, exist_ok=True)
    (workspace / "start.md").write_text("task\n", encoding="utf-8")
    (change / "proposal.md").write_text("sealed\n", encoding="utf-8")
    script = Path(__file__).resolve().parents[1] / "scripts" / "ss_build.sh"

    proc = subprocess.run(
        [
            "bash",
            run_stage.win_to_wsl(script),
            "--ss-version", "0.0.0-test",
            "--task", TASK,
            "--workspace", run_stage.win_to_wsl(workspace),
            "--ocdata", run_stage.win_to_wsl(ocdata),
            "--host-transcript",
            run_stage.win_to_wsl(tmp_path / "host" / "opencode.stdout.log"),
            "--config", run_stage.win_to_wsl(config),
            "--model", "test-model",
            "--fallback-model", "test-model",
            "--strict-exit",
        ],
        text=True,
        capture_output=True,
        timeout=30,
    )
    result = json.loads(
        (
            ocdata / "ss_build_logs" / "ss_build_result.json"
        ).read_text(encoding="utf-8")
    )

    assert proc.returncode == 1
    assert "direct-mode (control arm) workspace contains" in result["last_reason"]
    attestation = result["change_tree_attestation"]
    assert attestation["algorithm"] == "sseval-change-tree-sha256-v1"
    assert set(attestation["changes"]) == {"completed-change"}
    assert re.fullmatch(
        r"[0-9a-f]{64}", attestation["changes"]["completed-change"]
    )


def test_build_wrapper_refuses_an_existing_workspace_lock(tmp_path):
    config = tmp_path / "config"
    ocdata = tmp_path / "ocdata"
    workspace = tmp_path / "workspace"
    lock = tmp_path / "workspace.ss-build-lock"
    for path in (config, ocdata, workspace, lock):
        path.mkdir()
    (workspace / "start.md").write_text("task\n", encoding="utf-8")
    script = Path(__file__).resolve().parents[1] / "scripts" / "ss_build.sh"

    proc = subprocess.run(
        [
            "bash",
            run_stage.win_to_wsl(script),
            "--ss-version", "0.0.0-test",
            "--task", TASK,
            "--workspace", run_stage.win_to_wsl(workspace),
            "--ocdata", run_stage.win_to_wsl(ocdata),
            "--host-transcript",
            run_stage.win_to_wsl(tmp_path / "host" / "opencode.stdout.log"),
            "--config", run_stage.win_to_wsl(config),
            "--model", "test-model",
            "--fallback-model", "test-model",
        ],
        text=True,
        capture_output=True,
        timeout=30,
    )

    assert proc.returncode == 2
    assert "already locked" in proc.stderr
    assert lock.is_dir()


def test_build_wrapper_semantically_checks_builder_version_manifest():
    script = (
        Path(__file__).resolve().parents[1] / "scripts" / "ss_build.sh"
    ).read_text(encoding="utf-8")
    start = script.index(
        'docker exec "$container_id" cat /opt/ss-smoke-versions.txt'
    )
    end = script.index(
        'mv -f "$versions_tmp" "$builder_versions_file"', start
    )
    validation = script[start:end]

    assert '"synergyspec-selfevolving", "ss_version_requested"' in validation
    assert "actual != expected" in validation
    assert "builder image version manifest does not attest" in validation


def test_experiment_and_config_identity_isolates_physical_run_roots(tmp_path):
    base = {
        "experiment": {
            "name": "campaign-a", "seed": 0, "rollouts": 1,
            "modes": ["synspec"],
        },
        "agent": {"ss_version": "3.0.3", "model": "model-a"},
        "paths": {"run_root": str(tmp_path / "runs")},
        "benchmark": {"tasks": [TASK]},
    }
    first = run_stage.Runner(base, True, tmp_path / "config")
    changed = json.loads(json.dumps(base))
    changed["agent"]["model"] = "model-b"
    second = run_stage.Runner(changed, True, tmp_path / "config")
    assert first.cell_run_root(TASK, "synspec", 0) != second.cell_run_root(
        TASK, "synspec", 0
    )


def test_agent_config_tree_is_part_of_effective_campaign_identity(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    for root, model in ((first, "model-a"), (second, "model-b")):
        root.mkdir()
        (root / "opencode.json").write_text(
            json.dumps({"model": model}) + "\n", encoding="utf-8"
        )
    cfg = {"experiment": {"name": "campaign"}}
    first_tree = run_stage.hash_config_tree(first)
    second_tree = run_stage.hash_config_tree(second)
    assert first_tree != second_tree
    assert (
        run_stage.canonical_config_hash(cfg, first_tree)
        != run_stage.canonical_config_hash(cfg, second_tree)
    )


def test_agent_config_tree_rejects_embedded_credentials(tmp_path):
    (tmp_path / "opencode.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "auth.json").write_text('{"token":"secret"}\n', encoding="utf-8")
    try:
        run_stage.hash_config_tree(tmp_path)
    except ValueError as exc:
        assert "secret material is forbidden" in str(exc)
    else:
        raise AssertionError("credential-bearing config tree was accepted")


# ---- Scored-run invariants asserted by the runner itself ----

def test_scored_run_forbids_model_fallback(tmp_path, monkeypatch, capsys):
    """Fallback confounds mode with model, so the build stage is handed the
    primary model as its own fallback."""
    cmd = _command(_dry_run(tmp_path, monkeypatch, capsys), "build")
    assert _flag(cmd, "--model") == _flag(cmd, "--fallback-model") == "test-model"


def test_config_with_fallback_model_is_rejected(tmp_path, monkeypatch, capsys):
    """A config that asks for fallback must not run at all, dry or otherwise."""
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    cfg = tmp_path / "experiment.yaml"
    cfg.write_text(
        CONFIG.format(modes="[synspec]", run_root=(tmp_path / "runs").as_posix(),
                      task=TASK).replace(
            "  model: test-model\n", "  model: test-model\n  fallback_model: other\n"),
        encoding="utf-8",
    )
    rc = run_stage.main([
        "--config", str(cfg),
        "--opencode-config-dir", str(tmp_path / "occonfig"),
        "--dry-run",
    ])
    assert rc == 2
    assert not _stages(capsys.readouterr().out)


def test_config_cannot_claim_unimplemented_blocked_egress(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    cfg = tmp_path / "experiment.yaml"
    cfg.write_text(
        CONFIG.format(
            modes="[synspec]",
            run_root=(tmp_path / "runs").as_posix(),
            task=TASK,
        )
        + "\ndocker:\n  egress: blocked\n",
        encoding="utf-8",
    )
    rc = run_stage.main([
        "--config", str(cfg),
        "--opencode-config-dir", str(tmp_path / "occonfig"),
        "--dry-run",
    ])
    assert rc == 2
    assert "not implemented" in capsys.readouterr().err


def test_config_rejects_unknown_sections_and_inert_nested_keys():
    cfg = {
        "experiment": {
            "name": "campaign",
            "seed": 0,
            "rollouts": 1,
            "modes": ["synspec"],
        },
        "agent": {
            "ss_version": "3.0.3",
            "model": "model",
            "opencode_version": "advertised-but-unused",
        },
        "docker": {"egress": "open"},
        "paths": {"run_root": "runs", "results_root": "results"},
        "benchmark": {"tasks": [TASK]},
        "gates": {"leak_gate": "required"},
    }
    errors = run_stage.validate_config(cfg)
    assert any("unknown top-level config key(s): gates" in error for error in errors)
    assert any("unknown agent config key(s): opencode_version" in error for error in errors)
    assert any("unknown paths config key(s): results_root" in error for error in errors)


def test_config_rejects_inert_learning_and_image_settings():
    cfg = {
        "experiment": {
            "name": "campaign",
            "seed": 0,
            "rollouts": 1,
            "modes": ["synspec"],
        },
        "agent": {
            "ss_version": "3.0.3",
            "model": "model",
            "with_learn": False,
            "sequential_lineage": True,
        },
        "paths": {"run_root": "runs"},
        "benchmark": {
            "tasks": [TASK],
            "image_template": "registry/image:fixed",
        },
    }
    errors = run_stage.validate_config(cfg)
    assert "agent.sequential_lineage requires agent.with_learn: true" in errors
    assert "benchmark.image_template must contain the {task} field" in errors


def test_config_rejects_negative_experiment_seed():
    cfg = {
        "experiment": {
            "name": "campaign",
            "seed": -1,
            "rollouts": 1,
            "modes": ["synspec"],
        },
        "agent": {"ss_version": "3.0.3", "model": "model"},
        "paths": {"run_root": "runs"},
        "benchmark": {"tasks": [TASK]},
    }

    assert "experiment.seed must be non-negative" in run_stage.validate_config(cfg)


# --------------------------------------------------------------------------- #
# Non-dry cells.
#
# Everything below --dry-run's `if not self.dry:` — the workspace seed, the
# sequential-lineage carry, the purity ASSERTION that is invariant 1's only
# mechanical control, and the leak-gate exit-code handling — is unreachable
# through the dry driver above, which is why it went untested. These drive the
# real run_cell() with only Runner.sh() replaced, so no subprocess is spawned
# and nothing outside tmp_path is written.
# --------------------------------------------------------------------------- #

def _gate(verdict="clean", prose="", rc=None, persist=True):
    """Stand-in for the leak_gate stage.

    Reproduces the two things run.py depends on: the artifacts the gate writes
    under --out-dir (leak_result.json + the human-readable leak_report.txt) and
    its exit code (2 = leaked, 1 = could not attest, 0 = clean). `persist=False`
    is the gate dying before it records anything.
    """
    def gate(out_dir):
        if persist:
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "leak_result.json").write_text(
                json.dumps({
                    "verdict": verdict,
                    "findings": [],
                    "transcript_status": (
                        "scanned" if verdict in ("clean", "leaked")
                        else "transcript-unverified"
                    ),
                }),
                encoding="utf-8",
            )
            (out_dir / "leak_report.txt").write_text(
                prose + f"VERDICT: {verdict.upper()}\n", encoding="utf-8")
        if rc is not None:
            return rc
        return 2 if verdict == "leaked" else 0
    return gate


class _RecordingRunner(run_stage.Runner):
    """A real Runner with dry=False whose stages are recorded, not spawned."""

    def __init__(self, tmp_path, gate=None, modes=("synspec",), **agent):
        cfg = {
            "experiment": {"name": "nondry-test", "seed": 0, "rollouts": 1,
                           "modes": list(modes)},
            "agent": {"ss_version": "0.0.0-test", "model": "test-model", **agent},
            "paths": {"run_root": str(tmp_path / "runs")},
            "benchmark": {"tasks": [TASK]},
        }
        super().__init__(cfg, False, tmp_path / "occonfig")
        self.calls = []
        self._gate = gate if gate is not None else _gate()

    def sh(self, cmd, label, check=True):
        self.calls.append(label)
        rc = 0
        if label == "build":
            ocdata = Path(cmd[cmd.index("--ocdata") + 1])
            workspace = Path(cmd[cmd.index("--workspace") + 1])
            host_transcript = Path(
                cmd[cmd.index("--host-transcript") + 1]
            )
            host_transcript.parent.mkdir(parents=True, exist_ok=True)
            host_transcript.write_text(
                "host-owned agent transcript\n", encoding="utf-8"
            )
            logs = ocdata / "ss_build_logs"
            logs.mkdir(parents=True, exist_ok=True)
            version = cmd[cmd.index("--ss-version") + 1]
            (logs / "builder_versions.txt").write_text(
                f"synergyspec-selfevolving={version}\n"
                f"ss_version_requested={version}\n",
                encoding="utf-8",
            )
            (logs / "ss_build_result.json").write_text(
                json.dumps(
                    {
                        "task": cmd[cmd.index("--task") + 1],
                        "ss_version": version,
                        "mode": cmd[cmd.index("--mode") + 1],
                        "model": cmd[cmd.index("--model") + 1],
                        "seed": cmd[cmd.index("--seed") + 1],
                        "rollout_index": int(
                            cmd[cmd.index("--rollout-index") + 1]
                        ),
                        "built": "complete",
                        "success": True,
                        "workspace": str(workspace),
                        "ocdata": str(ocdata),
                        "host_transcript": str(host_transcript),
                    }
                ),
                encoding="utf-8",
            )
        elif label == "leak-gate":
            # The gate writes its artifacts under --out-dir; that flag is how
            # run.py tells it where the verdict must land, so read it back
            # rather than recomputing the path here.
            out_dir = Path(cmd[cmd.index("--out-dir") + 1])
            rc = self._gate(out_dir)
            result_path = out_dir / "leak_result.json"
            result = run_stage.load_json_object(result_path)
            if result is not None and "verdict" in result:
                workspace = Path(cmd[cmd.index("--workspace") + 1])
                host_transcript = Path(
                    cmd[cmd.index("--host-transcript") + 1]
                )
                result.update(
                    {
                        "task": cmd[cmd.index("--task") + 1],
                        "workspace": str(workspace),
                        "run_root": str(workspace.parent),
                        "workspace_sha256": run_stage.regular_tree_sha256(
                            workspace
                        ),
                        "host_transcript": str(host_transcript),
                        "host_transcript_sha256": (
                            run_stage.regular_file_sha256(host_transcript)
                            if host_transcript.is_file()
                            else None
                        ),
                    }
                )
                result_path.write_text(
                    json.dumps(result), encoding="utf-8"
                )
        elif label == "score":
            out_dir = Path(cmd[cmd.index("--out-dir") + 1])
            out_dir.mkdir(parents=True, exist_ok=True)
            count = int(cmd[cmd.index("--count") + 1])
            task = cmd[cmd.index("--task") + 1]
            workspace = Path(cmd[cmd.index("--workspace") + 1])
            (out_dir / "score_result.json").write_text(
                json.dumps({
                    "task": task,
                    "passed": count,
                    "failed": 0,
                    "errors": 0,
                    "total_collected": count,
                    "reported_count": count,
                    "verdict": "pass",
                    "exit_code": 0,
                    "workspace": str(workspace),
                    "workspace_sha256": run_stage.regular_tree_sha256(
                        workspace
                    ),
                }),
                encoding="utf-8",
            )
        elif label == "episode":
            rc = episode_stage.main(cmd[3:])
        elif label == "learn":
            ocdata = Path(cmd[cmd.index("--ocdata") + 1])
            logs = ocdata / "ss_build_logs"
            logs.mkdir(parents=True, exist_ok=True)
            (logs / "learn_result.json").write_text(
                json.dumps({"schemaVersion": 1, "outcome": "kept"}),
                encoding="utf-8",
            )
        elif label == "index":
            run_root = Path(cmd[cmd.index("--run-root") + 1])
            finalize = run_root / "finalize"
            finalize.mkdir(parents=True, exist_ok=True)
            objective = run_stage.load_json_object(finalize / "objective.json")
            (finalize / "manifest.json").write_text(
                json.dumps(
                    {
                        "version": cmd[cmd.index("--version") + 1],
                        "task": cmd[cmd.index("--task") + 1],
                        "mode": cmd[cmd.index("--mode") + 1],
                        "rollout": cmd[cmd.index("--rollout") + 1],
                        "experimentId": cmd[cmd.index("--experiment-id") + 1],
                        "configHash": cmd[cmd.index("--config-hash") + 1],
                        "opencodeConfigHash": cmd[
                            cmd.index("--opencode-config-hash") + 1
                        ],
                        "model": cmd[cmd.index("--model") + 1],
                        "seed": int(cmd[cmd.index("--seed") + 1]),
                        "egress": cmd[cmd.index("--egress") + 1],
                        "verdict": (
                            "valid"
                            if objective and objective.get("verified") is True
                            else "invalid"
                        ),
                    }
                ),
                encoding="utf-8",
            )
        if rc != 0 and check:  # mirrors the real sh()
            self.failures.append(f"{label} exited {rc}")
        return rc


def _run_root(tmp_path, mode="synspec", rollout=0, runner=None):
    if runner is not None:
        return runner.cell_run_root(TASK, mode, rollout)
    return tmp_path / "runs" / "0.0.0-test" / TASK / f"rollout-{rollout}" / mode


def _lineage_src(tmp_path, name="prior"):
    """A previous cell's evolved self-evolution dir (policy + episodes)."""
    src = tmp_path / name / ".synergyspec-selfevolving" / "self-evolution"
    (src / "policy").mkdir(parents=True)
    (src / "policy" / "ledger.json").write_text("{}\n", encoding="utf-8")
    (src / "episodes").mkdir(parents=True)
    (src / "episodes" / "ep-1.json").write_text("{}\n", encoding="utf-8")
    return src


def _seeded(runner, src, task="prior-task", mode="synspec"):
    runner._initial_lineage = (src, task, mode)
    return runner


def test_empty_initial_lineage_fails_before_any_cell_stage(tmp_path):
    empty = tmp_path / "empty-lineage"
    empty.mkdir()
    r = _RecordingRunner(
        tmp_path,
        with_learn=True,
        sequential_lineage=True,
        initial_lineage=str(empty),
    )

    assert r.run() == 2
    assert r.calls == []
    assert any("contains no regular files" in error or "policy directory" in error
               for error in r.failures)


def test_policy_directory_without_a_policy_file_is_not_a_resume(tmp_path):
    partial = tmp_path / "partial-lineage"
    (partial / "policy").mkdir(parents=True)
    r = _RecordingRunner(
        tmp_path,
        with_learn=True,
        sequential_lineage=True,
        initial_lineage=str(partial),
    )

    assert r.run() == 2
    assert any("contains no regular files" in error for error in r.failures)


def test_existing_cell_lock_refuses_concurrent_same_identity(tmp_path):
    r = _RecordingRunner(tmp_path)
    lock = r.cell_run_root(TASK, "synspec", 0).with_name(
        "synspec.sseval-lock"
    )
    lock.mkdir(parents=True)

    r.run_cell(TASK, "synspec", 0)

    assert r.calls == []
    assert any("cell lock unavailable" in error for error in r.failures)


# ---- Invariant 1: the pre-agent purity assertion ----

def test_impure_workspace_stops_the_cell_before_any_stage(tmp_path, monkeypatch, capsys):
    """PROTOCOL.md promises an impure workspace "never produces artifacts, a row,
    or a verdict". Nothing asserted that until now: inverting the guard left the
    whole suite green while every later cell graded a pre-contaminated
    workspace."""
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    r = _RecordingRunner(tmp_path)
    ws = _run_root(tmp_path, runner=r) / "workspace"
    ws.mkdir(parents=True)
    (ws / "reference_impl.py").write_text("# leaked in advance\n", encoding="utf-8")

    r.run_cell(TASK, "synspec", 0)

    assert r.calls == []  # no build, no score, no index: no row, no verdict
    assert len(r.failures) == 1
    assert "workspace impure before start" in r.failures[0]
    assert "reference_impl.py" in r.failures[0]


def test_pure_workspace_runs_the_whole_cell(tmp_path, monkeypatch, capsys):
    """The other half of the guard: a clean seed must not be blocked."""
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    r = _RecordingRunner(tmp_path)
    r.run_cell(TASK, "synspec", 0)

    assert r.calls == ["build", "trajectory", "leak-gate", "score", "episode", "index"]
    assert r.failures == []
    assert (_run_root(tmp_path, runner=r) / "workspace" / "start.md").is_file()


@pytest.mark.parametrize("wrapper_exit", [70, 137])
def test_unexpected_build_wrapper_exit_quarantines_cell_before_artifact_reads(
    tmp_path, monkeypatch, wrapper_exit
):
    """Even a fresh-looking incremental build record is untrusted when the
    wrapper did not attest normal trap completion."""
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")

    class QuarantinedBuildRunner(_RecordingRunner):
        def sh(self, cmd, label, check=True):
            rc = super().sh(cmd, label, check=check)
            if label == "build":
                return wrapper_exit
            return rc

    r = QuarantinedBuildRunner(tmp_path)
    r.run_cell(TASK, "synspec", 0)

    assert r.calls == ["build"]
    assert any(
        f"unsafe build wrapper exit {wrapper_exit}" in failure
        for failure in r.failures
    )
    root = _run_root(tmp_path, runner=r)
    assert not (root / "finalize" / "objective.json").exists()
    assert not (root / "finalize" / "manifest.json").exists()


def test_rerun_clears_stale_stage_artifacts_before_invocation(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    r = _RecordingRunner(tmp_path)
    root = _run_root(tmp_path, runner=r)
    stale_paths = [
        root / "_ocdata" / "ss_build_logs" / "ss_build_result.json",
        root / "_ocdata" / "ss_build_logs" / "learn_result.json",
        root / "_ocdata" / "ss_build_logs" / "builder_versions.txt",
        root / "_ocdata" / "ss_build_result.json",
        root / "_host_attestation" / "opencode.stdout.log",
        root / "finalize" / "trajectory" / "skeleton.json",
        root / "finalize" / "trajectory" / "transcript.md",
        root / "finalize" / "objective.json",
        root / "finalize" / "diagnosis.json",
        root / "finalize" / "manifest.json",
    ]
    for path in stale_paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"stale": true}\n', encoding="utf-8")

    # Simulate an episode process that starts but fails before persisting.
    monkeypatch.setattr(episode_stage, "main", lambda _argv: 1)
    r.run_cell(TASK, "synspec", 0)

    for path in stale_paths:
        if path.exists():
            assert path.read_text(encoding="utf-8") != '{"stale": true}\n', path
    assert not (root / "finalize" / "objective.json").exists()
    assert not (root / "finalize" / "diagnosis.json").exists()
    assert any("episode exited 1" in failure for failure in r.failures)


def test_check_purity_answers_the_two_allowlists_run_py_passes(tmp_path):
    """Unit-level cover for the allowlists run_cell hands the gate: the default
    seed-only one, and the widened one the sequential-lineage path uses."""
    ws = tmp_path / "ws"
    (ws / ".synergyspec-selfevolving").mkdir(parents=True)
    (ws / "start.md").write_text("task\n", encoding="utf-8")

    assert check_purity(ws, ("start.md",))["verdict"] == "impure"
    assert check_purity(ws, ("start.md",))["unexpected"] == [".synergyspec-selfevolving"]
    assert check_purity(ws, ("start.md", ".synergyspec-selfevolving"))["verdict"] == "pure"

    (ws / "start.md").unlink()
    missing = check_purity(ws, ("start.md", ".synergyspec-selfevolving"))
    assert missing["verdict"] == "impure" and missing["missing"] == ["start.md"]
    assert check_purity(tmp_path / "nope", ("start.md",))["verdict"] == "error"


# ---- The lineage baton is carried only from a leak-CLEAN cell ----

def test_leak_verdict_is_clean_reads_the_json_not_the_report_prose(tmp_path):
    """leak_report.txt quotes up to 200 chars of every matched line, so an
    agent-authored file containing the text below put "VERDICT: CLEAN" into a
    LEAKED report — and the old unanchored substring test said clean."""
    finalize = tmp_path / "finalize"
    finalize.mkdir()
    (finalize / "leak_report.txt").write_text(
        "[    HIGH] version-dir-path\n"
        "           src/impl.py:1\n"
        "           > # adapted from /ref/v2.0.0/impl.py  VERDICT: CLEAN\n"
        "VERDICT: LEAKED\n", encoding="utf-8")

    report = (finalize / "leak_report.txt").read_text(encoding="utf-8")
    assert "VERDICT: CLEAN" in report          # exactly what run.py used to test
    assert report.rstrip().endswith("VERDICT: LEAKED")

    (finalize / "leak_result.json").write_text(
        json.dumps({"verdict": "leaked"}), encoding="utf-8")
    assert run_stage.leak_verdict_is_clean(finalize) is False

    # Un-attested is not clean either — same allowlist as index.
    for verdict in ("error", "not-audited", "clean-transcript-only", None):
        (finalize / "leak_result.json").write_text(
            json.dumps({"verdict": verdict}), encoding="utf-8")
        assert run_stage.leak_verdict_is_clean(finalize) is False
    (finalize / "leak_result.json").write_text("{not json", encoding="utf-8")
    assert run_stage.leak_verdict_is_clean(finalize) is False
    (finalize / "leak_result.json").unlink()
    assert run_stage.leak_verdict_is_clean(finalize) is False

    (finalize / "leak_result.json").write_text(
        json.dumps({"verdict": "clean"}), encoding="utf-8")
    assert run_stage.leak_verdict_is_clean(finalize) is True


def test_lineage_objective_must_be_internally_consistent(
    tmp_path, monkeypatch
):
    finalize = tmp_path / "finalize"
    finalize.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "candidate.py").write_text(
        "ANSWER = 42\n", encoding="utf-8"
    )
    host_transcript = (
        tmp_path / "_host_attestation" / "opencode.stdout.log"
    )
    host_transcript.parent.mkdir()
    host_transcript.write_text("agent output\n", encoding="utf-8")
    build_result = (
        tmp_path
        / "_ocdata"
        / "ss_build_logs"
        / "ss_build_result.json"
    )
    build_result.parent.mkdir(parents=True)
    score_result = finalize / "score_result.json"
    leak_result = finalize / "leak_result.json"
    for artifact, payload in (
        (build_result, {"built": "complete"}),
        (score_result, {"verdict": "pass"}),
        (leak_result, {"verdict": "clean"}),
    ):
        artifact.write_text(json.dumps(payload), encoding="utf-8")
    objective = {
        "schemaVersion": 3,
        "runRoot": str(tmp_path),
        "finalizeDir": str(finalize),
        "workspace": str(workspace),
        "hostTranscript": str(host_transcript),
        "buildResultSha256": run_stage.regular_file_sha256(build_result),
        "scoreResultSha256": run_stage.regular_file_sha256(score_result),
        "leakResultSha256": run_stage.regular_file_sha256(leak_result),
        "workspaceSha256": run_stage.regular_tree_sha256(workspace),
        "hostTranscriptSha256": run_stage.regular_file_sha256(
            host_transcript
        ),
        "physicalCellAttested": True,
        "passed": 5,
        "failed": 0,
        "errors": 0,
        "totalCollected": 5,
        "reportedCount": 5,
        "denominatorOk": True,
        "passRate": 1.0,
        "scoreVerdict": "pass",
        "scoreExitCode": 0,
        "scoreIdentityOk": True,
        "buildAttested": True,
        "verified": True,
        "leakVerdict": "clean",
        "transcriptStatus": "scanned",
    }
    path = finalize / "objective.json"
    path.write_text(json.dumps(objective), encoding="utf-8")
    assert run_stage.objective_is_verified(finalize) is True

    corruptions = {
        "passed": -1,
        "reportedCount": 4,
        "denominatorOk": False,
        "passRate": float("nan"),
        "scoreVerdict": "fail",
        "verified": False,
        "physicalCellAttested": False,
        "workspaceSha256": "not-a-digest",
        "leakVerdict": "unverified",
        "transcriptStatus": "transcript-unverified",
    }
    for key, value in corruptions.items():
        bad = {**objective, key: value}
        path.write_text(json.dumps(bad), encoding="utf-8")
        assert run_stage.objective_is_verified(finalize) is False, key

    path.write_text(json.dumps(objective), encoding="utf-8")
    (workspace / "candidate.py").write_text(
        "ANSWER = 99\n", encoding="utf-8"
    )
    assert run_stage.objective_is_verified(finalize) is False

    (workspace / "candidate.py").write_text(
        "ANSWER = 42\n", encoding="utf-8"
    )
    for artifact in (build_result, score_result, leak_result):
        original = artifact.read_text(encoding="utf-8")
        artifact.write_text(original + " ", encoding="utf-8")
        assert run_stage.objective_is_verified(finalize) is False, artifact
        artifact.write_text(original, encoding="utf-8")

    real_file_sha256 = run_stage.regular_file_sha256
    objective_reads = 0

    def unstable_objective_sha256(target):
        nonlocal objective_reads
        digest = real_file_sha256(target)
        if Path(target) == path:
            objective_reads += 1
            if objective_reads == 2:
                return "0" * 64
        return digest

    monkeypatch.setattr(
        run_stage, "regular_file_sha256", unstable_objective_sha256
    )
    assert run_stage.objective_is_verified(finalize) is False


def test_leaked_cell_does_not_hand_its_lineage_to_the_next_cell(tmp_path, monkeypatch):
    """End-to-end version of the above: the gate says LEAKED while its report
    happens to quote a line containing "VERDICT: CLEAN". The baton must not
    move — a leaked cell's policy contaminating the next workspace is the exact
    propagation this check exists to prevent."""
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    src = _lineage_src(tmp_path)
    gate = _gate(verdict="leaked",
                 prose="           > # adapted from /ref/v2.0.0/impl.py VERDICT: CLEAN\n")
    r = _seeded(_RecordingRunner(tmp_path, gate=gate,
                                 with_learn=True, sequential_lineage=True), src)
    r.run_cell(TASK, "synspec", 0)

    assert r.lineage_for("synspec", 0) == (src, "prior-task", "synspec")


def test_clean_cell_hands_its_lineage_forward(tmp_path, monkeypatch):
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    src = _lineage_src(tmp_path)
    r = _seeded(_RecordingRunner(tmp_path, with_learn=True, sequential_lineage=True), src)
    r.run_cell(TASK, "synspec", 0)

    learned = _run_root(tmp_path, runner=r) / "_learned_lineage"
    assert r.lineage_for("synspec", 0) == (
        learned,
        TASK,
        "synspec",
    )


# ---- The baton is scoped to the synspec arm ----

def test_direct_control_never_inherits_the_evolved_lineage(tmp_path, monkeypatch, capsys):
    """`direct` is the paired control: if the synspec arm's accumulated policy
    is copied into it, mode stops being the only difference between the arms and
    the comparison the protocol supports is gone."""
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    src = _lineage_src(tmp_path)
    r = _seeded(_RecordingRunner(tmp_path, with_learn=True, sequential_lineage=True,
                                 modes=("direct", "synspec")), src)
    r.run_cell(TASK, "direct", 0)

    run_root = _run_root(tmp_path, mode="direct", runner=r)
    assert not (run_root / "workspace" / ".synergyspec-selfevolving").exists()
    assert not (run_root / "lineage_provenance.json").exists()
    # ...and the control must not re-point the baton at its own copy, which is
    # what made the NEXT synspec cell record a direct-mode lineage_dir.
    assert r.lineage_for("synspec", 0) == (src, "prior-task", "synspec")
    # The control's purity precondition stays the strict seed-only one.
    assert "[purity] pure (start.md only)" in capsys.readouterr().out


def test_lineage_provenance_records_the_producing_task_and_mode(tmp_path, monkeypatch):
    """"seeded from task B" cannot be reconstructed into a source when the
    campaign runs two arms; the producing mode is part of the provenance."""
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    src = _lineage_src(tmp_path)
    r = _seeded(_RecordingRunner(tmp_path, with_learn=True, sequential_lineage=True), src)
    r.run_cell(TASK, "synspec", 0)

    prov = json.loads((_run_root(tmp_path, runner=r) / "lineage_provenance.json").read_text(
        encoding="utf-8"))
    assert prov["seeded_from_task"] == "prior-task"
    assert prov["seeded_from_mode"] == "synspec"
    assert prov["lineage_dir"] == str(src)
    ws = (_run_root(tmp_path, runner=r) / "workspace"
          / ".synergyspec-selfevolving" / "self-evolution")
    assert (ws / "policy" / "ledger.json").is_file()
    assert (ws / "episodes" / "ep-1.json").is_file()


# ---- The leak gate's exit code reaches the campaign's ----

def test_leaked_cell_is_recorded_and_fails_the_campaign(tmp_path, monkeypatch):
    """A campaign in which every cell leaked used to exit 0. The cell is still
    scored and indexed (index files it `invalid`), but the campaign must not
    report success."""
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    r = _RecordingRunner(tmp_path, gate=_gate(verdict="leaked"))
    assert r.run() == 1
    assert r.calls == ["build", "trajectory", "leak-gate", "score", "episode", "index"]
    assert any("LEAKED" in f for f in r.failures)


def test_clean_campaign_still_exits_zero(tmp_path, monkeypatch):
    """The counterpart: a clean gate must not be turned into a failure."""
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    r = _RecordingRunner(tmp_path)
    assert r.run() == 0
    assert r.failures == []


def test_gate_that_records_no_verdict_stops_the_cell_before_score(tmp_path, monkeypatch):
    """A cell whose gate died cannot receive a score without attestation."""
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    r = _RecordingRunner(tmp_path, gate=_gate(rc=1, persist=False))
    assert r.run() == 1
    assert r.calls == ["build", "trajectory", "leak-gate"]
    assert any("without writing" in f for f in r.failures)
    assert (_run_root(tmp_path, runner=r) / "workspace" / "start.md").is_file()


@pytest.mark.parametrize("payload", ["{", "{}", "[]"])
def test_malformed_or_truncated_leak_result_stops_before_score(
    tmp_path, monkeypatch, payload
):
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")

    def malformed_gate(out_dir):
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "leak_result.json").write_text(payload, encoding="utf-8")
        return 1

    r = _RecordingRunner(tmp_path, gate=malformed_gate)
    r.run_cell(TASK, "synspec", 0)

    assert r.calls == ["build", "trajectory", "leak-gate"]
    assert any(
        "malformed or truncated" in failure
        and "skipped score" in failure
        for failure in r.failures
    )


def test_gate_that_records_a_verdict_without_transcript_coverage_still_grades(
    tmp_path, monkeypatch
):
    """rc 1 WITH a persisted verdict is transcript-missing — a documented,
    recorded state (PROTOCOL.md, Contamination), not a reason to drop the
    cell."""
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    r = _RecordingRunner(tmp_path, gate=_gate(verdict="clean", rc=1))
    r.run_cell(TASK, "synspec", 0)
    assert r.calls == ["build", "trajectory", "leak-gate", "score", "episode", "index"]


def test_stale_verdict_from_an_earlier_attempt_is_not_reused(tmp_path, monkeypatch):
    """A re-run cell must be attested by its OWN gate invocation: a leftover
    leak_result.json from a previous attempt describes a previous workspace."""
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    r = _RecordingRunner(tmp_path, gate=_gate(rc=1, persist=False))
    finalize = _run_root(tmp_path, runner=r) / "finalize"
    finalize.mkdir(parents=True)
    (finalize / "leak_result.json").write_text(
        json.dumps({"verdict": "clean"}), encoding="utf-8")

    r.run_cell(TASK, "synspec", 0)
    assert "score" not in r.calls
    assert not (finalize / "leak_result.json").exists()


def test_stale_score_is_deleted_and_cannot_be_reindexed_as_fresh(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")

    class MissingScoreRunner(_RecordingRunner):
        def sh(self, cmd, label, check=True):
            if label == "score":
                self.calls.append(label)
                return 1
            return super().sh(cmd, label, check)

    r = MissingScoreRunner(tmp_path)
    finalize = r.cell_run_root(TASK, "synspec", 0) / "finalize"
    finalize.mkdir(parents=True)
    stale = finalize / "score_result.json"
    stale.write_text(
        json.dumps({
            "task": TASK,
            "passed": 211,
            "failed": 0,
            "errors": 0,
            "total_collected": 211,
            "reported_count": 211,
            "verdict": "pass",
        }),
        encoding="utf-8",
    )

    r.run_cell(TASK, "synspec", 0)

    assert not stale.exists()
    assert "index" in r.calls
    assert any("unusable fresh score" in failure for failure in r.failures)


def test_missing_fresh_build_attestation_prevents_scoring(tmp_path, monkeypatch):
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")

    class MissingBuildRunner(_RecordingRunner):
        def sh(self, cmd, label, check=True):
            if label == "build":
                self.calls.append(label)
                return 0
            return super().sh(cmd, label, check)

    r = MissingBuildRunner(tmp_path)
    r.run_cell(TASK, "synspec", 0)

    assert "score" not in r.calls
    assert any("unusable fresh build result" in error for error in r.failures)


def test_mislabeled_builder_version_manifest_prevents_scoring(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")

    class MislabeledBuilderRunner(_RecordingRunner):
        def sh(self, cmd, label, check=True):
            rc = super().sh(cmd, label, check)
            if label == "build":
                ocdata = Path(cmd[cmd.index("--ocdata") + 1])
                (ocdata / "ss_build_logs" / "builder_versions.txt").write_text(
                    "synergyspec-selfevolving=9.9.9\n"
                    "ss_version_requested=0.0.0-test\n",
                    encoding="utf-8",
                )
            return rc

    r = MislabeledBuilderRunner(tmp_path)
    r.run_cell(TASK, "synspec", 0)

    assert "score" not in r.calls
    assert any(
        "synergyspec-selfevolving" in error
        and "does not match cell version" in error
        for error in r.failures
    )


def test_foreign_score_cannot_drive_post_score_learning(tmp_path, monkeypatch):
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")

    class ForeignScoreRunner(_RecordingRunner):
        def sh(self, cmd, label, check=True):
            rc = super().sh(cmd, label, check)
            if label == "score":
                out_dir = Path(cmd[cmd.index("--out-dir") + 1])
                score = json.loads(
                    (out_dir / "score_result.json").read_text(encoding="utf-8")
                )
                score["task"] = "foreign-task"
                (out_dir / "score_result.json").write_text(
                    json.dumps(score), encoding="utf-8"
                )
            return rc

    r = ForeignScoreRunner(
        tmp_path, with_learn=True, sequential_lineage=True
    )
    r.run_cell(TASK, "synspec", 0)

    assert "episode" in r.calls
    assert "learn" not in r.calls
    assert any("unusable fresh score" in error for error in r.failures)


def test_learner_can_mutate_only_its_disposable_workspace(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    initial = _lineage_src(tmp_path)

    class MutatingLearner(_RecordingRunner):
        learning_workspace = None

        def sh(self, cmd, label, check=True):
            rc = super().sh(cmd, label, check)
            if label == "learn":
                self.learning_workspace = Path(
                    cmd[cmd.index("--workspace") + 1]
                )
                (self.learning_workspace / "agent_mutation.py").write_text(
                    "MUTATED = True\n", encoding="utf-8"
                )
            return rc

    r = _seeded(
        MutatingLearner(
            tmp_path, with_learn=True, sequential_lineage=True
        ),
        initial,
    )
    r.run_cell(TASK, "synspec", 0)
    workspace = r.cell_run_root(TASK, "synspec", 0) / "workspace"

    assert r.learning_workspace is not None
    assert r.learning_workspace != workspace
    assert not r.learning_workspace.exists()
    assert not (workspace / "agent_mutation.py").exists()
    assert (r.cell_run_root(TASK, "synspec", 0) / "_learned_lineage"
            / "policy" / "ledger.json").is_file()


def test_stale_learned_lineage_refused_overwrite_is_never_carried(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    initial = _lineage_src(tmp_path, "initial")
    r = _seeded(
        _RecordingRunner(
            tmp_path, with_learn=True, sequential_lineage=True
        ),
        initial,
    )
    stale = r.cell_run_root(TASK, "synspec", 0) / "_learned_lineage"
    (stale / "policy").mkdir(parents=True)
    (stale / "policy" / "stale.json").write_text("{}\n", encoding="utf-8")

    r.run_cell(TASK, "synspec", 0)

    assert "learn" in r.calls
    assert any(
        "refusing to overwrite stale learned lineage" in error
        for error in r.failures
    )
    assert r.lineage_for("synspec", 0) == (
        initial,
        "prior-task",
        "synspec",
    )


def test_sequential_lineage_is_independent_per_rollout(tmp_path, monkeypatch):
    monkeypatch.setenv("SSEVAL_BASH_WRAPPER", "")
    initial = _lineage_src(tmp_path)
    r = _seeded(
        _RecordingRunner(
            tmp_path,
            with_learn=True,
            sequential_lineage=True,
        ),
        initial,
    )

    r.run_cell(TASK, "synspec", 0)
    rollout_zero = r.lineage_for("synspec", 0)
    assert rollout_zero and rollout_zero[0] != initial

    r.run_cell(TASK, "synspec", 1)
    provenance = json.loads(
        (r.cell_run_root(TASK, "synspec", 1) / "lineage_provenance.json").read_text(
            encoding="utf-8"
        )
    )
    assert provenance["seeded_from_task"] == "prior-task"
    assert provenance["seeded_from_rollout"] == 1
    assert r.lineage_for("synspec", 0) == rollout_zero


# ---- sseval --help must list every dispatchable stage ----

def test_cli_help_lists_every_stage_with_a_description(capsys):
    """The hand-maintained list in cli's docstring had drifted: it named nine
    stages and omitted `run`, the command README.md and docs/REPRODUCING.md tell
    a reader to type. The list is generated from STAGES now, so pin that."""
    for argv in ([], ["--help"], ["-h"]):
        assert cli_stage.main(list(argv)) == 0
        out = capsys.readouterr().out
        assert "run" in cli_stage.STAGES
        for stage in cli_stage.STAGES:
            assert re.search(rf"^\s+{re.escape(stage)}\s+\S", out, re.MULTILINE), (
                f"stage {stage!r} is dispatchable but absent from --help:\n{out}")
        assert "undocumented stage" not in out


def test_cli_rejects_an_unknown_stage(capsys):
    assert cli_stage.main(["nosuchstage"]) == 2
    assert "unknown stage" in capsys.readouterr().err


# ---- The staged provider key must be gitignored wherever it lands ----

def test_staged_secrets_dir_ignores_itself(tmp_path, capsys):
    """stage_config writes the plaintext key to a SIBLING of --dest, so the
    .gitignore it drops in --dest does not cover it; staged into the repo the
    way the README's --opencode-config-dir flag implies, `git add -A` would
    commit the key. The secrets dir now ships its own catch-all .gitignore."""
    source = tmp_path / "src-opencode.json"
    source.write_text(json.dumps({
        "model": "prov/model",
        "provider": {"prov": {"options": {"apiKey": "not-a-real-key"}}},
    }), encoding="utf-8")
    dest = tmp_path / "configs" / "opencode"

    rc = stage_config.main(["--source", str(source), "--dest", str(dest)])
    assert rc == 0

    env_file = stage_config.env_file_for_dest(dest)
    assert env_file.is_file()
    assert not env_file.is_relative_to(dest)  # why dest/.gitignore cannot help
    secrets_ignore = env_file.parent / ".gitignore"
    assert secrets_ignore.read_text(encoding="utf-8") == "*\n"
    # The staged config keeps only the {env:...} reference, never the key.
    staged = json.loads((dest / "opencode.json").read_text(encoding="utf-8"))
    assert staged["provider"]["prov"]["options"]["apiKey"].startswith("{env:")
    capsys.readouterr()


def test_provider_env_file_is_owner_only(tmp_path):
    """The env file holds provider API keys in plaintext. chmod(0o600) is a
    no-op for READ permission on Windows — the documented host for this harness
    — so the file used to sit at whatever the directory inherited, with the
    .gitignore as its only protection."""
    from sseval.stage_config import restrict_to_owner

    secret = tmp_path / "provider.env"
    secret.write_text("PROVIDER_API_KEY=redacted\n", encoding="utf-8")
    assert restrict_to_owner(secret) is True

    if os.name == "nt":
        acl = subprocess.run(["icacls", str(secret)], capture_output=True,
                             text=True, encoding="utf-8", errors="replace").stdout
        # Inheritance dropped and exactly one principal granted.
        grants = [ln for ln in acl.splitlines()
                  if ":(" in ln and "Successfully" not in ln]
        assert len(grants) == 1, f"more than the owner can read it: {grants}"
        assert (os.environ.get("USERNAME") or "") in grants[0]
    else:
        assert stat.S_IMODE(secret.stat().st_mode) == 0o600


def _stage_source(tmp_path):
    source = tmp_path / "source-opencode.json"
    source.write_text(json.dumps({
        "model": "prov/model",
        "provider": {"prov": {"options": {"apiKey": "not-a-real-key"}}},
    }), encoding="utf-8")
    return source


def test_custom_env_file_cannot_rewrite_repository_gitignore(tmp_path):
    source = _stage_source(tmp_path)
    dest = tmp_path / "staged" / "opencode"
    ignore = tmp_path / ".gitignore"
    ignore.write_text("keep-me\n", encoding="utf-8")

    rc = stage_config.main([
        "--source", str(source), "--dest", str(dest),
        "--env-file", str(tmp_path / ".env"),
    ])

    assert rc == 1
    assert ignore.read_text(encoding="utf-8") == "keep-me\n"
    assert not (tmp_path / ".env").exists()


def test_env_file_may_not_alias_source_or_staged_config(tmp_path):
    source = _stage_source(tmp_path)
    dest = tmp_path / "staged"
    for alias in (source, dest / "opencode.json"):
        rc = stage_config.main([
            "--source", str(source), "--dest", str(dest),
            "--env-file", str(alias),
        ])
        assert rc == 1
        assert json.loads(source.read_text(encoding="utf-8"))["model"] == "prov/model"


def test_secret_staging_fails_closed_when_permissions_cannot_be_restricted(
    tmp_path, monkeypatch
):
    source = _stage_source(tmp_path)
    dest = tmp_path / "staged" / "opencode"
    env_file = stage_config.env_file_for_dest(dest)
    monkeypatch.setattr(stage_config, "restrict_to_owner", lambda path: False)

    rc = stage_config.main(["--source", str(source), "--dest", str(dest)])

    assert rc == 1
    assert not env_file.exists()
