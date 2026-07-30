"""Orchestrate scored runs: seed -> purity -> build -> trajectory -> leak-gate
-> score -> episode -> index, per (task, mode, rollout) cell.

One command per experiment; every stage is also independently runnable. With
--dry-run, prints the exact commands without executing (used by CI to detect
doc/entry-point drift). Scored runs forbid model fallback by design: the
build stage receives the primary model as both primary and fallback.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shlex
import shutil
import string
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path
from typing import cast

from .attestation import (
    AttestationError,
    regular_file_sha256,
    regular_tree_sha256,
)
from .index import (
    CLEAN_LEAK_VERDICTS,
    normalize_physical_path,
    validate_builder_versions,
    validate_score_counts,
)
from .purity import check_purity


def resolve_runtime_root(
    source_root: Path | None = None,
    installed_data_root: Path | None = None,
) -> Path:
    """Locate benchmark metadata and the containerized build wrapper.

    Editable/source installs keep these assets at the repository root. Wheels
    install the same files under ``<sys.prefix>/share/sseval`` via setuptools
    ``data-files``. Deriving a repository root from ``site-packages`` made the
    advertised console command unusable from a normal wheel installation.
    """
    source = source_root or Path(__file__).resolve().parents[2]
    installed = installed_data_root or (
        Path(sysconfig.get_path("data")) / "share" / "sseval"
    )
    checked: list[Path] = []
    for candidate in (source, installed):
        candidate = candidate.resolve()
        if candidate in checked:
            continue
        checked.append(candidate)
        if (
            (candidate / "benchmarks" / "nl2repo" / "tasks").is_dir()
            and (candidate / "scripts" / "ss_build.sh").is_file()
        ):
            return candidate
    locations = ", ".join(str(path) for path in checked)
    raise RuntimeError(
        "sseval runtime assets are missing; expected benchmark task metadata "
        f"and scripts/ss_build.sh under one of: {locations}"
    )


REPO_ROOT = resolve_runtime_root()

CONFIG_KEYS = {
    "experiment": {"name", "seed", "rollouts", "modes"},
    "agent": {
        "ss_version",
        "model",
        "fallback_model",
        "max_attempts",
        "attempt_timeout_s",
        "max_total_s",
        "auth_file",
        "with_learn",
        "sequential_lineage",
        "initial_lineage",
    },
    "docker": {"egress"},
    "paths": {"run_root"},
    "benchmark": {"tasks", "image_template"},
}


def canonical_config_hash(
    cfg: dict, opencode_config_hash: str | None = None
) -> str:
    """Stable identity for YAML plus the mounted agent configuration tree."""
    value: object = cfg
    if opencode_config_hash is not None:
        value = {
            "experimentConfig": cfg,
            "opencodeConfigSha256": opencode_config_hash,
        }
    payload = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def hash_config_tree(root: Path) -> str:
    """Hash the exact read-only agent config tree; reject secrets and links."""
    root = root.resolve()
    if not root.is_dir():
        raise ValueError(f"opencode config directory does not exist: {root}")
    files: list[tuple[str, Path]] = []
    for path in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
        relative = path.relative_to(root)
        parts = {part.lower() for part in relative.parts}
        name = relative.name.lower()
        is_junction = bool(
            getattr(path, "is_junction", lambda: False)()
        )
        if path.is_symlink() or is_junction:
            raise ValueError(f"opencode config contains a link: {relative}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError(f"opencode config contains a non-file: {relative}")
        if (
            name == "auth.json"
            or name == ".env"
            or name.endswith(".env")
            or parts.intersection({"secrets", "_secrets", "_opencode_secrets"})
        ):
            raise ValueError(
                f"secret material is forbidden in opencode config tree: {relative}"
            )
        files.append((relative.as_posix(), path))
    if not any(relative == "opencode.json" for relative, _ in files):
        raise ValueError("opencode config tree must contain opencode.json")
    digest = hashlib.sha256()
    for relative_name, path in files:
        name_bytes = relative_name.encode("utf-8")
        digest.update(len(name_bytes).to_bytes(8, "big"))
        digest.update(name_bytes)
        size = path.stat().st_size
        digest.update(size.to_bytes(8, "big"))
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def safe_identity(value: object) -> str:
    """Filesystem-safe, non-empty experiment label."""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value or "")).strip(".-")
    return cleaned or "experiment"


def load_json_object(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def leak_verdict_is_clean(finalize: Path) -> bool:
    """True iff the gate's MACHINE-READABLE verdict attests this cell clean.

    Read from finalize/leak_result.json, never grepped out of leak_report.txt:
    that report quotes up to 200 chars of the matched line for every finding, so
    a workspace file or transcript line containing the text "VERDICT: CLEAN"
    made a LEAKED report satisfy a substring test. Anything that is not an
    attested-clean verdict — missing file, unparseable JSON, "error",
    "not-audited", "leaked" — is NOT clean; the allowlist is index's, so the
    lineage baton and the row verdict cannot disagree about what "clean" means.
    """
    try:
        result = json.loads((finalize / "leak_result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(result, dict) and result.get("verdict") in CLEAN_LEAK_VERDICTS


def objective_is_verified(
    finalize: Path,
    *,
    version: str | None = None,
    task: str | None = None,
    mode: str | None = None,
    rollout: int | str | None = None,
) -> bool:
    finalize = finalize.absolute()
    if (
        finalize.name != "finalize"
        or finalize.is_symlink()
        or bool(getattr(finalize, "is_junction", lambda: False)())
        or not finalize.is_dir()
    ):
        return False
    objective_path = finalize / "objective.json"
    try:
        objective_sha_before = regular_file_sha256(objective_path)
    except AttestationError:
        return False
    objective = load_json_object(objective_path)
    try:
        objective_sha_after = regular_file_sha256(objective_path)
    except AttestationError:
        return False
    if objective_sha_before != objective_sha_after:
        return False
    if not objective:
        return False
    schema_version = objective.get("schemaVersion")
    if (
        isinstance(schema_version, bool)
        or not isinstance(schema_version, int)
        or schema_version < 3
        or objective.get("physicalCellAttested") is not True
    ):
        return False
    digest_fields = (
        "buildResultSha256",
        "scoreResultSha256",
        "leakResultSha256",
        "workspaceSha256",
        "hostTranscriptSha256",
    )
    if any(
        not isinstance(objective.get(key), str)
        or re.fullmatch(r"[0-9a-f]{64}", objective[key].lower()) is None
        for key in digest_fields
    ):
        return False
    run_root = finalize.parent
    if (
        run_root.is_symlink()
        or bool(getattr(run_root, "is_junction", lambda: False)())
        or not run_root.is_dir()
    ):
        return False
    for directory in (
        run_root / "_ocdata",
        run_root / "_ocdata" / "ss_build_logs",
        run_root / "_host_attestation",
    ):
        if (
            directory.is_symlink()
            or bool(getattr(directory, "is_junction", lambda: False)())
            or not directory.is_dir()
        ):
            return False
    workspace = run_root / "workspace"
    host_transcript = (
        run_root / "_host_attestation" / "opencode.stdout.log"
    )
    for key, expected in (
        ("runRoot", run_root),
        ("finalizeDir", finalize),
        ("workspace", workspace),
        ("hostTranscript", host_transcript),
    ):
        actual = objective.get(key)
        if (
            not isinstance(actual, str)
            or normalize_physical_path(actual)
            != normalize_physical_path(str(expected))
        ):
            return False
    try:
        current_build_sha = regular_file_sha256(
            run_root
            / "_ocdata"
            / "ss_build_logs"
            / "ss_build_result.json"
        )
        current_score_sha = regular_file_sha256(
            finalize / "score_result.json"
        )
        current_leak_sha = regular_file_sha256(
            finalize / "leak_result.json"
        )
        current_workspace_sha = regular_tree_sha256(workspace)
        current_transcript_sha = regular_file_sha256(host_transcript)
    except AttestationError:
        return False
    if (
        objective.get("buildResultSha256") != current_build_sha
        or objective.get("scoreResultSha256") != current_score_sha
        or objective.get("leakResultSha256") != current_leak_sha
        or objective.get("workspaceSha256") != current_workspace_sha
        or objective.get("hostTranscriptSha256")
        != current_transcript_sha
    ):
        return False
    counts = [
        objective.get(key)
        for key in ("passed", "failed", "errors", "totalCollected")
    ]
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0
        for value in counts
    ):
        return False
    passed, failed, errors, total = cast(
        tuple[int, int, int, int], tuple(counts)
    )
    rate = objective.get("passRate")
    expected_verdict = (
        "pass" if passed > 0 and failed == 0 and errors == 0 else "fail"
    )
    score_exit = objective.get("scoreExitCode")
    score_exit_ok = bool(
        isinstance(score_exit, int)
        and not isinstance(score_exit, bool)
        and score_exit >= 0
        and (
            (expected_verdict == "pass" and score_exit == 0)
            or (expected_verdict == "fail" and score_exit != 0)
        )
    )
    identity_ok = all(
        expected is None or str(objective.get(key)) == str(expected)
        for key, expected in (
            ("version", version),
            ("task", task),
            ("mode", mode),
            ("rollout", rollout),
        )
    )
    return (
        identity_ok
        and passed + failed + errors == total
        and total > 0
        and objective.get("reportedCount") == total
        and objective.get("denominatorOk") is True
        and isinstance(rate, (int, float))
        and not isinstance(rate, bool)
        and math.isfinite(rate)
        and math.isclose(rate, passed / total, rel_tol=0.0, abs_tol=1e-12)
        and objective.get("scoreVerdict") == expected_verdict
        and score_exit_ok
        and objective.get("scoreIdentityOk") is True
        and objective.get("buildAttested") is True
        and objective.get("verified") is True
        and objective.get("leakVerdict") in CLEAN_LEAK_VERDICTS
        and objective.get("transcriptStatus") == "scanned"
    )


def learn_result_allows_lineage(ocdata: Path) -> bool:
    result = load_json_object(ocdata / "ss_build_logs" / "learn_result.json")
    return bool(
        result
        and result.get("outcome")
        in {"evolved", "kept", "abstained", "refused", "not-run"}
    )


def lineage_validation_error(lineage_dir: Path) -> str | None:
    """Return why a self-evolution lineage is unsafe/incomplete, else ``None``."""
    try:
        is_junction = bool(
            getattr(lineage_dir, "is_junction", lambda: False)()
        )
        if lineage_dir.is_symlink() or is_junction:
            return "lineage root is a link"
        if not lineage_dir.is_dir():
            return "lineage root is not a directory"
        policy_dir = lineage_dir / "policy"
        if (
            policy_dir.is_symlink()
            or bool(getattr(policy_dir, "is_junction", lambda: False)())
            or not policy_dir.is_dir()
        ):
            return "lineage policy directory is missing or is a link"

        policy_files = 0
        for path in lineage_dir.rglob("*"):
            if path.is_symlink() or bool(
                getattr(path, "is_junction", lambda: False)()
            ):
                return f"lineage contains a link: {path.relative_to(lineage_dir)}"
            if path.is_dir():
                continue
            if not path.is_file():
                return (
                    "lineage contains a non-regular entry: "
                    f"{path.relative_to(lineage_dir)}"
                )
            with path.open("rb") as fh:
                fh.read(1)
            if policy_dir in path.parents:
                policy_files += 1
        if policy_files == 0:
            return "lineage policy directory contains no regular files"
    except OSError as exc:
        return f"lineage could not be validated: {exc}"
    return None


def validate_build_for_cell(
    build: dict | None,
    *,
    task: str,
    version: str,
    mode: str,
    model: str,
    seed: int,
    rollout: int,
    require_complete: bool = False,
) -> list[str]:
    """Validate the fresh build attestation before score or learning."""
    if not isinstance(build, dict):
        return ["fresh build result is missing or malformed"]
    errors: list[str] = []
    expected = {
        "task": task,
        "ss_version": version,
        "mode": mode,
        "model": model,
        "seed": str(seed),
        "rollout_index": str(rollout),
    }
    for key, wanted in expected.items():
        actual = build.get(key)
        if key in {"seed", "rollout_index"} and actual is not None:
            actual = str(actual)
        if actual != wanted:
            errors.append(
                f"build {key} {actual!r} does not match cell {wanted!r}"
            )
    if require_complete and (
        build.get("built") != "complete" or build.get("success") is not True
    ):
        errors.append(
            "build result does not attest built='complete' and success=true"
        )
    return errors


def _longpath(p: Path) -> str:
    r"""Windows MAX_PATH-safe absolute path (\\?\ prefix) for shutil ops.

    The SS >= 3.0.3 lineage tree nests deep enough (snapshots of .opencode
    skill trees) to blow the legacy 260-char limit; the \\?\ prefix opts into
    long-path semantics. On other platforms this is a plain resolved path.
    """
    s = str(Path(p).resolve())
    if sys.platform == "win32" and not s.startswith("\\\\?\\"):
        s = "\\\\?\\" + s
    return s


def win_to_wsl(p: Path) -> str:
    """D:\\x\\y -> /mnt/d/x/y (for invoking bash scripts inside WSL)."""
    s = str(p.resolve())
    if len(s) > 1 and s[1] == ":":
        return "/mnt/" + s[0].lower() + s[2:].replace("\\", "/")
    return s.replace("\\", "/")


def bash_wrapper() -> str:
    """WSL wrapper for bash scripts on Windows (SSEVAL_BASH_WRAPPER overrides;
    empty string = plain bash even on Windows)."""
    import os
    wrapper = os.environ.get("SSEVAL_BASH_WRAPPER")
    if wrapper is None and sys.platform == "win32":
        wrapper = "wsl -d Ubuntu --"
    return wrapper or ""


def bash_invocation(script: Path) -> list[str]:
    wrapper = bash_wrapper()
    if wrapper:
        return [*wrapper.split(), "bash", win_to_wsl(script)]
    return ["bash", str(script)]


def bash_path(p: Path) -> str:
    """Path argument for a bash-side script. Through the WSL wrapper the inner
    shell EATS backslashes (D:\\x -> D:x), so convert to /mnt/<drive>/ form."""
    return win_to_wsl(p) if bash_wrapper() else str(p)


def load_config(path: Path) -> dict:
    try:
        import yaml
    except ImportError:
        print("error: pyyaml is required (pip install -e .)", file=sys.stderr)
        raise SystemExit(2)
    try:
        with open(path, encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except (OSError, yaml.YAMLError) as exc:
        print(f"error: could not load config {path}: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def validate_config(cfg: object) -> list[str]:
    """Validate the executable config surface and reject advertised no-ops."""
    if not isinstance(cfg, dict):
        return ["config root must be a YAML mapping"]
    errors: list[str] = []
    unknown_sections = sorted(set(cfg) - set(CONFIG_KEYS))
    if unknown_sections:
        errors.append(
            "unknown top-level config key(s): " + ", ".join(unknown_sections)
        )
    structure_errors: list[str] = []
    for section in ("experiment", "agent", "paths", "benchmark"):
        if not isinstance(cfg.get(section), dict):
            structure_errors.append(f"{section} must be a mapping")
    if "docker" in cfg and not isinstance(cfg["docker"], dict):
        structure_errors.append("docker must be a mapping")
    errors.extend(structure_errors)
    if structure_errors:
        return errors

    exp = cfg["experiment"]
    agent = cfg["agent"]
    bench = cfg["benchmark"]
    for section, allowed in CONFIG_KEYS.items():
        values = cfg.get(section)
        if not isinstance(values, dict):
            continue
        unknown = sorted(set(values) - allowed)
        if unknown:
            errors.append(
                f"unknown {section} config key(s): " + ", ".join(unknown)
            )

    for section, key in (
        ("experiment", "name"),
        ("agent", "ss_version"),
        ("agent", "model"),
        ("paths", "run_root"),
    ):
        value = cfg[section].get(key)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{section}.{key} must be a non-empty string")
    version = str(agent.get("ss_version") or "")
    if version and (
        version in (".", "..")
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", version) is None
    ):
        errors.append("agent.ss_version must be a safe path/tag component")

    modes = exp.get("modes", ["direct", "synspec"])
    if (
        not isinstance(modes, list)
        or not modes
        or any(mode not in ("direct", "synspec") for mode in modes)
        or len(set(modes)) != len(modes)
    ):
        errors.append("experiment.modes must be a unique non-empty list of direct/synspec")

    for key, default in (("rollouts", 5), ("seed", 0)):
        value = exp.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int):
            errors.append(f"experiment.{key} must be an integer")
        elif key == "rollouts" and value <= 0:
            errors.append("experiment.rollouts must be positive")
        elif key == "seed" and value < 0:
            errors.append("experiment.seed must be non-negative")

    for key, default in (
        ("max_attempts", 3),
        ("attempt_timeout_s", 1200),
        ("max_total_s", 3300),
    ):
        value = agent.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"agent.{key} must be a positive integer")

    for key in ("with_learn", "sequential_lineage"):
        if key in agent and not isinstance(agent[key], bool):
            errors.append(f"agent.{key} must be a boolean")
    if agent.get("sequential_lineage") is True and agent.get("with_learn") is not True:
        errors.append("agent.sequential_lineage requires agent.with_learn: true")
    initial_lineage = agent.get("initial_lineage")
    if initial_lineage is not None:
        if not isinstance(initial_lineage, str) or not initial_lineage.strip():
            errors.append("agent.initial_lineage must be a non-empty path string")
        if agent.get("with_learn") is not True or agent.get("sequential_lineage") is not True:
            errors.append(
                "agent.initial_lineage requires with_learn and sequential_lineage"
            )
    auth_file = agent.get("auth_file")
    if auth_file is not None and (
        not isinstance(auth_file, str) or not auth_file.strip()
    ):
        errors.append("agent.auth_file must be a non-empty path string")

    tasks = bench.get("tasks", "all")
    if tasks != "all" and (
        not isinstance(tasks, list)
        or not tasks
        or any(
            not isinstance(task, str)
            or task in (".", "..")
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", task) is None
            for task in tasks
        )
    ):
        errors.append("benchmark.tasks must be 'all' or a non-empty list of names")

    image_template = bench.get(
        "image_template",
        "ghcr.io/multimodal-art-projection/nl2repobench/{task}:1.0",
    )
    if not isinstance(image_template, str) or not image_template.strip():
        errors.append("benchmark.image_template must be a non-empty string")
    else:
        try:
            fields = [
                field
                for _, field, _, _ in string.Formatter().parse(image_template)
                if field is not None
            ]
        except ValueError:
            fields = []
            errors.append("benchmark.image_template has invalid format syntax")
        if fields and any(field != "task" for field in fields):
            errors.append("benchmark.image_template may only use the {task} field")
        if "task" not in fields:
            errors.append("benchmark.image_template must contain the {task} field")

    docker = cfg.get("docker") or {}
    if docker.get("egress", "open") != "open":
        errors.append(
            "docker.egress must be 'open'; blocked egress is not implemented "
            "and cannot be claimed by a scored run"
        )

    if agent.get("fallback_model"):
        errors.append(
            "agent.fallback_model must be unset for scored runs "
            "(model fallback confounds mode with model)"
        )
    return errors


def stage_cmd(module: str, *args: str) -> list[str]:
    return [sys.executable, "-m", f"sseval.{module}", *args]


class Runner:
    def __init__(
        self,
        cfg: dict,
        dry_run: bool,
        config_dir: Path,
        config_hash: str | None = None,
        opencode_config_hash: str | None = None,
    ):
        self.cfg = cfg
        self.dry = dry_run
        self.config_dir = config_dir
        self.config_hash = config_hash or canonical_config_hash(cfg)
        self.opencode_config_hash = opencode_config_hash or ""
        self.experiment_id = str(cfg["experiment"]["name"])
        self.experiment_dir = (
            f"{safe_identity(self.experiment_id)}-{self.config_hash[:12]}"
        )
        self.failures: list[str] = []
        # One independent lineage chain per (mode, rollout). A single global
        # baton made rollout 1 inherit rollout 0, destroying rollout
        # independence and understating uncertainty.
        self._lineages: dict[tuple[str, int], tuple[Path, str, str]] = {}
        self._initial_lineage: tuple[Path, str, str] | None = None
        # A resumed campaign can seed the baton from a prior cell's evolved
        # lineage (agent.initial_lineage) instead of restarting from the
        # frozen image seed.
        init_lineage = (cfg.get("agent") or {}).get("initial_lineage")
        if init_lineage:
            p = Path(init_lineage)
            lineage_error = lineage_validation_error(p)
            if lineage_error is None:
                self._initial_lineage = (
                    p,
                    f"initial:{p.as_posix()}",
                    "synspec",
                )
            else:
                self.failures.append(
                    "agent.initial_lineage is not a complete, safe policy "
                    f"lineage ({lineage_error}); refusing resume: {p}"
                )

    def cell_run_root(self, task: str, mode: str, rollout: int) -> Path:
        return (
            Path(self.cfg["paths"]["run_root"])
            / self.experiment_dir
            / str(self.cfg["agent"]["ss_version"])
            / task
            / f"rollout-{rollout}"
            / mode
        )

    def lineage_for(self, mode: str, rollout: int):
        return self._lineages.get((mode, rollout), self._initial_lineage)

    def sh(self, cmd: list[str], label: str, check: bool = True) -> int:
        printable = " ".join(shlex.quote(c) for c in cmd)
        print(f"  [{label}] {printable}")
        if self.dry:
            return 0
        try:
            rc = subprocess.run(cmd).returncode
        except OSError as exc:
            rc = 127
            print(f"  !! {label} could not start: {exc}", file=sys.stderr)
        if rc != 0:
            msg = f"{label} exited {rc}"
            print(f"  !! {msg}", file=sys.stderr)
            if check:
                self.failures.append(msg)
        return rc

    def run_cell(self, task: str, mode: str, rollout: int) -> None:
        """Run one cell under an exclusive physical-run-root lock."""
        if self.dry:
            self._run_cell_unlocked(task, mode, rollout)
            return
        run_root = self.cell_run_root(task, mode, rollout)
        lock_dir = run_root.with_name(run_root.name + ".sseval-lock")
        try:
            lock_dir.parent.mkdir(parents=True, exist_ok=True)
            lock_dir.mkdir()
            (lock_dir / "owner.json").write_text(
                json.dumps(
                    {
                        "pid": __import__("os").getpid(),
                        "task": task,
                        "mode": mode,
                        "rollout": rollout,
                    },
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            self.failures.append(
                f"cell lock unavailable for {task}/{mode}/rollout-{rollout}: "
                f"{lock_dir}: {exc}"
            )
            return
        try:
            self._run_cell_unlocked(task, mode, rollout)
        finally:
            try:
                (lock_dir / "owner.json").unlink(missing_ok=True)
                lock_dir.rmdir()
            except OSError as exc:
                self.failures.append(
                    f"could not release cell lock {lock_dir}: {exc}"
                )

    def _run_cell_unlocked(self, task: str, mode: str, rollout: int) -> None:
        cfg = self.cfg
        exp, agent, paths = cfg["experiment"], cfg["agent"], cfg["paths"]
        seed = int(exp.get("seed", 0)) + rollout
        version = str(agent["ss_version"])
        run_root = self.cell_run_root(task, mode, rollout)
        workspace = run_root / "workspace"
        ocdata = run_root / "_ocdata"
        finalize = run_root / "finalize"
        # This directory is deliberately outside both rw Docker mounts. The
        # build wrapper streams the agent command's stdout/stderr here, then
        # seals the file read-only before leak_gate consumes it.
        host_attestation = run_root / "_host_attestation"
        host_transcript = host_attestation / "opencode.stdout.log"
        print(f"\n== cell task={task} mode={mode} rollout={rollout} seed={seed}")
        print(f"   run_root={run_root}")

        task_dir = REPO_ROOT / "benchmarks" / "nl2repo" / "tasks" / task
        start_md = task_dir / "start.md"
        if not start_md.exists():
            self.failures.append(f"missing task spec: {start_md}")
            return

        with_learn = bool(agent.get("with_learn"))
        # The lineage baton is SYNSPEC-ONLY. `direct` is the paired control, so
        # it must not inherit the synspec arm's accumulated policy — that would
        # make mode stop being the only difference between the arms (and would
        # then re-point the baton at the control's copy, mislabelling the next
        # synspec cell's provenance). Mirrors ss_build.sh's own
        # `[[ "$mode" != "synspec" ]]` guard; under --with-learn ss_build.sh
        # still gives a direct cell the FROZEN image policy, which is the
        # control's intended starting state.
        seq_lineage = (with_learn and bool(agent.get("sequential_lineage"))
                       and mode == "synspec")
        lineage = self.lineage_for(mode, rollout) if seq_lineage else None
        allowed: tuple[str, ...] = ("start.md",)
        if not self.dry:
            workspace.mkdir(parents=True, exist_ok=True)
            ocdata.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(start_md, workspace / "start.md")
            # Sequential self-evolution: carry the policy lineage evolved by
            # the PREVIOUS task into this workspace before the agent starts,
            # so learning accumulates across the campaign instead of resetting
            # to the frozen image seed each task. The pre-seeded dir is part of
            # the asserted precondition (purity allowlist) and is recorded in
            # lineage_provenance.json — a run without that file started from
            # the frozen seed.
            if lineage:
                lineage_dir, lineage_from, lineage_mode = lineage
                lineage_error = lineage_validation_error(lineage_dir)
                if lineage_error is not None:
                    self.failures.append(
                        f"refusing invalid carried lineage {lineage_dir}: "
                        f"{lineage_error}"
                    )
                    return
                dest = workspace / ".synergyspec-selfevolving" / "self-evolution"
                # Carry ONLY the learning state: the policy (ledger +
                # snapshots of policy targets) and the episode history.
                # self-evolution/snapshots/ holds pre-change backups of the
                # PREVIOUS task's entire workspace — carrying that would drag
                # prior-task files across cells (contamination) and its depth
                # blows Windows MAX_PATH (WinError 206, 2026-07-22).
                dest.parent.mkdir(parents=True, exist_ok=True)
                for sub in ("policy", "episodes"):
                    src_sub = lineage_dir / sub
                    if src_sub.is_dir():
                        try:
                            shutil.copytree(
                                _longpath(src_sub),
                                _longpath(dest / sub),
                                symlinks=False,
                            )
                        except OSError as exc:
                            self.failures.append(
                                f"could not carry lineage {src_sub}: {exc}"
                            )
                            return
                copied_error = lineage_validation_error(dest)
                if copied_error is not None:
                    self.failures.append(
                        "carried lineage failed post-copy validation: "
                        f"{copied_error}"
                    )
                    return
                allowed = ("start.md", ".synergyspec-selfevolving")
                run_root.mkdir(parents=True, exist_ok=True)
                (run_root / "lineage_provenance.json").write_text(
                    json.dumps({
                        "seeded_from_task": lineage_from,
                        "seeded_from_mode": lineage_mode,
                        "seeded_from_rollout": rollout,
                        "lineage_dir": str(lineage_dir),
                    }, indent=2) + "\n", encoding="utf-8")
                print(f"  [lineage] carried forward from task={lineage_from} "
                      f"mode={lineage_mode} rollout={rollout}")
            purity = check_purity(workspace, allowed)
            if purity["verdict"] != "pure":
                self.failures.append(f"workspace impure before start: {purity}")
                return
            print(f"  [purity] pure ({' + '.join(allowed)} only)")
        else:
            print(f"  [seed] copy {start_md} -> {workspace}/start.md")
            print("  [purity] python -m sseval.purity --workspace", workspace)

        if not self.dry:
            # A rerun at the same cell identity must be judged only by artifacts
            # created by this invocation. In particular, a launcher failure
            # must not make an earlier build/learn provenance record look fresh.
            build_logs = ocdata / "ss_build_logs"
            for stale in (
                build_logs / "ss_build_result.json",
                build_logs / "learn_result.json",
                build_logs / "builder_versions.txt",
                ocdata / "ss_build_result.json",  # legacy location
            ):
                stale.unlink(missing_ok=True)
            # chmod is needed for a transcript sealed read-only by a previous
            # invocation. Unlinking a symlink removes the link itself and never
            # follows it.
            try:
                if host_transcript.exists() and not host_transcript.is_symlink():
                    host_transcript.chmod(0o600)
                host_transcript.unlink(missing_ok=True)
            except OSError as exc:
                self.failures.append(
                    f"could not clear stale host transcript "
                    f"{host_transcript}: {exc}"
                )
                return

        model = agent["model"]
        container_key = hashlib.sha256(
            "\0".join(
                (
                    self.experiment_id,
                    self.config_hash,
                    version,
                    task,
                    mode,
                    str(rollout),
                )
            ).encode("utf-8")
        ).hexdigest()[:20]
        build = [
            *bash_invocation(REPO_ROOT / "scripts" / "ss_build.sh"),
            "--ss-version", version,
            "--task", task,
            "--mode", mode,
            "--workspace", bash_path(workspace),
            "--ocdata", bash_path(ocdata),
            "--host-transcript", bash_path(host_transcript),
            "--config", bash_path(self.config_dir),
            "--model", model,
            "--fallback-model", model,  # fallback forbidden in scored runs
            "--max-attempts", str(agent.get("max_attempts", 3)),
            "--attempt-timeout", str(agent.get("attempt_timeout_s", 1200)),
            "--max-total-seconds", str(agent.get("max_total_s", 3300)),
            "--rollout-index", str(rollout),
            "--seed", str(seed),
            "--container-name", f"ss-build-{container_key}",
            "--strict-exit",
        ]
        if with_learn:
            build.append("--with-learn")
        auth_file = agent.get("auth_file")
        if auth_file:
            build += ["--auth-file", bash_path(Path(auth_file).expanduser())]
        build_rc = self.sh(build, "build")
        build_attested = self.dry
        build_can_learn = self.dry
        if not self.dry and build_rc not in {0, 1}:
            # Exit 70 is the wrapper's explicit "container removal could not be
            # confirmed" quarantine signal. Treat every other unexpected
            # launcher status the same way (including signal-derived codes):
            # no build artifact is safe to read while trap completion is
            # uncertain, and stale/incremental records must not reach scoring.
            self.failures.append(
                "unsafe build wrapper exit "
                f"{build_rc}; aborted cell before reading build artifacts, "
                "scoring, learning, or indexing"
            )
            return
        if build_rc != 0 and not self.dry:
            print("  build failed; continuing to finalize stages for the record")
        if not self.dry:
            build_obj = load_json_object(
                ocdata / "ss_build_logs" / "ss_build_result.json"
            )
            build_errors = validate_build_for_cell(
                build_obj,
                task=task,
                version=version,
                mode=mode,
                model=str(model),
                seed=seed,
                rollout=rollout,
            )
            if isinstance(build_obj, dict):
                for label, actual, expected in (
                    ("workspace", build_obj.get("workspace"), workspace),
                    ("ocdata", build_obj.get("ocdata"), ocdata),
                    (
                        "host_transcript",
                        build_obj.get("host_transcript"),
                        host_transcript,
                    ),
                ):
                    if normalize_physical_path(
                        actual
                    ) != normalize_physical_path(str(expected)):
                        build_errors.append(
                            f"build {label} {actual!r} does not match physical "
                            f"cell {str(expected)!r}"
                        )
            build_errors.extend(
                validate_builder_versions(
                    build_logs / "builder_versions.txt", version
                )
            )
            build_attested = not build_errors
            build_can_learn = bool(
                build_rc == 0
                and not build_errors
                and not validate_build_for_cell(
                    build_obj,
                    task=task,
                    version=version,
                    mode=mode,
                    model=str(model),
                    seed=seed,
                    rollout=rollout,
                    require_complete=True,
                )
                and not validate_builder_versions(
                    build_logs / "builder_versions.txt", version
                )
            )
            if build_errors:
                self.failures.append(
                    f"unusable fresh build result for "
                    f"{task}/{mode}/rollout-{rollout}: "
                    + "; ".join(build_errors)
                )

        image_template = self.cfg["benchmark"].get(
            "image_template", "ghcr.io/multimodal-art-projection/nl2repobench/{task}:1.0"
        )
        count = (task_dir / "test_case_count.txt").read_text(encoding="utf-8").strip()
        if not self.dry:
            for stale in (
                finalize / "trajectory" / "skeleton.json",
                finalize / "trajectory" / "transcript.md",
            ):
                stale.unlink(missing_ok=True)
        self.sh(stage_cmd("trajectory", "--ocdata", str(ocdata),
                          "--out-dir", str(finalize / "trajectory")), "trajectory")
        # Attest the completed candidate before grading. score.py now grades a
        # private copy, but keeping the gate first makes the audited bytes the
        # explicit precondition for every score and prevents future scorer-side
        # normalization from weakening the evidence. DO NOT REORDER.
        leak_result = finalize / "leak_result.json"
        if not self.dry:
            # This cell must be attested by ITS OWN gate invocation: if the gate
            # dies, a leftover verdict from an earlier attempt at the same
            # run_root must not be read as this attempt's.
            for stale in (leak_result, finalize / "leak_report.txt"):
                stale.unlink(missing_ok=True)
        # The gate outcome is recorded per cell; any non-clean result also makes
        # the overall campaign fail while still allowing an invalid row to be
        # finalized for auditability.
        leak_rc = self.sh(stage_cmd("leak_gate", "--cell-bound", "--task", task,
                                    "--workspace", str(workspace),
                                    "--host-transcript", str(host_transcript),
                                    "--transcript", str(ocdata),
                                    "--out-dir", str(finalize)),
                          "leak-gate", check=False)
        if not self.dry and not leak_result.is_file():
            # The gate produced NO verdict (it crashed before persisting). A
            # cell can never be graded without an attestation.
            self.failures.append(
                f"leak-gate exited {leak_rc} without writing {leak_result}: no "
                f"verdict for {task}/{mode}/rollout-{rollout}; skipped score so "
                "the workspace stays auditable")
            return
        if not self.dry:
            leak_obj = load_json_object(leak_result)
            leak_verdict = leak_obj.get("verdict") if leak_obj else None
            leak_errors: list[str] = []
            if leak_verdict not in {"clean", "leaked", "unverified"}:
                leak_errors.append(
                    f"machine verdict is {leak_verdict!r}"
                )
            if isinstance(leak_obj, dict):
                if leak_obj.get("task") != task:
                    leak_errors.append(
                        f"task {leak_obj.get('task')!r} does not match {task!r}"
                    )
                for label, actual, expected in (
                    ("workspace", leak_obj.get("workspace"), workspace),
                    ("run_root", leak_obj.get("run_root"), run_root),
                    (
                        "host_transcript",
                        leak_obj.get("host_transcript"),
                        host_transcript,
                    ),
                ):
                    if normalize_physical_path(
                        actual
                    ) != normalize_physical_path(str(expected)):
                        leak_errors.append(
                            f"{label} {actual!r} does not match physical cell "
                            f"{str(expected)!r}"
                        )
                try:
                    expected_workspace_sha = regular_tree_sha256(workspace)
                    expected_transcript_sha = regular_file_sha256(
                        host_transcript
                    )
                except AttestationError as exc:
                    leak_errors.append(f"host content attestation failed: {exc}")
                else:
                    if leak_obj.get("workspace_sha256") != expected_workspace_sha:
                        leak_errors.append(
                            "workspace digest does not match current candidate"
                        )
                    if (
                        leak_obj.get("host_transcript_sha256")
                        != expected_transcript_sha
                    ):
                        leak_errors.append(
                            "host transcript digest does not match current "
                            "capture"
                        )
            if leak_errors:
                self.failures.append(
                    f"leak-gate wrote malformed or truncated, foreign, or stale "
                    f"{leak_result}: {'; '.join(leak_errors)}; skipped score "
                    f"for {task}/{mode}/rollout-{rollout}"
                )
                return
        if not self.dry and not leak_verdict_is_clean(finalize):
            self.failures.append(
                f"leak-gate LEAKED or did not attest CLEAN for "
                f"{task}/{mode}/rollout-{rollout} (exit {leak_rc}; "
                "recorded as invalid; campaign continued)")
        score_result = finalize / "score_result.json"
        if not self.dry:
            # Successful creation by this invocation is the freshness token.
            for stale in (score_result, finalize / "pytest_output.log"):
                stale.unlink(missing_ok=True)
        score_rc = 2
        if build_attested:
            score_rc = self.sh(
                stage_cmd(
                    "score",
                    "--task", task,
                    "--workspace", str(workspace),
                    "--image", image_template.format(task=task),
                    "--count", count,
                    "--commands-json", str(task_dir / "test_commands.json"),
                    "--test-files-json", str(task_dir / "test_files.json"),
                    "--out-dir", str(finalize),
                ),
                "score",
                check=False,
            )
        elif not self.dry:
            print(
                "  [score] skipped: no fresh, identity-matched build attestation"
            )
        score_usable = self.dry
        if not self.dry:
            score_obj = load_json_object(score_result)
            score_errors = validate_score_counts(score_obj or {})
            if score_obj and score_obj.get("task") != task:
                score_errors.append(
                    f"score task {score_obj.get('task')!r} does not match {task!r}"
                )
            if score_obj:
                measured = score_obj.get("total_collected")
                reported = score_obj.get("reported_count")
                if measured != reported or reported != int(count):
                    score_errors.append(
                        f"score denominator mismatch: measured={measured!r}, "
                        f"reported={reported!r}, expected={int(count)}"
                    )
                expected_rc = 0 if score_obj.get("verdict") == "pass" else 1
                if score_rc != expected_rc:
                    score_errors.append(
                        f"score exit {score_rc} contradicts verdict "
                        f"{score_obj.get('verdict')!r}"
                    )
            if score_errors:
                self.failures.append(
                    f"unusable fresh score for {task}/{mode}/rollout-{rollout}: "
                    + "; ".join(score_errors)
                )
            score_usable = not score_errors

        if not self.dry:
            for stale in (
                finalize / "objective.json",
                finalize / "diagnosis.json",
            ):
                stale.unlink(missing_ok=True)
        self.sh(
            stage_cmd(
                "episode",
                "--run-root", str(run_root),
                "--version", version,
                "--task", task,
                "--mode", mode,
                "--rollout", str(rollout),
            ),
            "episode",
        )
        # Learning is deliberately post-score and consumes only the
        # leak-attested golden objective assembled above.
        learned_lineage_fresh = False
        objective_ok = self.dry or objective_is_verified(
            finalize,
            version=version,
            task=task,
            mode=mode,
            rollout=rollout,
        )
        if with_learn and mode == "synspec":
            learn = [arg for arg in build if arg != "--strict-exit"]
            learn += [
                "--learn-only",
                "--golden-objective",
                bash_path(finalize / "objective.json"),
            ]
            if self.dry:
                self.sh(learn, "learn")
            elif not (build_can_learn and score_usable and objective_ok):
                self.failures.append(
                    f"learning refused for {task}/{mode}/rollout-{rollout}: "
                    "build, score, or objective attestation is unusable"
                )
            else:
                # Learning runs against a disposable COPY of the scored
                # workspace. The implementation that received the score and
                # CLEAN verdict is never mounted into the learner read-write.
                learning_workspace = Path(
                    tempfile.mkdtemp(prefix=".learning-", dir=run_root)
                )
                learned_lineage = run_root / "_learned_lineage"
                try:
                    shutil.copytree(
                        _longpath(workspace),
                        _longpath(learning_workspace),
                        dirs_exist_ok=True,
                        symlinks=True,
                    )
                    workspace_flag = learn.index("--workspace") + 1
                    learn[workspace_flag] = bash_path(learning_workspace)
                    learn_rc = self.sh(learn, "learn")
                    source_lineage = (
                        learning_workspace
                        / ".synergyspec-selfevolving"
                        / "self-evolution"
                    )
                    lineage_error = lineage_validation_error(source_lineage)
                    if learn_rc == 0 and lineage_error is None:
                        if learned_lineage.exists():
                            self.failures.append(
                                "refusing to overwrite stale learned lineage: "
                                f"{learned_lineage}"
                            )
                        else:
                            learned_lineage.mkdir(parents=True)
                            for sub in ("policy", "episodes"):
                                source_sub = source_lineage / sub
                                if source_sub.is_dir():
                                    shutil.copytree(
                                        _longpath(source_sub),
                                        _longpath(learned_lineage / sub),
                                        symlinks=False,
                                    )
                            if lineage_validation_error(learned_lineage) is None:
                                learned_lineage_fresh = True
                            else:
                                self.failures.append(
                                    "copied learned lineage failed validation"
                                )
                    elif learn_rc == 0:
                        self.failures.append(
                            f"learner produced invalid lineage: {lineage_error}"
                        )
                except (OSError, ValueError) as exc:
                    self.failures.append(
                        f"isolated learning workspace failed: {exc}"
                    )
                finally:
                    try:
                        shutil.rmtree(_longpath(learning_workspace))
                    except OSError as exc:
                        self.failures.append(
                            f"could not remove isolated learning workspace: {exc}"
                        )

        if not self.dry:
            (finalize / "manifest.json").unlink(missing_ok=True)
        index_rc = self.sh(stage_cmd(
            "index",
            "--run-root", str(run_root),
            "--version", version,
            "--task", task,
            "--mode", mode,
            "--rollout", str(rollout),
            "--experiment-id", self.experiment_id,
            "--config-hash", self.config_hash,
            "--opencode-config-hash", self.opencode_config_hash,
            "--model", model,
            "--seed", str(seed),
            "--egress", str((cfg.get("docker") or {}).get("egress", "open")),
            "--smoke-root", str(Path(paths["run_root"])),
        ), "index")
        if not self.dry:
            manifest = load_json_object(finalize / "manifest.json")
            manifest_errors: list[str] = []
            if manifest is None:
                manifest_errors.append("fresh manifest is missing or malformed")
            else:
                expected_manifest = {
                    "version": version,
                    "task": task,
                    "mode": mode,
                    "rollout": str(rollout),
                    "experimentId": self.experiment_id,
                    "configHash": self.config_hash,
                    "opencodeConfigHash": self.opencode_config_hash,
                    "model": str(model),
                    "seed": seed,
                    "egress": str(
                        (cfg.get("docker") or {}).get("egress", "open")
                    ),
                }
                for key, wanted in expected_manifest.items():
                    if manifest.get(key) != wanted:
                        manifest_errors.append(
                            f"manifest {key} {manifest.get(key)!r} "
                            f"does not match {wanted!r}"
                        )
                if manifest.get("verdict") != "valid":
                    manifest_errors.append(
                        f"manifest verdict is {manifest.get('verdict')!r}, "
                        "not 'valid'"
                    )
            if index_rc != 0:
                manifest_errors.append(f"index exited {index_rc}")
            if manifest_errors:
                self.failures.append(
                    f"unusable final manifest for "
                    f"{task}/{mode}/rollout-{rollout}: "
                    + "; ".join(manifest_errors)
                )
        # Hand the (possibly evolved) lineage to the next sequential cell —
        # but ONLY from a leak-CLEAN cell: an invalid cell's policy must not
        # contaminate downstream runs.
        if seq_lineage and not self.dry:
            cand = run_root / "_learned_lineage"
            if (
                learned_lineage_fresh
                and
                cand.is_dir()
                and lineage_validation_error(cand) is None
                and objective_ok
                and learn_result_allows_lineage(ocdata)
            ):
                self._lineages[(mode, rollout)] = (cand, task, mode)
            elif cand.is_dir():
                print(
                    "  [lineage] NOT carried forward "
                    "(golden objective or learn outcome not verified)"
                )

    def run(self) -> int:
        if self.failures:
            for failure in self.failures:
                print(f"error: {failure}", file=sys.stderr)
            return 2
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
    errors = validate_config(cfg)
    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        return 2
    source_config = Path(args.opencode_config_dir)
    try:
        source_hash = hash_config_tree(source_config)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        with tempfile.TemporaryDirectory(prefix="sseval-opencode-config-") as tmp:
            snapshot = Path(tmp) / "config"
            shutil.copytree(source_config, snapshot, symlinks=True)
            snapshot_hash = hash_config_tree(snapshot)
            if snapshot_hash != source_hash:
                print(
                    "error: opencode config changed while it was being "
                    "snapshotted; refusing mislabeled campaign",
                    file=sys.stderr,
                )
                return 2
            config_hash = canonical_config_hash(cfg, snapshot_hash)
            return Runner(
                cfg,
                args.dry_run,
                snapshot,
                config_hash=config_hash,
                opencode_config_hash=snapshot_hash,
            ).run()
    except (OSError, ValueError) as exc:
        print(f"error: could not snapshot opencode config: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
