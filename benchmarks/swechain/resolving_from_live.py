"""Compute SWE-Chain resolving (recall) per chain from live_results.jsonl,
WITHOUT the replay stage.

The self-evolution learn lane writes artifacts into the workspace between
steps (synergyspec-selfevolving/changes/, test-evidence/, *-venv/), so the
recorded step diffs no longer reapply cleanly onto a clean base — the replay
evaluator's `git apply` fails. Resolving = tp/(tp+fn) over upgrade-related
test nodes depends only on the agent's own per-node results (captured live in
live_results.jsonl) and the oracle, NOT on the prev-version replay, so it is
fully recoverable here. Precision/F1 additionally need the prev replay
(regressions on non-upgrade tests) and are therefore not computed this run.

This is a recovery tool, but the number it prints is still a published number,
so it carries the same two obligations as the main lane: (1) no number without
provenance — every record names the arm, the agent dir it was read from and the
leak verdict that attests it; (2) a chain without a literal `clean` leak-gate
verdict is INVALID and is not scored at all.

Run from the SWE-Chain checkout root under its venv:
    python resolving_from_live.py [--arm synspec|direct] [chain ...]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

RESULTS = Path("results")
# SWE-Chain's per-chain oracle tree (baseline + cross test results), resolved
# relative to the checkout this script is run from, exactly as RESULTS is.
ORACLE_DIR = Path("oracle")

# Arm -> agent CLI name, exactly as generate/chain.py keys the output dir and as
# scripts/swechain_eval.sh resolves it. Hardcoding the treatment name here meant
# this tool could only ever report synspec numbers — and reported them with no
# field saying so, so a pasted table could not be traced back to an arm.
ARM_AGENTS = {"synspec": "synergyspec", "direct": "synergyspec-direct"}
DEFAULT_PROVIDER = "openai"
DEFAULT_MODEL = "gpt-5.4-mini"

# Mirrors src/sseval/index.py CLEAN_LEAK_VERDICTS and benchmarks/swechain/
# leak_audit.py's copy of it: an ALLOWLIST. "error", "not-audited" and
# "clean-transcript-only" all mean the gate did not attest this chain.
CLEAN_LEAK_VERDICTS = ("clean",)


def safe_model(model: str) -> str:
    """chain.py's output-dir normalization, so this tool and swechain_eval.sh
    resolve the same directory for the same model id."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", model).strip(".-")


def agent_dir_name(arm: str, provider: str = DEFAULT_PROVIDER,
                   model: str = DEFAULT_MODEL) -> str:
    try:
        agent = ARM_AGENTS[arm]
    except KeyError:
        raise SystemExit(f"unknown arm {arm!r} (expected one of "
                         f"{'/'.join(sorted(ARM_AGENTS))})")
    return f"{agent}-{provider}-{safe_model(model)}"


def leak_verdict(cdir: Path):
    """The chain's recorded leak verdict, or None when there is no readable one.

    None and a non-clean verdict are the SAME answer to the caller (not
    attested); they are distinguished only so the error message can say which.
    """
    path = Path(cdir) / "leak_result.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("verdict")
    except (OSError, ValueError):
        return None


def require_clean_leak_verdict(cdir: Path) -> str:
    """Refuse to score a chain the leak gate has not attested (invariant 3)."""
    verdict = leak_verdict(cdir)
    if verdict not in CLEAN_LEAK_VERDICTS:
        raise ValueError(
            f"leak verdict is {verdict!r}, not 'clean' — refusing to compute a "
            f"metric for an unattested chain; run "
            f"benchmarks/swechain/leak_audit.py --chain-dir {cdir}")
    return verdict


def live_rows(cdir: Path):
    """Rows of live_results.jsonl, minus the steps the harness failed.

    Returns (rows, excluded_steps). task.finalize() writes one row per hidden
    run with `"success": self.success`, so a step the leak gate rejected
    (audit_step -> success=False, chain stops) still has its build/fix_* rows on
    disk. Folding those passes into tp publishes a number that includes a step
    the gate threw out, which is exactly what the gate exists to prevent.
    """
    rows = []
    excluded = []
    text = (Path(cdir) / "live_results.jsonl").read_text(encoding="utf-8")
    for line in text.splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get("success") is False:
            step = f"{r.get('prev_version')}_to_{r.get('next_version')}"
            if step not in excluded:
                excluded.append(step)
            continue
        rows.append(r)
    return rows, excluded


