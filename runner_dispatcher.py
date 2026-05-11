"""Top-level dispatcher: parse config, probe CLIs, route per-task to runners.

Replaces the per-runner top-level orchestrator. Per-entry `runner` and `arm`
fields select where each task goes; entries without those fields default to
the OpenHands runner / baseline arm, preserving today's behavior.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import time
from typing import Any, Dict, List, Tuple

from logging_config import get_logger
from openhands import openhands_app
from openhands.openhands_app import AppData
from claude_code import claude_app
from claude_code.claude_app import (
    ClaudeTaskDescriptor,
    probe_claude_cli,
    probe_synergyspec_cli,
)

logger = get_logger(__name__)

RUNNER_OPENHANDS = "openhands"
RUNNER_CLAUDE_CODE = "claude_code"
ARM_BASELINE = "baseline"
ARM_SYNERGYSPEC = "synergyspec"


# ---------------------------------------------------------------------------
# Result persistence
# ---------------------------------------------------------------------------

def _sanitize_for_json(result: Dict[str, Any]) -> Dict[str, Any]:
    """Drop non-serializable fields (notably the openhands TestData object)."""
    save_data = dict(result)
    if "test_data" in save_data:
        td = save_data.pop("test_data")
        save_data["test_data_info"] = {
            "pro_name": getattr(td, "proName", None),
            "test_case_count": getattr(td, "testCaseCount", 0),
            "test_shell_count": len(getattr(td, "testShell", []) or []),
            "py_test_file_count": len(getattr(td, "pyTestFileList", []) or []),
        }
    return save_data


def _save_result_json(result: Dict[str, Any]) -> None:
    task_uuid = result.get("task_uuid", "unknown")
    result_dir = "result"
    os.makedirs(result_dir, exist_ok=True)

    save_data = _sanitize_for_json(result)
    save_data.setdefault("runner", RUNNER_OPENHANDS)
    save_data.setdefault("arm", ARM_BASELINE)
    save_data["saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    result_path = os.path.join(result_dir, f"{task_uuid}.json")
    try:
        with open(result_path, "w", encoding="utf-8") as f:
            json.dump(save_data, f, indent=2, ensure_ascii=False, default=str)
        logger.info(f"saved result: {result_path}")
    except Exception as exc:
        logger.error(f"failed to save result {result_path}: {exc}")


# ---------------------------------------------------------------------------
# Descriptor building
# ---------------------------------------------------------------------------

def _normalize(value: str, default: str) -> str:
    if not value:
        return default
    return str(value).strip().lower()


def _build_descriptors(config: Dict[str, Any]) -> List[Tuple[str, Any, str]]:
    """Walk config.startPro and produce a list of (runner, descriptor, arm)."""
    descriptors: List[Tuple[str, Any, str]] = []
    openhands_port_index = 0

    for pro in config.get("startPro", []) or []:
        module_name = pro.get("moduleName", "") or ""
        pro_name_list = pro.get("proNameList", []) or []
        base_url = pro.get("baseUrl") or pro.get("base_url") or ""
        sk = pro.get("sk", "") or ""
        runner = _normalize(pro.get("runner", ""), RUNNER_OPENHANDS)
        arm = _normalize(pro.get("arm", ""), ARM_BASELINE)
        claude_timeout = int(pro.get("claude_timeout_seconds",
                                     claude_app.DEFAULT_CLAUDE_TIMEOUT_SECONDS))
        synergyspec_bin = pro.get("synergyspec_bin")
        claude_bin = pro.get("claude_bin")
        claude_extra_args = pro.get("claude_extra_args") or []

        for pro_name in pro_name_list:
            if runner == RUNNER_OPENHANDS:
                ad = AppData(module_name, base_url, sk,
                             openhands_port_index + 3000, bo_size=1)
                ad.pro_name_list.append(pro_name)
                descriptors.append((RUNNER_OPENHANDS, ad, ARM_BASELINE))
                openhands_port_index += 1
            elif runner == RUNNER_CLAUDE_CODE:
                desc = ClaudeTaskDescriptor(
                    pro_name=pro_name,
                    arm=arm if arm in (ARM_BASELINE, ARM_SYNERGYSPEC) else ARM_BASELINE,
                    module_name=module_name,
                    base_url=base_url,
                    sk=sk,
                    claude_timeout_seconds=claude_timeout,
                    claude_extra_args=list(claude_extra_args),
                    synergyspec_bin=synergyspec_bin,
                    claude_bin=claude_bin,
                )
                descriptors.append((RUNNER_CLAUDE_CODE, desc, desc.arm))
            else:
                descriptors.append((
                    "unknown",
                    {
                        "runner": runner,
                        "pro_name": pro_name,
                        "module_name": module_name,
                        "arm": arm,
                    },
                    arm,
                ))
    return descriptors


# ---------------------------------------------------------------------------
# Prerequisite probing
# ---------------------------------------------------------------------------

def _probe_prereqs(descriptors: List[Tuple[str, Any, str]]) -> set:
    """Return a set of abort keys: {'claude_code', 'claude_code:synergyspec'}."""
    needs_claude = any(r == RUNNER_CLAUDE_CODE for r, _, _ in descriptors)
    needs_synergyspec = any(
        r == RUNNER_CLAUDE_CODE and a == ARM_SYNERGYSPEC
        for r, _, a in descriptors
    )
    aborted: set = set()

    if needs_claude:
        ok, info = probe_claude_cli()
        if not ok:
            logger.error(f"prereq missing: claude CLI: {info}")
            aborted.add(RUNNER_CLAUDE_CODE)
        else:
            logger.info(f"prereq OK: claude CLI ({info})")

    if needs_synergyspec:
        ok, info = probe_synergyspec_cli()
        if not ok:
            logger.error(f"prereq missing: synergyspec CLI: {info}")
            aborted.add(f"{RUNNER_CLAUDE_CODE}:{ARM_SYNERGYSPEC}")
        else:
            logger.info(f"prereq OK: synergyspec CLI ({info})")

    return aborted


def _synthetic_error_envelope(runner: str, descriptor: Any, arm: str, msg: str) -> Dict[str, Any]:
    if isinstance(descriptor, ClaudeTaskDescriptor):
        pro_name = descriptor.pro_name
        module_name = descriptor.module_name
    elif isinstance(descriptor, dict):
        pro_name = descriptor.get("pro_name", "unknown")
        module_name = descriptor.get("module_name", "")
    else:
        pro_name = "unknown"
        module_name = ""
    return {
        "task_uuid": f"{pro_name}_{arm}",
        "pro_name": pro_name,
        "module_name": module_name,
        "status": "error",
        "error": msg,
        "runner": runner,
        "arm": arm,
        "test_score": 0,
        "score": 0,
    }


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

def _dispatch(runner: str, descriptor: Any, arm: str) -> Dict[str, Any]:
    if runner == RUNNER_OPENHANDS:
        result = openhands_app.start_app(descriptor)
        if result is None:
            return _synthetic_error_envelope(
                RUNNER_OPENHANDS, descriptor, arm,
                "openhands start_app returned None",
            )
        result.setdefault("runner", RUNNER_OPENHANDS)
        result.setdefault("arm", arm)
        return result
    if runner == RUNNER_CLAUDE_CODE:
        return claude_app.start_app(descriptor)
    return _synthetic_error_envelope(
        runner, descriptor, arm,
        f"Unknown runner: {runner!r}",
    )


def _log_result_summary(result: Dict[str, Any]) -> None:
    logger.info("=" * 60)
    logger.info(f"Task: {result.get('task_uuid', 'unknown')}")
    logger.info(f"  runner: {result.get('runner', 'unknown')}  arm: {result.get('arm', 'unknown')}")
    logger.info(f"  pro_name: {result.get('pro_name', 'unknown')}  status: {result.get('status', 'unknown')}")
    logger.info(f"  test_score: {result.get('test_score', 0)}")
    pp = result.get("post_process_result") or {}
    pytest_results = pp.get("pytest_results") or {}
    if pytest_results:
        logger.info(
            f"  pytest: passed={pytest_results.get('passed', 0)} "
            f"failed={pytest_results.get('failed', 0)} "
            f"errors={pytest_results.get('errors', 0)} "
            f"total={pytest_results.get('total', 0)} "
            f"rate={pytest_results.get('success_rate', 0.0):.2%}"
        )
    if result.get("error"):
        logger.info(f"  error: {result['error']}")
    logger.info("=" * 60)


# ---------------------------------------------------------------------------
# Public entry
# ---------------------------------------------------------------------------

def start_batch(config: Dict[str, Any]) -> None:
    """Parse config, probe prereqs, dispatch tasks, save results."""
    logger.info("runner_dispatcher.start_batch starting")
    max_pool_size = int(config.get("max_pool_size", 10))
    logger.info(f"max_pool_size={max_pool_size}")

    descriptors = _build_descriptors(config)
    if not descriptors:
        logger.warning("config produced no task descriptors; nothing to do")
        return

    aborted = _probe_prereqs(descriptors)

    runnable: List[Tuple[str, Any, str]] = []
    for runner, desc, arm in descriptors:
        if runner == RUNNER_CLAUDE_CODE and RUNNER_CLAUDE_CODE in aborted:
            err = _synthetic_error_envelope(
                runner, desc, arm,
                "claude CLI prerequisite missing; task aborted at dispatch",
            )
            _save_result_json(err)
            continue
        if (
            runner == RUNNER_CLAUDE_CODE
            and arm == ARM_SYNERGYSPEC
            and f"{RUNNER_CLAUDE_CODE}:{ARM_SYNERGYSPEC}" in aborted
        ):
            err = _synthetic_error_envelope(
                runner, desc, arm,
                "synergyspec CLI prerequisite missing; task aborted at dispatch",
            )
            _save_result_json(err)
            continue
        if runner == "unknown":
            err = _synthetic_error_envelope(
                runner, desc, arm,
                f"Unknown runner {desc.get('runner', runner)!r}; task aborted at dispatch",
            )
            _save_result_json(err)
            continue
        runnable.append((runner, desc, arm))

    if not runnable:
        logger.warning("no runnable tasks after prereq checks")
        return

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_pool_size) as executor:
        futures = [executor.submit(_dispatch, r, d, a) for r, d, a in runnable]
        for fut in concurrent.futures.as_completed(futures):
            try:
                result = fut.result()
            except Exception as exc:
                logger.error(f"worker raised: {exc}")
                continue
            if result is None:
                logger.info("worker returned None")
                continue
            _log_result_summary(result)
            _save_result_json(result)

    logger.info("runner_dispatcher.start_batch done")
