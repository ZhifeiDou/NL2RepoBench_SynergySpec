"""Invariants of the builder image and of CI.

Neither can be executed from a dev box (no Docker daemon here, no GitHub
runner), and both fail LATE and expensively when they drift: a mislabeled
builder image only shows up months later as a benchmark number attributed to
the wrong SynergySpec version, by which time nothing on disk contradicts it.

So the invariants are pinned twice over:

  * statically, over the file text (the exact-path install exists, the
    version-agnostic glob install does not, CI runs what it claims to run);
  * behaviourally, by lifting the Dockerfile's own `sh` fragments out of the
    RUN instructions and executing them against fake staged tarballs. The
    fragments are POSIX sh, so a host shell runs them faithfully; `npm`/`node`
    are stubbed and /tmp/sspkg is repointed at a temp dir.
"""

import functools
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DOCKERFILE = REPO / "docker" / "builder.Dockerfile"
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
DEFAULT_CONFIG = REPO / "configs" / "default.yaml"
PYPROJECT = REPO / "pyproject.toml"


# --------------------------------------------------------------------------
# Dockerfile parsing
# --------------------------------------------------------------------------

def _instructions(text):
    """Dockerfile instructions with `\\`-continuations joined, as docker does.

    docker strips comment-only lines *inside* a continued instruction and then
    removes the backslash+newline, so `RUN a \\` + `    b` reaches /bin/sh as
    `RUN a     b`. Reproducing that is what makes the extracted fragment the
    same string the daemon would run.
    """
    out, buf, cont = [], "", False
    for raw in text.split("\n"):
        if raw.lstrip().startswith("#"):
            continue
        if not cont:
            if not raw.strip():
                continue
            buf = ""
        stripped = raw.rstrip()
        if stripped.endswith("\\"):
            buf += stripped[:-1]
            cont = True
        else:
            buf += raw
            out.append(buf)
            cont = False
    if cont:
        out.append(buf)
    return out


@functools.lru_cache(maxsize=1)
def _dockerfile():
    return DOCKERFILE.read_text(encoding="utf-8")


def _run_body(marker):
    """Shell body of the single RUN instruction containing `marker`."""
    hits = [i for i in _instructions(_dockerfile())
            if i.startswith("RUN ") and marker in i]
    assert len(hits) == 1, f"expected exactly one RUN containing {marker!r}, got {len(hits)}"
    return hits[0][len("RUN "):]


INSTALL_MARKER = "npm install -g opencode-ai"
# `npm root -g` is NOT unique — the policy-seed RUN uses it too — so the marker
# for the mislabel guard is its own error text, which nothing else emits.
ASSERT_MARKER = "image would be mislabeled"


# --------------------------------------------------------------------------
# Static: the tarball install is addressed by exact version, never by glob
# --------------------------------------------------------------------------

def test_dockerfile_has_no_cr_bytes():
    assert DOCKERFILE.read_bytes().count(b"\r") == 0


def test_base_image_is_pinned_by_full_multiarch_digest():
    match = re.search(
        r"^FROM node:20-bookworm@sha256:([0-9a-f]{64})$",
        _dockerfile(),
        re.MULTILINE,
    )
    assert match, "builder base must retain a readable tag plus immutable digest"
    assert "hub.docker.com/v2/namespaces/library/repositories/node/tags/" in _dockerfile()


def test_install_never_passes_a_glob_to_npm():
    """The defect: `npm install -g ... /tmp/sspkg/synergyspec-selfevolving-*.tgz`.

    The glob is version-agnostic AND expands to every staged tarball, so
    `--build-arg SS_VERSION=3.0.2` could install a 3.0.3-dev pack (or several
    packs) into an image tagged 3.0.2. A glob is still allowed for *counting*
    what is staged; it must never reach npm.
    """
    body = _run_body(INSTALL_MARKER)
    for cmd in re.findall(r"npm install[^;&|]*", body):
        assert "*" not in cmd, f"npm install still takes a glob: {cmd.strip()}"


def test_install_uses_the_exact_ss_version_tarball_path():
    body = _run_body(INSTALL_MARKER)
    assert "/tmp/sspkg/synergyspec-selfevolving-${SS_VERSION}.tgz" in body


