"""Static checks on the SWE-Chain launchers.

These scripts run detached in WSL and their failures show up hours later (or,
worse, as a silently wrong output dir), so the cheap invariants are pinned here
rather than only in scripts/preflight.py.
"""

import functools
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = ["swechain_launch.sh", "swechain_launch_selfevo.sh", "swechain_eval.sh"]


def _text(name):
    return (REPO / "scripts" / name).read_text(encoding="utf-8")


@functools.lru_cache(maxsize=1)
def _working_bash():
    """
    Path to Bash that both EXISTS and RUNS, or None.

    `shutil.which` is not enough on Windows: `bash.EXE` is usually the WSL stub,
    which sits on PATH and then fails to launch whenever the VM is down. Probing
    availability alone turned an infrastructure outage into five red assertions
    about a sed expression that was never wrong — the opposite of what a test is
    for. The launchers require Bash (`set -o pipefail`), so accepting `/bin/sh`
    also selects Dash on Ubuntu and tests the wrong interpreter. Skip when Bash
    is missing or broken; fail only when the thing under test actually drifted.
    """
    candidates = [shutil.which("bash")]
    if sys.platform == "win32":
        candidates = [
            r"C:\Program Files\Git\usr\bin\bash.exe",
            r"C:\Program Files\Git\bin\bash.exe",
            *candidates,
        ]
    for path in candidates:
        if not path or not os.path.exists(path):
            continue
        env = dict(os.environ)
        env["PATH"] = os.pathsep.join(
            [os.path.dirname(path), env.get("PATH", "")])
        try:
            probe = subprocess.run(
                [path, "-c",
                 'test -n "${BASH_VERSION:-}" && set -o pipefail && '
                 "printf test | sed s/test/ok/ | grep -q ok && "
                 "dirname /a/b >/dev/null"],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode == 0:
            return path, env
    return None, None


@pytest.mark.parametrize("name", SCRIPTS)
def test_launchers_have_no_hardcoded_host_paths(name):
    path = REPO / "scripts" / name
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    assert raw.count(b"\r") == 0, f"{name} has CR bytes (breaks bash in WSL)"
    assert "set -euo pipefail" in text
    # Comments may still NAME the removed roots (they explain why the paths are
    # derived now); only executable lines must be free of them.
    active = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    assert not any("/mnt/d/" in ln for ln in active), \
        f"{name} still hardcodes a host root"
    # mirrors scripts/preflight.py's launcher check so a regression fails here
    # too, not only in the preflight run
    assert any("PYTHONUNBUFFERED=1" in ln for ln in active), \
        f"{name} does not set PYTHONUNBUFFERED on a non-comment line"


@pytest.mark.parametrize("name", SCRIPTS)
def test_scripts_take_an_arm_and_guard_missing_paths(name):
    text = _text(name)
    assert "synergyspec-direct" in text, f"{name} cannot select the control arm"
    assert "die()" in text, f"{name} has no loud-failure helper"
    # Docker auto-creates a missing bind source, so a wrong root must be an
    # error here rather than a mysterious "no eligible task" later.
    assert "no SWE-Chain checkout at" in text


def test_arm_drives_both_agent_name_and_mode():
    """The two arms can never disagree: one `arm` variable feeds the agent name
    AND SSEVAL_MODE. That is the whole fix for the resume-inheritance defect."""
    for name in ("swechain_launch.sh", "swechain_launch_selfevo.sh"):
        text = _text(name)
        assert 'export SSEVAL_MODE="$arm"' in text, name
        assert "agent=synergyspec-direct" in text, name
        assert 'if [ -f "${outdir}/chain.json" ]' in text, name
        assert "SSEVAL_ARM_FORCE" in text, name


SAFE_MODEL_RX = re.compile(r'^safe_model=.*$', re.MULTILINE)


@pytest.mark.parametrize("model", [
    "gpt-5.4-mini", "claude/sonnet 4.5", "..weird__name..", "a", "x y z",
])
def test_safe_model_sed_matches_chain_py(model):
    """The launchers recompute chain.py's output-dir name in sh. A drift here
    silently points the arm guard and the eval script at the wrong directory."""
    bash, env = _working_bash()
    if bash is None:
        pytest.skip("no working Bash on this host")
    line = SAFE_MODEL_RX.search(_text("swechain_launch.sh"))
    assert line, "swechain_launch.sh no longer computes safe_model"
    prog = 'model="$1"; ' + line.group(0) + '; printf %s "$safe_model"'
    got = subprocess.run([bash, "-c", prog, "_", model],
                         capture_output=True, text=True, check=True,
                         env=env).stdout
    expected = re.sub(r"[^A-Za-z0-9_.-]+", "-", model).strip(".-")
    assert got == expected


def test_eval_script_orders_the_audit_before_the_scorer():
    """Static half: the gate must appear before the thing it gates.

    The script used to run `bash eval.sh` first and audit afterwards, directly
    beneath a comment claiming "no clean verdict, no score" — a score already on
    disk is indistinguishable from an attested one to every consumer that walks
    results/, whatever exit status the script eventually returned.
    """
    text = _text("swechain_eval.sh")
    audit = text.index("leak_audit.py")
    scorer = text.index("bash eval.sh")
    assert audit < scorer, "the scorer runs before the leak audit"


def test_eval_script_refuses_to_score_without_a_clean_leak_verdict(tmp_path):
    """Behavioural half: with a stub leak_audit.py that exits non-zero, the
    script must abort BEFORE the scorer runs.

    The previous version of this test only grepped four substrings out of the
    script, so it would have stayed green if the `|| die` were deleted — which
    is the entire behaviour it is named for.
    """
    bash, env = _working_bash()
    if bash is None:
        pytest.skip("no working Bash on this host")

    # A fake repo whose layout is just enough for the script to reach the gate.
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "benchmarks" / "swechain").mkdir(parents=True)
    chk = repo / "vendor" / "SWE-Chain"
    outdir = chk / "results" / "poetry_1.5.0_to_1.8.5" / "synergyspec-openai-gpt-5.4-mini"
    outdir.mkdir(parents=True)
    (outdir / "chain.json").write_text("{}", encoding="utf-8")
    (chk / ".venv" / "bin").mkdir(parents=True)
    (chk / ".venv" / "bin" / "activate").write_text("", encoding="utf-8")
    # eval.sh records that it ran; if the gate works, this file never appears.
    ran = tmp_path / "scorer-ran"
    (chk / "eval.sh").write_text(
        f'#!/bin/sh\ntouch "{ran.as_posix()}"\n', encoding="utf-8", newline="\n")

    (repo / "benchmarks" / "swechain" / "install_adapter.py").write_text(
        "import sys; sys.exit(0)\n", encoding="utf-8", newline="\n")
    # The gate says NOT clean.
    (repo / "benchmarks" / "swechain" / "leak_audit.py").write_text(
        "import sys\nprint('verdict: not-audited')\nsys.exit(1)\n",
        encoding="utf-8", newline="\n")

    script = repo / "scripts" / "swechain_eval.sh"
    script.write_text(_text("swechain_eval.sh"), encoding="utf-8", newline="\n")

    proc = subprocess.run([bash, "scripts/swechain_eval.sh",
                           "poetry_1.5.0_to_1.8.5", "synspec"],
                          capture_output=True, text=True, timeout=120,
                          cwd=str(repo), env=env)

    assert proc.returncode != 0, "a non-clean leak verdict did not abort the run"
    assert not ran.exists(), "the scorer ran despite a non-clean leak verdict"
    assert "leak audit not clean" in (proc.stderr + proc.stdout)


def test_eval_script_still_asserts_its_preconditions():
    text = _text("swechain_eval.sh")
    assert "install_adapter.py" in text
    assert "no chain.json at" in text