def upgrade_related(oracle_dir: Path, prev_ver: str, next_ver: str):
    # SWE-Chain's own modules are imported lazily: they exist only inside the
    # checkout's venv, and the gate/arm logic above must stay importable (and
    # testable) from the sseval repo without it.
    from validation.test_result import TestRunResult
    from evaluation.comparator import VersionComparator

    baseline = TestRunResult.load(oracle_dir / next_ver / f"v{next_ver}_test_results.json")
    cross = TestRunResult.load(oracle_dir / next_ver / f"v{prev_ver}_cross_test_results.json")
    cmp = VersionComparator(baseline, cross)
    return baseline, (cmp.f2p | cmp.e2p)


def resolving(baseline, curr, upg: set):
    from validation.test_result import TestStatus

    tp = fn = 0
    for nodeid in upg:
        bl = baseline.results.get(nodeid)
        if bl is None or bl.status != TestStatus.PASSED:
            raise ValueError(
                f"oracle upgrade node {nodeid!r} is absent from the next-version "
                "baseline or is not PASS")
        current = curr.results.get(nodeid)
        if current is None:
            # Missing output is not success.  The old recovery script skipped
            # these nodes, shrinking the denominator and turning incomplete
            # test runs into an inflated resolving rate.
            fn += 1
            continue
        st = current.status
        if st == TestStatus.PASSED:
            tp += 1
        else:
            # FAILED/ERROR are the common cases, but skipped/unknown statuses
            # also fail to demonstrate that an expected upgrade node resolves.
            fn += 1
    return tp, fn


def expected_chain_steps(chain_json: dict) -> list[tuple[str, str]]:
    """Return the complete, contiguous successful transition list.

    ``chain.json`` is also the completeness witness.  A killed run can leave a
    syntactically valid prefix on disk; aggregating that prefix produces a
    smaller but plausible number.  Require the chain to start and end where its
    metadata says it does, with no gaps, duplicate transitions, or failed
    steps.
    """
    start = chain_json.get("start_version")
    end = chain_json.get("end_version")
    raw_steps = chain_json.get("chain")
    if not isinstance(start, str) or not start:
        raise ValueError("chain.json has no valid start_version")
    if not isinstance(end, str) or not end:
        raise ValueError("chain.json has no valid end_version")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("chain.json has no steps; chain is incomplete")

    expected: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    cursor = start
    for index, step in enumerate(raw_steps):
        if not isinstance(step, dict):
            raise ValueError(f"chain step {index} is not an object")
        prev_ver = step.get("prev_version")
        next_ver = step.get("next_version")
        transition = (prev_ver, next_ver)
        if not all(isinstance(v, str) and v for v in transition):
            raise ValueError(f"chain step {index} has invalid version metadata")
        if prev_ver != cursor:
            raise ValueError(
                f"chain step {index} starts at {prev_ver!r}; expected {cursor!r}")
        if transition in seen:
            raise ValueError(f"duplicate chain transition {prev_ver} -> {next_ver}")
        if step.get("success") is not True:
            raise ValueError(
                f"chain transition {prev_ver} -> {next_ver} is not successful")
        expected.append(transition)
        seen.add(transition)
        cursor = next_ver

    if cursor != end:
        raise ValueError(
            f"chain stops at {cursor!r}, before declared end_version {end!r}")
    return expected