def test_registry_fallback_is_preserved():
    """docker/pkg/ empty (a fresh clone) must still build from the registry."""
    assert "synergyspec-selfevolving@${SS_VERSION}" in _run_body(INSTALL_MARKER)


def test_sha256sums_is_actually_verified():
    body = _run_body(INSTALL_MARKER)
    assert "SHA256SUMS" in body and "sha256sum" in body


def test_a_version_assertion_run_exists():
    body = _run_body(ASSERT_MARKER)
    assert "SS_VERSION" in body and "exit 1" in body


# --------------------------------------------------------------------------
# Behavioural: run the extracted fragments under a real POSIX shell
# --------------------------------------------------------------------------

@functools.lru_cache(maxsize=1)
def _posix_shell():
    """A POSIX shell that EXISTS, RUNS, and has the coreutils the fragment uses.

    `shutil.which` alone is not enough on Windows: `bash.EXE` there is usually
    the WSL stub, which sits on PATH and fails whenever the VM is down. Probing
    for real turns an infrastructure outage into a skip instead of five red
    assertions about a shell fragment that never changed.
    """
    if sys.platform == "win32":
        # Prefer native Git sh. WindowsApps\bash.exe is a WSL forwarding stub:
        # it may pass a trivial probe while re-quoting a real `-c` program.
        candidates = [r"C:\Program Files\Git\usr\bin\sh.exe",
                      r"C:\Program Files\Git\bin\sh.exe",
                      shutil.which("sh"), shutil.which("bash")]
    else:
        candidates = [shutil.which("sh"), shutil.which("bash")]
    for path in candidates:
        if not path or not os.path.exists(path):
            continue
        env = dict(os.environ)
        env["PATH"] = os.pathsep.join([os.path.dirname(path), env.get("PATH", "")])
        try:
            probe = subprocess.run(
                [path, "-c", "sha256sum --version >/dev/null && awk 'BEGIN{}' && printf ok"],
                capture_output=True, text=True, timeout=60, env=env)
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode == 0 and probe.stdout.strip() == "ok":
            return path, env["PATH"]
    return None, None


def _requires_shell():
    sh, path = _posix_shell()
    if sh is None:
        pytest.skip("no POSIX shell with coreutils on this host")
    return sh, path


NPM_STUB = """#!/bin/sh
# fake npm: `npm root -g` answers $FAKE_NPM_ROOT, everything else is logged.
if [ "$1" = "root" ]; then printf '%s\\n' "$FAKE_NPM_ROOT"; exit 0; fi
printf 'npm %s\\n' "$*" >> "$NPM_LOG"
exit 0
"""

# Only supports the one call the Dockerfile makes; reading the version out of
# the very file the fragment pointed at is what proves it resolved the right
# package.json.
NODE_STUB = """#!/bin/sh
p=$(printf '%s' "$2" | sed -e "s/^require('//" -e "s/').version$//")
sed -n 's/.*"version"[ ]*:[ ]*"\\([^"]*\\)".*/\\1/p' "$p"
"""


def _stub_bin(tmp_path):
    binned = tmp_path / "bin"
    binned.mkdir(exist_ok=True)
    for name, body in (("npm", NPM_STUB), ("node", NODE_STUB)):
        p = binned / name
        p.write_text(body, encoding="utf-8", newline="\n")
        p.chmod(0o755)
    return binned


