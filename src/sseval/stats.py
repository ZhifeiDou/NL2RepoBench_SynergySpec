"""Statistics for sseval result analysis. Stdlib only.

Reported interval procedures use a nominal 95% level. Bootstrap uses a seeded
RNG so report generation is deterministic.
"""

from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass
from typing import cast


Z_95 = 1.959963984540054


def mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else float("nan")


def sample_std(xs: list[float]) -> float:
    if len(xs) < 2:
        return float("nan")
    m = mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def wilson_interval(successes: int, n: int, z: float = Z_95) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion (pooled test outcomes)."""
    if (
        isinstance(successes, bool)
        or isinstance(n, bool)
        or not isinstance(successes, int)
        or not isinstance(n, int)
        or successes < 0
        or n < 0
        or successes > n
        or not math.isfinite(z)
        or z <= 0
    ):
        return (float("nan"), float("nan"))
    if n == 0:
        return (float("nan"), float("nan"))
    p = successes / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = (z / denom) * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (max(0.0, center - half), min(1.0, center + half))


def bootstrap_ci(
    xs: list[float], iters: int = 10_000, alpha: float = 0.05, seed: int = 0
) -> tuple[float, float]:
    """Percentile bootstrap CI for the mean of xs.

    Degenerate at small n, and callers must know it: the lower index is
    int((alpha/2) * iters), while the all-minimum resample alone has
    probability 1/n**n (3.7% at n=3, 25% at n=2) — above 2.5%, so the interval
    is EXACTLY (min(xs), max(xs)) for n <= 3 and its true coverage stays well
    under 95% until roughly n=20. That is why every consumer here gates on a
    minimum n of its own (CellSummary.MIN_ROLLOUTS_FOR_CI,
    PairedComparison.significant) instead of reading "excludes zero" off a
    handful of points.
    """
    if not xs:
        return (float("nan"), float("nan"))
    if len(xs) == 1:
        return (xs[0], xs[0])
    rng = random.Random(seed)
    n = len(xs)
    means = sorted(
        sum(xs[rng.randrange(n)] for _ in range(n)) / n for _ in range(iters)
    )
    lo = means[int((alpha / 2) * iters)]
    hi = means[min(iters - 1, int((1 - alpha / 2) * iters))]
    return (lo, hi)


def sign_test_p(positives: int, negatives: int) -> float:
    """Two-sided exact sign test p-value; ties are excluded by the caller."""
    n = positives + negatives
    if n == 0:
        return float("nan")
    k = min(positives, negatives)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2 ** n)
    return min(1.0, 2 * tail)


# ---- Version ordering ----

def version_sort_key(version: str) -> tuple:
    """Natural-sort key for a SynergySpec overlay/SUT version string.

    Plain lexicographic order puts "3.0.10" before "3.0.2", which makes the
    report read as if the experiment ran backwards. Splitting into digit and
    non-digit runs and tagging each chunk keeps int from ever being compared
    to str, and sorts a suffixed build just after its bare base ("3.0.3",
    then "3.0.3-dev.sedfix1"). This is a display order for the table, not a
    semver precedence claim.
    """
    key = []
    for chunk in re.findall(r"\d+|\D+", version or ""):
        if chunk.isdigit():
            key.append((0, int(chunk), ""))
        else:
            key.append((1, 0, chunk))
    return tuple(key)


def row_version(row: dict) -> str:
    """Version of a result row, or "unknown".

    Rows written before the field existed must group on their own rather than
    crashing the report or silently joining a real version's cell — a pooled
    mean across harness versions is the bug this module exists to prevent.
    """
    if not isinstance(row, dict):
        return "unknown"
    return str(row.get("version") or "") or "unknown"


def row_mode(row: dict) -> str:
    """Mode of a result row, or "unknown".

    normalize_mode() emits '' when the mode is absent, so '' and a missing key
    both land in "unknown" instead of forming two look-alike cells.
    """
    if not isinstance(row, dict):
        return "unknown"
    return str(row.get("mode") or "") or "unknown"


def row_experiment(row: dict) -> str:
    """Experiment identity, keeping legacy unstamped rows in their own group."""
    if not isinstance(row, dict):
        return "unknown"
    experiment = str(row.get("experimentId") or "")
    if experiment:
        return experiment
    source = str(row.get("_ssevalSource") or "")
    if source and source != ".":
        return f"legacy/source:{source}"
    return "legacy/unknown"


def row_config_hash(row: dict) -> str:
    """Configuration identity, never inferred from version or mode."""
    if not isinstance(row, dict):
        return "unknown"
    return str(row.get("configHash") or "") or "legacy/unknown"


def row_task(row: dict) -> str:
    """Task dimension normalized to a string after structural validation."""
    if not isinstance(row, dict):
        return "unknown"
    return str(row.get("task") or "") or "unknown"


def versions_present(rows: list[dict]) -> list[str]:
    """Distinct versions across rows, in display order.

    Callers warn when this has more than one entry: rows from different
    versions were produced by different harnesses and are not comparable.
    """
    return sorted({row_version(r) for r in rows}, key=version_sort_key)


@dataclass
class CellSummary:
    """Per-(experiment, config, version, task, mode) rollout summary.

    Campaign and config identity prevent independent runs with the same visible
    version/task/mode/rollout tuple from silently sharing a mean or interval.
    """

    version: str
    task: str
    mode: str
    rollouts: int
    pass_rates: list[float]
    pooled_passed: int
    pooled_total: int
    experiment_id: str = "legacy/unknown"
    config_hash: str = "legacy/unknown"

    @property
    def mean_pass_rate(self) -> float:
        return mean(self.pass_rates)

    @property
    def std(self) -> float:
        return sample_std(self.pass_rates)

    # One rollout is not a sample: there is nothing to resample, so no interval
    # exists. Two is the lowest count at which the bootstrap sees any spread.
    MIN_ROLLOUTS_FOR_CI = 2

    def ci(self, seed: int = 0) -> tuple[float, float]:
        """Bootstrap CI over the rollout pass rates, or NaN below
        MIN_ROLLOUTS_FOR_CI.

        bootstrap_ci() short-circuits a single value to (x, x), and the report
        printed that zero-width bracket under a "95% CI (bootstrap)" header —
        every cell on disk today reads "34.4% [34.4%, 34.4%]", i.e. a rate
        measured with zero uncertainty, from one rollout. NaN renders as "n/a"
        (report.fmt_pct), which is the honest statement. The pooled Wilson
        interval on the same row is the one that still means something at n=1:
        it has the individual test outcomes behind it.
        """
        if len(self.pass_rates) < self.MIN_ROLLOUTS_FOR_CI:
            return (float("nan"), float("nan"))
        return bootstrap_ci(self.pass_rates, seed=seed)

    def wilson(self) -> tuple[float, float]:
        return wilson_interval(self.pooled_passed, self.pooled_total)


@dataclass
class PairedComparison:
    """synspec − direct paired across tasks within one campaign identity.

    Pairing across experiment, config, or version boundaries smuggles those
    changes back into the delta, so each identity gets its own comparison.
    """

    version: str
    tasks: list[str]
    deltas: list[float]  # per-task mean(synspec) − mean(direct)
    experiment_id: str = "legacy/unknown"
    config_hash: str = "legacy/unknown"

    @property
    def mean_delta(self) -> float:
        return mean(self.deltas)

    def ci(self, seed: int = 0) -> tuple[float, float]:
        return bootstrap_ci(self.deltas, seed=seed)

    def sign_test(self) -> float:
        pos = sum(1 for d in self.deltas if d > 0)
        neg = sum(1 for d in self.deltas if d < 0)
        return sign_test_p(pos, neg)

    MIN_PAIRED_TASKS = 3

    def claim_supported(self, seed: int = 0) -> bool:
        """The pre-specified comparative criterion requires enough tasks, an
        exact sign test at p < 0.05, AND a bootstrap CI excluding zero.

        The CI alone was the whole criterion, and on this many tasks it is not
        a 5% test. bootstrap_ci() is forced to (min, max) at n <= 3, so
        "excludes zero" collapses into "all deltas share a sign" — probability
        1/4 under a zero-mean null at n=3 (simulated type-I rate 0.27 at n=3,
        0.19 at n=4, still 0.10 at n=12, nominal only near n=20). The report
        prints the exact sign test on the line directly above this verdict, so
        the old rule could publish "Sign test p-value: 0.250" and "a
        comparative claim is supported" as adjacent lines about the same three
        deltas. Requiring both makes that contradiction impossible, and it
        invents no new threshold: the sign test is simply unattainable below
        n=6 (its smallest two-sided p at n=5 is 0.0625), which is the small-n
        regime the bootstrap cannot police.
        """
        if len(self.deltas) < self.MIN_PAIRED_TASKS:
            return False
        lo, hi = self.ci(seed=seed)
        # NaN (every delta exactly 0, so no signs to test) compares False here,
        # which is the answer that case wants anyway.
        return self.sign_test() < 0.05 and not (lo <= 0.0 <= hi)

    def significant(self, seed: int = 0) -> bool:
        """Backward-compatible alias for :meth:`claim_supported`.

        The report avoids calling this generic criterion "statistical
        significance"; it states both constituent checks explicitly.
        """
        return self.claim_supported(seed=seed)


# ---- Exclusion accounting — every row summarize_cells() drops must be explainable ----

EXCLUSION_REASONS = {
    "degraded": "denominator shortfall the AGENT caused — the graded workspace "
                "collected fewer tests than the scorer declared, which RAISES "
                "passed/total",
    "grading-failed": "denominator shortfall the GRADING RUN caused — the "
                      "scorer exited container-level or measured nothing at "
                      "all; this says nothing about the agent",
    "build-failed": "the build never completed, so there was nothing to grade",
    "invalid": "leak-gate failure, missing/unparseable score, or unparseable verdict",
    "unscoreable": "verdict valid but no pass rate — zero tests were collected",
    "unparseable-rate": "verdict valid and a pass rate IS recorded, but it is "
                        "not a finite number, so it cannot enter a mean",
    "unparseable-count": "verdict valid and the pass rate parses, but passed/"
                         "failed/errors/total contains something that is not a "
                         "non-negative whole number",
    "impossible-counts": "count fields are individually numeric but violate "
                         "passed <= total or total = passed + failed + errors",
    "inconsistent-rate": "passRate is finite and in range but disagrees with "
                         "the recorded passed/total counts",
    "malformed-row": "the loaded record is not an object with scalar dimensions",
    "unknown-verdict": "verdict field missing or outside the known vocabulary",
}


# Exit codes at or above this are docker/container level, never pytest:
# 125 the run never started, 126/127 the command could not be invoked/found,
# 128+N killed by signal N (137 = SIGKILL is the one measured on disk). pytest
# only ever exits 0-5, so treating these as a grading failure can NEVER relabel
# a genuinely failing run as a harness bug.
CONTAINER_EXIT_FLOOR = 125


def grading_failed(row: dict) -> bool:
    """True when the row records the GRADING run failing, not the tests failing.

    The denominator check exists to catch an agent whose broken import shrinks
    collection — that shortfall RAISES passed/total and is the whole point of
    the check. score.py persists an identical-looking row when its OWN run
    failed (docker build never produced an image, an unexpected exception, or
    the container killed mid-suite): passed/failed/errors all 0, a declared
    count intact, and a short or empty denominator. Filing both under one
    reason tells an operator the agent broke something when nothing the agent
    did was measured. Two disjoint signatures, both read off score.py:

      * a container-level exit code (>= CONTAINER_EXIT_FLOOR) — unambiguous
        whatever was collected, because pytest cannot emit one;
      * nothing collected at all under a non-zero exit — pytest cannot report
        failures it never collected, so a zero denominator here means no
        measurement happened. score.py's two early-persist paths write exactly
        this, with the `docker build` return code or a bare 1.

    Exit code 1 with tests collected is an HONEST failing run (pytest ran, some
    tests failed) and must never land here. Rows indexed before scoreExitCode
    existed carry no code at all; they stay in the undifferentiated bucket
    rather than being guessed at.
    """
    if not isinstance(row, dict):
        return False
    code = row.get("scoreExitCode")
    if code is None:
        return False
    try:
        code = int(code)
    except (TypeError, ValueError):
        return False
    if code >= CONTAINER_EXIT_FLOOR:
        return True
    if code == 0:
        return False
    total = row.get("total")
    if total is None:
        return False
    try:
        return int(total) == 0
    except (TypeError, ValueError):
        return False


def numeric_pass_rate(row: dict) -> float | None:
    """The row's passRate as a number a mean can be taken of, else None.

    `passRate is not None` was never the same test as "numeric", but it was the
    test the aggregation predicate used, so a row carrying a present-but-
    non-numeric rate passed the filter and then died inside summarize_cells()'s
    float() — one malformed row aborted the WHOLE report instead of excluding
    itself (reproduced: ValueError: could not convert string to float: 'n/a').
    Such rows are real: "n/a" is what a hand-written or hand-repaired row holds,
    and json.loads accepts a bare NaN/Infinity literal without complaint.

    NaN and infinity are refused for the same reason a string is, one step
    later: they coerce, then silently void every mean and CI of the cell they
    land in, which is worse than a crash because nothing announces it.
    """
    if not isinstance(row, dict):
        return None
    value = row.get("passRate")
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    try:
        rate = float(value)
    except (TypeError, ValueError):
        return None
    return rate if math.isfinite(rate) and 0.0 <= rate <= 1.0 else None


def numeric_count(row: dict, key: str) -> int | None:
    """The row's passed/total as a whole number, or None if it is not one.

    The same lesson as numeric_pass_rate(), one field over: exclusion_reason()
    validated only passRate, so a row with a fine rate and `"passed": "n/a"`
    was ADMITTED and then died inside summarize_cells()'s int() — the whole
    report gone, including the exclusion listing that names the offending row
    (reproduced: ValueError: invalid literal for int() with base 10: 'n/a'; a
    bare NaN, which json.loads accepts, gives "cannot convert float NaN to
    integer" on the same line). Hand-repairing counts in results.jsonl is a
    real practice, so this is reachable without any harness bug.

    Absent is not corrupt: index.py writes int-or-None and pre-schema rows
    carry no counts at all, so a missing/None/empty field still pools as 0 —
    exactly what the `int(row.get(...) or 0)` idiom this replaces did. What is
    refused is a value that is PRESENT and not a count: a string, a bool (an
    int to Python, never a test count), a non-finite float, or a fractional one
    — int() would truncate that last case silently, which is the quiet kind of
    wrong number this module exists to prevent.
    """
    if not isinstance(row, dict):
        return None
    value = row.get(key)
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        return (
            int(value)
            if math.isfinite(value) and value >= 0 and value == int(value)
            else None
        )
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _field_recorded(row: dict, key: str) -> bool:
    return key in row and row.get(key) not in (None, "")


def counts_are_possible(row: dict) -> bool:
    """Whether individually valid count fields obey their joint invariants."""
    if not isinstance(row, dict):
        return False
    passed = numeric_count(row, "passed")
    total = numeric_count(row, "total")
    if passed is None or total is None or passed > total:
        return False

    # Legacy rows may omit failed/errors entirely. Only enforce the full
    # scorer identity when all four fields were actually recorded.
    keys = ("passed", "failed", "errors", "total")
    if all(_field_recorded(row, key) for key in keys):
        failed = numeric_count(row, "failed")
        errors = numeric_count(row, "errors")
        if failed is None or errors is None:
            return False
        if passed + failed + errors != total:
            return False
    return True


def pass_rate_matches_counts(row: dict) -> bool:
    """Whether a recorded rate agrees with recorded passed/total counts."""
    if not isinstance(row, dict):
        return False
    if not all(_field_recorded(row, key) for key in ("passed", "total")):
        return True
    rate = numeric_pass_rate(row)
    passed = numeric_count(row, "passed")
    total = numeric_count(row, "total")
    if rate is None or passed is None or total is None:
        return False
    if total == 0:
        return False
    # index.py persists passRate rounded to six decimals.
    return math.isclose(rate, passed / total, rel_tol=0.0, abs_tol=5.000001e-7)


def exclusion_reason(row: dict) -> str | None:
    """Why this row does not aggregate, or None if it does.

    This is the SINGLE predicate that decides aggregation, so summarize_cells()
    and the report can never drift apart. "unscoreable" is its own bucket
    because a valid row with no passRate is not invalid — the run happened and
    the scorer ran, it just collected nothing. An operator has to be able to
    tell "no data" from "data we refuse to trust".

    "unparseable-rate" is split off "unscoreable" on the same principle: a row
    that records NO rate and a row that records an unusable one are different
    facts about the run, and only the second one says the record itself is
    corrupt. Both are excluded, neither is allowed to reach float().

    "unparseable-count" is the same guarantee for passed/total. It gets its own
    bucket rather than joining "unparseable-rate" because the reason text is
    the operator's diagnosis: telling them the pass RATE is corrupt when the
    rate is fine and a COUNT is not sends them to the wrong field.

    "degraded" splits on grading_failed() for the same reason: it is the one
    bucket whose text makes a CAUSAL claim about the agent, and the harness's
    own failures were landing in it. The split is deliberately confined to that
    bucket — "unscoreable" already names both possibilities without blaming
    anyone, and the other reasons make no claim about cause at all.
    """
    if not isinstance(row, dict):
        return "malformed-row"
    if "_ssevalMalformedRow" in row:
        return "malformed-row"
    dimension_keys = (
        "experimentId",
        "configHash",
        "version",
        "task",
        "mode",
        "rollout",
        "model",
        "seed",
        "egress",
    )
    if any(
        isinstance(row.get(key), (dict, list, tuple, set))
        for key in dimension_keys
    ):
        return "malformed-row"
    verdict = row.get("verdict")
    if verdict == "valid":
        if row.get("passRate") is None:
            return "unscoreable"
        if "denominatorOk" in row and row.get("denominatorOk") is not True:
            return "degraded"
        if numeric_pass_rate(row) is None:
            return "unparseable-rate"
        if any(
            numeric_count(row, key) is None
            for key in ("passed", "failed", "errors", "total")
            if _field_recorded(row, key)
        ):
            return "unparseable-count"
        if not counts_are_possible(row):
            return "impossible-counts"
        if not pass_rate_matches_counts(row):
            return "inconsistent-rate"
        return None
    if verdict == "degraded":
        return "grading-failed" if grading_failed(row) else "degraded"
    if verdict in ("build-failed", "invalid"):
        return verdict
    return "unknown-verdict"


def count_exclusions(rows: list[dict]) -> dict[str, list[dict]]:
    """Bucket the non-aggregating rows by reason, preserving row order.

    Buckets come back in EXCLUSION_REASONS order with any unrecognized reason
    appended last. The accounting invariant
    len(rows) == sum(c.rollouts for c in cells) + sum(map(len, buckets.values()))
    is what makes "no run was excluded without being reported" a checkable
    statement, and report.accounting_lines() checks it on every render: it sums
    both sides, re-derives each independently from exclusion_reason(), and
    prints a mismatch block into the report body rather than asserting (an
    assert vanishes under -O and would suppress the very accounting a reader
    needs when the numbers stop reconciling). Structural agreement here is not
    the guarantee — this function and summarize_cells() sharing one predicate is
    only why the check passes today.
    """
    buckets: dict[str, list[dict]] = {}
    for r in rows:
        reason = exclusion_reason(r)
        if reason is not None:
            buckets.setdefault(reason, []).append(r)
    ordered = {k: buckets[k] for k in EXCLUSION_REASONS if k in buckets}
    for k, v in buckets.items():
        if k not in ordered:
            ordered[k] = v
    return ordered


def summarize_cells(rows: list[dict]) -> list[CellSummary]:
    """Group rows by experiment, config, version, task, and mode.

    Rows are results.jsonl records; only rows with verdict == "valid", a
    numeric passRate and integral passed/total participate — "numeric" and
    "integral" as numeric_pass_rate() and numeric_count() define them, which
    are the same tests exclusion_reason() applies, so nothing that reaches the
    coercions below can fail them. Every other row is bucketed by
    count_exclusions() — callers report the breakdown BY REASON, never a bare
    count.
    """
    cells: dict[tuple[str, str, str, str, str], list[dict]] = {}
    for r in rows:
        if exclusion_reason(r) is not None:
            continue
        cells.setdefault(
            (
                row_experiment(r),
                row_config_hash(r),
                row_version(r),
                row_task(r),
                row_mode(r),
            ),
            [],
        ).append(r)
    out = []
    for (experiment_id, config_hash, version, task, mode), rs in sorted(
        cells.items(),
        key=lambda kv: (
            kv[0][0],
            kv[0][1],
            version_sort_key(kv[0][2]),
            kv[0][3],
            kv[0][4],
        ),
    ):
        out.append(
            CellSummary(
                version=version,
                task=task,
                mode=mode,
                rollouts=len(rs),
                pass_rates=[
                    cast(float, numeric_pass_rate(r))
                    for r in rs
                ],
                pooled_passed=sum(
                    cast(int, numeric_count(r, "passed")) for r in rs
                ),
                pooled_total=sum(
                    cast(int, numeric_count(r, "total")) for r in rs
                ),
                experiment_id=experiment_id,
                config_hash=config_hash,
            )
        )
    return out


def compare_modes(
    cells: list[CellSummary], a: str = "synspec", b: str = "direct"
) -> list[PairedComparison]:
    """One comparison per experiment/config/version — never cross campaigns.

    A comparison is returned for every identity present, including identities
    where nothing pairs: a missing control is a finding to print.
    """
    grouped: dict[
        tuple[str, str, str], dict[str, dict[str, CellSummary]]
    ] = {}
    for c in cells:
        identity = (c.experiment_id, c.config_hash, c.version)
        grouped.setdefault(identity, {}).setdefault(c.task, {})[c.mode] = c
    out = []
    for experiment_id, config_hash, version in sorted(
        grouped,
        key=lambda key: (key[0], key[1], version_sort_key(key[2])),
    ):
        tasks, deltas = [], []
        for task, modes in sorted(
            grouped[(experiment_id, config_hash, version)].items()
        ):
            if a in modes and b in modes:
                tasks.append(task)
                deltas.append(modes[a].mean_pass_rate - modes[b].mean_pass_rate)
        out.append(PairedComparison(
            version=version,
            tasks=tasks,
            deltas=deltas,
            experiment_id=experiment_id,
            config_hash=config_hash,
        ))
    return out
