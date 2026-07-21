"""Orchestrate scored runs: seed -> purity -> build -> trajectory -> score
-> leak-gate -> episode -> index, per (task, mode, rollout) cell.

One command per experiment; every stage is also independently runnable. With
--dry-run, prints the exact commands without executing (used by CI to detect
doc/entry-point drift). Scored runs forbid model fallback by design: the
build stage receives the primary model as both primary and fallback.
"""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from .purity import check_purity

REPO_ROOT = Path(__file__).resolve().parents[2]


def load_config(path: Path) -> dict:
    try:
        import yaml
    except ImportError:
        print("error: pyyaml is required (pip install -e .)", file=sys.stderr)
        raise SystemExit(2)
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def stage_cmd(module: str, *args: str) -> list[str]:
    return [sys.executable, "-m", f"sseval.{module}", *args]


class Runner:
    def __init__(self, cfg: dict, dry_run: bool, config_dir: Path):
        self.cfg = cfg
        self.dry = dry_run
        self.config_dir = config_dir
        self.failures: list[str] = []

    def sh(self, cmd: list[str], label: str, check: bool = True) -> int:
        printable = " ".join(shlex.quote(c) for c in cmd)
        print(f"  [{label}] {printable}")
        if self.dry:
            return 0
        rc = subprocess.run(cmd).returncode
        if rc != 0:
            msg = f"{label} exited {rc}"
            print(f"  !! {msg}", file=sys.stderr)
            if check:
                self.failures.append(msg)
        return rc

    def run_cell(self, task: str, mode: str, rollout: int) -> None:
        cfg = self.cfg
        exp, agent, paths = cfg["experiment"], cfg["agent"], cfg["paths"]
        seed = int(exp.get("seed", 0)) + rollout
        version = str(agent["ss_version"])
        run_root = Path(paths["run_root"]) / version / task / f"rollout-{rollout}" / mode
        workspace = run_root / "workspace"
        ocdata = run_root / "_ocdata"
        finalize = run_root / "finalize"
        print(f"\n== cell task={task} mode={mode} rollout={rollout} seed={seed}")
        print(f"   run_root={run_root}")

        task_dir = REPO_ROOT / "benchmarks" / "nl2repo" / "tasks" / task
        start_md = task_dir / "start.md"
        if not start_md.exists():
            self.failures.append(f"missing task spec: {start_md}")
            return

        if not self.dry:
            workspace.mkdir(parents=True, exist_ok=True)
            ocdata.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(start_md, workspace / "start.md")
            purity = check_purity(workspace)
            if purity["verdict"] != "pure":
                self.failures.append(f"workspace impure before start: {purity}")
                return
            print("  [purity] pure (start.md only)")
        else:
            print(f"  [seed] copy {start_md} -> {workspace}/start.md")
            print("  [purity] python -m sseval.purity --workspace", workspace)

        model = agent["model"]
        build = [
            "bash", str(REPO_ROOT / "scripts" / "ss_build.sh"),
            "--ss-version", version,
            "--task", task,
            "--mode", mode,
            "--workspace", str(workspace),
            "--ocdata", str(ocdata),
            "--config", str(self.config_dir),
            "--model", model,
            "--fallback-model", model,  # fallback forbidden in scored runs
            "--max-attempts", str(agent.get("max_attempts", 3)),
            "--attempt-timeout", str(agent.get("attempt_timeout_s", 1200)),
            "--max-total-seconds", str(agent.get("max_total_s", 3300)),
            "--rollout-index", str(rollout),
            "--seed", str(seed),
            "--strict-exit",
        ]
        if self.sh(build, "build") != 0 and not self.dry:
            print("  build failed; continuing to finalize stages for the record")

        image_template = self.cfg["benchmark"].get(
            "image_template", "ghcr.io/multimodal-art-projection/nl2repobench/{task}:1.0"
        )
        count = (task_dir / "test_case_count.txt").read_text(encoding="utf-8").strip()
        self.sh(stage_cmd("trajectory", "--ocdata", str(ocdata),
                          "--out-dir", str(finalize / "trajectory")), "trajectory")
        self.sh(stage_cmd("score", "--task", task, "--workspace", str(workspace),
                          "--image", image_template.format(task=task),
                          "--count", count,
                          "--commands-json", str(task_dir / "test_commands.json"),
                          "--test-files-json", str(task_dir / "test_files.json"),
                          "--out-dir", str(finalize)),
                "score", check=False)  # score exit 1 = tests failed, still a result
        self.sh(stage_cmd("leak_gate", "--workspace", str(workspace),
                          "--transcript", str(ocdata), "--out-dir", str(finalize)),
                "leak-gate", check=False)
        self.sh(stage_cmd("episode", "--run-root", str(run_root)), "episode")
        self.sh(stage_cmd("index", "--run-root", str(run_root), "--version", version,
                          "--task", task, "--rollout", str(rollout),
                          "--smoke-root", str(Path(paths["run_root"]))), "index")

    def run(self) -> int:
        exp = self.cfg["experiment"]
        bench = self.cfg["benchmark"]
        tasks = bench.get("tasks", "all")
        if tasks == "all":
            tasks = sorted(
                p.name for p in (REPO_ROOT / "benchmarks" / "nl2repo" / "tasks").iterdir()
                if p.is_dir()
            )
        cells = [
            (t, m, r)
            for t in tasks
            for m in exp.get("modes", ["direct", "synspec"])
            for r in range(int(exp.get("rollouts", 5)))
        ]
        print(f"experiment={exp.get('name')} cells={len(cells)} "
              f"(tasks={len(tasks)} x modes={len(exp.get('modes', []))} "
              f"x rollouts={exp.get('rollouts')}) dry_run={self.dry}")
        for t, m, r in cells:
            self.run_cell(t, m, r)
        if self.failures:
            print(f"\n{len(self.failures)} failure(s):", file=sys.stderr)
            for f in self.failures:
                print(f"  - {f}", file=sys.stderr)
            return 1
        return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", required=True, help="experiment yaml (see configs/default.yaml)")
    p.add_argument("--opencode-config-dir", required=True,
                   help="staged opencode config directory (mounted ro into the build container)")
    p.add_argument("--dry-run", action="store_true", help="print commands without executing")
    args = p.parse_args(argv)

    cfg = load_config(Path(args.config))
    for key, sub in (("experiment", "name"), ("agent", "ss_version"), ("agent", "model")):
        if not (cfg.get(key) or {}).get(sub):
            print(f"error: config missing required {key}.{sub}", file=sys.stderr)
            return 2
    if (cfg.get("agent") or {}).get("fallback_model"):
        print("error: agent.fallback_model must be unset for scored runs "
              "(model fallback confounds mode with model)", file=sys.stderr)
        return 2
    return Runner(cfg, args.dry_run, Path(args.opencode_config_dir)).run()


if __name__ == "__main__":
    raise SystemExit(main())