def _exec_install(tmp_path, ss_version, staged=(), sums=None):
    """Run the install fragment with `staged` tarballs in a fake docker/pkg/."""
    sh, shell_path = _requires_shell()
    pkg = tmp_path / "sspkg"
    pkg.mkdir(exist_ok=True)
    for name, content in staged:
        (pkg / name).write_bytes(content)
    if sums is not None:
        (pkg / "SHA256SUMS").write_text(sums, encoding="utf-8", newline="\n")
    log = tmp_path / "npm.log"

    # Substitute RELATIVE paths and run with cwd=tmp_path. The image paths this
    # replaces (/tmp/sspkg, /opt/...) never contain spaces, but pytest's tmp_path
    # does on this host ("Zhifei Dou"), and the fragment redirects to
    # /opt/ss-install-source.txt unquoted — as it may, given its real target.
    # Injecting a spaced absolute path would test the harness, not the Dockerfile.
    body = (_run_body(INSTALL_MARKER)
            .replace("/tmp/sspkg", "./sspkg")
            .replace("/opt/ss-install-source.txt", "./ss-install-source.txt"))
    env = dict(os.environ)
    env.update(PATH=os.pathsep.join([str(_stub_bin(tmp_path)), shell_path]),
               SS_VERSION=ss_version, OPENCODE_VERSION="1.17.7",
               NPM_LOG=log.as_posix(), FAKE_NPM_ROOT=str(tmp_path / "nmroot"))
    proc = subprocess.run([sh, "-c", body], capture_output=True, text=True,
                          timeout=120, env=env, cwd=str(tmp_path))
    installed = log.read_text(encoding="utf-8") if log.exists() else ""
    return proc, installed


def _exec_version_assert(tmp_path, ss_version, installed_version):
    """Run the mislabel-guard fragment against a fake global node_modules."""
    sh, shell_path = _requires_shell()
    root = tmp_path / "nmroot"
    if installed_version is not None:
        pkg_dir = root / "synergyspec-selfevolving"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "package.json").write_text(
            json.dumps({"name": "synergyspec-selfevolving",
                        "version": installed_version}, indent=2) + "\n",
            encoding="utf-8", newline="\n")
    env = dict(os.environ)
    env.update(PATH=os.pathsep.join([str(_stub_bin(tmp_path)), shell_path]),
               SS_VERSION=ss_version, FAKE_NPM_ROOT=root.as_posix(),
               NPM_LOG=str(tmp_path / "npm.log"))
    return subprocess.run([sh, "-c", _run_body(ASSERT_MARKER)],
                          capture_output=True, text=True, timeout=120, env=env)


TARBALL = b"not really a tarball, only its sha256 matters here\n"


@pytest.fixture(scope="module")
def tarball_sha():
    import hashlib
    return hashlib.sha256(TARBALL).hexdigest()


def test_empty_pkg_dir_installs_from_the_registry(tmp_path):
    proc, installed = _exec_install(tmp_path, "3.0.2")
    assert proc.returncode == 0, proc.stderr
    assert "synergyspec-selfevolving@3.0.2" in installed
    assert ".tgz" not in installed


def test_matching_tarball_is_installed_by_exact_path(tmp_path, tarball_sha):
    name = "synergyspec-selfevolving-3.0.3-dev.20260728.tgz"
    proc, installed = _exec_install(
        tmp_path, "3.0.3-dev.20260728", staged=[(name, TARBALL)],
        sums=f"{tarball_sha} *{name}\n")
    assert proc.returncode == 0, proc.stderr
    assert name in installed
    # the registry spec must NOT also be installed
    assert "synergyspec-selfevolving@" not in installed


def test_tarball_for_another_version_fails_the_build(tmp_path, tarball_sha):
    """THE DEFECT. docker/pkg/ holds the 3.0.3-dev pack; the build asks for
    3.0.2. The old glob install silently baked 3.0.3-dev into an image tagged
    (and later reported as) 3.0.2. It must now be a hard build failure, and npm
    must not be invoked at all."""
    name = "synergyspec-selfevolving-3.0.3-dev.20260728.tgz"
    proc, installed = _exec_install(
        tmp_path, "3.0.2", staged=[(name, TARBALL)], sums=f"{tarball_sha} *{name}\n")
    assert proc.returncode != 0, "a mismatched staged pack must fail the build"
    assert installed == "", f"npm was invoked anyway: {installed!r}"
    assert "3.0.2" in proc.stderr and name in proc.stderr


def test_several_staged_tarballs_fail_the_build(tmp_path):
    """The glob expanded to ALL staged tarballs and handed every one to npm
    (last write wins, unpredictably). Ambiguity is now refused."""
    proc, installed = _exec_install(
        tmp_path, "3.0.2",
        staged=[("synergyspec-selfevolving-3.0.2.tgz", TARBALL),
                ("synergyspec-selfevolving-3.0.3.tgz", TARBALL)])
    assert proc.returncode != 0
    assert installed == "", f"npm was invoked anyway: {installed!r}"


