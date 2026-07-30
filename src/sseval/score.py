#!/usr/bin/env python3
"""
sseval.score — Score a built SynergySpec NL2Repo task.

This harness replaces the canonical image's ``/workspace`` with a sanitized
copy of an agent build, restores only the declared HIDDEN test paths from the
image, and runs those tests inside a container. The live agent workspace is
never stripped or otherwise mutated.

What the agent can and cannot influence about its own score
-----------------------------------------------------------
The build context is a COPY of the agent's workspace, and pytest runs with that
copy at /workspace as its rootdir — so any file the agent left there that pytest
executes or obeys is part of the grader unless it is removed. Closed here:

* declared test paths are deleted from the copied CONTEXT and their absence is
  re-asserted before the image is built — a failure is ScoringUnsafe;
* the final image clears the golden ``/workspace`` before copying the candidate,
  then restores only declared golden tests, so omitted candidate files cannot
  be silently supplied by the reference implementation;
* `conftest.py` (at any depth), pytest configuration, Python startup hooks,
  and local `pytest` shadows are stripped from the context — a root conftest
  is imported before
  collection, so a `pytest_runtest_makereport` hook there can report every
  hidden test as passed while collection stays intact, which grades `valid`;
* the grading container's image layer is read-only and the container has no
  network, capabilities, or privilege escalation. Packaging runs as an
  unprivileged user against a temporary source copy, without dependencies,
  indexes, or build isolation, and installs into a temporary target. A
  harness-owned check requires that target to contain the task-named
  distribution and import root from the local source before pytest starts;
* pytest itself is imported first by a harness-owned runner with plugin
  autoload disabled, so ordinary `pytest11`, configuration, and conftest-based
  substitution paths do not run during startup;
* counts are accepted only when pytest's terminal summary and JUnit XML agree.
  The report mount is writable by code in the grading container, so XML is
  corroboration, never preferred over a disagreeing transcript.

NOT closed, and deliberately recorded rather than overclaimed:

* the candidate package necessarily executes in the same Python process as the
  hidden tests. It can inspect and mutate that process after the preflight
  checks, and it can write both the terminal stream and the bind-mounted JUnit
  report. Read-only grading state, trusted pytest startup, origin checks, and
  count reconciliation catch configuration-level and accidental substitution;
  they are defense in depth, not an independent or cryptographic attestation
  against deliberately malicious candidate code.

Design notes
------------
* Uses ONLY the `docker` CLI via subprocess. It does NOT import the `docker`
  SDK or `python_on_whales`. Stdlib only.
* The logic mirrors the proven flow in
  `v2.1.1/openhands/post_processor.py`:
    - remove_test_files   -> delete agent's copies of the test paths
    - remove_package_files-> (kept minimal; driven by test_files.json here)
    - create_dockerfile   -> clear golden /workspace; COPY candidate; restore
                             only declared tests from an isolated golden stage
    - run_test_commands   -> run the chained test_commands inside the container
    - analyze_pytest_results -> regex "(\\d+) passed|failed|error"
* Linux/macOS is the primary path: `docker` is invoked directly. On native
  Windows (sys.platform == "win32") the docker CLI is reached via WSL by
  default, wrapping each command as:  wsl -d Ubuntu -u root -- bash -lc "<cmd>"
  and translating Windows paths, e.g. D:\\work\\x  ->  /mnt/d/work/x .
  Set the SSEVAL_DOCKER_WRAPPER env var to override the wrapper command (an
  empty string disables the wrapper even on Windows).

CLI contract:
  python -m sseval.score --task <name> --workspace <built_dir> \
      --image ghcr.io/multimodal-art-projection/nl2repobench/<task>:1.0 \
      --commands-json <path to test_commands.json> \
      --test-files-json <path to test_files.json> \
      --count <int> [--test-timeout <s>] [--container-timeout <s>] \
      [--json] [--keep]
"""

import argparse
import hashlib
import json
import ntpath
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from xml.etree import ElementTree

from .attestation import AttestationError, regular_tree_sha256


# --------------------------------------------------------------------------- #
# Logging helper (tiny — we avoid the logging module ceremony for a CLI tool)
# --------------------------------------------------------------------------- #
def log(msg):
    """Print a timestamp-free log line to stderr so --json on stdout stays clean."""
    print(f"[score_task] {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# Platform / WSL command construction + path translation
# --------------------------------------------------------------------------- #
def on_windows():
    """True when running on native Windows (docker CLI is reached via WSL by
    default; see docker_wrapper / SSEVAL_DOCKER_WRAPPER)."""
    return sys.platform == "win32"


def win_to_wsl_path(path):
    """
    Translate a Windows path like  D:\\work\\foo  ->  /mnt/d/work/foo .

    Already-POSIX paths (no drive letter) are returned with backslashes
    normalised to forward slashes. This is only meaningful on Windows; on Linux
    the path is returned unchanged.
    """
    if not on_windows():
        return path
    # Normalise to an absolute path first so relative inputs still translate.
    path = os.path.abspath(path)
    drive, rest = os.path.splitdrive(path)
    rest = rest.replace("\\", "/")
    if drive:
        # drive is like "D:" -> "/mnt/d"
        letter = drive[0].lower()
        if not rest.startswith("/"):
            rest = "/" + rest
        return f"/mnt/{letter}{rest}"
    # No drive letter — just slash-normalise.
    return path.replace("\\", "/")


# Default wrapper used to reach the docker CLI on native Windows (via WSL).
# Overridable with the SSEVAL_DOCKER_WRAPPER env var; empty string = no wrapper.
DEFAULT_WINDOWS_DOCKER_WRAPPER = "wsl -d Ubuntu -u root -- bash -lc"


def docker_wrapper():
    """
    Return the wrapper command string to prepend to docker invocations, or ""
    for none (the primary Linux/macOS path).

    Resolution order:
      * SSEVAL_DOCKER_WRAPPER env var, if set — an empty string explicitly
        disables the wrapper even on Windows.
      * On win32, DEFAULT_WINDOWS_DOCKER_WRAPPER (docker CLI lives inside WSL).
      * Otherwise "" (call `docker` directly).
    """
    override = os.environ.get("SSEVAL_DOCKER_WRAPPER")
    if override is not None:
        return override.strip()
    return DEFAULT_WINDOWS_DOCKER_WRAPPER if on_windows() else ""


# Where pytest's machine-readable report is written inside the grading
# container, and the host directory bind-mounted there. Created empty by the
# harness immediately before `docker run`, so nothing the agent produced can be
# in it.
JUNIT_CONTAINER_DIR = "/grader"
JUNIT_FILENAME = "results.xml"
JUNIT_CONTAINER_PATH = f"{JUNIT_CONTAINER_DIR}/{JUNIT_FILENAME}"


def mount_source(host_path):
    """Host side of a bind mount, in the namespace the docker CLI runs in.

    When the wrapper is active the docker CLI lives inside WSL, so a Windows
    path has to be translated the same way the rest of this module translates
    them; without a wrapper the path is already in the right namespace.
    """
    host_path = os.path.abspath(host_path)
    return win_to_wsl_path(host_path) if docker_wrapper() else host_path


def docker_cmd(inner_args):
    """
    Build the full argv list for invoking docker.

    `inner_args` is the list of arguments that follow `docker`, e.g.
    ["build", "--platform=linux/amd64", "-t", "x", "/ctx"].

    On Linux/macOS we just prepend "docker". When a wrapper is active (by
    default only on win32; see docker_wrapper) we pass the whole docker command
    as a single shell string appended to the wrapper argv, e.g.
    wsl -d Ubuntu -u root -- bash -lc "docker <args...>".

    Returns a list suitable for subprocess (shell=False).
    """
    wrapper = docker_wrapper()
    if wrapper:
        # Build a single shell string: docker <args...> with each arg quoted.
        joined = " ".join(_shquote(a) for a in (["docker"] + inner_args))
        return shlex.split(wrapper) + [joined]
    return ["docker"] + inner_args


def _shquote(arg):
    """
    Minimal POSIX shell single-quote escaping for embedding an argument inside
    a bash -lc string. Wraps in single quotes and escapes embedded ones.
    """
    if arg == "":
        return "''"
    if re.fullmatch(r"[A-Za-z0-9_@%+=:,./-]+", arg):
        return arg  # safe bareword, no quoting needed
    return "'" + arg.replace("'", "'\"'\"'") + "'"


def run(cmd, **kwargs):
    """
    Thin wrapper over subprocess.run that captures combined output as text.

    Returns a CompletedProcess. Never raises on non-zero exit (check=False);
    callers inspect returncode themselves so we can print the output tail.
    """
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        **kwargs,
    )


class ScoringUnsafe(RuntimeError):
    """Raised when the grading environment cannot be made trustworthy.

    Distinct from an ordinary failure: it means we could not establish that the
    number about to be produced would MEAN anything, so no number is produced.
    """


