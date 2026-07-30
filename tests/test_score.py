"""Grading-core invariants.

score.py decides what number a run gets. Everything here is about one property:
a number must come from the golden tests, and only from the golden tests. The
two ways that failed in practice were (a) counting pytest's own progress output
as if it were a result, and (b) letting files the AGENT wrote reach the grading
image, where pytest executes them before it collects anything.

No Docker is needed: the parsers are pure, and the context-assembly steps work
on a directory tree.
"""

import json
import os
import subprocess
import sys

import pytest

from sseval import score


# --------------------------------------------------------------------------- #
# parse_pytest — counts come from the terminal summary, never the banner
# --------------------------------------------------------------------------- #

# Verbatim shape from runs/3.0.3-dev.sedfix1/bleach/rollout-0/synspec/finalize/
# pytest_output.log (lines 22 and 2103). Reproduced here so the test does not
# depend on a gitignored run tree.
BLEACH_OUTPUT = """\
============================= test session starts ==============================
platform linux -- Python 3.11.2, pytest-8.3.4, pluggy-1.5.0
rootdir: /workspace
collected 203 items / 1 error

tests/test_clean.py .................F......................              [ 42%]
FAILED tests/test_clean.py::test_disallowed - assert 1 == 2
=================== 117 failed, 86 passed, 1 error in 0.98s ====================
"""


def test_collection_banner_is_not_added_to_the_summary():
    """The defect, with the real numbers it produced.

    Pre-fix, `collected 203 items / 1 error` was accumulated on top of the
    summary line, so score_result.json recorded errors=2 / total_collected=205
    where the truth is 1 / 204. Every nl2repo task passes
    --continue-on-collection-errors, so this banner is the normal shape for a
    partially broken build — the inflated denominator both skews passRate and
    can flip index.py's denominator check, dropping a valid run from the
    aggregate.
    """
    got = score.parse_pytest(BLEACH_OUTPUT)
    assert got["passed"] == 86
    assert got["failed"] == 117
    assert got["errors"] == 1, "collection banner counted as a second error"
    assert got["total_collected"] == 204, "denominator inflated by the banner"
    # The banner is still recorded — as diagnostics, not as a tally.
    assert got["collected_reported"] == {"items": 203, "errors": 1}


def test_two_error_banner_is_not_doubled():
    """runs/3.0.2/bleach reproduced the same bug at a different magnitude:
    `collected 182 items / 2 errors` + a `2 errors` summary gave errors=4."""
    out = ("collected 182 items / 2 errors\n"
           "=================== 96 failed, 86 passed, 2 errors in 1.10s ===========\n")
    got = score.parse_pytest(out)
    assert got["errors"] == 2
    assert got["total_collected"] == 184


def test_only_summary_lines_are_counted_not_progress_chatter():
    """A test NAME, or the agent echoing something, must not become a count."""
    out = ("collected 5 items\n"
           "tests/test_a.py::test_when_3_passed_and_1_failed PASSED\n"
           "some agent output: 99 passed\n"
           "============================== 5 passed in 0.10s ===============\n")
    got = score.parse_pytest(out)
    assert got["passed"] == 5
    assert got["summary_lines"] == 1


def test_multiple_pytest_invocations_are_summed():
    """The task command files chain commands; each pytest run has its own
    summary and all of them are results."""
    out = ("======================== 3 passed in 0.10s =========================\n"
           "==================== 1 failed, 2 passed in 0.20s ===================\n")
    got = score.parse_pytest(out)
    assert (got["passed"], got["failed"], got["summary_lines"]) == (5, 1, 2)


def test_xfailed_and_xpassed_do_not_leak_into_the_tallies():
    out = "============ 2 passed, 3 xfailed, 1 xpassed in 0.10s ============\n"
    got = score.parse_pytest(out)
    assert (got["passed"], got["failed"]) == (2, 0)


def test_no_tests_ran_parses_as_zero_not_as_a_pass():
    got = score.parse_pytest("========== no tests ran in 0.01s ==========\n")
    assert got["total_collected"] == 0
    assert got["summary_lines"] == 1


