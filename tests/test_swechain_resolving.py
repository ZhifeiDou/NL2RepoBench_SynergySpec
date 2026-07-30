"""Fail-closed denominator and completeness checks for live SWE-Chain recovery."""

from __future__ import annotations

import json
import sys
from enum import Enum
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "benchmarks" / "swechain"))

import resolving_from_live as live  # noqa: E402


class Status(Enum):
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"


def _install_test_result_stub(monkeypatch):
    validation = ModuleType("validation")
    test_result = ModuleType("validation.test_result")
    test_result.TestStatus = Status

    class TestRunResult:
        @staticmethod
        def from_dict(data):
            return SimpleNamespace(
                results={
                    nodeid: SimpleNamespace(status=Status[value])
                    for nodeid, value in data["results"].items()
                })

    test_result.TestRunResult = TestRunResult
    validation.test_result = test_result
    monkeypatch.setitem(sys.modules, "validation", validation)
    monkeypatch.setitem(sys.modules, "validation.test_result", test_result)


def _result(**statuses):
    return SimpleNamespace(
        results={
            nodeid: SimpleNamespace(status=status)
            for nodeid, status in statuses.items()
        })


def test_missing_expected_node_is_a_false_negative(monkeypatch):
    _install_test_result_stub(monkeypatch)
    baseline = _result(a=Status.PASSED, b=Status.PASSED)
    current = _result(a=Status.PASSED)

    assert live.resolving(baseline, current, {"a", "b"}) == (1, 1)


def test_every_nonpass_status_is_a_false_negative(monkeypatch):
    _install_test_result_stub(monkeypatch)
    baseline = _result(a=Status.PASSED, b=Status.PASSED, c=Status.PASSED)
    current = _result(a=Status.FAILED, b=Status.ERROR, c=Status.SKIPPED)

    assert live.resolving(baseline, current, {"a", "b", "c"}) == (0, 3)


def test_chain_metadata_must_reach_declared_end():
    truncated = {
        "start_version": "1.0",
        "end_version": "1.2",
        "chain": [{
            "prev_version": "1.0",
            "next_version": "1.1",
            "success": True,
        }],
    }
    with pytest.raises(ValueError, match="before declared end_version"):
        live.expected_chain_steps(truncated)


def test_chain_metadata_must_be_contiguous_and_successful():
    discontinuous = {
        "start_version": "1.0",
        "end_version": "1.2",
        "chain": [
            {"prev_version": "1.0", "next_version": "1.1", "success": True},
            {"prev_version": "1.0", "next_version": "1.2", "success": True},
        ],
    }
    with pytest.raises(ValueError, match="expected '1.1'"):
        live.expected_chain_steps(discontinuous)

    failed = {
        "start_version": "1.0",
        "end_version": "1.1",
        "chain": [
            {"prev_version": "1.0", "next_version": "1.1", "success": False},
        ],
    }
    with pytest.raises(ValueError, match="is not successful"):
        live.expected_chain_steps(failed)


def test_live_results_must_cover_every_chain_step(tmp_path, monkeypatch):
    _install_test_result_stub(monkeypatch)
    chain = "demo_1.0_to_1.2"
    cdir = (
        tmp_path / chain
        / live.agent_dir_name("synspec", "openai", "gpt-5.4-mini")
    )
    cdir.mkdir(parents=True)
    (cdir / "chain.json").write_text(json.dumps({
        "package": "demo",
        "start_version": "1.0",
        "end_version": "1.2",
        "mode": "synspec",
        "chain": [
            {"prev_version": "1.0", "next_version": "1.1", "success": True},
            {"prev_version": "1.1", "next_version": "1.2", "success": True},
        ],
    }), encoding="utf-8")
    (cdir / "leak_result.json").write_text(
        json.dumps({"verdict": "clean"}), encoding="utf-8")
    (cdir / "live_results.jsonl").write_text(json.dumps({
        "prev_version": "1.0",
        "next_version": "1.1",
        "phase": "build",
        "success": True,
        "run": {"results": {"node": "PASSED"}},
    }) + "\n", encoding="utf-8")

    monkeypatch.setattr(
        live, "upgrade_related",
        lambda *_: (_result(node=Status.PASSED), {"node"}))

    with pytest.raises(ValueError, match="missing chain step"):
        live.chain_resolving(chain, results=tmp_path)


def test_chain_mode_is_required_for_provenance(tmp_path, monkeypatch):
    _install_test_result_stub(monkeypatch)
    chain = "demo_1.0_to_1.1"
    cdir = tmp_path / chain / live.agent_dir_name("synspec")
    cdir.mkdir(parents=True)
    (cdir / "chain.json").write_text(json.dumps({
        "package": "demo",
        "start_version": "1.0",
        "end_version": "1.1",
        "chain": [
            {"prev_version": "1.0", "next_version": "1.1", "success": True},
        ],
    }), encoding="utf-8")

    with pytest.raises(ValueError, match=r"mode=None"):
        live.chain_resolving(chain, results=tmp_path)
