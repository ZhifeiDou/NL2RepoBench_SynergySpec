"""sseval — single entry point dispatching to the pipeline stages.

Each stage is also runnable as `python -m sseval.<module>`. The stage list in
--help is GENERATED from STAGES (see stage_help): the hand-maintained list that
used to live in this docstring had drifted, silently omitting `run` — the one
command README.md and docs/REPRODUCING.md tell a reader to type.

The containerized build stage lives in scripts/ss_build.sh (bash, drives
docker); see docs/REPRODUCING.md for the full run recipe.
"""

from __future__ import annotations

import sys

from . import episode, evidence, index, leak_gate, purity, report, run, score, smoke, trajectory

STAGES = {
    "run": run.main,
    "purity": purity.main,
    "score": score.main,
    "leak-gate": leak_gate.main,
    "trajectory": trajectory.main,
    "episode": episode.main,
    "evidence": evidence.main,
    "smoke": smoke.main,
    "index": index.main,
    "report": report.main,
}

# One line per dispatchable stage, keyed by the name STAGES accepts. A stage
# with no entry here still prints (with a placeholder) rather than vanishing
# from --help, which is the failure mode this table replaces.
STAGE_DESCRIPTIONS = {
    "run": "orchestrate a whole experiment: every stage below, per (task, mode, rollout) cell",
    "purity": "assert the agent workspace contains only the task seed",
    "score": "grade a finished workspace in the task's grading container",
    "leak-gate": "scan workspace + transcript for contamination",
    "trajectory": "export the agent trajectory from the opencode session store",
    "episode": "assemble objective.json / diagnosis.json for the learn loop",
    "evidence": "aggregate SynergySpec change evidence across runs",
    "smoke": "feature-level PASS/WARN/FAIL assertions for a run",
    "index": "index a finalized run into results.jsonl + manifest",
    "report": "regenerate result tables from results.jsonl (results-as-data)",
}


def stage_help() -> str:
    """The printed stage list, derived from STAGES so it cannot drift."""
    width = max(len(stage) for stage in STAGES)
    return "\n".join(
        f"  {stage:<{width}}  {STAGE_DESCRIPTIONS.get(stage, '(undocumented stage)')}"
        for stage in STAGES
    )


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        print("Stages:")
        print(stage_help())
        print()
        print("usage: sseval <stage> [stage args...]   (stage --help for details)")
        return 0
    stage = argv[0]
    if stage not in STAGES:
        print(f"error: unknown stage {stage!r}; choose from {', '.join(STAGES)}", file=sys.stderr)
        return 2
    return int(STAGES[stage](argv[1:]) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
