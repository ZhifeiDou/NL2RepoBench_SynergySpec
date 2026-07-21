"""Workspace purity check — run BEFORE the agent starts.

The old harness's worst leak was seeding the agent workspace with the entire
clean-seed tree, golden tests included. This gate makes workspace content an
asserted precondition instead of a convention: the workspace must contain
exactly the allowed seed entries, nothing else.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

DEFAULT_ALLOWED = ("start.md",)


def check_purity(workspace: Path, allowed: tuple[str, ...] = DEFAULT_ALLOWED) -> dict:
    """Return a verdict dict; verdict == "pure" iff only allowed entries exist."""
    workspace = Path(workspace)
    if not workspace.is_dir():
        return {"verdict": "error", "reason": f"workspace not found: {workspace}"}
    unexpected = sorted(
        e.name for e in workspace.iterdir() if e.name not in allowed
    )
    missing = sorted(a for a in allowed if not (workspace / a).exists())
    verdict = "pure" if not unexpected and not missing else "impure"
    return {
        "verdict": verdict,
        "workspace": str(workspace),
        "allowed": list(allowed),
        "unexpected": unexpected,
        "missing": missing,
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