# --------------------------------------------------------------------------- #
# Step 2: strip the agent's copies of the hidden test files / package shadows
# --------------------------------------------------------------------------- #
def resolve_test_path(workspace_path, entry):
    """Resolve one declared test path, refusing every escape from workspace.

    ``test_files.json`` is benchmark input, but it still crosses a destructive
    filesystem boundary when its entries are removed from the copied build
    context.  Validate both POSIX and Windows absolute-path spellings so a
    manifest authored on one platform cannot become unsafe on another.
    Existing symlinked parents are rejected via ``realpath`` as well as lexical
    ``..`` traversal.
    """
    if not isinstance(entry, str):
        raise ScoringUnsafe("declared test paths must be strings")
    if (
        not entry
        or "\x00" in entry
        or any(ord(ch) < 32 for ch in entry)
        or any(ch in entry for ch in "*?[")
    ):
        raise ScoringUnsafe(f"invalid declared test path {entry!r}")

    # Treat either slash as a separator on every host.  ntpath catches drive
    # letters and UNC paths even when the scorer itself runs on POSIX.
    portable = entry.replace("\\", "/")
    drive, _tail = ntpath.splitdrive(portable)
    if drive or portable.startswith("/") or ntpath.isabs(entry):
        raise ScoringUnsafe(
            f"declared test path must be relative to the workspace: {entry!r}"
        )

    parts = portable.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ScoringUnsafe(
            f"declared test path contains an unsafe component: {entry!r}"
        )

    root = os.path.realpath(os.path.abspath(workspace_path))
    target = os.path.join(root, *parts)
    resolved = os.path.realpath(target)
    try:
        contained = os.path.commonpath([root, resolved]) == root
    except ValueError:
        contained = False
    if not contained:
        raise ScoringUnsafe(
            f"declared test path escapes the workspace: {entry!r}"
        )
    return target


def validate_test_files(workspace_path, test_files):
    """Validate all declared paths before any deletion can begin."""
    return [resolve_test_path(workspace_path, entry) for entry in test_files]


def remove_test_files(workspace_path, test_files):
    """
    Delete `<workspace>/<entry>` for each entry in test_files.json so the
    agent's copies cannot shadow the test files baked into the base image.

    Mirrors post_processor.remove_test_files. Each entry may be a file or a
    directory. Returns the list of paths actually removed.
    """
    # Validate the complete list first.  This makes traversal rejection atomic:
    # a later bad entry can never be discovered after an earlier valid entry was
    # already removed.
    targets = validate_test_files(workspace_path, test_files)
    removed = []
    for entry, target in zip(test_files, targets):
        try:
            if os.path.isdir(target) and not os.path.islink(target):
                shutil.rmtree(target)
                log(f"removed test directory: {target}")
                removed.append(target)
            elif os.path.exists(target) or os.path.islink(target):
                os.remove(target)
                log(f"removed test file: {target}")
                removed.append(target)
            else:
                log(f"test path not present (nothing to remove): {target}")
        except Exception as exc:  # noqa: BLE001 — re-raised as ScoringUnsafe
            # NOT best-effort. This delete is what stops the agent's copy of the
            # tests from being baked over the golden tests in the scoring image;
            # a swallowed failure means the run is graded against the agent's own
            # tests and produces a plausible, entirely meaningless number. There
            # is no safe way to continue, so refuse to score.
            raise ScoringUnsafe(
                f"could not remove the agent's copy of test path {target!r}: {exc}. "
                "Scoring cannot continue: the agent's tests would shadow the "
                "golden tests baked into the grading image."
            ) from exc
    log(f"removed {len(removed)} test path(s) total")
    return removed


def remove_package_shadows(workspace_path, test_files):
    """
    Minimal mirror of post_processor.remove_package_files.

    We keep this intentionally simple and driven by test_files.json: the only
    "package shadow" we worry about is an agent-supplied top-level test
    directory that exactly matches a test_files entry. remove_test_files already
    handled those, so here we just re-assert that none of the declared top-level
    test directories remain (defensive double-check) and log the result.
    """
    targets = validate_test_files(workspace_path, test_files)
    for entry, target in zip(test_files, targets):
        # Only consider simple top-level names (no path separators) as packages.
        if "/" in entry or "\\" in entry:
            continue
        if os.path.exists(target):
            # Should already be gone; remove defensively.
            try:
                if os.path.isdir(target):
                    shutil.rmtree(target)
                else:
                    os.remove(target)
                log(f"removed lingering package/test shadow: {target}")
            except Exception as exc:  # noqa: BLE001
                raise ScoringUnsafe(
                    f"could not remove lingering package/test shadow "
                    f"{target!r}: {exc}"
                ) from exc


# --------------------------------------------------------------------------- #
# Step 3: assemble the docker build context
# --------------------------------------------------------------------------- #
# Directory names that must NEVER be copied into the scoring image. These are
# build venvs / caches / harness artifacts. Baking the agent's local venv or
# site-packages into the scoring image is the root cause of both the leak
# false-positives (reference solutions baked in via editable installs) AND the
# Windows WinError 1920 symlink copytree crash (venv symlinks to the host
# interpreter). They are skipped anywhere in the tree by name.
EXCLUDED_DIR_NAMES = frozenset(
    {
        ".venv",
        "venv",
        "env",
        ".git",
        "__pycache__",
        "node_modules",
        ".mypy_cache",
        ".pytest_cache",
        ".synergyspec-selfevolving",
        "synergyspec-selfevolving",
        "_ocdata",
        "_grader",
        "finalize",
        "_score",
        "build",
        "dist",
    }
)

# Glob-style names excluded anywhere in the tree. Agents name their venvs
# freely (observed: `.venv-aiofiles` inside a container build), so venv
# exclusion must be by pattern, not exact name.
EXCLUDED_DIR_GLOBS = (
    "*.egg-info", ".venv*", "venv*", ".tox", ".nox", "_score-*"
)


def _copytree_ignore(src, names):
    """
    shutil.copytree ignore callable: returns the subset of `names` (entries in
    directory `src`) that must be skipped: excluded directories, plus ALL
    symlinks and unstat-able entries. Symlinks in an agent workspace are
    venv/toolchain artifacts (e.g. a Linux venv's `lib64`) that a Windows host
    cannot even stat (WinError 1920) and that never belong in the grading
    image — skipping them uniformly keeps the context identical across hosts.
    """
    import fnmatch
    import stat as _stat

    skip = set()
    for name in names:
        full = os.path.join(src, name)
        try:
            st = os.lstat(full)
        except OSError:
            skip.add(name)
            continue
        if _stat.S_ISLNK(st.st_mode):
            skip.add(name)
            continue
        if not os.path.isdir(full):
            continue
        if name in EXCLUDED_DIR_NAMES:
            skip.add(name)
            continue
        # True venv detection: any dir carrying pyvenv.cfg is a virtualenv no
        # matter what it is named. The SS >= 3.0.3 runner leaves venvs named
        # <change>-clean-install-<rand> / <change>-import-smoke-<rand> in the
        # workspace, which the name globs below can never enumerate, and whose
        # Linux `lib64` symlinks fail Windows-side copying (WinError 1920,
        # 2026-07-22) even past the lstat/S_ISLNK check once the drvfs
        # metadata mount changes how they surface.
        if os.path.exists(os.path.join(full, "pyvenv.cfg")):
            skip.add(name)
            continue
        for pat in EXCLUDED_DIR_GLOBS:
            if fnmatch.fnmatch(name, pat):
                skip.add(name)
                break
    return skip


