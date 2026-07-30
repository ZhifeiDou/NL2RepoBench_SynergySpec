#!/usr/bin/env python3
"""Preflight checker — run BEFORE starting any eval campaign.

Exists because 5 of 13 campaign failures would each have been caught by a
one-minute check: CRLF in vendored .sh files; upstream chain.py hard-keying
provider/model composition to agent "opencode"; wsl.exe backslash path
mangling; missing opencode auth; buffered logs hiding progress.

Stdlib-only. Prints a PASS/FAIL table and exits 1 if anything fails.

Usage:
    py -3.12 -X utf8 scripts/preflight.py          # static checks only
    py -3.12 -X utf8 scripts/preflight.py --wsl    # + live WSL/docker/auth checks

The --wsl checks invoke WSL via the stdin-pipe pattern
(command piped into `wsl -d Ubuntu -- bash`) to dodge MSYS/wsl.exe path
mangling. The opencode auth check is existence-only (test -f); this script
never reads or prints auth file contents.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def wsl_run(command: str, timeout: int = 90) -> subprocess.CompletedProcess:
    """Run a shell command inside WSL Ubuntu via the stdin-pipe pattern.

    Equivalent to: printf %s\\n "<command>" | wsl -d Ubuntu -- bash
    Piping via stdin avoids wsl.exe/MSYS backslash path mangling. Output is
    decoded manually as UTF-8 (bash output is UTF-8, not the console codepage).
    """
    return subprocess.run(
        ["wsl", "-d", "Ubuntu", "--", "bash"],
        input=(command + "\n").encode("utf-8"),
        capture_output=True,
        timeout=timeout,
    )


def cr_count(path: Path) -> int:
    return path.read_bytes().count(b"\r")


# ---------------------------------------------------------------------------
# static checks
# ---------------------------------------------------------------------------

def check_crlf_scan() -> tuple[str, str]:
    """No CR bytes in vendor/SWE-Chain/*.sh (if present) or scripts/*.sh."""
    files: list[Path] = []
    vendor = REPO / "vendor" / "SWE-Chain"
    if vendor.is_dir():
        files += sorted(vendor.glob("*.sh"))
    files += sorted((REPO / "scripts").glob("*.sh"))
    if not files:
        return FAIL, "no .sh files found to scan"
    dirty = [(f, cr_count(f)) for f in files]
    dirty = [(f, n) for f, n in dirty if n]
    if dirty:
        detail = "; ".join(f"{f.relative_to(REPO)} has {n} CR byte(s)" for f, n in dirty)
        return FAIL, detail
    return PASS, f"{len(files)} file(s), 0 CR bytes"


def check_chain_py() -> tuple[str, str]:
    """chain.py composes agent_model for synergyspec too, and the agent module exists."""
    chain = REPO / "vendor" / "SWE-Chain" / "generate" / "chain.py"
    agent = REPO / "vendor" / "SWE-Chain" / "agent" / "synergyspec.py"
    problems = []
    if not chain.is_file():
        problems.append(f"missing {chain.relative_to(REPO)}")
    else:
        text = chain.read_text(encoding="utf-8", errors="replace")
        comp_lines = [
            ln for ln in text.splitlines()
            if ln.strip().startswith("agent_model") and "=" in ln
        ]
        if not comp_lines:
            problems.append("no agent_model composition line found in chain.py")
        elif not any("synergyspec" in ln for ln in comp_lines):
            problems.append("agent_model composition line lacks 'synergyspec' "
                            "(provider/model hard-keyed to opencode)")
        # A partial re-vendor can keep the composition line but drop the
        # registration — check the full wiring, not just one line.
        if '"synergyspec": SynergySpecRunner' not in text:
            problems.append("AGENT_CLASSES lacks '\"synergyspec\": SynergySpecRunner'")
        if "from agent.synergyspec import" not in text:
            problems.append("chain.py missing 'from agent.synergyspec import'")
    if not agent.is_file():
        problems.append(f"missing {agent.relative_to(REPO)}")
    if problems:
        return FAIL, "; ".join(problems)
    return PASS, "agent_model line includes synergyspec; agent/synergyspec.py exists"


def check_opencode_config() -> tuple[str, str]:
    """opencode.json parses, model is provider/model, webfetch denied + disabled."""
    cfg_path = REPO / "configs" / "opencode" / "opencode.json"
    if not cfg_path.is_file():
        return FAIL, f"missing {cfg_path.relative_to(REPO)}"
    try:
        # utf-8-sig: tolerate a BOM (PowerShell > / Out-File writes one by
        # default) that opencode itself accepts but bare utf-8 would reject.
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return FAIL, f"not valid JSON: {exc}"
    problems = []
    model = cfg.get("model")
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[^/\s]+", model):
        problems.append(f"model {model!r} is not provider/model form")
    if cfg.get("permission", {}).get("webfetch") != "deny":
        problems.append("permission.webfetch is not 'deny'")
    if cfg.get("tools", {}).get("webfetch") is not False:
        problems.append("tools.webfetch is not false")
    if problems:
        return FAIL, "; ".join(problems)
    return PASS, f"model={model}; webfetch denied and disabled"


def check_path_conversion() -> tuple[str, str]:
    r"""win_to_wsl from src/sseval/run.py converts D:\x\y -> /mnt/d/x/y."""
    src = str(REPO / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    try:
        from sseval.run import win_to_wsl
    except Exception as exc:  # import failure is a preflight failure, not a crash
        return FAIL, f"cannot import win_to_wsl from src/sseval/run.py: {exc}"
    sample = Path(r"D:\x\y")
    expected = "/mnt/d/x/y"
    try:
        got = win_to_wsl(sample)
    except Exception as exc:
        return FAIL, f"win_to_wsl({sample!r}) raised {exc!r}"
    if got != expected:
        return FAIL, f"win_to_wsl({sample!s}) = {got!r}, expected {expected!r}"
    return PASS, f"win_to_wsl({sample!s}) = {got}"


def check_launcher() -> tuple[str, str]:
    """swechain_launch.sh unbuffers Python and has no CR bytes."""
    launcher = REPO / "scripts" / "swechain_launch.sh"
    if not launcher.is_file():
        return FAIL, f"missing {launcher.relative_to(REPO)}"
    problems = []
    active_lines = [
        ln for ln in launcher.read_text(encoding="utf-8", errors="replace").splitlines()
        if not ln.lstrip().startswith("#")
    ]
    if not any("PYTHONUNBUFFERED=1" in ln for ln in active_lines):
        problems.append("PYTHONUNBUFFERED=1 not set on a non-comment line "
                        "(logs will buffer)")
    n = cr_count(launcher)
    if n:
        problems.append(f"{n} CR byte(s) present")
    if problems:
        return FAIL, "; ".join(problems)
    return PASS, "PYTHONUNBUFFERED=1 set; 0 CR bytes"


# ---------------------------------------------------------------------------
# live WSL checks (--wsl)
# ---------------------------------------------------------------------------

def check_wsl_alive() -> tuple[str, str]:
    try:
        proc = wsl_run("true")
    except FileNotFoundError:
        return FAIL, "wsl executable not found on PATH"
    except subprocess.TimeoutExpired:
        return FAIL, "wsl -d Ubuntu timed out"
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()[:120]
        return FAIL, f"exit {proc.returncode}: {err or 'no stderr'}"
    return PASS, "wsl -d Ubuntu -- true exited 0"


def check_wsl_auth() -> tuple[str, str]:
    # Existence check ONLY (test -f). Never read or print the file's contents.
    try:
        proc = wsl_run("test -f ~/.local/share/opencode/auth.json")
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return FAIL, f"wsl invocation failed: {exc}"
    if proc.returncode != 0:
        return FAIL, "~/.local/share/opencode/auth.json missing in WSL"
    return PASS, "auth.json present (existence checked only)"


def check_wsl_docker_images() -> tuple[str, str]:
    try:
        proc = wsl_run("docker images --format '{{.Repository}}:{{.Tag}}'", timeout=120)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return FAIL, f"wsl invocation failed: {exc}"
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()[:120]
        return FAIL, f"docker images failed (exit {proc.returncode}): {err}"
    lines = proc.stdout.decode("utf-8", errors="replace").splitlines()
    matches = [ln for ln in lines if ln.startswith("swe-chain:")]
    if not matches:
        return FAIL, "no docker images matching swe-chain: found"
    return PASS, f"{len(matches)} swe-chain: image(s) present"


# ---------------------------------------------------------------------------
# driver
# ---------------------------------------------------------------------------

CHECKS = [
    ("crlf-scan (.sh files)", check_crlf_scan, False),
    ("chain.py synergyspec wiring", check_chain_py, False),
    ("opencode.json config", check_opencode_config, False),
    ("win_to_wsl path conversion", check_path_conversion, False),
    ("swechain_launch.sh unbuffered", check_launcher, False),
    ("wsl: distro responds", check_wsl_alive, True),
    ("wsl: opencode auth present", check_wsl_auth, True),
    ("wsl: swe-chain docker images", check_wsl_docker_images, True),
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Eval-campaign preflight checks")
    parser.add_argument("--wsl", action="store_true",
                        help="also run live WSL checks (distro, auth file, docker images)")
    args = parser.parse_args()

    rows: list[tuple[str, str, str]] = []
    for name, fn, needs_wsl in CHECKS:
        if needs_wsl and not args.wsl:
            rows.append((SKIP, name, "live check; pass --wsl to run"))
            continue
        try:
            status, detail = fn()
        except Exception as exc:  # a crashing check must not crash preflight
            status, detail = FAIL, f"check raised {exc!r}"
        rows.append((status, name, detail))

    name_w = max(len(name) for _, name, _ in rows)
    print(f"{'STATUS':6}  {'CHECK':{name_w}}  DETAIL")
    print(f"{'-' * 6}  {'-' * name_w}  {'-' * 40}")
    for status, name, detail in rows:
        print(f"{status:6}  {name:{name_w}}  {detail}")

    n_fail = sum(1 for s, _, _ in rows if s == FAIL)
    n_pass = sum(1 for s, _, _ in rows if s == PASS)
    n_skip = sum(1 for s, _, _ in rows if s == SKIP)
    print()
    print(f"{n_pass} passed, {n_fail} failed, {n_skip} skipped")
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
