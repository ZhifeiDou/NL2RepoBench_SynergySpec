"""Statistics for sseval result analysis. Stdlib only.

All confidence intervals default to 95%. Bootstrap uses a seeded RNG so
report generation is deterministic.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass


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
    """Percentile bootstrap CI for the mean of xs."""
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


@dataclass
class CellSummary:
    """Per-(task, mode) rollout summary."""

    task: str
    mode: str
    rollouts: int
    pass_rates: list[float]
    pooled_passed: int
    pooled_total: int

    @property
    def mean_pass_rate(self) -> float:
        return mean(self.pass_rates)

    @property
    def std(self) -> float:
        return sample_std(self.pass_rates)

    def ci(self, seed: int = 0) -> tuple[float, float]:
        return bootstrap_ci(self.pass_rates, seed=seed)

    def wilson(self) -> tuple[float, float]:
        return wilson_interval(self.pooled_passed, self.pooled_total)


@dataclass
class PairedComparison:
    """synspec − direct paired across tasks (mean-per-cell pairing)."""

    tasks: list[str]
    deltas: list[float]  # per-task mean(synspec) − mean(direct)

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

    def significant(self, seed: int = 0) -> bool:
        """A comparative claim requires >= MIN_PAIRED_TASKS paired tasks AND a
        bootstrap CI excluding zero — a CI over 1-2 deltas is degenerate."""
        if len(self.deltas) < self.MIN_PAIRED_TASKS:
            return False
        lo, hi = self.ci(seed=seed)
        return not (lo <= 0.0 <= hi)


def summarize_cells(rows: list[dict]) -> list[CellSummary]:
    """Group indexed result rows into per-(task, mode) summaries.

    Rows are results.jsonl records; only rows with verdict == "valid" and a
    numeric passRate participate. Callers report the excluded count.
    """
    cells: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        if r.get("verdict") != "valid" or r.get("passRate") is None:
            continue
        cells.setdefault((r["task"], r.get("mode") or "unknown"), []).append(r)
    out = []
    for (task, mode), rs in sorted(cells.items()):
        out.append(
            CellSummary(
                task=task,
                mode=mode,
                rollouts=len(rs),
                pass_rates=[float(r["passRate"]) for r in rs],
                pooled_passed=sum(int(r.get("passed") or 0) for r in rs),
                pooled_total=sum(int(r.get("total") or 0) for r in rs),
            )
        )
    return out


def compare_modes(
    cells: list[CellSummary], a: str = "synspec", b: str = "direct"
) -> PairedComparison:
    by_task: dict[str, dict[str, CellSummary]] = {}
    for c in cells:
        by_task.setdefault(c.task, {})[c.mode] = c
    tasks, deltas = [], []
    for task, modes in sorted(by_task.items()):
        if a in modes and b in modes:
            tasks.append(task)
            deltas.append(modes[a].mean_pass_rate - modes[b].mean_pass_rate)
    return PairedComparison(tasks=tasks, deltas=deltas)
