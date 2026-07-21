#!/usr/bin/env python3
"""
sseval.score — Score a built SynergySpec NL2Repo task.

This harness overlays an agent's build (a "workspace" directory) onto the
canonical GHCR base image for the task and runs the HIDDEN tests *inside* a
container. The tests are baked into the base image; we deliberately delete the
agent's copies of the test files first so the agent cannot shadow the grader.

Design notes
------------
* Uses ONLY the `docker` CLI via subprocess. It does NOT import the `docker`
  SDK or `python_on_whales`. Stdlib only.
* The logic mirrors the proven flow in
  `v2.1.1/openhands/post_processor.py`:
    - remove_test_files   -> delete agent's copies of the test paths
    - remove_package_files-> (kept minimal; driven by test_files.json here)
    - create_dockerfile   -> FROM <base image> ; COPY workspace /workspace ;
                             WORKDIR /workspace ; ENV PYTHONPATH=/workspace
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
      --count <int> [--json] [--keep]
"""

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile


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


# --------------------------------------------------------------------------- #
# Step 2: strip the agent's copies of the hidden test files / package shadows
# --------------------------------------------------------------------------- #
def remove_test_files(workspace_path, test_files):
    """
    Delete `<workspace>/<entry>` for each entry in test_files.json so the
    agent's copies cannot shadow the test files baked into the base image.

    Mirrors post_processor.remove_test_files. Each entry may be a file or a
    directory. Returns the list of paths actually removed.
    """
    removed = []
    for entry in test_files:
        # Normalise the relative entry against the workspace; join handles "tests".
        target = os.path.normpath(os.path.join(workspace_path, entry))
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
        except Exception as exc:  # noqa: BLE001 — best-effort cleanup
            log(f"WARNING failed to remove {target}: {exc}")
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
    for entry in test_files:
        # Only consider simple top-level names (no path separators) as packages.
        if os.sep in entry or "/" in entry:
            continue
        target = os.path.normpath(os.path.join(workspace_path, entry))
        if os.path.exists(target):
            # Should already be gone; remove defensively.
            try:
                if os.path.isdir(target):
                    shutil.rmtree(target)
                else:
                    os.remove(target)
                log(f"removed lingering package/test shadow: {target}")
            except Exception as exc:  # noqa: BLE001
                log(f"WARNING failed to remove shadow {target}: {exc}")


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

# Glob-style names (currently just *.egg-info) excluded anywhere in the tree.
EXCLUDED_DIR_GLOBS = ("*.egg-info",)


def _copytree_ignore(src, names):
    """
    shutil.copytree ignore callable: returns the subset of `names` (entries in
    directory `src`) that must be skipped. We only ever skip *directories*
    matching EXCLUDED_DIR_NAMES or EXCLUDED_DIR_GLOBS; files are always copied.
    """
    import fnmatch

    skip = set()
    for name in names:
        full = os.path.join(src, name)
        # Only exclude directories (incl. dir symlinks) — never plain files.
        if not os.path.isdir(full):
            continue
        if name in EXCLUDED_DIR_NAMES:
            skip.add(name)
            continue
        for pat in EXCLUDED_DIR_GLOBS:
            if fnmatch.fnmatch(name, pat):
                skip.add(name)
                break
    return skip


