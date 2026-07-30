import ast
import inspect
import json
import math
import random
from pathlib import Path

from sseval import report
from sseval.stats import (
    CONTAINER_EXIT_FLOOR,
    EXCLUSION_REASONS,
    Z_95,
    CellSummary,
    PairedComparison,
    bootstrap_ci,
    compare_modes,
    count_exclusions,
    exclusion_reason,
    grading_failed,
    numeric_count,
    numeric_pass_rate,
    counts_are_possible,
    pass_rate_matches_counts,
    sample_std,
    sign_test_p,
    summarize_cells,
    version_sort_key,
    versions_present,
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


# ---- The bootstrap's own arithmetic: a CI that never resamples must FAIL here ----

def test_bootstrap_interval_has_width_when_the_sample_has_spread():
    """A bootstrap that stopped resampling — no RNG, or sampling WITHOUT
    replacement, which on n draws from n is only ever a permutation — returns
    lo == hi == mean(xs) for every input. Mutating stats.py that way left the
    whole suite green, because the only assertions here were `a == b` and
    `lo <= mean <= hi`, both of which a zero-width interval satisfies."""
    xs = [0.5, 0.6, 0.7, 0.8, 0.9]
    lo, hi = bootstrap_ci(xs, seed=1)
    m = sum(xs) / len(xs)
    assert lo < m < hi  # strict on BOTH sides: (m, m) is what the mutant gives
    assert hi - lo > 0.05


def test_bootstrap_resamples_with_replacement():
    """Only with-replacement resampling can draw the same element n times, so
    only it can push the interval out to the extremes of the sample. Without
    replacement every resample is a permutation of xs and every bootstrap mean
    is 0.5 here, giving (0.5, 0.5)."""
    lo, hi = bootstrap_ci([0.0, 1.0], seed=3)
    assert (lo, hi) == (0.0, 1.0)
    assert (lo, hi) != (0.5, 0.5)


def test_bootstrap_agrees_with_the_normal_approximation_on_a_large_sample():
    """The percentile bootstrap has no closed form, but at n=200 it has to land
    on the analytic normal interval for the mean. An off-by-one in the
    percentile indices (a whole 0.01% of the distribution) or a degraded RNG
    would not."""
    rng = random.Random(7)
    xs = [rng.gauss(0.5, 0.1) for _ in range(200)]
    m = sum(xs) / len(xs)
    half = Z_95 * sample_std(xs) / math.sqrt(len(xs))
    lo, hi = bootstrap_ci(xs, seed=11)
    assert abs(lo - (m - half)) < 0.002
    assert abs(hi - (m + half)) < 0.002
    assert half > 0.01  # the agreement above is not two zeros matching


def test_bootstrap_covers_a_known_mean_at_a_believable_rate():
    """Coverage, measured rather than assumed: 120 samples of n=20 drawn from a
    known mean, all seeds fixed so the number is reproducible. A zero-width or
    otherwise broken interval collapses this toward 0."""
    rng = random.Random(99)
    covered = 0
    for i in range(120):
        sample = [rng.gauss(0.5, 0.1) for _ in range(20)]
        lo, hi = bootstrap_ci(sample, iters=1000, seed=i)
        covered += lo <= 0.5 <= hi
    assert 0.85 <= covered / 120 <= 0.99


def test_bootstrap_is_forced_to_min_max_at_three_points():
    """Not a style note — the fact PairedComparison.significant() is built on.
    P(all-minimum resample) = 1/27 at n=3, above the 2.5% percentile index, so
    the interval cannot be anything but (min, max) however the deltas are
    spread; "the CI excludes zero" is then only "the deltas share a sign"."""
    lo, hi = bootstrap_ci([0.001, 0.002, 0.003], seed=0)
    assert (round(lo, 12), round(hi, 12)) == (0.001, 0.003)
    lo, hi = bootstrap_ci([0.0, 0.0, 3.0], seed=5)
    assert (lo, hi) == (0.0, 3.0)


def test_sign_test_symmetry_and_bounds():
    assert sign_test_p(5, 0) < 0.10
    assert sign_test_p(3, 3) == 1.0
    assert math.isnan(sign_test_p(0, 0))


def test_sample_std_small_n():
    assert math.isnan(sample_std([0.5]))


_UNSET = object()


def _row(
    version, task, mode, rollout, passed, total, verdict="valid",
    reported=_UNSET,
):
    if reported is _UNSET:
        reported = total
    return {
        "version": version,
        "task": task,
        "mode": mode,
        "rollout": str(rollout),
        "passed": passed,
        "failed": total - passed,
        "errors": 0,
        "total": total,
        "passRate": (passed / total) if total else None,
        "reportedCount": reported,
        "denominatorOk": None if reported is None else (total == reported),
        "verdict": verdict,
    }


def test_summarize_excludes_invalid_rows():
    rows = [
        _row("3.0.2", "aiofiles", "synspec", 0, 190, 200),
        _row("3.0.2", "aiofiles", "synspec", 1, 180, 200),
        _row("3.0.2", "aiofiles", "synspec", 2, 170, 200, verdict="invalid"),
    ]
    cells = summarize_cells(rows)
    assert len(cells) == 1
    assert cells[0].rollouts == 2
    assert cells[0].pooled_total == 400
    assert cells[0].version == "3.0.2"


def test_recorded_but_unattested_denominator_cannot_aggregate():
    row = _row("3.0.3", "aiofiles", "synspec", 0, 1, 2)
    row["denominatorOk"] = None
    assert exclusion_reason(row) == "degraded"
    assert summarize_cells([row]) == []


def test_compare_modes_pairs_only_complete_tasks():
    cells = [
        CellSummary("3.0.2", "aiofiles", "synspec", 2, [0.9, 0.8], 340, 400),
        CellSummary("3.0.2", "aiofiles", "direct", 2, [0.7, 0.6], 260, 400),
        CellSummary("3.0.2", "bleach", "synspec", 2, [0.5, 0.5], 100, 200),
    ]
    comparisons = compare_modes(cells)
    assert len(comparisons) == 1
    assert comparisons[0].version == "3.0.2"
    assert comparisons[0].tasks == ["aiofiles"]
    assert abs(comparisons[0].deltas[0] - 0.2) < 1e-9


# ---- Version dimension ----

def test_summarize_keeps_versions_separate():
    """The reproduced regression: two harness versions pooled into one cell
    yielded 'aiofiles | synspec | 2 | 40.5% | CI [0.0%, 81.0%]'."""
    rows = [
        _row("3.0.2", "aiofiles", "synspec", 0, 0, 200),
        _row("3.0.3-dev.sedfix1", "aiofiles", "synspec", 0, 162, 200),
    ]
    rows[0]["passRate"] = 0.0
    rows[1]["passRate"] = 0.81
    cells = summarize_cells(rows)
    assert len(cells) == 2
    assert all(c.rollouts == 1 for c in cells)
    assert not any(abs(c.mean_pass_rate - 0.405) < 0.01 for c in cells)


def test_cells_sorted_by_natural_version_order():
    rows = [
        _row("3.0.10", "aiofiles", "synspec", 0, 1, 2),
        _row("3.0.2", "aiofiles", "synspec", 0, 1, 2),
        _row("3.0.3", "aiofiles", "synspec", 0, 1, 2),
        _row("3.0.3-dev.sedfix1", "aiofiles", "synspec", 0, 1, 2),
    ]
    cells = summarize_cells(rows)
    assert [c.version for c in cells] == [
        "3.0.2",
        "3.0.3",
        "3.0.3-dev.sedfix1",
        "3.0.10",
    ]


def test_version_sort_key_orders_numerically():
    versions = ["3.1.0", "unknown", "3.0.10", "3.0.2", "", "3.0.3-dev.sedfix1", "3.0.3"]
    assert sorted(versions, key=version_sort_key) == [
        "",
        "3.0.2",
        "3.0.3",
        "3.0.3-dev.sedfix1",
        "3.0.10",
        "3.1.0",
        "unknown",
    ]


def test_versions_present_dedupes_and_orders():
    rows = [
        _row("3.0.10", "aiofiles", "synspec", 0, 1, 2),
        _row("3.0.2", "aiofiles", "synspec", 0, 1, 2),
        _row("3.0.2", "bleach", "synspec", 0, 1, 2),
        {"task": "legacy", "passRate": 0.5, "verdict": "valid"},
    ]
    assert versions_present(rows) == ["3.0.2", "3.0.10", "unknown"]


# ---- Legacy rows must degrade, never crash ----

def test_legacy_row_without_version_or_mode_does_not_crash():
    rows = [{"task": "aiofiles", "passed": 1, "total": 2, "passRate": 0.5, "verdict": "valid"}]
    cells = summarize_cells(rows)
    assert len(cells) == 1
    assert cells[0].version == "unknown"
    assert cells[0].mode == "unknown"
    assert count_exclusions(rows) == {}


def test_legacy_row_with_empty_mode_folds_into_unknown():
    rows = [
        {"task": "aiofiles", "mode": "", "passed": 1, "total": 2, "passRate": 0.5,
         "verdict": "valid"},
        {"task": "aiofiles", "passed": 1, "total": 2, "passRate": 0.5, "verdict": "valid"},
    ]
    cells = summarize_cells(rows)
    assert len(cells) == 1
    assert cells[0].rollouts == 2


# ---- Exclusion accounting ----

def test_count_exclusions_by_reason():
    rows = [
        _row("3.0.2", "a", "synspec", 0, 1, 2),
        _row("3.0.2", "b", "synspec", 0, 1, 2, verdict="degraded", reported=4),
        _row("3.0.2", "c", "synspec", 0, 1, 2, verdict="build-failed"),
        _row("3.0.2", "d", "synspec", 0, 1, 2, verdict="invalid"),
        _row("3.0.2", "e", "synspec", 0, 0, 0),
    ]
    buckets = count_exclusions(rows)
    assert set(buckets) == {"degraded", "build-failed", "invalid", "unscoreable"}
    assert all(len(v) == 1 for v in buckets.values())
    assert list(buckets) == ["degraded", "build-failed", "invalid", "unscoreable"]


def test_unscoreable_is_not_bucketed_as_invalid():
    assert exclusion_reason({"verdict": "valid", "passRate": None}) == "unscoreable"
    assert exclusion_reason({"verdict": "valid", "passRate": 0.0}) is None


def test_unknown_verdict_bucketed_not_crashed():
    rows = [{"task": "a", "passRate": 0.5}, {"task": "b", "passRate": 0.5, "verdict": "weird"}]
    buckets = count_exclusions(rows)
    assert list(buckets) == ["unknown-verdict"]
    assert len(buckets["unknown-verdict"]) == 2


def test_exclusion_accounting_is_total():
    """The invariant the report header prints; guards summarize_cells and
    count_exclusions drifting apart."""
    rows = [
        _row("3.0.2", "a", "synspec", 0, 1, 2),
        _row("3.0.3", "a", "synspec", 0, 1, 2),
        _row("3.0.2", "b", "synspec", 0, 1, 2, verdict="degraded", reported=9),
        _row("3.0.2", "c", "synspec", 0, 1, 2, verdict="build-failed"),
        _row("3.0.2", "d", "synspec", 0, 1, 2, verdict="invalid"),
        _row("3.0.2", "e", "synspec", 0, 0, 0),
        {"task": "legacy"},
    ]
    aggregated = sum(c.rollouts for c in summarize_cells(rows))
    excluded = sum(len(v) for v in count_exclusions(rows).values())
    assert len(rows) == aggregated + excluded


def test_degraded_row_is_excluded_from_cells():
    rows = [
        _row("3.0.2", "a", "synspec", 0, 1, 2),
        _row("3.0.2", "a", "synspec", 1, 2, 2, verdict="degraded", reported=9),
    ]
    cells = summarize_cells(rows)
    assert len(cells) == 1
    assert cells[0].pass_rates == [0.5]
    assert cells[0].pooled_total == 2


# ---- Denominator shortfall: the AGENT's cause vs the GRADING HARNESS's ----

def _agent_shortfall():
    """Measured shape of runs/3.0.2/bleach: pytest ran and 118 tests failed,
    but only 186 of a declared 448 were collected — the agent's own workspace
    shrank the denominator, which RAISES passed/total."""
    return dict(
        _row("3.0.2", "bleach", "synspec", 0, 64, 186, verdict="degraded",
             reported=448),
        scoreExitCode=1,
    )


def _grading_failure():
    """Measured shape of runs/3.0.2/jsonlines: the grading container was
    SIGKILLed, so score.py persisted 0 collected against a declared 27."""
    return dict(
        _row("3.0.2", "jsonlines", "synspec", 0, 0, 0, verdict="degraded",
             reported=27),
        scoreExitCode=137,
    )


def test_container_level_exit_code_is_a_grading_failure():
    assert grading_failed(_grading_failure())
    assert exclusion_reason(_grading_failure()) == "grading-failed"


def test_honest_failing_run_is_never_blamed_on_the_harness():
    """Getting this backwards is the expensive direction: exit 1 with tests
    collected is pytest reporting real failures, not a harness bug."""
    assert not grading_failed(_agent_shortfall())
    assert exclusion_reason(_agent_shortfall()) == "degraded"


def test_nothing_collected_under_a_nonzero_exit_is_a_grading_failure():
    """score.py's docker-build-failure and unexpected-exception paths persist
    total_collected=0 with a bare 1; pytest cannot report failures on tests it
    never collected, so a zero denominator there means nothing was measured."""
    row = dict(_row("3.0.2", "cattrs", "synspec", 0, 0, 0, verdict="degraded",
                    reported=211), scoreExitCode=1)
    assert grading_failed(row)
    assert exclusion_reason(row) == "grading-failed"


def test_exit_zero_is_not_a_grading_failure():
    row = dict(_row("3.0.2", "cattrs", "synspec", 0, 0, 0, verdict="degraded",
                    reported=211), scoreExitCode=0)
    assert not grading_failed(row)
    assert exclusion_reason(row) == "degraded"


def test_row_without_a_score_exit_code_is_not_guessed_at():
    """Every row on disk today predates the field. With no exit code there is
    no evidence either way, so the row stays in the undifferentiated bucket
    rather than being assigned a cause we cannot support."""
    row = _row("3.0.2", "jsonlines", "synspec", 0, 0, 0, verdict="degraded",
               reported=27)
    assert "scoreExitCode" not in row
    assert not grading_failed(row)
    assert exclusion_reason(row) == "degraded"


def test_unparseable_score_exit_code_degrades_quietly():
    row = dict(_agent_shortfall(), scoreExitCode="boom")
    assert not grading_failed(row)
    assert exclusion_reason(row) == "degraded"


def test_container_exit_floor_stays_clear_of_pytest_codes():
    """pytest only ever exits 0-5. Lowering this floor into that range would
    relabel honestly failing runs as harness bugs."""
    assert CONTAINER_EXIT_FLOOR == 125
    assert CONTAINER_EXIT_FLOOR > 5


def test_split_is_confined_to_the_bucket_that_blames_the_agent():
    """"degraded" is the one reason whose text makes a causal claim about the
    agent; the others make none, so a container-level exit does not relabel
    them."""
    for verdict in ("build-failed", "invalid"):
        row = dict(_row("3.0.2", "cattrs", "synspec", 0, 0, 0,
                        verdict=verdict), scoreExitCode=137)
        assert exclusion_reason(row) == verdict


def test_count_exclusions_separates_the_two_shortfalls():
    rows = [_agent_shortfall(), _grading_failure()]
    buckets = count_exclusions(rows)
    assert list(buckets) == ["degraded", "grading-failed"]
    assert all(len(v) == 1 for v in buckets.values())
    # Opposite diagnoses must not share a meaning line.
    assert EXCLUSION_REASONS["degraded"] != EXCLUSION_REASONS["grading-failed"]
    assert "AGENT" in EXCLUSION_REASONS["degraded"]
    assert "GRADING RUN" in EXCLUSION_REASONS["grading-failed"]


def test_exclusion_accounting_survives_the_new_bucket():
    """The report-header invariant, re-checked now that one verdict can produce
    two reasons."""
    rows = [
        _row("3.0.2", "a", "synspec", 0, 1, 2),
        _agent_shortfall(),
        _grading_failure(),
    ]
    aggregated = sum(c.rollouts for c in summarize_cells(rows))
    excluded = sum(len(v) for v in count_exclusions(rows).values())
    assert len(rows) == aggregated + excluded
    assert set(count_exclusions(rows)) <= set(EXCLUSION_REASONS)


# ---- A pass rate that is present but unusable excludes ONE row, not the report ----

def _malformed_rate(value):
    """A 'valid' row whose passRate is present but cannot enter a mean."""
    return dict(_row("3.0.2", "bleach", "synspec", 1, 1, 2), passRate=value)


def test_non_numeric_pass_rate_is_excluded_instead_of_crashing():
    """Reproduced before the fix: passRate "n/a" passed the `is not None`
    filter, reached float() inside summarize_cells and raised
    `ValueError: could not convert string to float: 'n/a'` — one malformed row
    took the entire report down instead of excluding itself."""
    good = _row("3.0.2", "bleach", "synspec", 0, 1, 2)
    bad = _malformed_rate("n/a")
    assert exclusion_reason(bad) == "unparseable-rate"
    cells = summarize_cells([good, bad])  # must not raise
    assert len(cells) == 1
    assert cells[0].rollouts == 1
    assert cells[0].pass_rates == [0.5]
    assert list(count_exclusions([good, bad])) == ["unparseable-rate"]


def test_every_unusable_pass_rate_shape_is_bucketed_not_coerced():
    for value in ("n/a", "", "none", [], {}, object()):
        assert exclusion_reason(_malformed_rate(value)) == "unparseable-rate", value
        assert summarize_cells([_malformed_rate(value)]) == []


def test_non_finite_pass_rate_does_not_silently_void_a_cell_mean():
    """NaN/inf coerce where a string does not, so they survive float() and then
    poison every mean and CI in the cell — a quieter failure than the crash."""
    for value in (float("nan"), float("inf"), float("-inf")):
        assert exclusion_reason(_malformed_rate(value)) == "unparseable-rate"
    good = _row("3.0.2", "bleach", "synspec", 0, 1, 2)
    cells = summarize_cells([good, _malformed_rate(float("nan"))])
    assert cells[0].mean_pass_rate == 0.5
    assert not math.isnan(cells[0].mean_pass_rate)


def test_numeric_pass_rate_still_accepts_what_the_index_writes():
    """The fix narrows the predicate to "coercible"; it must not narrow it to
    "already a float" — CSV/JSON round-trips hand back numeric strings."""
    assert numeric_pass_rate({"passRate": 0.81}) == 0.81
    assert numeric_pass_rate({"passRate": "0.5"}) == 0.5
    assert numeric_pass_rate({"passRate": 0}) == 0.0
    assert numeric_pass_rate({"passRate": None}) is None
    assert exclusion_reason({"verdict": "valid", "passRate": "0.5"}) is None


def test_absent_and_unusable_pass_rates_are_different_facts():
    """"the scorer collected nothing" and "this record is corrupt" are separate
    diagnoses, so they must not share a bucket or a meaning line."""
    assert exclusion_reason({"verdict": "valid", "passRate": None}) == "unscoreable"
    assert exclusion_reason({"verdict": "valid", "passRate": "n/a"}) == "unparseable-rate"
    assert EXCLUSION_REASONS["unscoreable"] != EXCLUSION_REASONS["unparseable-rate"]


def test_exclusion_accounting_survives_a_malformed_pass_rate():
    rows = [
        _row("3.0.2", "a", "synspec", 0, 1, 2),
        _malformed_rate("n/a"),
        _malformed_rate(float("nan")),
        _row("3.0.2", "e", "synspec", 0, 0, 0),
    ]
    aggregated = sum(c.rollouts for c in summarize_cells(rows))
    excluded = sum(len(v) for v in count_exclusions(rows).values())
    assert len(rows) == aggregated + excluded
    assert set(count_exclusions(rows)) <= set(EXCLUSION_REASONS)


# ---- A count that is present but unusable excludes ONE row, not the report ----

def _malformed_count(key, value):
    """A 'valid' row with a usable passRate whose passed/total is not a count."""
    return dict(_row("3.0.2", "bleach", "synspec", 1, 1, 2), **{key: value})


def test_non_integral_count_is_excluded_instead_of_crashing():
    """The same hole as the passRate one, one field over: exclusion_reason()
    validated only passRate, so `"passed": "n/a"` on a row with a fine rate was
    ADMITTED and then raised `ValueError: invalid literal for int() with base
    10: 'n/a'` inside summarize_cells — `sseval report` died with a traceback
    and printed nothing, including the exclusion listing that names the row."""
    good = _row("3.0.2", "bleach", "synspec", 0, 1, 2)
    bad = _malformed_count("passed", "n/a")
    assert exclusion_reason(bad) == "unparseable-count"
    cells = summarize_cells([good, bad])  # must not raise
    assert len(cells) == 1
    assert cells[0].rollouts == 1
    assert (cells[0].pooled_passed, cells[0].pooled_total) == (1, 2)
    assert list(count_exclusions([good, bad])) == ["unparseable-count"]


def test_every_unusable_count_shape_is_bucketed_not_coerced():
    """2.5 is the quiet one: int() truncates it to 2 without a word, moving a
    pooled denominator. NaN raises "cannot convert float NaN to integer" on the
    same line a string does. True is an int to Python and is not a count."""
    for key in ("passed", "total"):
        for value in ("n/a", "1.5", 2.5, float("nan"), float("inf"), True, [], {}):
            row = _malformed_count(key, value)
            assert exclusion_reason(row) == "unparseable-count", (key, value)
            assert summarize_cells([row]) == [], (key, value)


def test_absent_counts_still_pool_as_zero():
    """A missing count is not a corrupt one: index.py writes int-or-None and
    pre-schema rows carry no counts at all. Those rows aggregated before and
    must keep aggregating — narrowing the predicate to "present" would silently
    delete real runs from the table."""
    row = {"task": "aiofiles", "passRate": 0.5, "verdict": "valid"}
    assert exclusion_reason(row) is None
    assert exclusion_reason(dict(row, passed=None, total="")) is None
    cells = summarize_cells([row])
    assert cells[0].rollouts == 1
    assert (cells[0].pooled_passed, cells[0].pooled_total) == (0, 0)


def test_numeric_count_accepts_what_the_index_writes():
    assert numeric_count({"passed": 190}, "passed") == 190
    assert numeric_count({"passed": "190"}, "passed") == 190  # JSON/CSV round-trip
    assert numeric_count({"total": 200.0}, "total") == 200  # integral float
    assert numeric_count({}, "passed") == 0
    assert numeric_count({"passed": None}, "passed") == 0
    assert numeric_count({"passed": "n/a"}, "passed") is None


def test_a_corrupt_count_and_a_corrupt_rate_are_different_diagnoses():
    """The bucket name is what an operator reads to know which field to open;
    filing a bad count under "unparseable-rate" sends them to the wrong one."""
    assert exclusion_reason(_malformed_count("total", "n/a")) == "unparseable-count"
    assert exclusion_reason(_malformed_rate("n/a")) == "unparseable-rate"
    assert (
        EXCLUSION_REASONS["unparseable-count"] != EXCLUSION_REASONS["unparseable-rate"]
    )


def test_exclusion_accounting_survives_a_malformed_count():
    rows = [
        _row("3.0.2", "a", "synspec", 0, 1, 2),
        _malformed_count("passed", "n/a"),
        _malformed_count("total", float("nan")),
        _malformed_rate("n/a"),
    ]
    aggregated = sum(c.rollouts for c in summarize_cells(rows))
    excluded = sum(len(v) for v in count_exclusions(rows).values())
    assert len(rows) == aggregated + excluded
    assert set(count_exclusions(rows)) <= set(EXCLUSION_REASONS)


def test_out_of_range_rates_are_rejected_before_aggregation():
    for value in (-0.01, 1.01, "-1", "2", True):
        row = _malformed_rate(value)
        assert numeric_pass_rate(row) is None
        assert exclusion_reason(row) == "unparseable-rate"
        assert summarize_cells([row]) == []


def test_negative_counts_are_never_coerced_into_pooled_totals():
    for key in ("passed", "failed", "errors", "total"):
        row = _malformed_count(key, -1)
        assert numeric_count(row, key) is None
        assert exclusion_reason(row) == "unparseable-count"
        assert summarize_cells([row]) == []


def test_joint_count_invariants_are_checked_before_wilson_math():
    passed_over_total = dict(
        _row("3.0.2", "a", "synspec", 0, 1, 2),
        passed=3,
        failed=0,
        errors=0,
        total=2,
        passRate=1.0,
    )
    subtotal_mismatch = dict(
        _row("3.0.2", "b", "synspec", 0, 1, 2),
        failed=0,
        errors=0,
    )
    for row in (passed_over_total, subtotal_mismatch):
        assert counts_are_possible(row) is False
        assert exclusion_reason(row) == "impossible-counts"
        assert summarize_cells([row]) == []


def test_pass_rate_must_agree_with_explicit_counts():
    row = dict(
        _row("3.0.2", "a", "synspec", 0, 1, 4),
        passRate=0.75,
    )
    assert counts_are_possible(row) is True
    assert pass_rate_matches_counts(row) is False
    assert exclusion_reason(row) == "inconsistent-rate"
    assert summarize_cells([row]) == []


def test_index_six_decimal_rate_rounding_is_accepted():
    row = _row("3.0.2", "a", "synspec", 0, 1, 3)
    row["passRate"] = 0.333333
    assert pass_rate_matches_counts(row) is True
    assert exclusion_reason(row) is None


def test_wilson_returns_no_interval_for_impossible_counts():
    for successes, total in ((2, 1), (-1, 2), (1, -2)):
        lo, hi = wilson_interval(successes, total)
        assert math.isnan(lo) and math.isnan(hi)


# ---- No interval is printed where no interval exists ----

def test_single_rollout_cell_has_no_confidence_interval():
    """What every cell under results/ publishes today: "| 1 | 34.4% |
    [34.4%, 34.4%] |" beneath a "95% CI (bootstrap)" header — a zero-width
    bracket that reads as a rate measured with zero uncertainty, off one
    rollout with nothing to resample."""
    c = CellSummary("3.0.2", "bleach", "synspec", 1, [0.344086], 32, 93)
    lo, hi = c.ci()
    assert math.isnan(lo) and math.isnan(hi)  # was (0.344086, 0.344086)
    assert report.fmt_pct(lo) == "n/a"
    # The pooled Wilson interval is the one that still means something at n=1:
    # it is computed from the individual test outcomes, not from one number.
    wlo, whi = c.wilson()
    assert whi > wlo


def test_two_rollout_cell_still_gets_an_interval():
    """The guard must not swallow every CI: two rollouts are replication."""
    c = CellSummary("3.0.2", "aiofiles", "synspec", 2, [0.4, 0.8], 120, 200)
    lo, hi = c.ci(seed=1)
    assert not math.isnan(lo) and not math.isnan(hi)
    assert lo < hi


# ---- A comparative claim must survive BOTH tests the report prints ----

def test_significance_cannot_contradict_the_sign_test_printed_beside_it():
    """The published contradiction, on adjacent lines of the same block:
    "Sign test p-value: 0.250" and "CI excludes zero: YES — a comparative claim
    is supported". Three deltas of one sign force the bootstrap to (min, max),
    so the CI-only rule fired on the weakest non-degenerate evidence there is
    (measured type-I rate ~0.27 at n=3, against a nominal 0.05)."""
    cmp = PairedComparison("3.0.2", ["a", "b", "c"], [0.001, 0.002, 0.003])
    lo, hi = cmp.ci()
    assert not (lo <= 0.0 <= hi)  # the OLD criterion, still true — and not enough
    assert cmp.sign_test() == 0.25
    assert cmp.significant() is False  # was True


def test_no_comparative_claim_is_reachable_below_six_paired_tasks():
    """Not a new threshold: the exact sign test simply cannot reach p < 0.05
    with fewer than six non-tied deltas (its smallest two-sided p at n=5 is
    0.0625), which closes exactly the small-n regime the percentile bootstrap
    cannot police."""
    assert sign_test_p(5, 0) > 0.05
    assert sign_test_p(6, 0) < 0.05
    for n in range(1, 6):
        deltas = [0.01 * (i + 1) for i in range(n)]
        cmp = PairedComparison("3.0.2", [f"t{i}" for i in range(n)], deltas)
        assert cmp.significant() is False, n


def test_significance_still_fires_when_both_criteria_agree():
    """The fix must not make a supported claim unreachable — eight tasks all
    favouring synspec pass the sign test AND the interval."""
    deltas = [0.05, 0.07, 0.09, 0.11, 0.06, 0.08, 0.10, 0.12]
    cmp = PairedComparison("3.0.2", [f"t{i}" for i in range(8)], deltas)
    assert cmp.sign_test() < 0.05
    assert cmp.ci()[0] > 0.0
    assert cmp.significant() is True


def test_significance_needs_the_interval_too_not_just_the_sign_test():
    """The other direction of the conjunction: nine tiny wins and one large
    loss pass the sign test (p = 0.021) on a MEAN delta that is negative, so
    the interval is what refuses the claim. Dropping either clause publishes a
    conclusion the other one contradicts."""
    deltas = [0.01] * 9 + [-1.0]
    cmp = PairedComparison("3.0.2", [f"t{i}" for i in range(10)], deltas)
    assert cmp.sign_test() < 0.05
    assert cmp.mean_delta < 0.0
    lo, hi = cmp.ci()
    assert lo <= 0.0 <= hi
    assert cmp.significant() is False


def test_all_zero_deltas_are_never_significant():
    """sign_test() is NaN with no signs to test; NaN must not sneak through a
    `< 0.05` comparison as a supported claim."""
    cmp = PairedComparison("3.0.2", [f"t{i}" for i in range(6)], [0.0] * 6)
    assert math.isnan(cmp.sign_test())
    assert cmp.significant() is False


def test_report_names_interval_and_combined_comparative_criterion_truthfully():
    cmp = PairedComparison(
        "3.0.2", ["a", "b", "c"], [0.001, 0.002, 0.003]
    )
    cells = []
    for task, delta in zip(cmp.tasks, cmp.deltas):
        cells.extend([
            CellSummary("3.0.2", task, "synspec", 1,
                        [0.5 + delta], 1, 2),
            CellSummary("3.0.2", task, "direct", 1, [0.5], 1, 2),
        ])

    out = "\n".join(report.render_comparisons(cells))
    assert "Bootstrap percentile interval excludes zero: YES" in out
    assert "Exact two-sided sign-test p-value: 0.250" in out
    assert "95% CI [" not in out
    # n=3 is explicitly insufficient; the interval's property is not falsely
    # relabelled NO merely because the combined criterion is unmet.
    assert "Insufficient paired tasks" not in out  # floor is 3, sign test gates
    assert "comparative criterion" in out
    assert "NOT MET" in out


# ---- Pairing stays inside a version ----

def test_compare_modes_pairs_within_version():
    cells = [
        CellSummary("3.0.2", "aiofiles", "synspec", 1, [0.9], 90, 100),
        CellSummary("3.0.2", "aiofiles", "direct", 1, [0.7], 70, 100),
        CellSummary("3.0.3", "aiofiles", "synspec", 1, [0.5], 50, 100),
    ]
    comparisons = compare_modes(cells)
    assert [c.version for c in comparisons] == ["3.0.2", "3.0.3"]
    assert comparisons[0].tasks == ["aiofiles"]
    assert comparisons[1].tasks == []


def test_compare_modes_never_pairs_across_versions():
    cells = [
        CellSummary("3.0.2", "aiofiles", "synspec", 1, [0.9], 90, 100),
        CellSummary("3.0.3", "aiofiles", "direct", 1, [0.7], 70, 100),
    ]
    comparisons = compare_modes(cells)
    assert len(comparisons) == 2
    assert all(c.tasks == [] and c.deltas == [] for c in comparisons)


def test_compare_modes_returns_versions_in_natural_order():
    cells = [
        CellSummary("3.0.10", "a", "synspec", 1, [0.5], 50, 100),
        CellSummary("3.0.2", "a", "synspec", 1, [0.5], 50, 100),
    ]
    assert [c.version for c in compare_modes(cells)] == ["3.0.2", "3.0.10"]


def test_independent_experiments_and_configs_never_share_a_cell():
    common = _row("3.0.2", "aiofiles", "synspec", 0, 1, 2)
    rows = [
        dict(common, experimentId="exp-a", configHash="cfg-1"),
        dict(common, experimentId="exp-b", configHash="cfg-1"),
        dict(common, experimentId="exp-a", configHash="cfg-2"),
    ]
    cells = summarize_cells(rows)

    assert len(cells) == 3
    assert {
        (cell.experiment_id, cell.config_hash, cell.rollouts)
        for cell in cells
    } == {
        ("exp-a", "cfg-1", 1),
        ("exp-b", "cfg-1", 1),
        ("exp-a", "cfg-2", 1),
    }


def test_mode_pairing_never_crosses_experiment_or_config_boundaries():
    rows = [
        dict(_row("3.0.2", "aiofiles", "synspec", 0, 2, 2),
             experimentId="exp-a", configHash="cfg-1"),
        dict(_row("3.0.2", "aiofiles", "direct", 0, 1, 2),
             experimentId="exp-b", configHash="cfg-1"),
        dict(_row("3.0.2", "bleach", "synspec", 0, 2, 2),
             experimentId="exp-a", configHash="cfg-2"),
        dict(_row("3.0.2", "bleach", "direct", 0, 1, 2),
             experimentId="exp-a", configHash="cfg-2"),
    ]
    comparisons = compare_modes(summarize_cells(rows))
    by_identity = {
        (item.experiment_id, item.config_hash): item.tasks
        for item in comparisons
    }

    assert by_identity[("exp-a", "cfg-1")] == []
    assert by_identity[("exp-b", "cfg-1")] == []
    assert by_identity[("exp-a", "cfg-2")] == ["bleach"]


# ---- Report rendering (lives here until tests/test_report.py exists) ----

def _render(rows):
    return report.render(rows, [__file__])


def test_load_rows_rejects_scalars_invalid_utf8_and_nonstandard_numbers(
        tmp_path, capsys):
    source = tmp_path / "results.jsonl"
    valid = json.dumps(_row("3.0.2", "aiofiles", "synspec", 0, 1, 2))
    source.write_bytes(
        b"\xef\xbb\xbf" + valid.encode("utf-8") + b"\n"
        b"null\n"
        b"[]\n"
        b"\"scalar\"\n"
        b"{\"task\":\"bad-\xff\"}\n"
        b"{\"verdict\":\"valid\",\"passRate\":NaN}\n"
    )

    rows, sources, unreadable = report.load_rows(tmp_path)

    assert len(rows) == 1
    assert rows[0]["task"] == "aiofiles"
    assert sources == [source]
    assert unreadable == {source: 5}
    assert "WARN: unreadable row" in capsys.readouterr().err


def test_render_handles_a_direct_non_dict_row_without_crashing():
    out = report.render([None, "scalar", ["list"]], [Path("results.jsonl")])
    assert "### malformed-row (3)" in out
    assert "3 run record(s) = 0 aggregated + 3 excluded" in out


def test_render_excludes_object_rows_with_composite_dimensions():
    for value in (["aiofiles"], {"name": "aiofiles"}):
        row = _row("3.0.2", value, "synspec", 0, 1, 2)
        out = report.render([row], [Path("results.jsonl")])
        assert "### malformed-row (1)" in out
        assert "0 aggregated + 1 excluded" in out


def test_load_rows_partitions_unstamped_legacy_campaigns_by_source(tmp_path):
    for campaign, passed in (("campaign-a", 1), ("campaign-b", 0)):
        directory = tmp_path / campaign
        directory.mkdir()
        (directory / "results.jsonl").write_text(
            json.dumps(
                _predates_denominator_check(
                    _row("3.0.2", "aiofiles", "synspec", 0, passed, 1)
                )
            )
            + "\n",
            encoding="utf-8",
        )
    rows, _, unreadable = report.load_rows(tmp_path)
    cells = summarize_cells(rows)
    assert unreadable == {}
    assert len(cells) == 2
    assert {cell.experiment_id for cell in cells} == {
        "legacy/source:campaign-a",
        "legacy/source:campaign-b",
    }


def test_sources_use_platform_stable_posix_paths():
    source = Path("nested") / "campaign" / "results.jsonl"
    out = report.render(
        [_row("3.0.2", "aiofiles", "synspec", 0, 1, 2)],
        [source],
    )
    assert f"- `{source.as_posix()}`" in out
    assert "\\campaign\\" not in out


def test_main_survives_an_ascii_only_windows_style_stdout(
        tmp_path, monkeypatch):
    source = tmp_path / "results.jsonl"
    source.write_text(
        json.dumps(_row("3.0.2", "aiofiles", "synspec", 0, 1, 2)) + "\n",
        encoding="utf-8",
    )

    class StrictAscii:
        encoding = "ascii"

        def __init__(self):
            self.text = ""

        def write(self, value):
            value.encode("ascii", errors="strict")
            self.text += value

        def flush(self):
            pass

    stdout = StrictAscii()
    monkeypatch.setattr(report.sys, "stdout", stdout)

    assert report.main(["--results", str(tmp_path)]) == 0
    assert "# Results" in stdout.text
    # Typographic punctuation is escaped rather than raising UnicodeEncodeError.
    assert "\\u" in stdout.text


def test_main_writes_platform_stable_lf_report(tmp_path):
    source = tmp_path / "results.jsonl"
    source.write_text(
        json.dumps(_row("3.0.2", "aiofiles", "synspec", 0, 1, 2)) + "\n",
        encoding="utf-8",
    )
    output = tmp_path / "REPORT.md"

    assert report.main(
        ["--results", str(tmp_path), "--out", str(output)]
    ) == 0
    payload = output.read_bytes()
    assert payload.endswith(b"\n")
    assert b"\r\n" not in payload


def test_render_has_campaign_identity_columns_and_nine_column_separator():
    rows = [
        _row("3.0.2", "aiofiles", "synspec", 0, 1, 2),
        _row("3.0.3", "aiofiles", "synspec", 0, 1, 2),
    ]
    out = _render(rows).splitlines()
    header = next(
        i for i, line in enumerate(out)
        if line.startswith("| Experiment | Config hash | Version |")
    )
    sep = out[header + 1]
    assert sep.strip("|").count("|") + 1 == 9


def test_render_displays_campaign_identity_and_discloses_legacy_rows():
    rows = [
        dict(_row("3.0.2", "aiofiles", "synspec", 0, 1, 2),
             experimentId="exp-a", configHash="cfg-123"),
        _row("3.0.2", "aiofiles", "synspec", 1, 1, 2),
    ]
    out = _render(rows)
    assert "| exp-a | cfg-123 | 3.0.2 | aiofiles | synspec |" in out
    assert "| legacy/unknown | legacy/unknown |" in out
    assert "CAMPAIGN IDENTITY UNRECORDED" in out
    assert "cells and paired comparisons never cross those identities" in out


def test_blank_campaign_identity_is_disclosed_as_unrecorded():
    row = dict(
        _row("3.0.3", "aiofiles", "synspec", 0, 1, 2),
        experimentId="",
        configHash="",
    )
    out = _render([row])
    assert "CAMPAIGN IDENTITY UNRECORDED" in out


def test_render_does_not_print_a_zero_width_bracket_under_the_ci_header():
    """The published table, before the fix: `| 1 | 50.0% | [50.0%, 50.0%] |`
    under "95% CI (bootstrap)". One rollout has no interval, and "n/a" is the
    only honest thing to print there."""
    out = _render([_row("3.0.2", "aiofiles", "synspec", 0, 1, 2)])
    assert "Bootstrap percentile interval (nominal 95%)" in out
    assert "[50.0%, 50.0%]" not in out
    assert "| 1 | 50.0% | n/a |" in out


def test_render_warns_when_rows_span_versions():
    rows = [
        _row("3.0.2", "aiofiles", "synspec", 0, 1, 2),
        _row("3.0.3-dev.sedfix1", "aiofiles", "synspec", 0, 1, 2),
    ]
    out = _render(rows)
    assert "WARNING" in out
    assert "`3.0.2`" in out and "`3.0.3-dev.sedfix1`" in out
    single = _render([_row("3.0.2", "aiofiles", "synspec", 0, 1, 2)])
    assert "WARNING" not in single


def test_render_states_provenance_unrecorded():
    rows = [_row("3.0.2", "aiofiles", "synspec", 0, 1, 2)]
    rows[0]["schemaVersion"] = 1
    out = _render(rows)
    assert "UNRECORDED" in out
    rows2 = [
        dict(_row("3.0.2", "aiofiles", "synspec", 0, 1, 2), harnessSha="aaa111"),
        dict(_row("3.0.2", "aiofiles", "synspec", 1, 1, 2), harnessSha="bbb222"),
    ]
    out2 = _render(rows2)
    assert "PROVENANCE MISMATCH" in out2
    assert "aaa111" in out2 and "bbb222" in out2


def test_render_recognizes_schema_five_builder_environment_provenance():
    row = dict(
        _row("3.0.3", "aiofiles", "synspec", 0, 1, 2),
        schemaVersion=5,
        imageId="sha256:" + "a" * 64,
        builderVersionsSha256="b" * 64,
        builderProvenanceOk=True,
        opencodeConfigHash="c" * 64,
        model="provider/model",
        seed=0,
        egress="open",
    )
    out = _render([row])
    for field in (
        "imageId",
        "builderVersionsSha256",
        "builderProvenanceOk",
        "opencodeConfigHash",
        "model",
        "seed",
        "egress",
    ):
        assert f"`{field}` is uniform" in out


def _predates_denominator_check(row):
    """A row as written before the denominator check existed: no denominatorOk
    key at all, so its 'valid' was decided by the older verdict rules."""
    row = dict(row, schemaVersion=1)
    row.pop("denominatorOk", None)
    row.pop("reportedCount", None)
    return row


def test_render_warns_when_rows_mix_schema_versions():
    rows = [
        dict(_row("3.0.2", "aiofiles", "synspec", 0, 1, 2), schemaVersion=1),
        dict(_row("3.0.2", "aiofiles", "synspec", 1, 1, 2), schemaVersion=2),
    ]
    out = _render(rows)
    assert "SCHEMA MISMATCH" in out
    assert "`1`" in out and "`2`" in out


def test_render_warns_when_aggregated_rows_predate_the_denominator_check():
    """Measured on the real tree: re-indexing flips such rows to 'degraded' and
    a published cell leaves the aggregate — a rule change, not a data change."""
    rows = [
        _predates_denominator_check(_row("3.0.2", "bleach", "synspec", 0, 64, 186)),
        dict(_row("3.0.2", "bleach", "synspec", 1, 64, 186, reported=186),
             schemaVersion=2),
    ]
    out = _render(rows)
    assert "1 of 2 rows predate the denominator check" in out
    assert "not comparable" in out


def test_render_is_quiet_when_every_row_carries_the_denominator_field():
    rows = [
        dict(_row("3.0.2", "aiofiles", "synspec", 0, 1, 2), schemaVersion=2),
        dict(_row("3.0.2", "aiofiles", "synspec", 1, 1, 2), schemaVersion=2),
    ]
    out = _render(rows)
    assert "SCHEMA MISMATCH" not in out
    assert "predate the denominator check" not in out


def test_render_ignores_the_vintage_of_rows_that_do_not_aggregate():
    """An excluded row is already reported by reason, so its vintage cannot
    quietly move a number and must not raise a comparability alarm."""
    rows = [
        _predates_denominator_check(
            _row("3.0.2", "cattrs", "synspec", 0, 0, 4, verdict="build-failed")),
        dict(_row("3.0.2", "aiofiles", "synspec", 0, 1, 2), schemaVersion=1),
    ]
    out = _render(rows)
    assert "predate the denominator check" not in out


def test_render_lists_excluded_rows_by_reason():
    rows = [
        _row("3.0.2", "aiofiles", "synspec", 0, 1, 2),
        _row("3.0.2", "bleach", "synspec", 0, 3, 6, verdict="degraded", reported=12),
        _row("3.0.2", "cattrs", "synspec", 0, 0, 4, verdict="build-failed"),
        _row("3.0.2", "dill", "synspec", 0, 1, 4, verdict="invalid"),
        _row("3.0.2", "jsonlines", "synspec", 0, 0, 0),
    ]
    out = _render(rows)
    for reason in ("degraded", "build-failed", "invalid", "unscoreable"):
        assert f"### {reason} (1)" in out
    assert "3.0.2/bleach/synspec/rollout=0" in out
    assert "collected 6 of 12 reported tests" in out
    assert "50.0%" in out
    assert f"{len(rows)} run record(s) = 1 aggregated + 4 excluded" in out


def test_render_paired_message_names_modes_present():
    rows = [_row("3.0.2", "aiofiles", "synspec", 0, 1, 2)]
    out = _render(rows)
    assert "modes present: synspec" in out
    # The old wording asserted the control had not run; the data only shows it
    # is absent from the aggregatable set.
    assert "No task has valid runs in both modes yet" not in out
    assert "before concluding a control did not run" in out


def test_render_separates_the_grading_failure_from_the_agents_shortfall():
    """One reason line for two opposite diagnoses is the bug: the harness's own
    failure was being reported as the agent shrinking the denominator."""
    rows = [
        _row("3.0.2", "aiofiles", "synspec", 0, 1, 2),
        _agent_shortfall(),
        _grading_failure(),
    ]
    out = _render(rows)
    assert "### degraded (1)" in out
    assert "### grading-failed (1)" in out
    assert "collected 186 of 448 reported tests in the agent's workspace" in out
    assert "the scorer exited 137 having collected 0 of 27 reported tests" in out
    assert "not the agent's" in out
    assert f"{len(rows)} run record(s) = 1 aggregated + 2 excluded" in out


def test_render_unscoreable_does_not_invent_an_expected_count():
    """The fallback used `total` — the COLLECTED count — as the expected one,
    so the bullet degenerated to "collected 0 of 0 expected tests", reading as
    if the benchmark had declared nothing."""
    rows = [
        _row(
            "3.0.2", "jsonlines", "synspec", 0, 0, 0, reported=None
        )
    ]
    out = _render(rows)
    assert "0 of 0" not in out
    assert "collected 0 test(s)" in out
    assert "the count the benchmark declared is UNRECORDED on this row" in out


def test_render_unscoreable_uses_n_of_m_when_the_count_is_recorded():
    rows = [_row("3.0.2", "jsonlines", "synspec", 0, 0, 0, reported=27)]
    out = _render(rows)
    assert "collected 0 of 27 reported tests" in out
    assert "UNRECORDED on this row" not in out


# ---- Duplicate detection: exact key repeats AND identity drift ----

_ROOT_A = r"D:\SS_nl2repo_smoking_test\runs\3.0.2\aiofiles\rollout-0\synspec"
_ROOT_B = r"D:\SS_nl2repo_smoking_test\runs\3.0.2\bleach\rollout-0\synspec"


def test_runroot_collision_is_surfaced_not_deduped():
    """Mode is in the identity key, so ONE physical run survives as a legacy
    row with no mode plus a re-indexed row with mode='synspec'. Surviving is
    right; being silent about it lets the same run be counted twice."""
    rows = [
        dict(_row("3.0.2", "aiofiles", "", 0, 1, 2), runRoot=_ROOT_A),
        dict(_row("3.0.2", "aiofiles", "synspec", 0, 1, 2), runRoot=_ROOT_A),
    ]
    assert report.duplicate_ids(rows) == []  # the exact-key check cannot see it
    collisions = report.runroot_collisions(rows)
    assert len(collisions) == 1
    assert _ROOT_A in collisions[0]
    assert "synspec" in collisions[0]
    out = report.render(rows, [__file__])
    assert "Same run root, different identity keys" in out
    # ...and the run really is counted twice, which is what the section warns of.
    assert sum(c.rollouts for c in summarize_cells(rows)) == 2


def test_runroot_collision_catches_rollout_and_version_drift():
    for drifted in (
        dict(_row("3.0.2", "aiofiles", "synspec", 1, 1, 2), runRoot=_ROOT_A),
        dict(_row("3.0.3", "aiofiles", "synspec", 0, 1, 2), runRoot=_ROOT_A),
    ):
        rows = [dict(_row("3.0.2", "aiofiles", "synspec", 0, 1, 2),
                     runRoot=_ROOT_A), drifted]
        assert len(report.runroot_collisions(rows)) == 1


def test_runroot_collision_quiet_on_an_exact_archived_copy():
    """Measured on the 16 rows under results/ + runs/: 11 distinct run roots
    and 0 collisions. The archived copy of runs/3.0.2 repeats the identity key
    exactly, which duplicate_ids already reports — this check must not double
    up on it."""
    rows = [
        dict(_row("3.0.2", "aiofiles", "synspec", 0, 1, 2), runRoot=_ROOT_A),
        dict(_row("3.0.2", "aiofiles", "synspec", 0, 1, 2), runRoot=_ROOT_A),
        dict(_row("3.0.2", "bleach", "synspec", 0, 1, 2), runRoot=_ROOT_B),
    ]
    assert report.runroot_collisions(rows) == []
    assert report.duplicate_ids(rows) == ["3.0.2/aiofiles/synspec/rollout=0"]
    out = report.render(rows, [__file__])
    assert "Same run root, different identity keys" not in out
    assert "## Duplicate run records" in out


def test_rows_without_a_run_root_are_not_pooled_into_a_collision():
    """An absent runRoot is not evidence that two rows are the same run."""
    rows = [
        _row("3.0.2", "aiofiles", "synspec", 0, 1, 2),
        _row("3.0.2", "aiofiles", "direct", 0, 1, 2),
        dict(_row("3.0.2", "bleach", "synspec", 0, 1, 2), runRoot=""),
    ]
    assert report.runroot_collisions(rows) == []


def test_render_survives_legacy_rows_only():
    rows = [
        {"task": "aiofiles", "rollout": "0", "passed": 1, "total": 2,
         "passRate": 0.5, "verdict": "valid", "schemaVersion": 1},
        {"task": "jsonlines", "rollout": "0", "passed": 0, "total": 0,
         "passRate": None, "verdict": "valid", "schemaVersion": 1},
    ]
    out = _render(rows)
    assert isinstance(out, str)
    assert "unknown" in out


def test_render_reports_a_malformed_pass_rate_rather_than_dying_on_it():
    rows = [
        _row("3.0.2", "aiofiles", "synspec", 0, 1, 2),
        _malformed_rate("n/a"),
    ]
    out = _render(rows)
    assert "### unparseable-rate (1)" in out
    assert "'n/a'" in out  # the offending value verbatim, so it can be traced
    assert f"{len(rows)} run record(s) = 1 aggregated + 1 excluded" in out
    assert "ACCOUNTING MISMATCH" not in out


def test_render_reports_a_malformed_count_rather_than_dying_on_it():
    """Before the fix this raised inside summarize_cells and `sseval report`
    produced no output at all — no table, and no exclusion listing to point at
    the offending row."""
    rows = [
        _row("3.0.2", "aiofiles", "synspec", 0, 1, 2),
        _malformed_count("passed", "n/a"),
    ]
    out = _render(rows)  # must not raise
    assert "### unparseable-count (1)" in out
    assert f"{len(rows)} run record(s) = 1 aggregated + 1 excluded" in out
    assert "ACCOUNTING MISMATCH" not in out


# ---- The header's arithmetic is CHECKED, not claimed ----

def test_render_states_that_the_accounting_reconciles():
    rows = [
        _row("3.0.2", "a", "synspec", 0, 1, 2),
        _agent_shortfall(),
        _grading_failure(),
    ]
    out = _render(rows)
    assert "Accounting checked: 3 loaded = 1 aggregated + 2 excluded" in out
    assert "ACCOUNTING MISMATCH" not in out


def test_render_flags_a_filter_added_to_only_the_aggregating_side(monkeypatch):
    """The rot the check exists for: a skip added inside summarize_cells() and
    not to exclusion_reason() removes runs from the table AND from the exclusion
    list at once, while the header sentence goes on reading as if it balanced."""
    rows = [
        _row("3.0.2", "a", "synspec", 0, 1, 2),
        _row("3.0.2", "b", "synspec", 0, 1, 2),
    ]
    real = report.summarize_cells
    monkeypatch.setattr(report, "summarize_cells", lambda rs: real(rs)[:1])
    out = report.render(rows, [__file__])
    assert "ACCOUNTING MISMATCH" in out
    assert "summarize_cells()" in out
    assert "vanished from this report" in out
    # ...and the rest of the report is still rendered: refusing to render
    # destroys the accounting the reader needs to find the missing run.
    assert "## Per-cell summary" in out
    assert "## Paired comparison" in out


def test_render_flags_a_bucket_dropped_by_the_excluding_side(monkeypatch):
    rows = [
        _row("3.0.2", "a", "synspec", 0, 1, 2),
        _row("3.0.2", "c", "synspec", 0, 1, 2, verdict="build-failed"),
        _row("3.0.2", "d", "synspec", 0, 1, 2, verdict="invalid"),
    ]
    real = report.count_exclusions
    monkeypatch.setattr(
        report, "count_exclusions", lambda rs: dict(list(real(rs).items())[:1])
    )
    out = report.render(rows, [__file__])
    assert "ACCOUNTING MISMATCH" in out
    assert "count_exclusions()" in out
    assert "## Excluded runs" in out


def test_render_flags_a_run_counted_twice(monkeypatch):
    """A duplicated rollout inflates a cell without touching the loaded-row
    count, so the identity must catch the surplus direction too."""
    rows = [_row("3.0.2", "a", "synspec", 0, 1, 2)]
    monkeypatch.setattr(
        report,
        "summarize_cells",
        lambda rs: [CellSummary("3.0.2", "a", "synspec", 2, [0.5, 0.5], 2, 4)],
    )
    out = report.render(rows, [__file__])
    assert "ACCOUNTING MISMATCH" in out
    assert "counted TWICE" in out


def test_accounting_lines_agree_with_the_header_sentence():
    """Both sides are computed from the same three quantities the header
    prints; a check that reconciled different numbers would prove nothing."""
    rows = [
        _row("3.0.2", "a", "synspec", 0, 1, 2),
        _row("3.0.2", "b", "synspec", 0, 1, 2, verdict="invalid"),
    ]
    cells = summarize_cells(rows)
    lines = report.accounting_lines(rows, cells, count_exclusions(rows))
    assert any("2 loaded = 1 aggregated + 1 excluded" in line for line in lines)
    assert not any("MISMATCH" in line for line in lines)


def test_the_accounting_check_is_not_an_assert():
    """`assert` is stripped by `python -O`, which would silently retire the
    check in exactly the batch environment where reports get regenerated. The
    mismatch has to reach the rendered markdown instead."""
    tree = ast.parse(inspect.getsource(report))
    asserts = [n for n in ast.walk(tree) if isinstance(n, ast.Assert)]
    assert asserts == [], f"report.py must not rely on assert (lines {[n.lineno for n in asserts]})"