def test_sha256_mismatch_fails_the_build(tmp_path):
    name = "synergyspec-selfevolving-3.0.2.tgz"
    proc, installed = _exec_install(
        tmp_path, "3.0.2", staged=[(name, TARBALL)],
        sums=f"{'0' * 64} *{name}\n")
    assert proc.returncode != 0
    assert installed == ""
    assert "sha256" in proc.stderr


def test_sha256sums_without_an_entry_for_the_pack_fails_the_build(tmp_path):
    """A SHA256SUMS that does not cover the file being installed is a
    provenance hole, not a pass."""
    name = "synergyspec-selfevolving-3.0.2.tgz"
    proc, installed = _exec_install(
        tmp_path, "3.0.2", staged=[(name, TARBALL)],
        sums=f"{'0' * 64} *synergyspec-selfevolving-9.9.9.tgz\n")
    assert proc.returncode != 0
    assert installed == ""


def test_missing_sha256sums_fails_closed(tmp_path):
    """A local pack without a provenance hash must never enter an image."""
    name = "synergyspec-selfevolving-3.0.2.tgz"
    proc, installed = _exec_install(tmp_path, "3.0.2", staged=[(name, TARBALL)])
    assert proc.returncode != 0
    assert installed == ""
    assert "requires docker/pkg/SHA256SUMS" in proc.stderr


def test_install_source_is_recorded_for_provenance(tmp_path, tarball_sha):
    name = "synergyspec-selfevolving-3.0.2.tgz"
    proc, _ = _exec_install(tmp_path, "3.0.2", staged=[(name, TARBALL)],
                            sums=f"{tarball_sha} *{name}\n")
    assert proc.returncode == 0, proc.stderr
    recorded = (tmp_path / "ss-install-source.txt").read_text(encoding="utf-8")
    assert name in recorded and tarball_sha in recorded


def test_version_assert_accepts_the_matching_version(tmp_path):
    proc = _exec_version_assert(tmp_path, "3.0.3-dev.20260728", "3.0.3-dev.20260728")
    assert proc.returncode == 0, proc.stderr


def test_version_assert_rejects_a_mislabeled_image(tmp_path):
    """Belt and braces for the defect: even if some other path installed the
    wrong pack, an image tagged 3.0.2 containing 3.0.3-dev must never be
    produced. There was no such assertion before."""
    proc = _exec_version_assert(tmp_path, "3.0.2", "3.0.3-dev.20260728")
    assert proc.returncode != 0
    assert "3.0.2" in proc.stderr and "3.0.3-dev.20260728" in proc.stderr


def test_version_assert_ignores_semver_build_metadata(tmp_path):
    proc = _exec_version_assert(tmp_path, "3.0.3", "3.0.3+build.5")
    assert proc.returncode == 0, proc.stderr


def test_version_assert_fails_when_nothing_was_installed(tmp_path):
    proc = _exec_version_assert(tmp_path, "3.0.2", None)
    assert proc.returncode != 0


