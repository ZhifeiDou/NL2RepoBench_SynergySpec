"""Install the SynergySpec agent wrapper into a SWE-Chain checkout.

Idempotent: copies synergyspec_runner.py to <checkout>/agent/synergyspec.py and
registers "synergyspec" in generate/chain.py (AGENT_CLASSES + --agent choices)
and agent/__init__.py. Re-running is a no-op.

Usage: python install_adapter.py --checkout ../../vendor/SWE-Chain
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

PINNED_COMMIT = "4d4851222f6d64b48a9917af48dd5fd4d9df4a0d"


def patch_file(path: Path, old: str, new: str, marker: str) -> bool:
    text = path.read_text(encoding="utf-8")
    if marker in text:
        return False
    if old not in text:
        raise SystemExit(f"patch anchor not found in {path}: {old!r}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--checkout", required=True, help="path to the SWE-Chain repo")
    args = p.parse_args(argv)
    root = Path(args.checkout).resolve()
    if not (root / "generate" / "chain.py").exists():
        raise SystemExit(f"not a SWE-Chain checkout: {root}")

    head = (root / ".git").exists() and (root / ".git" / "HEAD").exists()
    if head:
        import subprocess
        sha = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True,
        ).stdout.strip()
        if sha and sha != PINNED_COMMIT:
            print(f"WARNING: checkout at {sha[:12]}, adapter written against "
                  f"{PINNED_COMMIT[:12]} — re-verify patch anchors", file=sys.stderr)

    src = Path(__file__).with_name("synergyspec_runner.py")
    dst = root / "agent" / "synergyspec.py"
    shutil.copyfile(src, dst)
    print(f"copied wrapper -> {dst}")

    changed = patch_file(
        root / "generate" / "chain.py",
        '    "opencode": OpenCodeRunner,',
        '    "opencode": OpenCodeRunner,\n    "synergyspec": SynergySpecRunner,',
        '"synergyspec": SynergySpecRunner',
    )
    if changed:
        patch_file(
            root / "generate" / "chain.py",
            "from agent.opencode import OpenCodeRunner",
            "from agent.opencode import OpenCodeRunner\nfrom agent.synergyspec import SynergySpecRunner",
            "from agent.synergyspec import",
        )
        patch_file(
            root / "generate" / "chain.py",
            'choices=["opencode", "claudecode", "codex"]',
            'choices=["opencode", "claudecode", "codex", "synergyspec"]',
            '"synergyspec"]',
        )
    patch_file(
        root / "agent" / "__init__.py",
        "from agent.opencode import OpenCodeRunner",
        "from agent.opencode import OpenCodeRunner\nfrom agent.synergyspec import SynergySpecRunner",
        "from agent.synergyspec import",
    )
    print("registry patched" if changed else "registry already patched (no-op)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
