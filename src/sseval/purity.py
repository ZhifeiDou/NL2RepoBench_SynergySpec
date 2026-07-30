"""Workspace purity check — run BEFORE the agent starts.

The old harness's worst leak was seeding the agent workspace with the entire
clean-seed tree, golden tests included. This gate makes workspace content an
asserted precondition instead of a convention: the workspace must contain
exactly the allowed seed entries, nothing else.

The allowlist names TOP-LEVEL entries and an allowed entry may be a DIRECTORY —
the sequential self-evolution lane widens it to `.synergyspec-selfevolving`,
whose contents are carried across cells. So the check walks the whole tree
rather than comparing names at the top level: a one-level comparison attests
"pure" with an entire subtree uninspected (prior-task files, a hand-edited
policy, an aborted run's residue — run.py never wipes the workspace before
seeding). Content under an allowed directory is permitted, but it is
ENUMERATED in the verdict's `seeded` map so the recorded precondition names
what was actually carried in instead of implying an empty seed.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
from pathlib import Path

DEFAULT_ALLOWED = ("start.md",)


def _is_contained(path: Path, root: Path) -> bool:
    """Whether resolved ``path`` is at or below resolved ``root``."""
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_allowed(allowed: tuple[str, ...]) -> str | None:
    """Return an error for unsafe/non-top-level allowlist entries."""
    if "start.md" not in allowed:
        return "allowlist must include the required start.md seed"
    if len(set(allowed)) != len(allowed):
        return "allowlist entries must be unique"
    for name in allowed:
        candidate = Path(name)
        if (
            not name
            or candidate.is_absolute()
            or "/" in name
            or "\\" in name
            or len(candidate.parts) != 1
            or candidate.parts[0] in (".", "..")
        ):
            return f"allowlist entry must be one top-level name: {name!r}"
    return None


def check_purity(workspace: Path, allowed: tuple[str, ...] = DEFAULT_ALLOWED) -> dict:
    """Return a verdict dict; verdict == "pure" iff only allowed entries exist.

    The walk is recursive. `unexpected` still names the offending TOP-LEVEL
    entry (once, not once per descendant), because that is the allowlist's unit.
    `seeded` maps each allowed entry that is a directory to everything inside
    it, as sorted POSIX paths relative to the WORKSPACE (so a recorded path can
    be joined back to it verbatim) — an allowed directory is permitted content,
    never unexamined content, and the enumeration is what the run's provenance
    can quote.
    """
    workspace = Path(workspace)
    allowed_error = _validate_allowed(allowed)
    if allowed_error:
        return {"verdict": "error", "reason": allowed_error}
    if not workspace.is_dir() or workspace.is_symlink():
        return {"verdict": "error", "reason": f"workspace not found: {workspace}"}

    try:
        workspace_real = workspace.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        return {
            "verdict": "error",
            "reason": f"could not resolve workspace {workspace}: {exc}",
        }

    seeded: dict[str, list[str]] = {}
    unexpected: set[str] = set()
    missing: list[str] = []
    unsafe: set[str] = set()
    invalid: set[str] = set()

    # Validate every allowlisted top-level entry before walking it.  In
    # particular, start.md must be a real regular file rather than a symlink to
    # hidden material, and an allowlisted directory cannot itself redirect the
    # recursive walk through a symlink/junction.
    for name in allowed:
        entry = workspace / name
        try:
            mode = entry.lstat().st_mode
        except (FileNotFoundError, OSError):
            missing.append(name)
            continue
        try:
            resolved = entry.resolve(strict=True)
        except (OSError, RuntimeError):
            unsafe.add(name)
            continue
        if not _is_contained(resolved, workspace_real):
            unsafe.add(name)
        if name == "start.md":
            if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
                invalid.add("start.md:not-regular-non-symlink")
        elif stat.S_ISLNK(mode):
            invalid.add(f"{name}:allowlisted-entry-is-symlink")
        elif stat.S_ISDIR(mode):
            seeded[name] = []
        elif not stat.S_ISREG(mode):
            invalid.add(f"{name}:unsupported-file-type")

    walk_errors: list[str] = []

    def on_walk_error(exc):
        walk_errors.append(str(exc))

    # os.walk is deliberately non-following.  Every discovered link is still
    # recorded and resolved for containment, while a directory link cannot
    # smuggle an unenumerated external subtree into an attested seed.
    for current, dirnames, filenames in os.walk(
        workspace, topdown=True, onerror=on_walk_error, followlinks=False
    ):
        dirnames.sort()
        filenames.sort()
        current_path = Path(current)
        for name in list(dirnames) + filenames:
            entry = current_path / name
            rel = entry.relative_to(workspace)
            top = rel.parts[0]
            if top not in allowed:
                unexpected.add(top)
                if name in dirnames:
                    dirnames.remove(name)
                continue

            # Top-level entries were validated above. Descendants are the
            # recursively carried seed that must be named in the verdict.
            if len(rel.parts) > 1:
                seeded.setdefault(top, []).append(rel.as_posix())

            try:
                mode = entry.lstat().st_mode
                resolved = entry.resolve(strict=True)
            except (OSError, RuntimeError):
                unsafe.add(rel.as_posix())
                if name in dirnames:
                    dirnames.remove(name)
                continue
            if not _is_contained(resolved, workspace_real):
                unsafe.add(rel.as_posix())
                if name in dirnames:
                    dirnames.remove(name)
                continue
            if not (
                stat.S_ISREG(mode)
                or stat.S_ISDIR(mode)
                or stat.S_ISLNK(mode)
            ):
                invalid.add(f"{rel.as_posix()}:unsupported-file-type")

            # Never recurse through a symlink/junction. Internal links are
            # contained and recorded, and their physical target is reached by
            # the ordinary walk; following aliases here permits loops and
            # makes the recorded seed path-dependent.
            is_directory_alias = name in dirnames and (
                stat.S_ISLNK(mode) or resolved != workspace_real / rel
            )
            if is_directory_alias:
                if name in dirnames:
                    dirnames.remove(name)
                if len(rel.parts) == 1:
                    invalid.add(f"{top}:allowlisted-entry-is-symlink")

    if walk_errors:
        return {
            "verdict": "error",
            "reason": (
                f"could not fully enumerate workspace {workspace}: "
                + "; ".join(walk_errors)
            ),
        }

    missing.sort()
    verdict = (
        "pure"
        if not unexpected and not missing and not unsafe and not invalid
        else "impure"
    )
    return {
        "verdict": verdict,
        "workspace": str(workspace),
        "allowed": list(allowed),
        "unexpected": sorted(unexpected),
        "missing": missing,
        "seeded": {k: sorted(v) for k, v in sorted(seeded.items())},
        "unsafe": sorted(unsafe),
        "invalid": sorted(invalid),
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--workspace", required=True)
    p.add_argument(
        "--allow",
        action="append",
        default=None,
        help="allowed entry name (repeatable); default: start.md",
    )
    p.add_argument("--out", default=None, help="optional path to write the JSON verdict")
    args = p.parse_args(argv)

    allowed = tuple(args.allow) if args.allow else DEFAULT_ALLOWED
    result = check_purity(Path(args.workspace), allowed)
    payload = json.dumps(result, indent=2)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0 if result["verdict"] == "pure" else 2


if __name__ == "__main__":
    raise SystemExit(main())
