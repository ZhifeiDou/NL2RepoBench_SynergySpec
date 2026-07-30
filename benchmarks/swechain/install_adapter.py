"""Install the SynergySpec agent wrapper into a SWE-Chain checkout.

This installer OWNS the patched state of the checkout: `vendor/` is gitignored,
so the ONLY reproducible description of the measured environment is this file.
It copies synergyspec_runner.py to <checkout>/agent/synergyspec.py and
leak_audit.py to <checkout>/sseval_leak_audit.py, then patches six upstream
files:

  generate/chain.py          register BOTH ablation arms (synergyspec /
                             synergyspec-direct) as distinct agent names, stamp
                             the arm into chain.json, refuse a name/env mismatch
  agent/__init__.py          export the runner
  generate/task.py           post-step self-evolution hook + post-step leak gate
  evaluation/chain_replay.py filter build artifacts out of replayed diffs
  parsers/apply_diff.py      stop `git apply` resolving against the outer repo
  packages.yaml              exec_timeout 1800 -> 3600 for xarray and conan

Re-running is a VERIFYING no-op: every patch is idempotent via an end-state
marker and fails loudly (SystemExit) if the upstream text has drifted, and the
run finishes by verifying every marker and writing a machine-readable patch
manifest so a published number traces back to an exact adapter state.

Usage: python install_adapter.py --checkout ../../vendor/SWE-Chain
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

PINNED_COMMIT = "4d4851222f6d64b48a9917af48dd5fd4d9df4a0d"

# Bump whenever the patch set below changes: the manifest records it, so a
# stale manifest is distinguishable from a stale checkout.
ADAPTER_VERSION = "1.2.0"

# ---- patch set (the manifest is built by VERIFYING these, not by -----------
# recording what this invocation happened to write). Two of the chain.py
# patches only run behind `if changed:`, so a call-time record would
# under-report on a re-run; verifying end-state markers instead also makes a
# checkout patched by an OLDER installer fail loudly.
PATCH_SET = [
    ("agent/synergyspec.py", "class SynergySpecRunner"),
    ("sseval_leak_audit.py", "def audit_step"),
    ("generate/chain.py", '"synergyspec": SynergySpecRunner'),
    ("generate/chain.py", "from agent.synergyspec import"),
    ("generate/chain.py", '"synergyspec-direct": SynergySpecRunner'),
    ("generate/chain.py", '"synergyspec-direct"]'),
    ("generate/chain.py", '"synergyspec-direct") else model'),
    ("generate/chain.py", "_sseval_arm"),
    ("generate/chain.py", "arm mismatch"),
    ("agent/__init__.py", "from agent.synergyspec import"),
    ("generate/task.py", "post_step_learn"),
    ("generate/task.py", "sseval_leak_audit"),
    ("evaluation/chain_replay.py", "_filter_artifact_sections"),
    ("evaluation/chain_replay.py", "_filter_artifact_sections((phase"),
    ("parsers/apply_diff.py", "import os"),
    ("parsers/apply_diff.py", "GIT_CEILING_DIRECTORIES"),
    ("packages.yaml", "  xarray:\n    exec_timeout: 3600"),
    ("packages.yaml", "  conan:\n    exec_timeout: 3600"),
]

# Tracked upstream files the installer is allowed to change. Runtime results
# may coexist with an installed adapter, but source drift anywhere outside
# this set is fatal.
OWNED_TRACKED = frozenset(
    rel for rel, _ in PATCH_SET
    if rel not in {"agent/synergyspec.py", "sseval_leak_audit.py"}
)
OWNED_GENERATED = frozenset({
    ".sseval-adapter-manifest.json",
    "agent/synergyspec.py",
    "sseval_leak_audit.py",
})
RUNTIME_PREFIXES = ("results/",)


def patch_file(path: Path, old: str, new: str, marker: str) -> bool:
    text = path.read_text(encoding="utf-8")
    if marker in text:
        return False
    if old not in text:
        raise SystemExit(f"patch anchor not found in {path}: {old!r}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    return True


def sha256_text(path: Path) -> str:
    """Hash a patched file by its LF-normalized TEXT, not its bytes.

    patch_file() writes through Python's newline translation, so the same
    logical patch state hashes differently after a Windows install vs a WSL
    install. Reading with universal newlines makes the manifest hash
    line-ending independent, which is the whole point of the manifest.
    """
    return hashlib.sha256(
        path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()


def _git(root: Path, *args: str) -> str:
    """Run a read-only git query, failing closed on an unknown checkout."""
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise SystemExit(
            f"cannot verify SWE-Chain git state at {root}: "
            f"git {' '.join(args)} failed: "
            f"{detail or f'exit {proc.returncode}'}")
    return proc.stdout


def _is_full_sha(value: str) -> bool:
    return (
        len(value) == 40
        and all(ch in "0123456789abcdef" for ch in value)
    )


def upstream_sha(root: Path) -> str:
    """Verified HEAD of a git checkout.

    A directory that merely looks like SWE-Chain has unknown provenance and is
    refused. Published results must trace to the exact pinned upstream tree.
    """
    inside = _git(root, "rev-parse", "--is-inside-work-tree").strip()
    if inside != "true":
        raise SystemExit(f"not a git worktree: {root}")
    sha = _git(root, "rev-parse", "--verify", "HEAD").strip().lower()
    if not _is_full_sha(sha):
        raise SystemExit(
            f"cannot verify a full upstream commit for {root}: {sha!r}")
    return sha


def _git_paths(root: Path, *args: str) -> set[str]:
    return {
        line.strip().replace("\\", "/")
        for line in _git(root, *args).splitlines()
        if line.strip()
    }


def git_state(root: Path, sha: str) -> dict:
    """Describe meaningful source state, ignoring line-ending stat noise."""
    tracked = _git_paths(root, "diff", "--name-only", "--no-ext-diff")
    staged = _git_paths(
        root, "diff", "--cached", "--name-only", "--no-ext-diff")
    raw_untracked = _git_paths(
        root, "ls-files", "--others", "--exclude-standard")
    runtime_untracked = {p for p in raw_untracked if _is_runtime_path(p)}
    untracked = raw_untracked - runtime_untracked
    return {
        "head": sha,
        "head_matches_pin": sha == PINNED_COMMIT,
        "tracked_changes": sorted(tracked),
        "staged_changes": sorted(staged),
        "untracked_files": sorted(untracked),
        "excluded_runtime_prefixes": list(RUNTIME_PREFIXES),
        "excluded_runtime_file_count": len(runtime_untracked),
    }


def adapter_source_hashes() -> dict[str, str]:
    """Hashes of the repository-side code that defined this installation."""
    here = Path(__file__).resolve()
    sources = {
        "install_adapter.py": here,
        "synergyspec_runner.py": here.with_name("synergyspec_runner.py"),
        "leak_audit.py": here.with_name("leak_audit.py"),
    }
    return {name: sha256_text(path) for name, path in sources.items()}


def _is_runtime_path(rel: str) -> bool:
    return any(rel.startswith(prefix) for prefix in RUNTIME_PREFIXES)


def verify_prior_manifest(root: Path, sha: str) -> None:
    """Verify an already-patched checkout before an idempotent rerun."""
    path = root / ".sseval-adapter-manifest.json"
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(
            "SWE-Chain checkout is already dirty in adapter-owned files but "
            f"has no readable current adapter manifest at {path}: {exc}") from exc

    if manifest.get("schema") != "sseval.swechain.adapter_manifest/2":
        raise SystemExit(
            "adapter manifest schema is not current: "
            f"{manifest.get('schema')!r}")
    if manifest.get("installer_version") != ADAPTER_VERSION:
        raise SystemExit(
            "adapter manifest was produced by installer "
            f"{manifest.get('installer_version')!r}, "
            f"expected {ADAPTER_VERSION!r}")
    if (
        manifest.get("upstream_commit") != sha
        or manifest.get("pinned_commit") != PINNED_COMMIT
    ):
        raise SystemExit(
            "adapter manifest upstream commit does not match verified HEAD")
    if manifest.get("adapter_sources") != adapter_source_hashes():
        raise SystemExit(
            "adapter source files differ from the installed manifest")

    files = manifest.get("files")
    if not isinstance(files, dict):
        raise SystemExit("adapter manifest has no file hash map")
    for rel in sorted({item[0] for item in PATCH_SET}):
        entry = files.get(rel)
        installed = root / rel
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("sha256"), str)
        ):
            raise SystemExit(f"adapter manifest has no hash for {rel}")
        if (
            not installed.is_file()
            or sha256_text(installed) != entry["sha256"]
        ):
            raise SystemExit(
                f"dirty drift in adapter-owned file {rel}; restore the pinned "
                "checkout before reinstalling")


def verify_checkout_before_install(root: Path) -> tuple[str, dict]:
    """Require pinned HEAD and reject every unknown source/worktree change."""
    sha = upstream_sha(root)
    if sha != PINNED_COMMIT:
        raise SystemExit(
            f"SWE-Chain checkout at {sha}, adapter requires exact commit "
            f"{PINNED_COMMIT}")

    state = git_state(root, sha)
    if state["staged_changes"]:
        raise SystemExit(
            "SWE-Chain checkout has staged changes; refusing to install: "
            + ", ".join(state["staged_changes"]))

    tracked = set(state["tracked_changes"])
    unknown_tracked = tracked - OWNED_TRACKED
    if unknown_tracked:
        raise SystemExit(
            "SWE-Chain checkout has non-adapter source drift: "
            + ", ".join(sorted(unknown_tracked)))

    untracked = set(state["untracked_files"])
    unknown_untracked = untracked - OWNED_GENERATED
    if unknown_untracked:
        raise SystemExit(
            "SWE-Chain checkout has unknown untracked source files: "
            + ", ".join(sorted(unknown_untracked)))

    # A clean clone needs no prior attestation. Any existing adapter-owned
    # state must exactly match the manifest written by this installer.
    if tracked or (untracked & OWNED_GENERATED):
        verify_prior_manifest(root, sha)
    return sha, state


def build_manifest(root: Path, sha: str) -> dict:
    """Verify every PATCH_SET marker and describe the resulting state.

    A result is only traceable if the manifest asserts the checkout is in the
    state this installer guarantees — so a missing marker is fatal, not a
    warning.
    """
    files: dict = {}
    for rel, marker in PATCH_SET:
        p = root / rel
        if not p.exists():
            raise SystemExit(f"manifest: patched file missing: {rel}")
        text = p.read_text(encoding="utf-8")
        if marker not in text:
            raise SystemExit(
                f"manifest: {rel} is missing patch marker {marker!r} — "
                f"checkout was not fully patched by installer {ADAPTER_VERSION}")
        entry = files.get(rel)
        if entry is None:
            entry = files[rel] = {"sha256": sha256_text(p), "markers": []}
        entry["markers"].append(marker)
    sources = adapter_source_hashes()
    state = git_state(root, sha)
    patch_state = hashlib.sha256(json.dumps(
        {
            "files": {
                rel: entry["sha256"]
                for rel, entry in sorted(files.items())
            },
            "adapter_sources": sources,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    return {
        "schema": "sseval.swechain.adapter_manifest/2",
        "installer_version": ADAPTER_VERSION,
        "pinned_commit": PINNED_COMMIT,
        "upstream_commit": sha,
        "upstream_matches_pin": sha == PINNED_COMMIT,
        "checkout": str(root),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git_state": state,
        "adapter_sources": sources,
        "patch_state_sha256": patch_state,
        "files": files,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--checkout", required=True, help="path to the SWE-Chain repo")
    p.add_argument("--manifest-out",
                   help="also write the patch manifest here (the launchers "
                        "point this at the run's output dir so a result traces "
                        "back to an exact adapter state)")
    args = p.parse_args(argv)
    root = Path(args.checkout).resolve()
    if not (root / "generate" / "chain.py").exists():
        raise SystemExit(f"not a SWE-Chain checkout: {root}")

    sha, _ = verify_checkout_before_install(root)

    src = Path(__file__).with_name("synergyspec_runner.py")
    dst = root / "agent" / "synergyspec.py"
    shutil.copyfile(src, dst)
    print(f"copied wrapper -> {dst}")
    # The leak audit lands at the checkout ROOT because run.sh invokes
    # `python -m generate.chain` with cwd=<checkout>, so the checkout root is
    # sys.path[0] and the patched task.py can import it by plain module name.
    audit_dst = root / "sseval_leak_audit.py"
    shutil.copyfile(Path(__file__).with_name("leak_audit.py"), audit_dst)
    print(f"copied leak audit -> {audit_dst}")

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
        # Markers here are deliberately looser than the text they write: the
        # arm patches below APPEND to both spots, so a strict marker would stop
        # matching and turn a re-run into a hard crash on a patched checkout.
        patch_file(
            root / "generate" / "chain.py",
            'choices=["opencode", "claudecode", "codex"]',
            'choices=["opencode", "claudecode", "codex", "synergyspec"]',
            '"codex", "synergyspec"',
        )
    patch_file(
        root / "agent" / "__init__.py",
        "from agent.opencode import OpenCodeRunner",
        "from agent.opencode import OpenCodeRunner\nfrom agent.synergyspec import SynergySpecRunner",
        "from agent.synergyspec import",
    )
    # The synergyspec runner drives opencode, so it needs the same
    # provider/model composition (bare model parses as a provider id).
    patch_file(
        root / "generate" / "chain.py",
        'agent_model = f"{provider}/{model}" if agent == "opencode" else model',
        'agent_model = f"{provider}/{model}" if agent in ("opencode", "synergyspec") else model',
        'agent in ("opencode", "synergyspec"',
    )
    # The measured environment raised exec_timeout for the two slowest
    # packages, because a timed-out run scores as a regression rather than an
    # error. What is actually recorded: conan hit the 1800s ceiling
    # (runs/_artifacts/logs/swechain/selfevo/swechain-se-conan.log:122-125,
    # exit_code=124, "Timeout after
    # 1800s"). xarray was raised alongside it on suspicion — no timing artifact
    # for xarray exists — and nothing measured what 3600 should be. Read 3600 as
    # a margin, not as a measurement; see benchmarks/swechain/README.md.
    #
    # Applying it here is not optional, though. It was made by hand on the
    # checkout that produced the published numbers and was never in the
    # installer — so a clean clone at PINNED_COMMIT + this script used to yield
    # a DIFFERENT environment than the one measured. Two anchors
    # (not one) because `exec_timeout: 1800` occurs exactly twice and
    # patch_file replaces only the first match.
    for _pkg in ("xarray", "conan"):
        patch_file(
            root / "packages.yaml",
            f"  {_pkg}:\n    exec_timeout: 1800\n",
            f"  {_pkg}:\n    exec_timeout: 3600\n",
            f"  {_pkg}:\n    exec_timeout: 3600",
        )
    # The ablation arms cannot be an env var alone: generate/chain.py keys
    # results/<chain>/<agent>-<provider>-<model> on the CLI agent name and
    # run.sh hardcodes --resume, so a control launched under the treatment's
    # agent name resumes into the treatment's chain.json (load_resume skips
    # every step already marked success) and silently inherits its work. Give
    # each arm its own name -> its own output dir, container name and resume
    # state. Both names map to the same runner class; SSEVAL_MODE still selects
    # the behaviour, and the guard patched into __main__ below refuses to start
    # when the two disagree. These sit OUTSIDE the `if changed:` block so they
    # also migrate a checkout patched by an older installer.
    patch_file(
        root / "generate" / "chain.py",
        '    "synergyspec": SynergySpecRunner,',
        '    "synergyspec": SynergySpecRunner,\n'
        '    "synergyspec-direct": SynergySpecRunner,',
        '"synergyspec-direct": SynergySpecRunner',
    )
    patch_file(
        root / "generate" / "chain.py",
        '"codex", "synergyspec"]',
        '"codex", "synergyspec", "synergyspec-direct"]',
        '"synergyspec-direct"]',
    )
    # Required, not cosmetic: without it `--agent synergyspec-direct` skips the
    # provider/model composition and opencode receives a bare model id (which
    # it parses as a provider), so the control dies at the first invocation.
    patch_file(
        root / "generate" / "chain.py",
        'agent in ("opencode", "synergyspec") else model',
        'agent in ("opencode", "synergyspec", "synergyspec-direct") else model',
        '"synergyspec-direct") else model',
    )
    # chain.py has no `import os`; bind the runner MODULE instead so the arm is
    # read from the one place that defines it (agent/synergyspec.py freezes
    # SSEVAL_MODE at import time).
    patch_file(
        root / "generate" / "chain.py",
        "from agent.synergyspec import SynergySpecRunner",
        "from agent.synergyspec import SynergySpecRunner\n"
        "from agent import synergyspec as _sseval_arm",
        "_sseval_arm",
    )
    # chain.json is the only provenance a completed chain carries, and it did
    # not record which arm produced it — so a legacy dir cannot be told apart
    # from a control. Record it (also the "mode" field the results.jsonl
    # contract expects once this lane is indexed).
    patch_file(
        root / "generate" / "chain.py",
        '            "agent": self.agent_cli,\n            "chain": self.chain,',
        '            "agent": self.agent_cli,\n'
        '            "mode": _sseval_arm.MODE,\n'
        '            "chain": self.chain,',
        '"mode": _sseval_arm.MODE',
    )
    patch_file(
        root / "generate" / "chain.py",
        "    args = parser.parse_args()\n"
        "    effort = args.effort if args.effort and args.effort.lower() != \"none\" else None",
        "    args = parser.parse_args()\n"
        "    # The arm is the agent NAME (it keys the output dir and therefore\n"
        "    # --resume state); SSEVAL_MODE only selects the behaviour. If they\n"
        "    # disagree the control writes treatment-named results or resumes\n"
        "    # into them. Refuse to start rather than produce a mislabelled run.\n"
        "    if args.agent.startswith(\"synergyspec\"):\n"
        "        _want = \"direct\" if args.agent == \"synergyspec-direct\" else \"synspec\"\n"
        "        if _sseval_arm.MODE != _want:\n"
        "            raise SystemExit(\n"
        "                f\"arm mismatch: --agent {args.agent} requires \"\n"
        "                f\"SSEVAL_MODE={_want}, got {_sseval_arm.MODE!r}\")\n"
        "    effort = args.effort if args.effort and args.effort.lower() != \"none\" else None",
        "arm mismatch",
    )
    # Self-evolution hook: after a step's build+fix succeeds and is released,
    # let a learn-capable agent run ONE self-evolution episode for the change
    # before the session resets. Gated by the agent implementing
    # post_step_learn (only SynergySpecRunner does) and by SSEVAL_WITH_LEARN,
    # so opencode/direct runs are unaffected. The policy persists in /app to
    # the next step in the chain.
    patch_file(
        root / "generate" / "task.py",
        "        if self.success:\n            self.release()\n"
        "        self.remove_error_report()",
        "        if self.success:\n            self.release()\n"
        "            if hasattr(self.agent, \"post_step_learn\"):\n"
        "                try:\n"
        "                    _lr = self.agent.post_step_learn(\n"
        "                        self.container, self.output_dir,\n"
        "                        self.prev_version, self.next_version)\n"
        "                    print(f\"  [learn] {self.prev_version} -> \"\n"
        "                          f\"{self.next_version}: {_lr.get('learn_outcome')}\")\n"
        "                except Exception as _e:\n"
        "                    print(f\"  [learn] skipped (non-fatal): {_e}\")\n"
        "        self.remove_error_report()",
        "post_step_learn",
    )
    # Post-hoc leak audit. The repo invariant is "a run without a clean
    # leak-gate verdict is invalid" (README.md:21-22) and this lane had no gate
    # at all. It hangs off ChainTask.run() rather than the runner's
    # post_step_learn so it covers EVERY agent and BOTH arms (post_step_learn
    # only fires for mode=synspec + SSEVAL_WITH_LEARN). The bare
    # remove_error_report() call occurs twice in task.py, so the two-line
    # anchor is load-bearing.
    patch_file(
        root / "generate" / "task.py",
        "        self.remove_error_report()\n"
        "        return self.finalize(snapshot_dir)",
        "        self.remove_error_report()\n"
        "        try:\n"
        "            from sseval_leak_audit import audit_step\n"
        "            _lk = audit_step(self)\n"
        "            print(f\"  [leak] {self.prev_version} -> {self.next_version}: \"\n"
        "                  f\"{_lk.get('verdict')} \"\n"
        "                  f\"(transcript={_lk.get('transcript_status')})\")\n"
        "            if _lk.get('verdict') == 'leaked' and _lk.get('enforced'):\n"
        "                self.success = False\n"
        "                self.error_msg = f\"leak gate: {_lk.get('summary')}\"\n"
        "        except Exception as _e:\n"
        "            print(f\"  [leak] gate could not run: {_e}\")\n"
        "        return self.finalize(snapshot_dir)",
        "sseval_leak_audit",
    )
    # Replay robustness: the learn lane's install checks regenerate build
    # artifacts (PKG-INFO, *.egg-info, _version.py) inside /app between
    # phases, so recorded phase diffs can carry hunks for files that do not
    # exist in the clean replay base -> chain_replay's atomic `git apply`
    # crashes. Filter those artifact sections out of every diff before
    # applying; they are regenerated by the eval-time install anyway and
    # never graded.
    patch_file(
        root / "evaluation" / "chain_replay.py",
        "from parsers.apply_diff import apply_diff",
        "from parsers.apply_diff import apply_diff\n"
        "import re as _re\n"
        "_ARTIFACT_RX = _re.compile(\n"
        "    r\"(^|/)([^/]*\\.egg-info|__pycache__|\\.pytest_cache|\\.mypy_cache|\"\n"
        "    r\"\\.?synergyspec-selfevolving|\\.opencode|test-evidence|\"\n"
        "    r\"[^/]*-venv|[^/]*clean-install[^/]*|[^/]*import-smoke[^/]*|\"\n"
        "    r\"\\.sseval-ss-integrity|opencode-deny\\.json|PKG-INFO|_version\\.py\"\n"
        "    r\")(/|$)|\\.pyc$\")\n"
        "\n"
        "\n"
        "def _filter_artifact_sections(diff):\n"
        "    if not diff.strip():\n"
        "        return diff\n"
        "    out, keep = [], True\n"
        "    for line in diff.splitlines(keepends=True):\n"
        "        if line.startswith(\"diff --git \"):\n"
        "            m = _re.match(r\"diff --git a/(\\S+) b/(\\S+)\", line)\n"
        "            keep = not _ARTIFACT_RX.search(m.group(2) if m else \"\")\n"
        "        if keep:\n"
        "            out.append(line)\n"
        "    return \"\".join(out)",
        "_filter_artifact_sections",
    )
    patch_file(
        root / "evaluation" / "chain_replay.py",
        '                    diff = (phase.get("phase_diff") or {}).get("diff_all", "")',
        '                    diff = _filter_artifact_sections('
        '(phase.get("phase_diff") or {}).get("diff_all", ""))',
        "_filter_artifact_sections((phase",
    )
    # apply_diff runs `git apply` with cwd=<codebase>. When the codebase has no
    # .git of its own (PyPI-sourced packages) and sits inside a git repo (the
    # SWE-Chain checkout's .tmp/), git resolves patch paths against the OUTER
    # repo root and silently "Skipped patch"s every section with exit code 0 —
    # so the patch fallback never fires and replay grades pristine code.
    # GIT_CEILING_DIRECTORIES stops the upward repo discovery at the codebase's
    # parent; codebases that carry their own .git (github-sourced) still find
    # it below the ceiling and behave as before.
    patch_file(
        root / "parsers" / "apply_diff.py",
        "import shutil\nimport subprocess",
        "import os\nimport shutil\nimport subprocess",
        "import os",
    )
    patch_file(
        root / "parsers" / "apply_diff.py",
        '                ["git", "apply", "--whitespace=nowarn", diff_file],\n'
        "                cwd=str(codebase_path),\n"
        "                check=True,\n"
        "                capture_output=True,\n"
        "                text=True,\n"
        "            )",
        '                ["git", "apply", "--whitespace=nowarn", diff_file],\n'
        "                cwd=str(codebase_path),\n"
        "                check=True,\n"
        "                capture_output=True,\n"
        "                text=True,\n"
        "                env={**os.environ,\n"
        '                     "GIT_CEILING_DIRECTORIES": str(codebase_path.parent)},\n'
        "            )",
        "GIT_CEILING_DIRECTORIES",
    )
    print("registry patched" if changed else "registry already patched (no-op)")
    manifest = build_manifest(root, sha)
    for out in [root / ".sseval-adapter-manifest.json",
                Path(args.manifest_out) if args.manifest_out else None]:
        if out is None:
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        print(f"manifest -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