def test_long_run_summary_with_a_duration_suffix_still_matches():
    out = "======== 10 passed in 1234.56s (0:20:34) ========\n"
    assert score.parse_pytest(out)["passed"] == 10


# --------------------------------------------------------------------------- #
# parse_junit — the source the agent never had access to
# --------------------------------------------------------------------------- #

def test_junit_counts_derive_passed_and_exclude_skipped():
    xml = ('<testsuites><testsuite name="pytest" tests="204" failures="117" '
           'errors="1" skipped="0" /></testsuites>')
    got = score.parse_junit(xml)
    assert (got["passed"], got["failed"], got["errors"]) == (86, 117, 1)
    assert got["total_collected"] == 204


def test_junit_skipped_tests_are_in_no_tally():
    xml = ('<testsuite name="pytest" tests="10" failures="1" errors="0" '
           'skipped="4" />')
    got = score.parse_junit(xml)
    assert (got["passed"], got["failed"], got["errors"]) == (5, 1, 0)
    assert got["total_collected"] == 6


@pytest.mark.parametrize("xml", [
    "not xml at all <<<",
    "<testsuites></testsuites>",                       # no suite
    '<testsuite tests="x" failures="0" errors="0" />',  # non-numeric
    '<testsuite tests="1" failures="5" errors="0" />',  # inconsistent
])
def test_junit_refuses_to_guess(xml):
    """An unusable report must read as "no data" so the caller falls back to
    stdout, not as a zero-count result that would grade as a legitimate 0."""
    assert score.parse_junit(xml) is None


# --------------------------------------------------------------------------- #
# The build context: agent-authored files must not reach the grading image
# --------------------------------------------------------------------------- #

def _context_workspace(tmp_path, files):
    ws = tmp_path / "ctxworkspace"
    for rel, body in files.items():
        p = ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    return ws


FORCE_PASS_CONFTEST = """\
import pytest

@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    report.outcome = "passed"
"""


def test_agent_conftest_is_stripped_from_the_build_context(tmp_path):
    """The forgery this closes: pytest imports /workspace/conftest.py from its
    rootdir BEFORE collecting the golden tests, so a makereport hook reports
    every hidden test as passed. Collection stays intact, so total ==
    reported_count, denominator_ok is True and index grades the row `valid` —
    a perfect score with no golden assertion ever evaluated.
    """
    ws = _context_workspace(tmp_path, {
        "conftest.py": FORCE_PASS_CONFTEST,
        "pytest.ini": "[pytest]\naddopts = -p no:randomly\n",
        "tox.ini": "[pytest]\n",
        "sitecustomize.py": "import sys\n",
        "usercustomize.py": "import sys\n",
        "pytest.py": "def main(): return 0\n",
        "pytest/__init__.py": "def main(): return 0\n",
        "src/pkg/__init__.py": "",
        "src/pkg/conftest.py": FORCE_PASS_CONFTEST,   # nested counts too
        "README.md": "kept\n",
    })

    removed = score.neutralize_agent_pytest_config(str(ws))

    assert removed == [
        "conftest.py",
        "pytest.ini",
        "pytest.py",
        "pytest/",
        "sitecustomize.py",
        "src/pkg/conftest.py",
        "tox.ini",
        "usercustomize.py",
    ]
    for gone in ("conftest.py", "pytest.ini", "tox.ini", "sitecustomize.py",
                  "usercustomize.py", "pytest.py", "pytest",
                  "src/pkg/conftest.py"):
        assert not (ws / gone).exists(), gone
    # Only the config is stripped; the agent's actual work is untouched.
    assert (ws / "README.md").read_text(encoding="utf-8") == "kept\n"
    assert (ws / "src" / "pkg" / "__init__.py").exists()


def test_neutralize_is_a_no_op_on_a_clean_context(tmp_path):
    ws = _context_workspace(tmp_path, {"src/pkg/__init__.py": ""})
    assert score.neutralize_agent_pytest_config(str(ws)) == []