# Files the AGENT may author that pytest executes or obeys before it collects a
# single golden test. A conftest.py at the workspace root sits in pytest's
# rootdir and is imported ahead of collection, so a `pytest_runtest_makereport`
# hook there can report every hidden test as passed while collection stays
# intact — total == reported_count, denominator_ok True, verdict `valid`. None
# of these are needed to run the golden tests, which live in the base image, so
# they are removed from the BUILD CONTEXT (never from the agent's workspace,
# which stays exactly as the agent left it for the leak gate to audit).
AGENT_PYTEST_CONFIG_NAMES = (
    "conftest.py",      # executed at collection; can force outcomes
    "pytest.ini",       # addopts can load arbitrary plugins
    "tox.ini",          # [pytest] section, same
    "sitecustomize.py",  # imported by CPython at interpreter start
    "usercustomize.py",  # imported by site.py after sitecustomize
    "pytest.py",         # can shadow the trusted pytest package
)
AGENT_PYTEST_CONFIG_DIR_NAMES = ("pytest",)
CANDIDATE_INSTALL_TARGET = "/tmp/sseval-candidate"
CANDIDATE_SOURCE_COPY = "/tmp/sseval-source"
CANDIDATE_IDENTITY_MARKER = "SSEVAL_CANDIDATE_IDENTITY"
CANDIDATE_IDENTITY_SOURCE = r'''\
"""Harness-owned preflight for the locally installed candidate distribution."""

import argparse
from importlib import metadata
from importlib.machinery import PathFinder
import json
import os
from pathlib import PurePosixPath
import re
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

MARKER = "SSEVAL_CANDIDATE_IDENTITY"
REQUIREMENT_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9_.-]*)")
TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def canonical_distribution(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def expected_module(task):
    if TASK_RE.fullmatch(task) is None:
        raise ValueError("task is not a safe Python distribution identifier")
    return re.sub(r"[-.]+", "_", task)


def contained(root, candidate):
    try:
        return os.path.commonpath([root, candidate]) == root
    except ValueError:
        return False


def verify(target, source, task):
    target = os.path.realpath(target)
    source = os.path.realpath(source)
    expected_dist = canonical_distribution(task)
    module = expected_module(task)
    if not os.path.isdir(target):
        raise ValueError("candidate install target is missing")

    matches = []
    for dist in metadata.distributions(path=[target]):
        name = dist.metadata.get("Name")
        if isinstance(name, str) and canonical_distribution(name) == expected_dist:
            matches.append(dist)
    if len(matches) != 1:
        raise ValueError(
            f"expected exactly one {task!r} distribution in the candidate "
            f"target, found {len(matches)}"
        )
    dist = matches[0]
    dist_root = os.path.realpath(str(dist.locate_file("")))
    if not contained(target, dist_root):
        raise ValueError("candidate distribution metadata resolves outside target")

    direct_url_text = dist.read_text("direct_url.json")
    if not direct_url_text:
        raise ValueError("candidate distribution has no pip direct_url.json")
    try:
        direct_url = json.loads(direct_url_text)
        parsed = urlsplit(direct_url["url"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("candidate direct_url.json is invalid") from exc
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        raise ValueError("candidate distribution was not installed from a local path")
    installed_from = os.path.realpath(url2pathname(unquote(parsed.path)))
    if installed_from != source:
        raise ValueError(
            "candidate distribution direct URL does not match the private source copy"
        )

    for requirement in dist.requires or ():
        match = REQUIREMENT_NAME_RE.match(requirement)
        if (
            match
            and canonical_distribution(match.group(1)) == expected_dist
        ):
            raise ValueError(
                "candidate declares the upstream task distribution as a dependency"
            )

    files = dist.files
    if not files:
        raise ValueError("candidate distribution has no installed file manifest")
    module_recorded = False
    for entry in files:
        parts = PurePosixPath(str(entry).replace("\\", "/")).parts
        if parts and (parts[0] == module or parts[0] == module + ".py"):
            module_recorded = True
            break
    if not module_recorded:
        raise ValueError(
            f"candidate distribution does not record the expected {module!r} "
            "import root"
        )

    spec = PathFinder.find_spec(module, [target])
    if spec is None:
        raise ValueError(
            f"expected candidate import root {module!r} is absent from target"
        )
    locations = []
    if spec.origin not in (None, "built-in", "frozen"):
        locations.append(spec.origin)
    if spec.submodule_search_locations is not None:
        locations.extend(spec.submodule_search_locations)
    if not locations:
        raise ValueError(f"candidate import root {module!r} has no file location")
    for location in locations:
        resolved = os.path.realpath(location)
        if not contained(target, resolved):
            raise ValueError(
                f"candidate import root {module!r} resolves outside target"
            )
    return module


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--task", required=True)
    args = parser.parse_args()
    try:
        module = verify(args.target, args.source, args.task)
    except Exception as exc:
        print(f"{MARKER}_FAILED: {exc}", flush=True)
        return 86
    print(f"{MARKER}_OK: distribution={args.task} module={module}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''
PYTEST_RUNNER_SOURCE = """\
import os
import sys

# Import the harness-owned pytest and optional timeout plugin before making the
# candidate install target importable.  This file lives on the read-only image
# layer, while the candidate is confined to /tmp/sseval-candidate.
import pytest
from candidate_identity import verify

plugins = []
try:
    import pytest_timeout
except ImportError:
    pass
else:
    plugins.append(pytest_timeout)

# The timeout prelude asks this runner for --help before the install command has
# run. Its one-command environment bypass is accepted only for that exact
# introspection shape; every real pytest invocation repeats candidate identity
# verification immediately before collection.
help_probe = (
    os.environ.get("SSEVAL_PYTEST_HELP_PROBE") == "1"
    and sys.argv[1:] == ["--help"]
)
if not help_probe:
    verify(
        "/tmp/sseval-candidate",
        "/tmp/sseval-source",
        os.environ["SSEVAL_EXPECTED_TASK"],
    )
sys.path.insert(0, "/tmp/sseval-candidate")
raise SystemExit(pytest.main(sys.argv[1:], plugins=plugins))
"""


def neutralize_agent_pytest_config(context_workspace):
    """Delete agent-authored pytest configuration from the build context.

    Returns the sorted list of context-relative paths removed, which is recorded
    in score_result.json so a run states what had to be stripped to grade it.

    Pytest is separately forced to use ``-c /dev/null`` so configuration inside
    load-bearing packaging files is not honored.
    """
    removed = []
    for dirpath, dirnames, filenames in os.walk(context_workspace):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDED_DIR_NAMES]
        for name in tuple(dirnames):
            if name not in AGENT_PYTEST_CONFIG_DIR_NAMES:
                continue
            target = os.path.join(dirpath, name)
            rel = os.path.relpath(target, context_workspace).replace(os.sep, "/")
            try:
                shutil.rmtree(target)
            except OSError as exc:
                raise ScoringUnsafe(
                    f"could not remove agent-authored {rel!r} from the build "
                    f"context: {exc}. Scoring cannot continue."
                ) from exc
            dirnames.remove(name)
            removed.append(rel + "/")
        for name in filenames:
            if name not in AGENT_PYTEST_CONFIG_NAMES:
                continue
            target = os.path.join(dirpath, name)
            rel = os.path.relpath(target, context_workspace).replace(os.sep, "/")
            try:
                os.remove(target)
            except OSError as exc:
                raise ScoringUnsafe(
                    f"could not remove agent-authored {rel!r} from the build "
                    f"context: {exc}. Scoring cannot continue: it would run "
                    "against configuration the agent controls."
                ) from exc
            removed.append(rel)
    if removed:
        log(f"neutralized agent pytest config in context: {', '.join(sorted(removed))}")
    return sorted(removed)


def assert_no_test_paths_in_context(context_workspace, test_files):
    """Refuse to build an image in which the agent's tests shadow the golden ones.

    remove_test_files already deleted these from the context copy; this re-checks
    the thing that actually gets baked, so a copy that slipped through (a
    symlink, a case-difference, a race with the agent's container) is a refusal
    rather than a wrong number.
    """
    targets = validate_test_files(context_workspace, test_files)
    still_there = []
    for entry, target in zip(test_files, targets):
        if os.path.exists(target) or os.path.islink(target):
            still_there.append(entry)
    if still_there:
        raise ScoringUnsafe(
            "the build context still contains declared test path(s) "
            f"{still_there!r}; they would be baked over the golden tests."
        )


def build_context(workspace_path, image, task, test_files=(), context_path=None):
    """
    Create a temp build dir next to the workspace containing:
      <ctx>/Dockerfile
      <ctx>/.dockerignore
      <ctx>/workspace/...   (a copy of the agent's built dir)

    The Dockerfile first empties the base image's ``/workspace``, copies the
    candidate, then restores only the declared golden test paths from an
    isolated base-image stage.  Thus undeclared files from the golden solution
    cannot survive as accidental candidate code.  Returns
    (context dir path, list of neutralized agent pytest-config paths).

    Build venvs / caches / harness artifacts (EXCLUDED_DIR_NAMES /
    EXCLUDED_DIR_GLOBS) are skipped during the copy so the agent's local venv or
    site-packages are never baked into the scoring image.
    """
    workspace_path = os.path.abspath(workspace_path)
    # Validate the whole manifest before creating or mutating any context.
    validate_test_files(workspace_path, test_files)
    parent = os.path.dirname(workspace_path)
    # A fixed ``_score`` directory allowed concurrent invocations to delete or
    # overwrite each other's context.  The randomized sibling also remains
    # excluded by _copytree_ignore via the ``_score-*`` pattern below.
    if context_path is None:
        ctx = tempfile.mkdtemp(prefix="_score-", dir=parent)
    else:
        ctx = os.path.abspath(context_path)
        if os.path.commonpath([parent, ctx]) != parent:
            raise ScoringUnsafe("build context must be a child of the run root")
        os.makedirs(ctx, exist_ok=True)
        if os.listdir(ctx):
            raise ScoringUnsafe(f"build context was not empty: {ctx}")

    dest = os.path.join(ctx, "workspace")
    log(f"copying workspace into build context: {dest}")
    # copytree copies the *contents* of workspace_path into ctx/workspace,
    # skipping build venvs / caches / harness dirs while preserving symlinks for
    # everything else.
    shutil.copytree(
        workspace_path, dest, symlinks=True, ignore=_copytree_ignore
    )

    # Everything below runs on the COPY, so the agent's workspace is left exactly
    # as it was for the leak gate to audit.
    remove_test_files(dest, test_files)
    remove_package_shadows(dest, test_files)
    neutralized = neutralize_agent_pytest_config(dest)
    assert_no_test_paths_in_context(dest, test_files)

    # A .dockerignore in the context covering the same names keeps the daemon
    # from ingesting anything that slipped through (and documents intent).
    dockerignore = "\n".join(
        ["# Auto-generated by sseval.score — exclude build venvs / caches."]
        + [f"**/{name}" for name in sorted(EXCLUDED_DIR_NAMES)]
        + [f"**/{pat}" for pat in EXCLUDED_DIR_GLOBS]
        + [""]
    )
    with open(os.path.join(ctx, ".dockerignore"), "w", encoding="utf-8") as fh:
        fh.write(dockerignore)

    # Use a separate stage as the immutable source of golden tests.  The final
    # stage starts from the same image only to retain its toolchain, explicitly
    # empties /workspace, copies the candidate, and then restores *only* paths
    # declared by the benchmark.  A plain COPY overlay would leave every
    # golden implementation file absent from the candidate in place.
    docker_lines = [
        f"FROM --platform=linux/amd64 {image} AS golden",
        "",
        f"FROM --platform=linux/amd64 {image} AS scorer",
        "USER root",
        "RUN mkdir -p /workspace && "
        "find /workspace -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +",
        'COPY ["workspace/", "/workspace/"]',
    ]
    for entry in test_files:
        portable = entry.replace("\\", "/")
        src = f"/workspace/{portable}"
        dst = f"/workspace/{portable}"
        docker_lines.append(
            "COPY --from=golden "
            + json.dumps([src, dst], ensure_ascii=True, separators=(",", ":"))
        )
    docker_lines += [
        "",
        "RUN mkdir -p /opt/sseval",
        'COPY ["pytest_runner.py", "/opt/sseval/pytest_runner.py"]',
        'COPY ["candidate_identity.py", "/opt/sseval/candidate_identity.py"]',
        "RUN chmod 0555 /opt/sseval/pytest_runner.py "
        "/opt/sseval/candidate_identity.py",
        "",
        "WORKDIR /workspace",
        # Do not import pytest plugins or Python startup hooks from the
        # candidate implicitly. Trusted optional plugins are loaded explicitly
        # by the host-owned timeout prelude.
        "ENV PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
        "ENV PYTHONSAFEPATH=1",
        "",
        '# Keep the container alive if run without an explicit command.',
        'CMD ["tail", "-f", "/dev/null"]',
        "",
    ]
    dockerfile = "\n".join(docker_lines)
    with open(os.path.join(ctx, "Dockerfile"), "w", encoding="utf-8") as fh:
        fh.write(dockerfile)
    with open(
        os.path.join(ctx, "pytest_runner.py"), "w", encoding="utf-8", newline="\n"
    ) as fh:
        fh.write(PYTEST_RUNNER_SOURCE)
    with open(
        os.path.join(ctx, "candidate_identity.py"),
        "w",
        encoding="utf-8",
        newline="\n",
    ) as fh:
        fh.write(CANDIDATE_IDENTITY_SOURCE)
    log(f"wrote Dockerfile (FROM {image})")
    return ctx, neutralized


# --------------------------------------------------------------------------- #
# Step 4 + 5: docker build and docker run
# --------------------------------------------------------------------------- #
def docker_build(ctx, tag):
    """
    docker build --platform=linux/amd64 -t <tag> <ctx>

    The image pull for the FROM line happens automatically during build.
    Returns (returncode, output).
    """
    ctx_arg = win_to_wsl_path(ctx) if (on_windows() and docker_wrapper()) else ctx
    cmd = docker_cmd(
        ["build", "--platform=linux/amd64", "-t", tag, ctx_arg]
    )
    log(f"building image {tag} ...")
    proc = run(cmd)
    return proc.returncode, proc.stdout


def chained_commands(commands):
    """
    Chain test commands fail-fast while retaining the failing step's output.

    A semicolon chain allowed ``pip install -e .`` (or any other prerequisite)
    to fail and then graded whatever pytest happened to import from the golden
    image. Each command now runs in the same shell/environment and a non-zero
    status is logged before the chain exits.
    """
    guarded = []
    for index, command in enumerate(commands):
        guarded.append(
            "{ "
            + command
            + "; } || { __sseval_rc=$?; "
            + "printf '\\n"
            + COMMAND_FAILURE_PREFIX
            + f" index={index} exit=%s\\n' \"$__sseval_rc\" >&2; "
            + 'exit "$__sseval_rc"; }'
        )
    return "set -o pipefail; " + " && ".join(guarded)


COMMAND_FAILURE_PREFIX = "SSEVAL_COMMAND_FAILED"
DOCKER_RUN_TIMEOUT_MARKER = "SSEVAL_DOCKER_RUN_TIMEOUT"


# Default per-test timeout (seconds) enforced inside the grading container via
# pytest-timeout. One agent-written blocking read (jsonlines) hung a single
# test until the grading container was killed, zeroing out the other collected
# results; a per-test timeout lets the rest of the suite still report.
DEFAULT_TEST_TIMEOUT_S = 60
# Backstop for hangs outside pytest itself (package setup hooks, collection,
# subprocesses, or environments where pytest-timeout is unavailable).
DEFAULT_CONTAINER_TIMEOUT_S = 1800
SHELL_CONTROL_TOKENS = frozenset(
    {"||", "|", ";", "&", "&&", "!", "(", ")", "<", ">", "2>", "2>&1"}
)


def _pip_command(tokens):
    """Return ``(subcommand, args)`` for supported direct pip spellings."""
    executable = os.path.basename(tokens[0]) if tokens else ""
    if re.fullmatch(r"pip(?:\d+(?:\.\d+)*)?", executable):
        return (tokens[1], tokens[2:]) if len(tokens) >= 2 else ("", [])
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", executable):
        if len(tokens) >= 3 and tokens[1:3] == ["-m", "pip"]:
            return (
                (tokens[3], tokens[4:]) if len(tokens) >= 4 else ("", [])
            )
    return None


def _candidate_identity_command(task):
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", task) is None:
        raise ScoringUnsafe(
            "task must be a safe Python distribution identifier "
            "(letters, digits, dot, underscore, hyphen)"
        )
    return shlex.join(
        [
            "/usr/local/bin/python",
            "-I",
            "/opt/sseval/candidate_identity.py",
            "--target",
            CANDIDATE_INSTALL_TARGET,
            "--source",
            CANDIDATE_SOURCE_COPY,
            "--task",
            task,
        ]
    )


def harden_test_commands(commands, task):
    """Route package installation and pytest through harness-owned entrypoints."""
    hardened = []
    for command in commands:
        try:
            tokens = shlex.split(command, posix=True)
        except ValueError as exc:
            raise ScoringUnsafe(f"invalid test command quoting: {exc}") from exc
        pip_command = _pip_command(tokens)
        if pip_command is not None:
            pip_subcommand, pip_args = pip_command
            if pip_subcommand != "install" or pip_args != ["-e", "."]:
                raise ScoringUnsafe(
                    "the scorer permits only the exact local package install "
                    "'pip install -e .'"
                )
            install = shlex.join(
                [
                    "/usr/local/bin/python",
                    "-m",
                    "pip",
                    "install",
                    "--isolated",
                    "--disable-pip-version-check",
                    "--no-deps",
                    "--no-index",
                    "--no-build-isolation",
                    "--target",
                    CANDIDATE_INSTALL_TARGET,
                    CANDIDATE_SOURCE_COPY,
                ]
            )
            hardened.append(
                f"mkdir -p {CANDIDATE_SOURCE_COPY} && "
                f"cp -a /workspace/. {CANDIDATE_SOURCE_COPY}/ && "
                f"PIP_CONFIG_FILE=/dev/null PIP_NO_INDEX=1 {install} && "
                + _candidate_identity_command(task)
            )
            continue

        is_pytest = bool(
            tokens
            and (
                os.path.basename(tokens[0]) == "pytest"
                or (
                    len(tokens) >= 3
                    and os.path.basename(tokens[0]) in {"python", "python3"}
                    and tokens[1:3] == ["-m", "pytest"]
                )
            )
        )
        if not is_pytest:
            hardened.append(command)
            continue
        controls = [token for token in tokens if token in SHELL_CONTROL_TOKENS]
        if controls:
            raise ScoringUnsafe(
                "pytest command contains shell control syntax that can mask "
                f"its exit status: {controls!r}"
            )
        args = tokens[1:] if os.path.basename(tokens[0]) == "pytest" else tokens[3:]
        # ``-n 0`` means no xdist workers. Removing it preserves that behavior
        # without relying on an auto-loaded xdist plugin.
        while "-n" in args:
            index = args.index("-n")
            if index + 1 >= len(args) or args[index + 1] != "0":
                raise ScoringUnsafe(
                    "parallel pytest execution is not allowed by the scorer"
                )
            del args[index:index + 2]
        hardened.append(
            shlex.join(
                [
                    "/usr/local/bin/python",
                    "-I",
                    "/opt/sseval/pytest_runner.py",
                    *args,
                ]
            )
        )
    return hardened


def default_test_timeout():
    """
    Resolve the default per-test timeout: the SSEVAL_TEST_TIMEOUT_S env var
    when set to a valid integer, else DEFAULT_TEST_TIMEOUT_S. The --test-timeout
    CLI flag (see parse_args) takes precedence over both.
    """
    raw = os.environ.get("SSEVAL_TEST_TIMEOUT_S")
    if raw:
        try:
            return int(raw)
        except ValueError:
            log(
                f"WARNING invalid SSEVAL_TEST_TIMEOUT_S={raw!r}; "
                f"using {DEFAULT_TEST_TIMEOUT_S}"
            )
    return DEFAULT_TEST_TIMEOUT_S


def default_container_timeout():
    """Resolve the outer docker-run timeout from the environment."""
    raw = os.environ.get("SSEVAL_CONTAINER_TIMEOUT_S")
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            pass
        log(
            f"WARNING invalid SSEVAL_CONTAINER_TIMEOUT_S={raw!r}; "
            f"using {DEFAULT_CONTAINER_TIMEOUT_S}"
        )
    return DEFAULT_CONTAINER_TIMEOUT_S


def per_test_timeout_prelude(seconds):
    """
    Bash snippet prepended to the chained test commands that arms a PER-TEST
    timeout inside the grading container:

      * arm the flags ONLY if the harness-owned pytest runner advertises
        --timeout= in its help (the plugin is registered for that exact
        pytest). Passing the flag blindly would crash pytest with
        "unrecognized arguments" where the plugin is absent.

    --timeout-method=signal (the plugin's POSIX default; grading containers
    are linux) lets the offending test fail and the run continue, so the
    final summary line parse_pytest needs still prints. The thread method
    would os._exit the whole pytest process and lose the summary.

    PYTEST_ADDOPTS carries only harness flags into the trusted runner, so they
    take precedence over image-provided options. The overall container timeout
    enforced by the calling harness remains the unchanged backstop.
    """
    return (
        "export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 ; "
        "if SSEVAL_PYTEST_HELP_PROBE=1 "
        "/usr/local/bin/python -I /opt/sseval/pytest_runner.py --help "
        "2>/dev/null | grep -q -e '--timeout=' ; then "
        'export PYTEST_ADDOPTS="${PYTEST_ADDOPTS:-} '
        f'--timeout={int(seconds)} '
        '--timeout-method=signal" ; fi'
    )


def scoring_id(workspace_path):
    """Short token that makes the scoring image tag and container name unique.

    Both used to be keyed on the task alone (`ss-score-<task>:latest`), so two
    campaigns scoring the same task at once — different versions, modes or
    rollouts — raced on one tag: whichever build finished last was the image
    both `docker run`s used, silently attributing one run's test results to the
    other run's manifest. Path and pid are not enough for two calls on the same
    workspace in one long-lived process, so each invocation also gets a nonce.
    """
    digest = hashlib.sha256(os.path.abspath(workspace_path).encode("utf-8"))
    return f"{digest.hexdigest()[:10]}-{os.getpid()}-{secrets.token_hex(6)}"


def _timeout_output(exc):
    """Return text captured by ``subprocess.TimeoutExpired`` on every Python."""
    captured = exc.stdout or exc.output or ""
    if isinstance(captured, bytes):
        return captured.decode("utf-8", errors="replace")
    return str(captured)


def read_container_id(cidfile):
    """Return the immutable Docker ID from a private cidfile, or ``None``.

    Docker names are mutable and can be recycled immediately after an ``--rm``
    container exits.  Timeout cleanup must therefore never resolve a name.
    """
    flags = os.O_RDONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(cidfile, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            raw = os.read(fd, 68)
        finally:
            os.close(fd)
    except OSError:
        return None
    match = re.fullmatch(rb"([0-9a-f]{64})(?:\r?\n)?", raw)
    if match is None:
        return None
    return match.group(1).decode("ascii")


def force_remove_container_id(container_id):
    """Best-effort removal of one exact immutable Docker container ID."""
    if re.fullmatch(r"[0-9a-f]{64}", str(container_id)) is None:
        log("WARNING refusing timeout cleanup without an immutable container ID")
        return
    try:
        proc = run(docker_cmd(["rm", "-f", container_id]), timeout=30)
        if proc.returncode != 0:
            log(
                "WARNING could not force-remove timed-out container "
                f"{container_id}: "
                f"{tail(proc.stdout, 5)}"
            )
    except Exception as exc:  # noqa: BLE001
        log(
            "WARNING error force-removing timed-out container "
            f"{container_id}: {exc}"
        )


def docker_run(tag, task, commands, test_timeout=None, junit_host_dir=None,
               run_id="", container_timeout=None):
    """
    docker run --rm --name ss-score-<task>-<run_id> <tag> bash -lc "<chained commands>"

    When `test_timeout` is a positive number of seconds, the per-test timeout
    prelude (see per_test_timeout_prelude) is prepended so one hanging test
    cannot zero out the rest of the suite.

    When `junit_host_dir` is given it is bind-mounted at /grader and pytest is
    asked (via PYTEST_ADDOPTS, the same lever the timeout prelude uses, so the
    opaque task command strings stay untouched) to write its machine-readable
    report there. The directory starts empty, but code under test shares the
    container and can write it; callers must corroborate XML against stdout
    rather than treating it as privileged evidence.

    The docker client itself is bounded by ``container_timeout``. On expiry,
    cleanup uses only the exact immutable ID Docker wrote to a private cidfile;
    it never resolves the mutable human-readable name. Return code 124 plus a
    diagnostic marker are returned. The runtime has no network, runs as nobody
    with all capabilities dropped and privilege escalation disabled, and has
    a read-only image layer. This constrains candidate code but does not
    isolate it from pytest, which necessarily imports that code in-process.

    Returns (returncode, combined_output).
    """
    name = f"ss-score-{task}-{run_id}" if run_id else f"ss-score-{task}"
    cid_dir = tempfile.mkdtemp(prefix="sseval-score-cid-")
    cidfile = os.path.join(cid_dir, "container.cid")
    try:
        inner = chained_commands(commands)
        if junit_host_dir:
            # Appended AFTER any image-provided opts so it takes precedence, and
            # before the timeout prelude's own append so both survive.
            inner = (
                'export PYTEST_ADDOPTS="${PYTEST_ADDOPTS:-} '
                f'-c /dev/null --rootdir=/workspace '
                f'--junit-xml={JUNIT_CONTAINER_PATH}" ; ' + inner
            )
        if test_timeout and test_timeout > 0:
            inner = per_test_timeout_prelude(test_timeout) + " ; " + inner
        inner = (
            "export HOME=/tmp/sseval-home TMPDIR=/tmp "
            "PYTHONDONTWRITEBYTECODE=1; "
            "mkdir -p /tmp/sseval-home /tmp/sseval-candidate; "
            + inner
        )
        args = [
            "run",
            "--rm",
            "--read-only",
            "--network",
            "none",
            "--user",
            "65534:65534",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges=true",
            "--pids-limit",
            "512",
            "--tmpfs",
            "/tmp:rw,exec,nosuid,nodev,size=2g,mode=1777",
            "--cidfile",
            mount_source(cidfile),
            "--name",
            name,
        ]
        args += [
            "-e", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
            "-e", "PYTEST_PLUGINS=",
            "-e", "PYTHONSAFEPATH=1",
            "-e", "PYTHONPATH=",
            "-e", f"SSEVAL_EXPECTED_TASK={task}",
        ]
        if junit_host_dir:
            args += ["-v", f"{mount_source(junit_host_dir)}:{JUNIT_CONTAINER_DIR}:rw"]
        args += [tag, "bash", "-lc", inner]
        cmd = docker_cmd(args)
        log(f"running tests in container {name} ...")
        timeout = (
            container_timeout
            if container_timeout is not None
            else default_container_timeout()
        )
        try:
            proc = run(cmd, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            container_id = read_container_id(cidfile)
            if container_id is None:
                log(
                    "WARNING timed-out container has no valid immutable ID; "
                    "refusing unsafe name-based cleanup"
                )
            else:
                force_remove_container_id(container_id)
            output = _timeout_output(exc)
            diagnostic = (
                f"\n{DOCKER_RUN_TIMEOUT_MARKER} container={name} "
                f"timeout_s={timeout}\n"
            )
            return 124, output + diagnostic
        return proc.returncode, proc.stdout
    finally:
        shutil.rmtree(cid_dir, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Step 6: parse pytest summary out of the captured output
# --------------------------------------------------------------------------- #
# pytest's TERMINAL SUMMARY line — the only line whose counts are a result:
#   =================== 117 failed, 86 passed, 1 error in 0.98s ====================
#   ============================== 26 passed in 0.42s ==============================
# The trailing "(0:20:34)" appears for long runs. Anything else that mentions a
# count — most importantly the pre-run banner "collected 203 items / 1 error" —
# is progress reporting, not a tally.
SUMMARY_LINE_RE = re.compile(
    r"^=+\s+(?P<body>.+?)\s+in\s+\d+(?:\.\d+)?s(?:\s+\([^)]*\))?\s+=+$"
)
COLLECTED_BANNER_RE = re.compile(
    r"^collected\s+(?P<items>\d+)\s+items?(?:\s*/\s*(?P<errors>\d+)\s+errors?)?"
)


def parse_pytest(output):
    """
    Parse passed / failed / error counts from pytest's terminal summary lines.

    Counts are summed ONLY over summary lines (one per pytest invocation; the
    task command files chain several commands). The previous implementation
    accumulated over EVERY line, so pytest's own pre-run banner
    "collected 203 items / 1 error" was added on top of the summary
    "117 failed, 86 passed, 1 error in 0.98s" — yielding errors=2 and
    total_collected=205 where the truth is 1 and 204. Every nl2repo task passes
    --continue-on-collection-errors, so that banner shape is the NORMAL one for
    a partially broken build, and the inflated denominator both skews passRate
    and can flip index.py's denominator check, filing a valid run as `degraded`
    where it is dropped from the aggregate entirely.

    `collected_reported` carries the banner's own numbers for diagnostics; it is
    never folded into the totals.

    Returns dict {passed, failed, errors, total_collected, summary_lines,
    collected_reported}.
    """
    passed = failed = errors = 0
    summary_lines = 0
    collected_reported = None
    for line in output.splitlines():
        banner = COLLECTED_BANNER_RE.match(line.strip())
        if banner and collected_reported is None:
            collected_reported = {
                "items": int(banner.group("items")),
                "errors": int(banner.group("errors") or 0),
            }
        m = SUMMARY_LINE_RE.match(line.strip())
        if not m:
            continue
        body = m.group("body")
        summary_lines += 1
        # \b before the digits keeps "3 xfailed" / "2 xpassed" out of the
        # failed/passed tallies, which is also how pytest reports them.
        got = re.search(r"\b(\d+) passed\b", body)
        if got:
            passed += int(got.group(1))
        got = re.search(r"\b(\d+) failed\b", body)
        if got:
            failed += int(got.group(1))
        # Matches both "error" and "errors".
        got = re.search(r"\b(\d+) error", body)
        if got:
            errors += int(got.group(1))
    total = passed + failed + errors
    return {
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "total_collected": total,
        "summary_lines": summary_lines,
        "collected_reported": collected_reported,
    }


def parse_junit(xml_text):
    """
    Counts from pytest's junit-xml report, or None when it cannot be trusted.

    The XML is written into a directory mounted at score time. Code under test
    can also write that mount, so this parser validates structure and callers
    must compare its counts with the terminal transcript. Returns the same keys
    as parse_pytest so the two are comparable downstream.

    `passed` is derived (tests - failures - errors - skipped) because junit-xml
    has no "passed" attribute; skipped tests are excluded from every tally, so
    `total_collected` stays comparable to the stdout parse.
    """
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as exc:
        log(f"WARNING junit-xml did not parse: {exc}")
        return None
    all_suites = list(root.iter("testsuite"))
    # Count only leaf suites. Some JUnit producers put aggregate counts on a
    # parent <testsuite>; summing parent and children double-counts every test.
    suites = [
        suite for suite in all_suites
        if not any(child.tag == "testsuite" for child in list(suite))
    ]
    if root.tag == "testsuite" and not suites:
        suites = [root]
    if not suites:
        log("WARNING junit-xml contained no <testsuite>")
        return None
    tests = failures = errors = skipped = 0
    for suite in suites:
        try:
            suite_tests = int(suite.get("tests", 0))
            suite_failures = int(suite.get("failures", 0))
            suite_errors = int(suite.get("errors", 0))
            suite_skipped = int(suite.get("skipped", 0))
        except ValueError as exc:
            log(f"WARNING junit-xml had a non-numeric count: {exc}")
            return None
        values = (suite_tests, suite_failures, suite_errors, suite_skipped)
        if any(value < 0 for value in values):
            log("WARNING junit-xml had a negative count")
            return None
        if suite_failures + suite_errors + suite_skipped > suite_tests:
            log("WARNING junit-xml counts are inconsistent")
            return None
        tests += suite_tests
        failures += suite_failures
        errors += suite_errors
        skipped += suite_skipped
    passed = tests - failures - errors - skipped
    if passed < 0:
        log("WARNING junit-xml counts are inconsistent (negative passed)")
        return None
    return {
        "passed": passed,
        "failed": failures,
        "errors": errors,
        "total_collected": passed + failures + errors,
        "summary_lines": len(suites),
        "collected_reported": None,
    }


def read_junit_report(path, max_bytes=16 * 1024 * 1024):
    """Read a stopped container's report without following an attacker symlink."""
    try:
        if os.path.islink(path) or not os.path.isfile(path):
            return None
        size = os.path.getsize(path)
        if size > max_bytes:
            log(f"WARNING junit-xml exceeded {max_bytes} bytes")
            return None
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags)
        try:
            raw = os.read(fd, max_bytes + 1)
        finally:
            os.close(fd)
        if len(raw) > max_bytes:
            return None
        return raw.decode("utf-8", errors="replace")
    except OSError as exc:
        log(f"WARNING could not safely read {path}: {exc}")
        return None


def reconcile_test_results(stdout_results, junit_results):
    """Accept counts only when two independently parsed channels agree.

    The candidate runs in the same container and can write the JUnit mount, so
    XML is corroborating evidence, not a source that may override a disagreeing
    transcript. Missing or disagreeing evidence is unscoreable.
    """
    if junit_results is None:
        raise ScoringUnsafe("pytest produced no usable JUnit report")
    keys = ("passed", "failed", "errors", "total_collected")
    if any(stdout_results[key] != junit_results[key] for key in keys):
        raise ScoringUnsafe(
            "JUnit counts disagree with the pytest transcript: "
            f"junit={{{', '.join(f'{key}={junit_results[key]}' for key in keys)}}}, "
            f"stdout={{{', '.join(f'{key}={stdout_results[key]}' for key in keys)}}}"
        )
    if stdout_results["summary_lines"] < 1:
        raise ScoringUnsafe("pytest transcript contained no terminal summary")
    return dict(junit_results)


COMMAND_FAILURE_RE = re.compile(
    rf"^{re.escape(COMMAND_FAILURE_PREFIX)}\s+index=(?P<index>\d+)"
    r"\s+exit=(?P<exit>\d+)\s*$",
    re.MULTILINE,
)


def parse_command_failure(output):
    """Return the last fail-fast command marker, if present."""
    matches = list(COMMAND_FAILURE_RE.finditer(output))
    if not matches:
        return None
    match = matches[-1]
    return {"index": int(match.group("index")), "exit_code": int(match.group("exit"))}


def tail(text, n=60):
    """Return the last n lines of `text` for error reporting."""
    lines = text.splitlines()
    return "\n".join(lines[-n:])


# --------------------------------------------------------------------------- #
# Step 8: cleanup the temp context + image
# --------------------------------------------------------------------------- #
def cleanup(ctx, tag, keep):
    """Remove the temp build dir and the scoring image unless --keep was set."""
    if keep:
        log(f"--keep set: leaving context {ctx} and image {tag} in place")
        return
    if ctx and os.path.isdir(ctx):
        try:
            shutil.rmtree(ctx)
            log(f"removed build context {ctx}")
        except Exception as exc:  # noqa: BLE001
            log(f"WARNING failed to remove context {ctx}: {exc}")
    try:
        proc = run(docker_cmd(["rmi", "-f", tag]), timeout=60)
        if proc.returncode == 0:
            log(f"removed image {tag}")
        else:
            log(f"WARNING could not remove image {tag}: {tail(proc.stdout, 5)}")
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING error removing image {tag}: {exc}")


# --------------------------------------------------------------------------- #
# Input loading / validation
# --------------------------------------------------------------------------- #
def load_json_list(path, what):
    """Load a JSON file expected to contain a list of strings. Exits on error."""
    if not os.path.isfile(path):
        fail(f"{what} file not found: {path}")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        fail(f"could not parse {what} JSON {path}: {exc}")
    if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
        fail(f"{what} JSON must be a list of strings: {path}")
    return data


def fail(msg, code=2):
    """Print an error and exit non-zero."""
    log(f"ERROR {msg}")
    sys.exit(code)


# --------------------------------------------------------------------------- #
# Persistence: write score_result.json + pytest_output.log under <out-dir>
# --------------------------------------------------------------------------- #
def run_root_of(workspace_path):
    """Run-root = abspath(parent of --workspace). Mirrors the canonical layout
    where <run-root>/{workspace,finalize,_ocdata,_grader} are siblings."""
    return os.path.dirname(os.path.abspath(workspace_path))


def default_out_dir(workspace_path):
    """Default --out-dir is <run-root>/finalize."""
    return os.path.join(run_root_of(workspace_path), "finalize")


def persist_results(out_dir, result_obj, raw_output):
    """
    Best-effort write of the two finalize artifacts:
      <out-dir>/score_result.json   (result_obj — the --json dict + extras)
      <out-dir>/pytest_output.log   (the full raw container output)

    Always attempted (mkdir -p), even when total_collected==0 and even on an
    early build/run failure. Never raises — failures are logged and swallowed so
    persistence can never change the verdict / exit code.
    """
    try:
        os.makedirs(out_dir, exist_ok=True)
    except Exception as exc:  # noqa: BLE001 — best-effort
        log(f"WARNING could not create out-dir {out_dir}: {exc}")
        return
    json_text = json.dumps(result_obj, indent=2)
    output_text = raw_output if raw_output is not None else ""

    def atomic_write(path, text):
        fd, temp_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(path)}.", dir=os.path.dirname(path)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temp_path, path)
        except Exception:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            raise

    for filename, text in (
        ("score_result.json", json_text),
        ("pytest_output.log", output_text),
    ):
        try:
            path = os.path.join(out_dir, filename)
            atomic_write(path, text)
            log(f"wrote {path}")
        except Exception as exc:  # noqa: BLE001
            log(f"WARNING could not write {filename}: {exc}")

    # Keep immutable per-attempt evidence as well as the backward-compatible
    # canonical filenames. Concurrent or repeated scoring calls can race on the
    # latter, but no invocation's diagnostics are lost.
    attempt_id = result_obj.get("attempt_id")
    if isinstance(attempt_id, str) and re.fullmatch(r"[A-Za-z0-9-]+", attempt_id):
        attempt_dir = os.path.join(out_dir, "attempts", attempt_id)
        try:
            os.makedirs(attempt_dir, exist_ok=False)
            atomic_write(os.path.join(attempt_dir, "score_result.json"), json_text)
            atomic_write(os.path.join(attempt_dir, "pytest_output.log"), output_text)
        except FileExistsError:
            log(f"WARNING attempt artifact already exists: {attempt_dir}")
        except Exception as exc:  # noqa: BLE001
            log(f"WARNING could not archive attempt {attempt_id}: {exc}")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="sseval.score",
        description="Score a built SynergySpec NL2Repo task by overlaying the "
        "agent's build onto the canonical GHCR image and running the hidden "
        "tests inside a container (docker CLI only, stdlib only).",
    )
    p.add_argument("--task", required=True, help="Task name (e.g. xlrd).")
    p.add_argument(
        "--workspace",
        required=True,
        help="Path to the agent's built directory (the overlay root).",
    )
    p.add_argument(
        "--image",
        required=True,
        help="Full base image, e.g. "
        "ghcr.io/multimodal-art-projection/nl2repobench/<task>:1.0",
    )
    p.add_argument(
        "--commands-json",
        required=True,
        help="Path to test_commands.json (JSON list of shell commands).",
    )
    p.add_argument(
        "--test-files-json",
        required=True,
        help="Path to test_files.json (JSON list of test paths to strip).",
    )
    p.add_argument(
        "--count",
        required=True,
        type=int,
        help="Expected/reported test case count.",
    )
    p.add_argument(
        "--test-timeout",
        type=int,
        default=None,
        help="Per-test timeout in seconds enforced inside the grading "
        "container via pytest-timeout (best-effort; skipped when the plugin "
        "is unavailable). Defaults to the SSEVAL_TEST_TIMEOUT_S env var, "
        f"else {DEFAULT_TEST_TIMEOUT_S}. Pass 0 to disable.",
    )
    p.add_argument(
        "--container-timeout",
        type=int,
        default=None,
        help="Outer timeout in seconds for the entire docker run, including "
        "setup and collection. Defaults to SSEVAL_CONTAINER_TIMEOUT_S, else "
        f"{DEFAULT_CONTAINER_TIMEOUT_S}.",
    )
    p.add_argument(
        "--out-dir",
        default=None,
        help="Directory to persist score_result.json + pytest_output.log. "
        "Defaults to <run-root>/finalize where run-root is the parent of "
        "--workspace.",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit a machine-readable JSON result object on stdout.",
    )
    p.add_argument(
        "--keep",
        action="store_true",
        help="Keep the temp build context and scoring image after running.",
    )
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)

    # ---- Step 1: validate inputs ----
    ws = os.path.abspath(args.workspace)
    if not os.path.isdir(ws):
        fail(f"workspace does not exist or is not a directory: {ws}")
    if not os.listdir(ws):
        fail(f"workspace is empty: {ws}")

    # Resolve the persistence dir early so every exit path can write to it.
    out_dir = os.path.abspath(args.out_dir) if args.out_dir else default_out_dir(ws)
    expected_out_dir = default_out_dir(ws)
    if os.path.normcase(os.path.realpath(out_dir)) != os.path.normcase(
        os.path.realpath(expected_out_dir)
    ):
        fail(
            "--out-dir must be the canonical finalize directory beside "
            f"--workspace ({expected_out_dir}); refusing to route score "
            "artifacts into another physical cell"
        )
    try:
        workspace_sha256 = regular_tree_sha256(ws)
    except AttestationError as exc:
        fail(f"workspace cannot be content-attested: {exc}")

    test_files = load_json_list(args.test_files_json, "test-files-json")
    commands = load_json_list(args.commands_json, "commands-json")
    if not commands:
        fail("commands-json contained no commands")
    try:
        commands = harden_test_commands(commands, args.task)
    except ScoringUnsafe as exc:
        fail(f"unsafe test command: {exc}")
    if args.count <= 0:
        fail("--count must be a positive integer")

    # Per-test timeout: CLI flag wins, then SSEVAL_TEST_TIMEOUT_S, then default.
    test_timeout = (
        args.test_timeout
        if args.test_timeout is not None
        else default_test_timeout()
    )
    container_timeout = (
        args.container_timeout
        if args.container_timeout is not None
        else default_container_timeout()
    )
    if test_timeout < 0:
        fail("--test-timeout must be non-negative")
    if container_timeout <= 0:
        fail("--container-timeout must be positive")

    log(f"task={args.task} workspace={ws}")
    log(f"image={args.image} count={args.count}")
    log(f"test_files={test_files}")
    log(f"commands={commands}")
    if test_timeout > 0:
        log(f"per-test timeout: {test_timeout}s")
    else:
        log("per-test timeout: disabled")
    log(f"outer container timeout: {container_timeout}s")

    run_id = scoring_id(ws)

    # ---- Step 2: validate paths before creating the sanitized context copy ----
    try:
        validate_test_files(ws, test_files)
    except ScoringUnsafe as exc:
        log(f"ERROR refusing to score: {exc}")
        persist_results(out_dir, {
            "task": args.task,
            "passed": 0, "failed": 0, "errors": 0,
            "reported_count": args.count,
            "exit_code": 1,
            "verdict": "unscoreable",
            "scoringUnsafeReason": str(exc),
            "total_collected": 0,
            "workspace": ws,
            "workspace_sha256": workspace_sha256,
            "attempt_id": run_id,
        }, f"score_task refused to score: {exc}")
        return 1

    tag = f"ss-score-{args.task}-{run_id}:latest"
    ctx = tempfile.mkdtemp(prefix="_score-", dir=os.path.dirname(ws))
    neutralized = []
    junit_dir = None
    try:
        # ---- Step 3: assemble build context ----
        ctx, neutralized = build_context(
            ws, args.image, args.task, test_files, context_path=ctx
        )

        # ---- Step 4: build (pulls FROM image automatically) ----
        rc, out = docker_build(ctx, tag)
        if rc != 0:
            log("docker build FAILED — output tail:")
            print(tail(out), file=sys.stderr)
            # Persist a best-effort result so downstream joins always find one,
            # even when the build never produced a container to run tests in.
            build_fail_obj = {
                "task": args.task,
                "passed": 0,
                "failed": 0,
                "errors": 0,
                "reported_count": args.count,
                "exit_code": rc,
                "verdict": "fail",
                "total_collected": 0,
                "workspace": ws,
                "workspace_sha256": workspace_sha256,
                "attempt_id": run_id,
            }
            persist_results(out_dir, build_fail_obj, out)
            cleanup(ctx, tag, args.keep)
            # NOTE: stdout --json behavior is intentionally unchanged from the
            # original — no JSON is emitted on the early build-failure path.
            return 1
        log("build succeeded")

        # ---- Step 5: run the hidden tests in a container ----
        # Fresh and empty. It is still writable by code in the grading
        # container, so its contents are accepted only when stdout agrees.
        junit_dir = os.path.join(ctx, "_grader")
        os.makedirs(junit_dir, exist_ok=True)
        # docker run drops to nobody. The directory contains only this
        # attempt's corroborating XML and is deleted with the private context;
        # make that one bind mount writable without granting container root.
        os.chmod(junit_dir, 0o777)
        run_rc, run_out = docker_run(tag, args.task, commands, test_timeout,
                                     junit_host_dir=junit_dir, run_id=run_id,
                                     container_timeout=container_timeout)
        # We do NOT treat a non-zero run exit as fatal: pytest exits non-zero
        # when tests fail, but we still want to parse and report those results.
        log(f"container exited with code {run_rc}")
    except ScoringUnsafe as exc:
        # The grading environment could not be made trustworthy. Distinguished
        # from `fail` so a downstream consumer cannot mistake it for a build
        # that legitimately scored zero.
        log(f"ERROR refusing to score: {exc}")
        persist_results(out_dir, {
            "task": args.task,
            "passed": 0, "failed": 0, "errors": 0,
            "reported_count": args.count,
            "exit_code": 1,
            "verdict": "unscoreable",
            "scoringUnsafeReason": str(exc),
            "total_collected": 0,
            "workspace": ws,
            "workspace_sha256": workspace_sha256,
            "attempt_id": run_id,
        }, f"score_task refused to score: {exc}")
        cleanup(ctx, tag, args.keep)
        return 1
    except Exception as exc:  # noqa: BLE001 — persist before propagating
        # An unexpected error during context assembly / build / run (e.g. a
        # copytree failure) must still leave a best-effort result behind so the
        # downstream joins always find a score_result.json + pytest_output.log.
        log(f"ERROR unexpected failure before parsing results: {exc}")
        err_obj = {
            "task": args.task,
            "passed": 0,
            "failed": 0,
            "errors": 0,
            "reported_count": args.count,
            "exit_code": 1,
            "verdict": "fail",
            "total_collected": 0,
            "workspace": ws,
            "workspace_sha256": workspace_sha256,
            "attempt_id": run_id,
        }
        persist_results(out_dir, err_obj, f"score_task error: {exc}")
        cleanup(ctx, tag, args.keep)
        raise
    finally:
        # Defer image/context cleanup until after we've parsed results below,
        # but ensure we still clean up if something raised before parsing.
        pass

    # ---- Step 6: parse pytest results ----
    # Parse both machine-readable XML and the terminal transcript; neither may
    # override the other when they disagree.
    stdout_results = parse_pytest(run_out)
    junit_results = None
    junit_path = os.path.join(junit_dir, JUNIT_FILENAME) if junit_dir else None
    junit_text = read_junit_report(junit_path) if junit_path else None
    if junit_text is not None:
        junit_results = parse_junit(junit_text)
    command_failure = parse_command_failure(run_out)
    timed_out = DOCKER_RUN_TIMEOUT_MARKER in run_out
    execution_failure = None

    if timed_out:
        results = {
            "passed": 0, "failed": 0, "errors": 0, "total_collected": 0,
            "summary_lines": 0, "collected_reported": None,
        }
        counts_source = "none-timeout"
        execution_failure = (
            f"docker run exceeded the {container_timeout}s outer timeout"
        )
    elif command_failure and command_failure["index"] < len(commands) - 1:
        results = {
            "passed": 0, "failed": 0, "errors": 0, "total_collected": 0,
            "summary_lines": 0, "collected_reported": None,
        }
        counts_source = "none-prerequisite-failed"
        execution_failure = (
            f"command {command_failure['index']} failed with exit "
            f"{command_failure['exit_code']}"
        )
    else:
        try:
            results = reconcile_test_results(stdout_results, junit_results)
            counts_source = "junit-xml+stdout-agree"
        except ScoringUnsafe as exc:
            log(f"ERROR refusing to score: {exc}")
            unsafe_obj = {
                "task": args.task,
                "passed": 0, "failed": 0, "errors": 0,
                "reported_count": args.count,
                "exit_code": run_rc,
                "verdict": "unscoreable",
                "scoringUnsafeReason": str(exc),
                "total_collected": 0,
                "workspace": ws,
                "workspace_sha256": workspace_sha256,
                "counts_source": "none-untrusted",
                "stdout_counts": stdout_results,
                "test_timeout_s": test_timeout or 0,
                "container_timeout_s": container_timeout,
                "attempt_id": run_id,
            }
            persist_results(out_dir, unsafe_obj, run_out)
            cleanup(ctx, tag, args.keep)
            if args.json:
                print(json.dumps({
                    key: unsafe_obj[key]
                    for key in (
                        "task", "passed", "failed", "errors",
                        "reported_count", "exit_code", "verdict",
                    )
                }))
            return 1
    passed = results["passed"]
    failed = results["failed"]
    errors = results["errors"]
    total_collected = results["total_collected"]

    # ---- verdict ----
    denominator_ok = total_collected == args.count
    verdict = "pass" if (
        not execution_failure
        and run_rc == 0
        and passed > 0
        and failed == 0
        and errors == 0
    ) else "fail"

    # ---- Step 7: human summary ----
    log("=" * 60)
    log(f"TASK            : {args.task}")
    log(f"reported count  : {args.count}")
    log(f"collected total : {total_collected}")
    log(f"passed          : {passed}")
    log(f"failed          : {failed}")
    log(f"errors          : {errors}")
    log(f"container exit  : {run_rc}")
    log(f"VERDICT         : {verdict.upper()}")
    log("=" * 60)
    if total_collected and total_collected != args.count:
        log(
            f"NOTE collected total ({total_collected}) != reported count "
            f"({args.count})"
        )

    # The stdout --json object is exactly the original seven-key dict, kept
    # byte-for-byte compatible with existing callers.
    result_obj = {
        "task": args.task,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "reported_count": args.count,
        "exit_code": run_rc,
        "verdict": verdict,
    }
    # The persisted score_result.json is that dict PLUS total_collected and
    # workspace (the stable cross-script join schema).
    persisted_obj = dict(result_obj)
    persisted_obj["total_collected"] = total_collected
    persisted_obj["workspace"] = ws
    persisted_obj["workspace_sha256"] = workspace_sha256
    # Record the grading condition so runs scored under different per-test
    # timeouts are distinguishable after the fact (0 = disabled).
    persisted_obj["test_timeout_s"] = test_timeout or 0
    persisted_obj["container_timeout_s"] = container_timeout
    persisted_obj["attempt_id"] = run_id
    persisted_obj["denominator_ok"] = denominator_ok
    if execution_failure:
        persisted_obj["executionFailureReason"] = execution_failure
    if command_failure:
        persisted_obj["command_failure"] = command_failure
    # WHERE the counts came from. A run graded off scraped stdout is weaker
    # evidence than one graded off pytest's own report, and the difference has
    # to be visible in the record rather than inferred from a log.
    persisted_obj["counts_source"] = counts_source
    persisted_obj["stdout_counts"] = {
        k: stdout_results[k]
        for k in ("passed", "failed", "errors", "total_collected",
                  "summary_lines", "collected_reported")
    }
    # Agent-authored pytest configuration that had to be stripped from the
    # build context before the golden tests could be trusted to run unmodified.
    persisted_obj["neutralized_agent_config"] = neutralized

    # Show a slice of pytest output to stderr for context when nothing parsed.
    if total_collected == 0:
        log("WARNING parsed 0 tests — pytest output tail:")
        print(tail(run_out), file=sys.stderr)

    # ---- persist finalize artifacts (always, incl. when 0 tests parsed) ----
    persist_results(out_dir, persisted_obj, run_out)

    # ---- Step 8: cleanup ----
    cleanup(ctx, tag, args.keep)

    # ---- emit JSON on stdout if requested (unchanged seven-key dict) ----
    if args.json:
        print(json.dumps(result_obj))

    # Exit code reflects the verdict so callers can branch on $?.
    return 0 if verdict == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