def test_clean_clone_keeps_the_docker_pkg_context():
    pkg = REPO / "docker" / "pkg"
    assert (pkg / ".gitkeep").is_file()
    assert (pkg / "README.md").is_file()
    assert (pkg / "SHA256SUMS").is_file()
    entries = [
        line for line in (pkg / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    for entry in entries:
        name = entry.split()[1].lstrip("*")
        assert (pkg / name).is_file(), f"checksum entry names absent file {name}"


def test_policy_seed_is_deterministic_and_fails_closed():
    text = _dockerfile()
    assert 'AT="1970-01-01T00:00:00.000Z"' in text
    assert "date -u" not in text
    assert "policy ledger is empty" in text
    assert "policy snapshot hash mismatch" in text
    assert "canonical policy template missing" in text
    policy = text[text.index("canonical self-evolution POLICY SEED"):]
    assert "WITHOUT v0 design snapshot" not in policy


def test_default_config_does_not_advertise_inert_controls():
    import yaml
    cfg = yaml.safe_load(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    assert cfg["docker"] == {"egress": "open"}
    assert set(cfg["paths"]) == {"run_root"}
    assert "suite" not in cfg["benchmark"]
    assert "gates" not in cfg
    assert "opencode_version" not in cfg["agent"]


def test_curated_result_provenance_is_not_globally_ignored():
    def ignored(path):
        return subprocess.run(
            ["git", "check-ignore", "--no-index", "-q", path],
            cwd=REPO,
        ).returncode == 0

    assert ignored("runs/example.log")
    assert ignored("runs/_artifacts/logs/example.log")
    assert not ignored("runs/README.md")
    assert ignored("archive/legacy/example.log")
    assert not ignored("archive/README.md")
    assert ignored("_ocdata/opencode.db")
    assert ignored("docker/pkg/synergyspec-selfevolving-9.9.9.tgz")
    assert not ignored("results/campaign/run.log")
    assert not ignored("results/campaign/_ocdata/manifest.json")
    assert not ignored("docker/pkg/SHA256SUMS")
    assert not ignored("docker/pkg/.gitkeep")


# --------------------------------------------------------------------------
# CI: run.py claims --dry-run is "used by CI to detect doc/entry-point drift"
# --------------------------------------------------------------------------

@functools.lru_cache(maxsize=1)
def _workflow():
    import yaml
    text = WORKFLOW.read_text(encoding="utf-8")
    # `on:` is YAML 1.1 truthy, so pyyaml parses the key as the bool True.
    return yaml.safe_load(text), text


def _steps():
    doc, _ = _workflow()
    return [s for job in doc["jobs"].values() for s in job["steps"]]


def _scripts():
    return "\n".join(s.get("run", "") for s in _steps())


def test_ci_workflow_exists_and_parses():
    assert WORKFLOW.is_file(), "run.py documents a CI that does not exist"
    assert WORKFLOW.read_bytes().count(b"\r") == 0
    doc, _ = _workflow()
    triggers = doc[True] if True in doc else doc["on"]
    assert set(triggers) >= {"push", "pull_request"}
    assert all(job["runs-on"] == "ubuntu-latest" for job in doc["jobs"].values())


def test_ci_installs_the_package_and_runs_the_tests():
    scripts = _scripts()
    assert "uv==0.11.18" in scripts
    assert "uv sync --frozen --extra dev" in scripts
    assert "pip install --upgrade pip" not in scripts
    assert 'pip install -e ".[dev]"' not in scripts
    assert re.search(
        r"^\s*uv run --frozen --extra dev pytest tests\b", scripts, re.M
    )


def test_ci_smoke_tests_the_installed_wheel_and_runtime_assets():
    scripts = _scripts()
    assert "uv build --wheel" in scripts
    assert 'uv pip install --python "$wheel_venv/bin/python"' in scripts
    assert '"$wheel_venv/bin/sseval" run' in scripts
    assert '--config "$GITHUB_WORKSPACE/configs/' in scripts


def test_wheel_data_manifest_covers_every_runtime_asset():
    pyproject = PYPROJECT.read_text(encoding="utf-8")
    runtime_files = [REPO / "scripts" / "ss_build.sh"]
    tasks = REPO / "benchmarks" / "nl2repo" / "tasks"
    runtime_files.extend(path for path in tasks.rglob("*") if path.is_file())
    for path in runtime_files:
        relative = path.relative_to(REPO).as_posix()
        assert f'"{relative}"' in pyproject, (
            f"runtime asset omitted from wheel data-files: {relative}"
        )


def test_ci_dry_runs_the_configs():
    scripts = _scripts()
    assert "--dry-run" in scripts
    assert "--opencode-config-dir configs/opencode" in scripts
    assert "configs/*.yaml" in scripts, "CI must cover EVERY committed config, not a list"


def test_ci_is_runnable_by_a_fork():
    """No Docker, no secrets, no GHCR: a fork must be able to run CI unchanged,
    and CI must never be the thing that needs a model API key."""
    _, text = _workflow()
    body = "\n".join(ln for ln in text.split("\n") if not ln.lstrip().startswith("#"))
    for forbidden in ("secrets.", "ghcr.io", "docker "):
        assert forbidden not in body, f"CI must not need {forbidden!r}"


def test_ci_pins_actions_to_immutable_commits():
    uses = [s["uses"] for s in _steps() if "uses" in s]
    assert uses, "no actions used?"
    for ref in uses:
        assert re.search(r"@[0-9a-f]{40}$", ref), f"unpinned action: {ref}"


def test_ci_has_minimal_permissions_and_no_persisted_checkout_token():
    doc, text = _workflow()
    assert doc["permissions"] == {"contents": "read"}
    assert "persist-credentials: false" in text


def test_ci_side_effect_snapshot_includes_ignored_paths():
    scripts = _scripts()
    assert "find . -path ./.git -prune -o -type f -print0" in scripts
    assert "sha256sum" in scripts
    assert "git status --porcelain" not in scripts


def test_ci_checks_quality_reports_and_builder_context():
    scripts = _scripts()
    assert "uv pip check" in scripts
    assert "python -m compileall" in scripts
    assert "ruff check src benchmarks scripts tests" in scripts
    assert "mypy src" in scripts
    assert "git diff --check" in scripts
    assert "sseval report" in scripts and "diff -u \"$report\"" in scripts
    assert "rebuild_results_index" in scripts
    assert "find results -name results_index.csv" in scripts
    assert "diff -u \"$index\" \"$generated\"" in scripts
    assert "docker/pkg/.gitkeep" in scripts
    assert "docker/pkg/SHA256SUMS" in scripts
    assert "entry names absent file" in scripts


def test_ci_expected_exit_codes_match_clean_clone_preconditions():
    """Exit 2 covers templates and any operator-local resume recipes.

    Committed runnable configs must be portable. If an operator-local resume
    recipe is ever committed, CI must expect its missing lineage to fail closed
    rather than silently restarting policy v0 under a resume label.
    """
    import yaml
    _, text = _workflow()
    rejected = set(re.findall(r"^\s*(configs/[\w.-]+\.yaml)\)\s*expect=2", text, re.M))
    required = [("experiment", "name"), ("agent", "ss_version"), ("agent", "model")]
    rejected_configs = set()
    for cfg in sorted((REPO / "configs").glob("*.yaml")):
        doc = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
        if any(not (doc.get(k) or {}).get(sub) for k, sub in required):
            rejected_configs.add(cfg.relative_to(REPO).as_posix())
        if (doc.get("agent") or {}).get("initial_lineage"):
            rejected_configs.add(cfg.relative_to(REPO).as_posix())
    assert rejected == rejected_configs


def test_repository_root_pytest_collection_is_scoped_to_owned_tests():
    """Historical run archives contain vendored test trees and must stay data.

    A bare ``pytest`` from the repository root is the normal developer/CI
    entrypoint.  Without an explicit collection boundary pytest recursively
    imports archived benchmark projects, whose dependencies are intentionally
    not installed in the harness environment.
    """
    text = PYPROJECT.read_text(encoding="utf-8")
    match = re.search(
        r"(?ms)^\[tool\.pytest\.ini_options\]\s*$\n(.*?)(?=^\[|\Z)",
        text,
    )
    assert match, "pyproject.toml must configure repository-root pytest collection"
    section = match.group(1)
    assert re.search(r'(?m)^testpaths\s*=\s*\[\s*"tests"\s*\]\s*$', section)
    excluded = re.search(r"(?m)^norecursedirs\s*=\s*\[(.*?)\]\s*$", section)
    assert excluded
    for path in ("archive", "results", "runs", "vendor"):
        assert f'"{path}"' in excluded.group(1)


def test_dry_run_of_the_template_config_exits_2_as_ci_expects():
    """The dynamic half of the check above, run the way CI runs it."""
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "sseval.cli", "run",
         "--config", "configs/default.yaml",
         "--opencode-config-dir", "configs/opencode", "--dry-run"],
        cwd=REPO, capture_output=True, text=True, timeout=300,
        env={**os.environ, "PYTHONPATH": str(REPO / "src")})
    assert proc.returncode == 2, f"rc={proc.returncode}\n{proc.stdout}\n{proc.stderr}"
