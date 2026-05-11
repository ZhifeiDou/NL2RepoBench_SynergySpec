"""Claude Code runner for NL2RepoBench.

Mirrors the public shape of `openhands.openhands_app.start_app` so the
runner_dispatcher can route tasks transparently. The agent invocation is an
opaque subprocess: we hand it a prompt, wait for exit (or timeout), then
hand the workspace off to the existing post-processor.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from logging_config import get_logger
from openhands.post_processor import post_process_task
from test_data_service import test_data_list

from .prompts import baseline_prompt, synergyspec_prompt

logger = get_logger(__name__)

DEFAULT_CLAUDE_TIMEOUT_SECONDS = 1800
SYNERGYSPEC_INIT_TIMEOUT_SECONDS = 300
ERROR_TAIL_BYTES = 8 * 1024


@dataclass
class ClaudeTaskDescriptor:
    """One Claude Code task. Shape is intentionally distinct from openhands' AppData."""

    pro_name: str
    arm: str = "baseline"  # "baseline" | "synergyspec"
    module_name: str = ""
    base_url: str = ""
    sk: str = ""
    claude_timeout_seconds: int = DEFAULT_CLAUDE_TIMEOUT_SECONDS
    claude_extra_args: List[str] = field(default_factory=list)
    synergyspec_bin: Optional[str] = None  # explicit override
    claude_bin: Optional[str] = None  # explicit override


# ---------------------------------------------------------------------------
# CLI resolution
# ---------------------------------------------------------------------------

def _resolve_synergyspec_invocation(explicit_bin: Optional[str]) -> Optional[List[str]]:
    """Resolve the argv prefix to invoke `synergyspec`.

    If `explicit_bin` is provided, it is sticky: a non-existent override
    returns None (so the caller surfaces a clear "CLI not found" failure)
    rather than silently falling back to PATH. When no override is provided,
    fall through to PATH then to SYNERGYSPEC_BIN env var.
    """
    if explicit_bin:
        if explicit_bin.endswith(".js") and os.path.exists(explicit_bin):
            return ["node", explicit_bin]
        if os.path.exists(explicit_bin):
            return [explicit_bin]
        # Explicit override that doesn't resolve — fail loudly.
        return None
    found = shutil.which("synergyspec")
    if found:
        return [found]
    env_bin = os.environ.get("SYNERGYSPEC_BIN")
    if env_bin:
        if os.path.isdir(env_bin):
            for candidate_rel in ("synergyspec.js", os.path.join("bin", "synergyspec.js")):
                candidate = os.path.join(env_bin, candidate_rel)
                if os.path.exists(candidate):
                    return ["node", candidate]
        elif env_bin.endswith(".js") and os.path.exists(env_bin):
            return ["node", env_bin]
        elif os.path.exists(env_bin):
            return [env_bin]
    return None


def _resolve_claude_invocation(explicit_bin: Optional[str]) -> Optional[List[str]]:
    """Same explicit-override-is-sticky rule as `_resolve_synergyspec_invocation`."""
    if explicit_bin:
        if os.path.exists(explicit_bin):
            return [explicit_bin]
        return None
    found = shutil.which("claude")
    if found:
        return [found]
    return None