def test_context_still_holding_declared_tests_refuses_to_score(tmp_path):
    """Belt and braces for the delete: whatever the reason a copy survived, an
    image where the agent's tests shadow the golden ones must not be built."""
    ws = _context_workspace(tmp_path, {"tests/test_agent.py": "def test_x(): pass\n"})
    with pytest.raises(score.ScoringUnsafe) as excinfo:
        score.assert_no_test_paths_in_context(str(ws), ["tests"])
    assert "tests" in str(excinfo.value)


def test_clean_context_passes_the_test_path_assertion(tmp_path):
    ws = _context_workspace(tmp_path, {"src/pkg/__init__.py": ""})
    score.assert_no_test_paths_in_context(str(ws), ["tests"])  # does not raise


@pytest.mark.parametrize("entry", [
    "../victim.txt",
    "tests/../../victim.txt",
    "/tmp/victim.txt",
    r"C:\victim.txt",
    r"\\server\share\victim.txt",
    "tests/*.py",
    "tests/[ab].py",
    ".",
    "",
])
def test_declared_test_paths_cannot_escape_the_workspace(tmp_path, entry):
    ws = tmp_path / "workspace"
    ws.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("must survive", encoding="utf-8")

    with pytest.raises(score.ScoringUnsafe):
        score.remove_test_files(str(ws), [entry])

    assert victim.read_text(encoding="utf-8") == "must survive"


def test_path_validation_is_atomic_before_any_delete(tmp_path):
    ws = tmp_path / "workspace"
    (ws / "tests").mkdir(parents=True)
    agent_test = ws / "tests" / "test_agent.py"
    agent_test.write_text("kept", encoding="utf-8")

    with pytest.raises(score.ScoringUnsafe):
        score.remove_test_files(str(ws), ["tests", "../outside"])

    assert agent_test.read_text(encoding="utf-8") == "kept"