def build_context(workspace_path, image, task):
    """
    Create a temp build dir next to the workspace containing:
      <ctx>/Dockerfile
      <ctx>/.dockerignore
      <ctx>/workspace/...   (a copy of the agent's built dir)

    The Dockerfile uses `COPY workspace /workspace`, so the build context must
    contain a folder literally named `workspace`. Returns the context dir path.

    Build venvs / caches / harness artifacts (EXCLUDED_DIR_NAMES /
    EXCLUDED_DIR_GLOBS) are skipped during the copy so the agent's local venv or
    site-packages are never baked into the scoring image.
    """
    parent = os.path.dirname(os.path.abspath(workspace_path))
    ctx = os.path.join(parent, "_score")

    # Fresh context each run.
    if os.path.exists(ctx):
        shutil.rmtree(ctx)
    os.makedirs(ctx, exist_ok=True)

    dest = os.path.join(ctx, "workspace")
    log(f"copying workspace into build context: {dest}")
    # copytree copies the *contents* of workspace_path into ctx/workspace,
    # skipping build venvs / caches / harness dirs while preserving symlinks for
    # everything else.
    shutil.copytree(
        workspace_path, dest, symlinks=True, ignore=_copytree_ignore
    )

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

    # Dockerfile mirrors post_processor.create_dockerfile. We were told to use
    # the FULL --image value in FROM (it already carries the ghcr prefix).
    dockerfile = (
        f"FROM --platform=linux/amd64 {image}\n"
        "\n"
        "# Overlay the agent's build onto the canonical image.\n"
        "COPY workspace /workspace\n"
        "\n"
        "WORKDIR /workspace\n"
        "\n"
        "ENV PYTHONPATH=/workspace:$PYTHONPATH\n"
        "\n"
        '# Keep the container alive if run without an explicit command.\n'
        'CMD ["tail", "-f", "/dev/null"]\n'
    )
    with open(os.path.join(ctx, "Dockerfile"), "w", encoding="utf-8") as fh:
        fh.write(dockerfile)
    log(f"wrote Dockerfile (FROM {image})")
    return ctx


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
    Chain the test_commands into a single bash command string.

    We want pytest to run (and its output to be captured) even if an earlier
    step such as `pip install -e .` emits warnings. We therefore separate steps
    with `;` (keep going) rather than `&&` (stop on failure), so a noisy install
    does not suppress the pytest run we need to parse.
    """
    return " ; ".join(commands)


def docker_run(tag, task, commands):
    """
    docker run --rm --name ss-score-<task> <tag> bash -lc "<chained commands>"

    Returns (returncode, combined_output).
    """
    name = f"ss-score-{task}"
    inner = chained_commands(commands)
    cmd = docker_cmd(
        ["run", "--rm", "--name", name, tag, "bash", "-lc", inner]
    )
    log(f"running tests in container {name} ...")
    proc = run(cmd)
    return proc.returncode, proc.stdout


# --------------------------------------------------------------------------- #
# Step 6: parse pytest summary out of the captured output
# --------------------------------------------------------------------------- #
def parse_pytest(output):
    """
    Parse passed / failed / error counts from pytest output.

    Mirrors post_processor.analyze_pytest_results: scan every line and sum the
    numbers that precede 'passed', 'failed', and 'error'. Pytest's summary line
    looks like "=== 80 passed, 4 failed, 2 errors in 1.2s ===".

    Returns dict {passed, failed, errors, total_collected}.
    """
    passed = failed = errors = 0
    for line in output.splitlines():
        m = re.search(r"(\d+) passed", line)
        if m:
            passed += int(m.group(1))
        m = re.search(r"(\d+) failed", line)
        if m:
            failed += int(m.group(1))
        # Matches both "error" and "errors".
        m = re.search(r"(\d+) error", line)
        if m:
            errors += int(m.group(1))
    total = passed + failed + errors
    return {
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "total_collected": total,
    }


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
        proc = run(docker_cmd(["rmi", "-f", tag]))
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
    try:
        path = os.path.join(out_dir, "score_result.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(result_obj, fh, indent=2)
        log(f"wrote {path}")
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING could not write score_result.json: {exc}")
    try:
        path = os.path.join(out_dir, "pytest_output.log")
        with open(path, "w", encoding="utf-8", errors="replace") as fh:
            fh.write(raw_output if raw_output is not None else "")
        log(f"wrote {path}")
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING could not write pytest_output.log: {exc}")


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

    test_files = load_json_list(args.test_files_json, "test-files-json")
    commands = load_json_list(args.commands_json, "commands-json")
    if not commands:
        fail("commands-json contained no commands")

    log(f"task={args.task} workspace={ws}")
    log(f"image={args.image} count={args.count}")
    log(f"test_files={test_files}")
    log(f"commands={commands}")

    # ---- Step 2: strip agent's test-file copies / shadows ----
    remove_test_files(ws, test_files)
    remove_package_shadows(ws, test_files)

    tag = f"ss-score-{args.task}:latest"
    ctx = None
    try:
        # ---- Step 3: assemble build context ----
        ctx = build_context(ws, args.image, args.task)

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
            }
            persist_results(out_dir, build_fail_obj, out)
            cleanup(ctx, tag, args.keep)
            # NOTE: stdout --json behavior is intentionally unchanged from the
            # original — no JSON is emitted on the early build-failure path.
            return 1
        log("build succeeded")

        # ---- Step 5: run the hidden tests in a container ----
        run_rc, run_out = docker_run(tag, args.task, commands)
        # We do NOT treat a non-zero run exit as fatal: pytest exits non-zero
        # when tests fail, but we still want to parse and report those results.
        log(f"container exited with code {run_rc}")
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
        }
        persist_results(out_dir, err_obj, f"score_task error: {exc}")
        cleanup(ctx, tag, args.keep)
        raise
    finally:
        # Defer image/context cleanup until after we've parsed results below,
        # but ensure we still clean up if something raised before parsing.
        pass

    # ---- Step 6: parse pytest results ----
    results = parse_pytest(run_out)
    passed = results["passed"]
    failed = results["failed"]
    errors = results["errors"]
    total_collected = results["total_collected"]

    # ---- verdict ----
    verdict = "pass" if (passed > 0 and failed == 0 and errors == 0) else "fail"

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