def chain_resolving(chain: str, arm: str = "synspec",
                    provider: str = DEFAULT_PROVIDER, model: str = DEFAULT_MODEL,
                    results: Path = RESULTS, oracle: Path = None):
    # Lazily imported here for the same reason as in upgrade_related(): the
    # SWE-Chain modules live in the checkout's venv, and the arm/gate logic in
    # this module must stay importable from the sseval repo without it. The name
    # is function-local in every function that uses it — importing it in one and
    # reading it in another is a NameError at the first upgrade-related step.
    from validation.test_result import TestRunResult

    oracle_root = Path(oracle) if oracle is not None else ORACLE_DIR
    agent_dir = agent_dir_name(arm, provider, model)
    cdir = Path(results) / chain / agent_dir
    chain_json = json.loads((cdir / "chain.json").read_text(encoding="utf-8"))
    # chain.json records the arm that produced it. If it disagrees with the arm
    # we were asked for, the dir is mislabelled and stamping either answer into
    # the output would attribute one arm's numbers to the other.
    mode = chain_json.get("mode")
    if mode != arm:
        raise ValueError(f"{cdir}/chain.json says mode={mode!r} but this run "
                         f"was asked for arm {arm!r}")
    verdict = require_clean_leak_verdict(cdir)
    pkg, start, end = chain_json["package"], chain_json["start_version"], chain_json["end_version"]
    oracle_dir = oracle_root / f"{pkg}_{start}_to_{end}"
    expected_steps = expected_chain_steps(chain_json)

    rows, excluded = live_rows(cdir)
    if excluded:
        raise ValueError(
            "live results contain unsuccessful step(s): " + ", ".join(excluded))
    by_step = {}
    for index, row in enumerate(rows):
        try:
            step_key = (row["prev_version"], row["next_version"])
            phase = row["phase"]
        except KeyError as exc:
            raise ValueError(
                f"live_results.jsonl row {index} is missing {exc.args[0]!r}") from exc
        phases = by_step.setdefault(step_key, {})
        if phase in phases:
            raise ValueError(
                f"duplicate live result for {step_key[0]} -> {step_key[1]} "
                f"phase {phase!r}")
        phases[phase] = row

    expected_set = set(expected_steps)
    observed_set = set(by_step)
    missing_steps = [f"{pv}->{nv}" for pv, nv in expected_steps
                     if (pv, nv) not in observed_set]
    unexpected_steps = sorted(observed_set - expected_set)
    if missing_steps:
        raise ValueError(
            "live results are incomplete; missing chain step(s): "
            + ", ".join(missing_steps))
    if unexpected_steps:
        raise ValueError(
            "live results contain transition(s) absent from chain.json: "
            + ", ".join(f"{pv}->{nv}" for pv, nv in unexpected_steps))

    agg = {"build": [0, 0], "build+fix": [0, 0]}
    per_step = []
    for pv, nv in expected_steps:
        phases = by_step[(pv, nv)]
        if "build" not in phases:
            raise ValueError(
                f"live results lack build phase for {pv} -> {nv}")
        baseline, upg = upgrade_related(oracle_dir, pv, nv)
        # build phase
        curr = TestRunResult.from_dict(phases["build"]["run"])
        tp, fn = resolving(baseline, curr, upg)
        if tp + fn != len(upg):
            raise ValueError(
                f"build denominator mismatch for {pv} -> {nv}: "
                f"{tp}+{fn} != {len(upg)}")
        agg["build"][0] += tp
        agg["build"][1] += fn
        # build+fix = last fix phase if any else build
        fixes = sorted((p for p in phases if p.startswith("fix_")),
                       key=lambda p: int(p.split("_")[1]))
        final = phases[fixes[-1]] if fixes else phases.get("build")
        curr = TestRunResult.from_dict(final["run"])
        tp, fn = resolving(baseline, curr, upg)
        if tp + fn != len(upg):
            raise ValueError(
                f"final denominator mismatch for {pv} -> {nv}: "
                f"{tp}+{fn} != {len(upg)}")
        agg["build+fix"][0] += tp
        agg["build+fix"][1] += fn
        rate = tp / (tp + fn) if (tp + fn) else None
        per_step.append((pv, nv, tp, fn, rate, len(upg)))

    def rate(pair):
        tp, fn = pair
        return round(tp / (tp + fn), 4) if (tp + fn) else None

    return {
        "chain": chain,
        # provenance: which arm, which directory, which verdict attests it
        "arm": arm,
        "mode": mode,
        "agent_dir": agent_dir,
        "chain_dir": str(cdir),
        "leak_verdict": verdict,
        "excluded_steps": excluded,
        "build_resolving": rate(agg["build"]),
        "buildfix_resolving": rate(agg["build+fix"]),
        "build_tpfn": agg["build"],
        "buildfix_tpfn": agg["build+fix"],
        "steps_expected": len(expected_steps),
        "steps_scored": len(per_step),
        "per_step": per_step,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="SWE-Chain resolving from live_results.jsonl (no replay).")
    ap.add_argument("chains", nargs="*", help="chain ids; default: all under --results")
    ap.add_argument("--arm", default="synspec", choices=sorted(ARM_AGENTS),
                    help="which arm's results dir to read (default: synspec)")
    ap.add_argument("--provider", default=DEFAULT_PROVIDER)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--results", default=str(RESULTS), type=Path)
    args = ap.parse_args(argv)

    chains = args.chains or sorted(p.name for p in Path(args.results).iterdir() if p.is_dir())
    out = []
    failed = 0
    for c in chains:
        try:
            out.append(chain_resolving(c, args.arm, args.provider, args.model,
                                       args.results))
        except Exception as e:
            # A dropped chain used to be a stderr WARN only, so a table built
            # from this JSON was short a row without saying so. Emit the row as
            # an explicit error and fail the run.
            failed += 1
            print(f"WARN {c}: {e}", file=sys.stderr)
            out.append({"chain": c, "arm": args.arm, "error": f"{e}"})
    print(json.dumps(out, indent=1))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
