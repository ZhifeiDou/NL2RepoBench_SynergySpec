import math

from sseval.stats import (
    CellSummary,
    bootstrap_ci,
    compare_modes,
    sample_std,
    sign_test_p,
    summarize_cells,
    wilson_interval,
)


def test_wilson_matches_known_value():
    lo, hi = wilson_interval(8, 10)
    assert 0.49 < lo < 0.50
    assert 0.94 < hi < 0.95


def test_wilson_zero_n():
    lo, hi = wilson_interval(0, 0)
    assert math.isnan(lo) and math.isnan(hi)


def test_bootstrap_degenerate_single_value():
    assert bootstrap_ci([0.7]) == (0.7, 0.7)


def test_bootstrap_deterministic_and_contains_mean():
    xs = [0.5, 0.6, 0.7, 0.8, 0.9]
    a = bootstrap_ci(xs, seed=1)
    b = bootstrap_ci(xs, seed=1)
    assert a == b
    assert a[0] <= sum(xs) / len(xs) <= a[1]


def test_sign_test_symmetry_and_bounds():
    assert sign_test_p(5, 0) < 0.10
    assert sign_test_p(3, 3) == 1.0
    assert math.isnan(sign_test_p(0, 0))


def test_sample_std_small_n():
    assert math.isnan(sample_std([0.5]))


def _row(task, mode, rollout, passed, total, verdict="valid"):
    return {
        "task": task,
        "mode": mode,
        "rollout": str(rollout),
        "passed": passed,
        "failed": total - passed,
        "errors": 0,
        "total": total,
        "passRate": passed / total,
        "verdict": verdict,
    }


def test_summarize_excludes_invalid_rows():
    rows = [
        _row("aiofiles", "synspec", 0, 190, 200),
        _row("aiofiles", "synspec", 1, 180, 200),
        _row("aiofiles", "synspec", 2, 170, 200, verdict="invalid"),
    ]
    cells = summarize_cells(rows)
    assert len(cells) == 1
    assert cells[0].rollouts == 2
    assert cells[0].pooled_total == 400


def test_compare_modes_pairs_only_complete_tasks():
    cells = [
        CellSummary("aiofiles", "synspec", 2, [0.9, 0.8], 340, 400),
        CellSummary("aiofiles", "direct", 2, [0.7, 0.6], 260, 400),
        CellSummary("bleach", "synspec", 2, [0.5, 0.5], 100, 200),
    ]
    cmp = compare_modes(cells)
    assert cmp.tasks == ["aiofiles"]
    assert abs(cmp.deltas[0] - 0.2) < 1e-9