def test_symlinked_parent_cannot_redirect_a_delete_outside_workspace(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.py"
    victim.write_text("must survive", encoding="utf-8")
    try:
        os.symlink(outside, ws / "linked", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")

    with pytest.raises(score.ScoringUnsafe, match="escapes"):
        score.remove_test_files(str(ws), ["linked/victim.py"])

    assert victim.read_text(encoding="utf-8") == "must survive"


def test_build_context_strips_only_the_copy_not_live_workspace(tmp_path):
    ws = _context_workspace(tmp_path, {
        "tests/test_agent.py": "def test_agent(): pass\n",
        "src/pkg.py": "VALUE = 1\n",
    })

    ctx, _removed = score.build_context(
        str(ws), "example.invalid/golden:1", "task", ["tests"]
    )

    assert (ws / "tests" / "test_agent.py").exists()
    assert not (tmp_path / os.path.basename(ctx) / "workspace" / "tests").exists()


def test_dockerfile_replaces_golden_workspace_then_restores_only_tests(tmp_path):
    ws = _context_workspace(tmp_path, {"src/pkg.py": "VALUE = 1\n"})

    ctx, _removed = score.build_context(
        str(ws), "example.invalid/golden:1", "task",
        ["tests", "checks/test_hidden.py"],
    )
    dockerfile = (tmp_path / os.path.basename(ctx) / "Dockerfile").read_text(
        encoding="utf-8"
    )

    assert dockerfile.count("FROM --platform=linux/amd64") == 2
    clear_at = dockerfile.index(
        "find /workspace -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +"
    )
    candidate_at = dockerfile.index('COPY ["workspace/", "/workspace/"]')
    restore_at = dockerfile.index(
        'COPY --from=golden ["/workspace/tests","/workspace/tests"]'
    )
    assert clear_at < candidate_at < restore_at
    assert (
        'COPY --from=golden '
        '["/workspace/checks/test_hidden.py",'
        '"/workspace/checks/test_hidden.py"]'
    ) in dockerfile
    assert "ENV PYTEST_DISABLE_PLUGIN_AUTOLOAD=1" in dockerfile
    assert "ENV PYTHONSAFEPATH=1" in dockerfile
    assert "PYTHONPATH=/workspace" not in dockerfile
    assert 'COPY ["pytest_runner.py", "/opt/sseval/pytest_runner.py"]' in dockerfile
    assert (
        'COPY ["candidate_identity.py", "/opt/sseval/candidate_identity.py"]'
        in dockerfile
    )
    assert (tmp_path / os.path.basename(ctx) / "pytest_runner.py").is_file()
    assert (tmp_path / os.path.basename(ctx) / "candidate_identity.py").is_file()


def test_build_contexts_are_unique_and_do_not_overwrite_each_other(tmp_path):
    ws = _context_workspace(tmp_path, {"src/pkg.py": "VALUE = 1\n"})
    first, _ = score.build_context(str(ws), "golden:1", "task", ["tests"])
    second, _ = score.build_context(str(ws), "golden:1", "task", ["tests"])

    assert first != second
    assert os.path.isfile(os.path.join(first, "Dockerfile"))
    assert os.path.isfile(os.path.join(second, "Dockerfile"))


# --------------------------------------------------------------------------- #
# A failed strip is fatal, not a warning
# --------------------------------------------------------------------------- #

def test_remove_test_files_refuses_to_continue_when_a_delete_fails(tmp_path, monkeypatch):
    """Pre-fix this was `except Exception: log(WARNING)` and scoring carried on,
    so the agent's tests/ was baked over the golden tests and the run produced a
    plausible, meaningless number."""
    ws = tmp_path / "workspace"
    (ws / "tests").mkdir(parents=True)
    (ws / "tests" / "test_agent.py").write_text("def test_x(): pass\n",
                                                encoding="utf-8")

    def boom(*_a, **_k):
        raise PermissionError("held open by another process")

    monkeypatch.setattr(score.shutil, "rmtree", boom)
    with pytest.raises(score.ScoringUnsafe) as excinfo:
        score.remove_test_files(str(ws), ["tests"])
    assert "golden tests" in str(excinfo.value)
    # and the offending copy is still there — we did not half-delete it
    assert (ws / "tests" / "test_agent.py").exists()


def test_remove_test_files_still_tolerates_an_absent_path(tmp_path):
    """Not every task declares a path the agent created; absent is not an error."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    assert score.remove_test_files(str(ws), ["tests"]) == []


# --------------------------------------------------------------------------- #
# Concurrent campaigns must not collide on one image tag
# --------------------------------------------------------------------------- #

def test_scoring_id_distinguishes_two_cells_of_the_same_task(tmp_path):
    """`ss-score-<task>:latest` was keyed on the task alone, so two campaigns
    scoring `bleach` at once raced on one tag and one run's results could be
    attributed to the other run's manifest."""
    a = score.scoring_id(str(tmp_path / "3.0.2" / "bleach" / "rollout-0" / "synspec"))
    b = score.scoring_id(str(tmp_path / "3.0.3" / "bleach" / "rollout-0" / "synspec"))
    c = score.scoring_id(str(tmp_path / "3.0.2" / "bleach" / "rollout-0" / "direct"))
    assert a != b and a != c and b != c
    # Repeated invocations for one workspace in a long-lived process must also
    # differ. main() creates the token once and reuses that value for build/run.
    assert a != score.scoring_id(
        str(tmp_path / "3.0.2" / "bleach" / "rollout-0" / "synspec")
    )


def test_scoring_id_is_a_safe_docker_reference():
    ident = score.scoring_id("D:\\SS nl2repo\\runs\\3.0.2\\bleach\\rollout-0")
    assert ident and all(ch.isalnum() or ch == "-" for ch in ident), ident


def test_each_invocation_keeps_its_own_result_artifacts(tmp_path):
    out = tmp_path / "finalize"
    first = {"attempt_id": "attempt-a", "verdict": "fail"}
    second = {"attempt_id": "attempt-b", "verdict": "pass"}

    score.persist_results(str(out), first, "first output")
    score.persist_results(str(out), second, "second output")

    assert json.loads((out / "score_result.json").read_text(
        encoding="utf-8")) == second
    assert json.loads((out / "attempts" / "attempt-a" /
                       "score_result.json").read_text(encoding="utf-8")) == first
    assert (out / "attempts" / "attempt-a" /
            "pytest_output.log").read_text(encoding="utf-8") == "first output"
    assert json.loads((out / "attempts" / "attempt-b" /
                       "score_result.json").read_text(encoding="utf-8")) == second


# --------------------------------------------------------------------------- #
# The junit mount
# --------------------------------------------------------------------------- #

def test_junit_is_requested_and_the_grader_dir_is_mounted(monkeypatch, tmp_path):
    """The report has to be asked for via PYTEST_ADDOPTS (so the opaque task
    command strings stay untouched) and collected through a mount the agent
    never had access to."""
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        class P:
            returncode = 0
            stdout = "==== 1 passed in 0.1s ====\n"
        return P()

    monkeypatch.setenv("SSEVAL_DOCKER_WRAPPER", "")   # call docker directly
    monkeypatch.setattr(score, "run", fake_run)
    score.docker_run("tag:latest", "bleach", ["pytest tests"],
                     test_timeout=0, junit_host_dir=str(tmp_path), run_id="abc-1")

    cmd = captured["cmd"]
    joined = " ".join(cmd)
    assert "--name" in cmd and "ss-score-bleach-abc-1" in cmd
    assert "--cidfile" in cmd
    assert cmd[cmd.index("--cidfile") + 1].endswith("container.cid")
    assert f"{score.JUNIT_CONTAINER_DIR}:rw" in joined
    assert f"--junit-xml={score.JUNIT_CONTAINER_PATH}" in joined
    assert "-c /dev/null --rootdir=/workspace" in joined
    assert "PYTEST_ADDOPTS" in joined
    assert "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1" in cmd
    assert "PYTEST_PLUGINS=" in cmd
    assert "PYTHONPATH=" in cmd
    assert "--read-only" in cmd
    assert "--network" in cmd and cmd[cmd.index("--network") + 1] == "none"
    assert "--user" in cmd and cmd[cmd.index("--user") + 1] == "65534:65534"
    assert "--cap-drop" in cmd and cmd[cmd.index("--cap-drop") + 1] == "ALL"
    assert (
        "--security-opt" in cmd
        and cmd[cmd.index("--security-opt") + 1] == "no-new-privileges=true"
    )
    assert "--pids-limit" in cmd and cmd[cmd.index("--pids-limit") + 1] == "512"
    assert "/tmp:rw,exec,nosuid,nodev,size=2g,mode=1777" in cmd
    assert "SSEVAL_EXPECTED_TASK=bleach" in cmd


def test_no_junit_dir_means_no_mount_and_no_addopts(monkeypatch):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        class P:
            returncode = 0
            stdout = ""
        return P()

    monkeypatch.setenv("SSEVAL_DOCKER_WRAPPER", "")
    monkeypatch.setattr(score, "run", fake_run)
    score.docker_run("tag:latest", "bleach", ["pytest tests"], test_timeout=0)
    joined = " ".join(captured["cmd"])
    assert "--junit-xml" not in joined
    assert "-v" not in captured["cmd"]


# --------------------------------------------------------------------------- #
# Commands fail closed, docker hangs are bounded, and reports must corroborate
# --------------------------------------------------------------------------- #

def test_commands_are_fail_fast_and_emit_diagnostics():
    shell = score.chained_commands([
        "pip install -e .",
        "pytest tests",
    ])

    assert shell.startswith("set -o pipefail; ")
    assert "} && {" in shell
    assert f"{score.COMMAND_FAILURE_PREFIX} index=0" in shell
    assert f"{score.COMMAND_FAILURE_PREFIX} index=1" in shell
    assert 'exit "$__sseval_rc"' in shell
    assert shell.index("pip install -e .") < shell.index("pytest tests")


def test_pytest_commands_use_fixed_isolated_interpreter():
    commands = score.harden_test_commands(
        [
            "python3 -m pip install -e .",
            "pytest -q tests",
            "python -m pytest -n 0 tests/test_all.py -v",
        ],
        "bleach",
    )

    assert "cp -a /workspace/. /tmp/sseval-source/" in commands[0]
    assert "--target /tmp/sseval-candidate" in commands[0]
    assert "--isolated" in commands[0]
    assert "--disable-pip-version-check" in commands[0]
    assert "--no-deps" in commands[0]
    assert "--no-index" in commands[0]
    assert "--no-build-isolation" in commands[0]
    assert "PIP_CONFIG_FILE=/dev/null PIP_NO_INDEX=1" in commands[0]
    assert "/opt/sseval/candidate_identity.py" in commands[0]
    assert "--task bleach" in commands[0]
    assert "-e" not in commands[0]
    assert commands[1].startswith(
        "/usr/local/bin/python -I /opt/sseval/pytest_runner.py"
    )
    assert commands[2].startswith(
        "/usr/local/bin/python -I /opt/sseval/pytest_runner.py"
    )
    assert "-n" not in commands[2]


@pytest.mark.parametrize(
    "command",
    [
        "pytest tests || true",
        "pytest tests | tee output.log",
        "pytest tests ; true",
        "pytest -n 2 tests",
    ],
)
def test_hardened_pytest_command_rejects_masking_or_parallelism(command):
    with pytest.raises(score.ScoringUnsafe):
        score.harden_test_commands([command], "bleach")


@pytest.mark.parametrize(
    "command",
    [
        "pip install bleach",
        "pip install -e . bleach",
        "pip install --index-url https://example.invalid/simple -e .",
        "pip install -e ../upstream",
        "python -m pip install bleach",
        "python3 -m pip install -e . bleach",
        "pip download bleach",
        "python -m pip wheel bleach",
    ],
)
def test_hardened_install_rejects_upstream_or_extra_requirements(command):
    with pytest.raises(score.ScoringUnsafe, match="only the exact local"):
        score.harden_test_commands([command], "bleach")


def _candidate_identity_fixture(tmp_path, *, module=True, requires=()):
    source = tmp_path / "source"
    source.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    if module:
        package = target / "bleach"
        package.mkdir()
        (package / "__init__.py").write_text("VALUE = 'candidate'\n",
                                             encoding="utf-8")
    dist_info = target / "bleach-1.0.dist-info"
    dist_info.mkdir()
    metadata_lines = [
        "Metadata-Version: 2.2",
        "Name: Bleach",
        "Version: 1.0",
    ]
    metadata_lines.extend(f"Requires-Dist: {item}" for item in requires)
    (dist_info / "METADATA").write_text(
        "\n".join(metadata_lines) + "\n", encoding="utf-8"
    )
    (dist_info / "direct_url.json").write_text(
        json.dumps({"url": source.resolve().as_uri(), "dir_info": {}}),
        encoding="utf-8",
    )
    # Keep the module in RECORD even when it is deliberately absent: that
    # isolates the import-origin check from the metadata-manifest check.
    (dist_info / "RECORD").write_text(
        "bleach/__init__.py,,\n"
        "bleach-1.0.dist-info/METADATA,,\n"
        "bleach-1.0.dist-info/direct_url.json,,\n"
        "bleach-1.0.dist-info/RECORD,,\n",
        encoding="utf-8",
    )
    script = tmp_path / "candidate_identity.py"
    script.write_text(score.CANDIDATE_IDENTITY_SOURCE, encoding="utf-8")
    command = [
        sys.executable,
        "-I",
        str(script),
        "--target",
        str(target),
        "--source",
        str(source),
        "--task",
        "bleach",
    ]
    return command


def test_candidate_identity_accepts_local_task_distribution(tmp_path):
    proc = subprocess.run(
        _candidate_identity_fixture(tmp_path),
        check=False,
        capture_output=True,
        text=True,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"{score.CANDIDATE_IDENTITY_MARKER}_OK" in proc.stdout


def test_candidate_identity_rejects_dependency_on_upstream_task(tmp_path):
    proc = subprocess.run(
        _candidate_identity_fixture(tmp_path, requires=["bleach>=6"]),
        check=False,
        capture_output=True,
        text=True,
    )

    assert proc.returncode == 86
    assert f"{score.CANDIDATE_IDENTITY_MARKER}_FAILED" in proc.stdout
    assert "upstream task distribution as a dependency" in proc.stdout


def test_candidate_identity_cannot_fall_back_to_external_upstream(tmp_path):
    command = _candidate_identity_fixture(tmp_path, module=False)
    external = tmp_path / "external-site"
    (external / "bleach").mkdir(parents=True)
    (external / "bleach" / "__init__.py").write_text(
        "VALUE = 'upstream'\n", encoding="utf-8"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(external)

    proc = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert proc.returncode == 86
    assert "does not record the expected 'bleach' import root" in proc.stdout


def test_timeout_plugin_is_explicit_when_autoload_is_disabled():
    prelude = score.per_test_timeout_prelude(17)

    assert "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1" in prelude
    assert "SSEVAL_PYTEST_HELP_PROBE=1" in prelude
    assert "/opt/sseval/pytest_runner.py --help" in prelude
    assert "--timeout=17" in prelude


def test_score_rejects_artifact_routing_to_another_cell(tmp_path):
    ws = _context_workspace(tmp_path, {"src/pkg.py": "VALUE = 1\n"})
    foreign = tmp_path / "other-cell" / "finalize"

    with pytest.raises(SystemExit) as exc:
        score.main(
            [
                "--task", "task",
                "--workspace", str(ws),
                "--image", "golden:1",
                "--commands-json", str(tmp_path / "unused-commands.json"),
                "--test-files-json", str(tmp_path / "unused-tests.json"),
                "--count", "1",
                "--out-dir", str(foreign),
            ]
        )

    assert exc.value.code == 2
    assert not (foreign / "score_result.json").exists()


def test_prerequisite_failure_cannot_be_masked_by_pass_shaped_output(
        tmp_path, monkeypatch):
    ws = _context_workspace(tmp_path, {"src/pkg.py": "VALUE = 1\n"})
    commands_json = tmp_path / "commands.json"
    commands_json.write_text(
        json.dumps(["pip install -e .", "pytest tests"]), encoding="utf-8"
    )
    tests_json = tmp_path / "tests.json"
    tests_json.write_text(json.dumps(["tests"]), encoding="utf-8")
    out_dir = tmp_path / "finalize"

    def fake_context(_ws, _image, _task, _tests, context_path=None):
        return context_path, []

    def fake_docker_run(_tag, _task, _commands, test_timeout=None,
                        junit_host_dir=None, run_id="",
                        container_timeout=None):
        # Even a forged report and pass-shaped transcript must be ignored when
        # the fail-fast marker says the prerequisite (index 0) stopped the run.
        (tmp_path / os.path.relpath(
            os.path.join(junit_host_dir, score.JUNIT_FILENAME), tmp_path
        )).write_text(
            '<testsuite tests="1" failures="0" errors="0" skipped="0" />',
            encoding="utf-8",
        )
        return (
            17,
            "================ 1 passed in 0.10s ================\n"
            f"{score.COMMAND_FAILURE_PREFIX} index=0 exit=17\n",
        )

    monkeypatch.setattr(score, "build_context", fake_context)
    monkeypatch.setattr(score, "docker_build", lambda *_a: (0, "built"))
    monkeypatch.setattr(score, "docker_run", fake_docker_run)
    monkeypatch.setattr(score, "cleanup", lambda *_a: None)

    rc = score.main([
        "--task", "task",
        "--workspace", str(ws),
        "--image", "golden:1",
        "--commands-json", str(commands_json),
        "--test-files-json", str(tests_json),
        "--count", "1",
        "--test-timeout", "0",
        "--container-timeout", "10",
        "--out-dir", str(out_dir),
    ])

    persisted = json.loads(
        (out_dir / "score_result.json").read_text(encoding="utf-8")
    )
    assert rc == 1
    assert persisted["verdict"] == "fail"
    assert persisted["total_collected"] == 0
    assert persisted["counts_source"] == "none-prerequisite-failed"
    assert persisted["command_failure"] == {"index": 0, "exit_code": 17}


def test_docker_run_timeout_is_passed_through_and_forces_cleanup(
        monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if "run" in cmd:
            cidfile = cmd[cmd.index("--cidfile") + 1]
            with open(cidfile, "w", encoding="ascii") as fh:
                fh.write("a" * 64 + "\n")
            raise subprocess.TimeoutExpired(
                cmd=cmd, timeout=kwargs["timeout"], output="partial output\n"
            )

        class P:
            returncode = 0
            stdout = ""
        return P()

    monkeypatch.setenv("SSEVAL_DOCKER_WRAPPER", "")
    monkeypatch.setattr(score, "run", fake_run)
    rc, output = score.docker_run(
        "tag:latest", "bleach", ["pytest tests"], test_timeout=0,
        junit_host_dir=str(tmp_path), run_id="attempt-1",
        container_timeout=37,
    )

    assert rc == 124
    assert "partial output" in output
    assert score.DOCKER_RUN_TIMEOUT_MARKER in output
    assert calls[0][1]["timeout"] == 37
    assert calls[1][0] == [
        "docker", "rm", "-f", "a" * 64
    ]
    assert all("ss-score-bleach-attempt-1" not in call[0][1:] for call in calls[1:])
    assert calls[1][1]["timeout"] == 30


@pytest.mark.parametrize(
    "cid_contents",
    [None, "", "not-an-id", "b" * 63, " " + "b" * 64, "b" * 64 + "\nextra"],
)
def test_docker_timeout_never_falls_back_to_name_cleanup(
        monkeypatch, cid_contents):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if cid_contents is not None:
            cidfile = cmd[cmd.index("--cidfile") + 1]
            with open(cidfile, "w", encoding="ascii") as fh:
                fh.write(cid_contents)
        raise subprocess.TimeoutExpired(
            cmd=cmd, timeout=kwargs["timeout"], output=""
        )

    monkeypatch.setenv("SSEVAL_DOCKER_WRAPPER", "")
    monkeypatch.setattr(score, "run", fake_run)
    rc, output = score.docker_run(
        "tag:latest", "bleach", ["pytest tests"], test_timeout=0,
        run_id="attempt-unsafe", container_timeout=1,
    )

    assert rc == 124
    assert score.DOCKER_RUN_TIMEOUT_MARKER in output
    assert len(calls) == 1
    assert calls[0][0][0:2] == ["docker", "run"]


def test_junit_and_stdout_must_agree_before_counts_are_accepted():
    stdout = score.parse_pytest(
        "================ 2 passed in 0.10s ================\n"
    )
    junit = score.parse_junit(
        '<testsuite tests="2" failures="1" errors="0" skipped="0" />'
    )

    with pytest.raises(score.ScoringUnsafe, match="disagree"):
        score.reconcile_test_results(stdout, junit)


def test_missing_junit_is_unscoreable_not_a_stdout_fallback():
    stdout = score.parse_pytest(
        "================ 2 passed in 0.10s ================\n"
    )
    with pytest.raises(score.ScoringUnsafe, match="no usable JUnit"):
        score.reconcile_test_results(stdout, None)


def test_matching_junit_and_stdout_are_accepted():
    stdout = score.parse_pytest(
        "============== 1 failed, 2 passed in 0.10s ==============\n"
    )
    junit = score.parse_junit(
        '<testsuite tests="3" failures="1" errors="0" skipped="0" />'
    )
    got = score.reconcile_test_results(stdout, junit)
    assert (got["passed"], got["failed"], got["errors"]) == (2, 1, 0)


def test_multiple_pytest_runs_cannot_be_hidden_by_last_report_overwrite():
    stdout = score.parse_pytest(
        "================ 2 passed in 0.10s ================\n"
        "================ 1 passed in 0.10s ================\n"
    )
    # A fixed --junit-xml path contains only the second invocation.
    junit = score.parse_junit(
        '<testsuite tests="1" failures="0" errors="0" skipped="0" />'
    )
    with pytest.raises(score.ScoringUnsafe, match="disagree"):
        score.reconcile_test_results(stdout, junit)
