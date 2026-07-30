"""The SWE-Chain installer owns the patched state of a gitignored checkout.

vendor/ is not in git, so these tests are the only thing that can catch "the
installer no longer reproduces the environment that was measured". They build a
minimal fake checkout carrying just the patch anchors — no docker, no network,
no vendor tree required.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "benchmarks" / "swechain"))

import install_adapter  # noqa: E402

# ---- a minimal checkout carrying exactly the anchors the installer needs ----
CHAIN_PY = '''\
from agent.opencode import OpenCodeRunner

AGENT_CLASSES = {
    "opencode": OpenCodeRunner,
    "claudecode": ClaudeCodeRunner,
}


class ChainRunner:
    def __init__(self, agent, provider, model):
        agent_model = f"{provider}/{model}" if agent == "opencode" else model

    def save_step(self):
        output = {
            "agent": self.agent_cli,
            "chain": self.chain,
        }


if __name__ == "__main__":
    parser.add_argument("--agent", required=True, choices=["opencode", "claudecode", "codex"], help="Agent CLI")
    args = parser.parse_args()
    effort = args.effort if args.effort and args.effort.lower() != "none" else None
'''

TASK_PY = '''\
class ChainTask:
    def run(self):
        if self.success:
            self.release()
        self.remove_error_report()
        return self.finalize(snapshot_dir)
'''

CHAIN_REPLAY_PY = '''\
from parsers.apply_diff import apply_diff


def replay(chain):
    for phase in chain:
                    diff = (phase.get("phase_diff") or {}).get("diff_all", "")
'''

APPLY_DIFF_PY = '''\
import shutil
import subprocess


def apply_diff(codebase_path, diff_file):
    subprocess.run(
                ["git", "apply", "--whitespace=nowarn", diff_file],
                cwd=str(codebase_path),
                check=True,
                capture_output=True,
                text=True,
            )
'''

# urllib3 also sits at 1800: the patch must be package-scoped, not a blanket
# "every 1800 becomes 3600".
PACKAGES_YAML = '''\
defaults:
  exec_timeout: 1200

packages:
  urllib3:
    exec_timeout: 1800
    testing_folder: test

  xarray:
    exec_timeout: 1800
    testing_folder: xarray/tests

  conan:
    exec_timeout: 1800
    testing_folder: test
'''

AGENT_INIT_PY = "from agent.opencode import OpenCodeRunner\n"


def _fake_checkout(root):
    """Write the smallest tree install_adapter.main() will accept."""
    (root / "generate").mkdir(parents=True)
    (root / "agent").mkdir()
    (root / "evaluation").mkdir()
    (root / "parsers").mkdir()
    (root / "generate" / "chain.py").write_text(CHAIN_PY, encoding="utf-8")
    (root / "generate" / "task.py").write_text(TASK_PY, encoding="utf-8")
    (root / "evaluation" / "chain_replay.py").write_text(CHAIN_REPLAY_PY, encoding="utf-8")
    (root / "parsers" / "apply_diff.py").write_text(APPLY_DIFF_PY, encoding="utf-8")
    (root / "packages.yaml").write_text(PACKAGES_YAML, encoding="utf-8")
    (root / "agent" / "__init__.py").write_text(AGENT_INIT_PY, encoding="utf-8")
    (root / "README.md").write_text("fake pinned SWE-Chain\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "sseval tests",
        "GIT_AUTHOR_EMAIL": "sseval@example.invalid",
        "GIT_COMMITTER_NAME": "sseval tests",
        "GIT_COMMITTER_EMAIL": "sseval@example.invalid",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+00:00",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+00:00",
    }
    subprocess.run(
        ["git", "-C", str(root), "commit", "-q", "-m", "pinned fixture"],
        check=True,
        env=env,
    )
    sha = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    # All fake roots have the same deterministic base tree/commit. Production
    # still uses the module's real pinned SHA.
    install_adapter.PINNED_COMMIT = sha
    return root


def _apply_old_installer(root):
    """Reproduce the state installer 1.0.0 left behind (no arm split, no leak
    hook, and packages.yaml still at the upstream 1800)."""
    p = root / "generate" / "chain.py"
    t = p.read_text(encoding="utf-8")
    t = t.replace('    "opencode": OpenCodeRunner,',
                  '    "opencode": OpenCodeRunner,\n    "synergyspec": SynergySpecRunner,', 1)
    t = t.replace("from agent.opencode import OpenCodeRunner",
                  "from agent.opencode import OpenCodeRunner\n"
                  "from agent.synergyspec import SynergySpecRunner", 1)
    t = t.replace('choices=["opencode", "claudecode", "codex"]',
                  'choices=["opencode", "claudecode", "codex", "synergyspec"]', 1)
    t = t.replace('agent_model = f"{provider}/{model}" if agent == "opencode" else model',
                  'agent_model = f"{provider}/{model}" if agent in ("opencode", "synergyspec") else model', 1)
    p.write_text(t, encoding="utf-8")
    p = root / "agent" / "__init__.py"
    p.write_text(p.read_text(encoding="utf-8").replace(
        "from agent.opencode import OpenCodeRunner",
        "from agent.opencode import OpenCodeRunner\n"
        "from agent.synergyspec import SynergySpecRunner", 1), encoding="utf-8")
    return root


PATCHED_FILES = [
    "generate/chain.py", "generate/task.py", "evaluation/chain_replay.py",
    "parsers/apply_diff.py", "packages.yaml", "agent/__init__.py",
]


def _snapshot(root):
    return {rel: (root / rel).read_text(encoding="utf-8") for rel in PATCHED_FILES}


def test_patch_set_markers_match_installer(tmp_path):
    """PATCH_SET is a second source of truth beside the patch_file calls; a
    patch added without a manifest entry would silently under-report."""
    root = _fake_checkout(tmp_path / "checkout")
    assert install_adapter.main(["--checkout", str(root)]) == 0
    for rel, marker in install_adapter.PATCH_SET:
        assert marker in (root / rel).read_text(encoding="utf-8"), (rel, marker)


def test_install_is_idempotent_and_old_unattested_state_is_refused(tmp_path):
    """A manifested current install is a no-op; unknown legacy dirt is not."""
    fresh = _fake_checkout(tmp_path / "fresh")
    legacy = _apply_old_installer(_fake_checkout(tmp_path / "legacy"))
    assert install_adapter.main(["--checkout", str(fresh)]) == 0
    before = _snapshot(fresh)
    assert install_adapter.main(["--checkout", str(fresh)]) == 0
    assert _snapshot(fresh) == before
    with pytest.raises(SystemExit, match="manifest"):
        install_adapter.main(["--checkout", str(legacy)])


def test_packages_yaml_exec_timeout(tmp_path):
    """The sixth edit: only xarray and conan move, and drift fails loudly."""
    root = _fake_checkout(tmp_path / "checkout")
    install_adapter.main(["--checkout", str(root)])
    text = (root / "packages.yaml").read_text(encoding="utf-8")
    assert "  xarray:\n    exec_timeout: 3600" in text
    assert "  conan:\n    exec_timeout: 3600" in text
    assert "  urllib3:\n    exec_timeout: 1800" in text
    # re-running must not touch it again
    install_adapter.main(["--checkout", str(root)])
    assert (root / "packages.yaml").read_text(encoding="utf-8") == text

    drifted = _fake_checkout(tmp_path / "drifted")
    (drifted / "packages.yaml").write_text(
        PACKAGES_YAML.replace("  xarray:\n    exec_timeout: 1800",
                              "  xarray:\n    exec_timeout: 2400"), encoding="utf-8")
    with pytest.raises(SystemExit):
        install_adapter.main(["--checkout", str(drifted)])


def test_manifest_shape_and_normalized_hash(tmp_path):
    root = _fake_checkout(tmp_path / "checkout")
    out = tmp_path / "run" / "adapter_manifest.json"
    install_adapter.main(["--checkout", str(root), "--manifest-out", str(out)])
    manifest = json.loads(out.read_text(encoding="utf-8"))
    assert manifest["schema"] == "sseval.swechain.adapter_manifest/2"
    assert manifest["installer_version"] == install_adapter.ADAPTER_VERSION
    assert manifest["pinned_commit"] == install_adapter.PINNED_COMMIT
    assert "upstream_commit" in manifest and "upstream_matches_pin" in manifest
    assert set(manifest["files"]) == {rel for rel, _ in install_adapter.PATCH_SET}
    assert set(manifest["adapter_sources"]) == {
        "install_adapter.py", "synergyspec_runner.py", "leak_audit.py"}
    assert len(manifest["patch_state_sha256"]) == 64
    assert manifest["git_state"]["head_matches_pin"] is True
    for entry in manifest["files"].values():
        assert len(entry["sha256"]) == 64 and entry["markers"]
    # the default location is written too, so a checkout always describes itself
    assert (root / ".sseval-adapter-manifest.json").is_file()

    # line endings must not change the hash: a Windows install and a WSL
    # install of the same patch state have to be comparable.
    lf = tmp_path / "lf.txt"
    crlf = tmp_path / "crlf.txt"
    lf.write_bytes(b"alpha\nbeta\n")
    crlf.write_bytes(b"alpha\r\nbeta\r\n")
    assert install_adapter.sha256_text(lf) == install_adapter.sha256_text(crlf)

    # a marker removed by hand means the checkout is no longer the one this
    # installer guarantees — that must be fatal, not a warning.
    (root / "packages.yaml").write_text(
        (root / "packages.yaml").read_text(encoding="utf-8").replace(
            "  conan:\n    exec_timeout: 3600", "  conan:\n    exec_timeout: 900"),
        encoding="utf-8")
    with pytest.raises(SystemExit):
        install_adapter.build_manifest(root, install_adapter.upstream_sha(root))


def test_installer_rejects_unknown_or_wrong_git_provenance(tmp_path):
    nongit = tmp_path / "nongit"
    (nongit / "generate").mkdir(parents=True)
    (nongit / "generate" / "chain.py").write_text(
        CHAIN_PY, encoding="utf-8")
    with pytest.raises(SystemExit, match="git state"):
        install_adapter.main(["--checkout", str(nongit)])

    wrong = _fake_checkout(tmp_path / "wrong")
    install_adapter.PINNED_COMMIT = "0" * 40
    with pytest.raises(SystemExit, match="requires exact commit"):
        install_adapter.main(["--checkout", str(wrong)])


def test_installer_rejects_dirty_drift_but_allows_manifested_state(tmp_path):
    root = _fake_checkout(tmp_path / "checkout")
    install_adapter.main(["--checkout", str(root)])
    # A current, manifested adapter state is the only dirty source state that
    # may be re-run.
    assert install_adapter.main(["--checkout", str(root)]) == 0

    path = root / "packages.yaml"
    path.write_text(
        path.read_text(encoding="utf-8") + "\n# marker-preserving drift\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="dirty drift"):
        install_adapter.main(["--checkout", str(root)])


def test_installer_rejects_non_adapter_source_changes(tmp_path):
    tracked = _fake_checkout(tmp_path / "tracked")
    (tracked / "README.md").write_text("operator edit\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="non-adapter source drift"):
        install_adapter.main(["--checkout", str(tracked)])

    untracked = _fake_checkout(tmp_path / "untracked")
    (untracked / "mystery.py").write_text("print('drift')\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="unknown untracked source"):
        install_adapter.main(["--checkout", str(untracked)])


def test_arm_names_are_distinct_output_dirs(tmp_path):
    """Defect 2, asserted without docker: the two arms must be distinct agent
    NAMES, because the name is what keys the output dir and --resume state."""
    root = _fake_checkout(tmp_path / "checkout")
    install_adapter.main(["--checkout", str(root)])
    chain_py = (root / "generate" / "chain.py").read_text(encoding="utf-8")
    assert '"synergyspec": SynergySpecRunner' in chain_py
    assert '"synergyspec-direct": SynergySpecRunner' in chain_py
    assert 'choices=["opencode", "claudecode", "codex", "synergyspec", "synergyspec-direct"]' in chain_py
    # without this the control gets a bare model id (parsed as a provider)
    assert 'agent in ("opencode", "synergyspec", "synergyspec-direct") else model' in chain_py
    # the arm is stamped into chain.json and a name/env mismatch is refused
    assert '"mode": _sseval_arm.MODE' in chain_py
    assert "arm mismatch" in chain_py

    def outdir(agent):
        return f"results/conan_2.23.0_to_2.28.1/{agent}-openai-gpt-5.4-mini"

    assert outdir("synergyspec") != outdir("synergyspec-direct")


def test_runner_verifies_the_installed_overlay_version():
    text = (
        REPO / "benchmarks" / "swechain" / "synergyspec_runner.py"
    ).read_text(encoding="utf-8")
    assert "synergyspec-selfevolving/package.json" in text
    assert "${installed%%+*}" in text
    assert "${declared%%+*}" in text
    assert "installed SynergySpec" in text
    assert "declared $declared" in text
    # Integrity/provenance collection must not be allowed to fail silently.
    integrity_lines = [
        line for line in text.splitlines()
        if "sseval-ss-integrity" in line or "dist.integrity" in line
    ]
    assert integrity_lines
    assert not any("|| true" in line for line in integrity_lines)