def probe_claude_cli(claude_bin: Optional[str] = None) -> Tuple[bool, str]:
    argv_prefix = _resolve_claude_invocation(claude_bin)
    if argv_prefix is None:
        return False, "claude CLI not found on PATH (set claude_bin or install Claude Code)"
    try:
        proc = subprocess.run(
            argv_prefix + ["--version"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:
        return False, f"claude probe raised: {exc}"
    if proc.returncode == 0:
        return True, (proc.stdout or "").strip() or "ok"
    return False, f"claude --version exited {proc.returncode}: {(proc.stderr or '').strip()}"


def probe_synergyspec_cli(synergyspec_bin: Optional[str] = None) -> Tuple[bool, str]:
    argv_prefix = _resolve_synergyspec_invocation(synergyspec_bin)
    if argv_prefix is None:
        return False, "synergyspec CLI not found (set synergyspec_bin, install it, or set SYNERGYSPEC_BIN)"
    try:
        proc = subprocess.run(
            argv_prefix + ["--version"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except Exception as exc:
        return False, f"synergyspec probe raised: {exc}"
    if proc.returncode == 0:
        return True, (proc.stdout or "").strip() or "ok"
    return False, f"synergyspec --version exited {proc.returncode}: {(proc.stderr or '').strip()}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _find_test_data(pro_name: str):
    for td in test_data_list:
        if td.proName == pro_name:
            return td
    return None


def _error_envelope(
    descriptor: ClaudeTaskDescriptor,
    task_uuid: str,
    workspace_path: str,
    error_msg: str,
    *,
    status: str = "error",
    exit_code: int = -1,
) -> dict:
    return {
        "task_uuid": task_uuid,
        "workspace_path": workspace_path,
        "config_path": "",
        "container_id": "",
        "container_name": "",
        "exit_code": exit_code,
        "module_name": descriptor.module_name,
        "pro_name": descriptor.pro_name,
        "port": 0,
        "logs_length": 0,
        "status": status,
        "post_process_result": {"status": "skipped", "reason": error_msg},
        "test_score": 0,
        "score": 0,
        "runner": "claude_code",
        "arm": descriptor.arm,
        "error": error_msg,
    }


def _tail(text: str, max_bytes: int = ERROR_TAIL_BYTES) -> str:
    if not text:
        return ""
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text
    return "...[truncated]...\n" + encoded[-max_bytes:].decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Subprocess steps
# ---------------------------------------------------------------------------

def _run_synergyspec_init(
    workspace_path: str, descriptor: ClaudeTaskDescriptor
) -> Tuple[int, str]:
    """Returns (returncode, error_tail). returncode 0 means success."""
    argv_prefix = _resolve_synergyspec_invocation(descriptor.synergyspec_bin)
    if argv_prefix is None:
        return -1, "synergyspec CLI not found"
    argv = argv_prefix + ["init", "--tools", "claude", "--force"]
    logger.info(f"[{descriptor.pro_name}] synergyspec init: {argv}")
    try:
        proc = subprocess.run(
            argv,
            cwd=workspace_path,
            capture_output=True,
            text=True,
            timeout=SYNERGYSPEC_INIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return -1, f"synergyspec init timed out after {SYNERGYSPEC_INIT_TIMEOUT_SECONDS}s"
    except Exception as exc:
        return -1, f"synergyspec init raised: {exc}"
    if proc.returncode != 0:
        return proc.returncode, _tail((proc.stderr or "") + (proc.stdout or ""))
    return 0, ""


def _run_claude_cli(
    workspace_path: str,
    prompt: str,
    descriptor: ClaudeTaskDescriptor,
) -> Tuple[int, str, str, str]:
    """Returns (exit_code, error_msg, stdout_log_path, stderr_log_path)."""
    argv_prefix = _resolve_claude_invocation(descriptor.claude_bin)
    if argv_prefix is None:
        return -1, "claude CLI not found", "", ""

    argv = argv_prefix + ["-p", "--dangerously-skip-permissions"]
    if descriptor.module_name:
        argv.extend(["--model", descriptor.module_name])
    if descriptor.claude_extra_args:
        argv.extend(descriptor.claude_extra_args)

    env = os.environ.copy()
    if descriptor.sk:
        env["ANTHROPIC_API_KEY"] = descriptor.sk
    if descriptor.base_url:
        env["ANTHROPIC_BASE_URL"] = descriptor.base_url

    stdout_path = os.path.join(os.path.dirname(workspace_path), "claude_stdout.log")
    stderr_path = os.path.join(os.path.dirname(workspace_path), "claude_stderr.log")
    logger.info(f"[{descriptor.pro_name}] claude CLI: {argv} (cwd={workspace_path})")

    timeout = descriptor.claude_timeout_seconds
    try:
        with open(stdout_path, "w", encoding="utf-8") as out_f, open(
            stderr_path, "w", encoding="utf-8"
        ) as err_f:
            proc = subprocess.Popen(
                argv,
                cwd=workspace_path,
                stdin=subprocess.PIPE,
                stdout=out_f,
                stderr=err_f,
                env=env,
                text=True,
            )
            try:
                proc.communicate(input=prompt, timeout=timeout)
            except subprocess.TimeoutExpired:
                logger.warning(
                    f"[{descriptor.pro_name}] claude CLI exceeded timeout {timeout}s; terminating"
                )
                proc.terminate()
                try:
                    proc.communicate(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                return -1, f"claude CLI timed out after {timeout}s", stdout_path, stderr_path
        return proc.returncode, "", stdout_path, stderr_path
    except FileNotFoundError as exc:
        return -1, f"claude CLI launch failed: {exc}", "", ""
    except Exception as exc:
        return -1, f"claude CLI raised: {exc}", stdout_path, stderr_path


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def start_app(descriptor: ClaudeTaskDescriptor) -> dict:
    """Run one Claude Code task end-to-end and return a result envelope."""
    pro_name = descriptor.pro_name
    arm = descriptor.arm
    task_uuid = f"{pro_name}_{arm}"

    # Resume support: if a previous result exists and is not a hard error,
    # skip the run and return the persisted envelope. Lets a long sweep
    # survive reboots and interrupts. To force a re-run, delete the file.
    existing = os.path.join("result", f"{task_uuid}.json")
    if os.path.exists(existing):
        try:
            import json as _json
            with open(existing, "r", encoding="utf-8") as _f:
                prior = _json.load(_f)
            if prior.get("status") in ("completed", "failed"):
                logger.info(f"[{pro_name}] resume: skipping, prior result has status={prior.get('status')}")
                return prior
        except Exception as _exc:
            logger.warning(f"[{pro_name}] resume: failed to load {existing}: {_exc}; re-running")

    task_workspace_path = os.path.join("workspaces", task_uuid)
    workspace_path = os.path.join(task_workspace_path, "workspace")
    os.makedirs(workspace_path, exist_ok=True)
    logger.info(f"[{pro_name}] workspace prepared: {workspace_path}")

    test_data = _find_test_data(pro_name)
    if test_data is None:
        return _error_envelope(
            descriptor, task_uuid, workspace_path,
            f"test data not found for pro_name={pro_name}",
        )

    if not test_data.md or not os.path.exists(test_data.md):
        return _error_envelope(
            descriptor, task_uuid, workspace_path,
            f"start.md missing for pro_name={pro_name} (expected at {test_data.md!r})",
        )

    start_md_filename = os.path.basename(test_data.md)
    dest_md = os.path.join(workspace_path, start_md_filename)
    try:
        shutil.copy2(test_data.md, dest_md)
    except Exception as exc:
        return _error_envelope(
            descriptor, task_uuid, workspace_path,
            f"failed to copy start.md: {exc}",
        )
    logger.info(f"[{pro_name}] copied start.md -> {dest_md}")

    if arm == "synergyspec":
        rc, err = _run_synergyspec_init(workspace_path, descriptor)
        if rc != 0:
            logger.error(f"[{pro_name}] synergyspec init failed: {err}")
            return _error_envelope(
                descriptor, task_uuid, workspace_path,
                f"synergyspec init failed: {err}",
            )

    prompt = synergyspec_prompt(start_md_filename) if arm == "synergyspec" else baseline_prompt(start_md_filename)

    exit_code, claude_err, stdout_path, stderr_path = _run_claude_cli(
        workspace_path, prompt, descriptor,
    )

    if exit_code == 0:
        agent_status = "completed"
        envelope_error = ""
    else:
        agent_status = "failed"
        envelope_error = claude_err or f"claude CLI exited with code {exit_code}"
        logger.warning(f"[{pro_name}] {envelope_error}")

    logger.info(f"[{pro_name}] handing workspace to post-processor")
    try:
        post_process_result = post_process_task(task_uuid, workspace_path, test_data, logger)
    except Exception as exc:
        logger.error(f"[{pro_name}] post-processor crashed: {exc}")
        post_process_result = {"status": "error", "task_uuid": task_uuid, "error": str(exc)}

    if post_process_result.get("status") == "success":
        pytest_results = post_process_result.get("pytest_results", {}) or {}
        if pytest_results.get("total", 0) > 0:
            test_score = pytest_results.get("passed", 0)
        else:
            test_score = 0
        final_status = "completed" if agent_status == "completed" else "failed"
    else:
        test_score = 0
        final_status = "failed"

    return {
        "task_uuid": task_uuid,
        "workspace_path": workspace_path,
        "config_path": "",
        "container_id": "",
        "container_name": "",
        "exit_code": exit_code,
        "module_name": descriptor.module_name,
        "pro_name": pro_name,
        "port": 0,
        "logs_length": 0,
        "status": final_status,
        "post_process_result": post_process_result,
        "test_score": test_score,
        "score": test_score,
        "runner": "claude_code",
        "arm": arm,
        "error": envelope_error,
        "claude_stdout_log": stdout_path,
        "claude_stderr_log": stderr_path,
    }
