"""Regenerate result tables from indexed run records (results-as-data).

Reads every results.jsonl under --results, groups rows by experiment, config,
version, task, and mode, and emits a markdown report with per-cell mean pass
rate, bootstrap percentile intervals, pooled Wilson score intervals, paired
synspec−direct comparisons computed only within one campaign identity, and a
per-reason accounting of every excluded run. Hand-editing reported numbers is
a protocol violation — regenerate instead.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

from .stats import (
    EXCLUSION_REASONS,
    compare_modes,
    count_exclusions,
    exclusion_reason,
    row_config_hash,
    row_experiment,
    summarize_cells,
    versions_present,
)


# Harness-provenance fields a row MAY carry. Everything except schemaVersion is
# "strong" provenance: schemaVersion pins the record format, not the build that
# produced it, so it can never license a cross-version comparison.
PROVENANCE_KEYS = (
    "harnessVersion",
    "harnessSha",
    "imageDigest",
    "scorerVersion",
    "imageId",
    "builderVersionsSha256",
    "builderProvenanceOk",
    "opencodeConfigHash",
    "model",
    "seed",
    "egress",
    "schemaVersion",
)


def safe_print(message: object = "", *, stream=None) -> None:
    """Print without crashing when a Windows console cannot encode Unicode.

    Reports deliberately contain typographic punctuation.  A cp1252/ascii
    stdout (common for redirected Windows jobs) must degrade those glyphs, not
    abort after all aggregation work has completed.
    """
    stream = stream or sys.stdout
    text = f"{message}\n"
    try:
        stream.write(text)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        try:
            safe = text.encode(encoding, errors="backslashreplace").decode(
                encoding, errors="strict"
            )
        except (LookupError, UnicodeError):
            safe = text.encode("ascii", errors="backslashreplace").decode("ascii")
        stream.write(safe)
    try:
        stream.flush()
    except (AttributeError, OSError):
        pass


def _reject_json_constant(value: str):
    """Reject NaN/Infinity, which are not JSON and poison downstream math."""
    raise ValueError(f"non-standard JSON constant {value}")


def load_rows(
    results_root: Path,
) -> tuple[list[dict], list[Path], dict[Path, int]]:
    """Load every results.jsonl under `results_root`.

    Returns (rows, sources, unreadable) where `unreadable` counts the lines that
    failed to parse, per file. The count is RETURNED rather than only logged: a
    dropped line is a deleted run record, and accounting_lines() reconciles only
    rows that loaded, so nothing downstream can notice the loss on its own —
    the report would certify the books balance while a rollout went missing.

    utf-8-sig, not utf-8, and for the same reason index.read_jsonl uses it: a
    results.jsonl re-saved by PowerShell on this host carries a BOM, and
    `line.strip()` does not strip U+FEFF, so plain utf-8 silently deleted the
    FIRST record of every such file from every number in the report.
    """
    rows, sources = [], []
    unreadable: dict[Path, int] = {}
    for path in sorted(results_root.rglob("results.jsonl")):
        sources.append(path)
        try:
            fh = open(path, "rb")
        except OSError as exc:
            unreadable[path] = unreadable.get(path, 0) + 1
            safe_print(f"WARN: unreadable results file {path}: {exc}",
                       stream=sys.stderr)
            continue
        with fh:
            for lineno, raw_line in enumerate(fh, start=1):
                if not raw_line.strip():
                    continue
                try:
                    encoding = "utf-8-sig" if lineno == 1 else "utf-8"
                    line = raw_line.decode(encoding).strip()
                    if not line:
                        continue
                    parsed = json.loads(
                        line, parse_constant=_reject_json_constant
                    )
                    if not isinstance(parsed, dict):
                        raise ValueError(
                            f"result row is {type(parsed).__name__}, not an object"
                        )
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                    unreadable[path] = unreadable.get(path, 0) + 1
                    safe_print(
                        f"WARN: unreadable row {path}:{lineno}: {exc}",
                        stream=sys.stderr,
                    )
                    continue
                try:
                    source = path.parent.relative_to(results_root).as_posix()
                except ValueError:
                    source = path.parent.as_posix()
                parsed.setdefault("_ssevalSource", source or ".")
                rows.append(parsed)
    return rows, sources, unreadable


def fmt_pct(x: float) -> str:
    return "n/a" if x != x else f"{100 * x:.1f}%"  # NaN-safe


def fmt_num(x) -> str:
    """Render a count, distinguishing a real 0 from a missing value.

    The `r.get('total') or '?'` idiom prints '?' for a genuine zero, which is
    exactly the case ("collected 0 of ...") these bullets exist to describe.
    """
    return "?" if x is None else str(x)


def fmt_rate(x) -> str:
    """Pass rate of an excluded row, without NaN gymnastics at the call site.

    Deliberately total: this renders EXCLUDED rows, i.e. exactly the rows whose
    fields are already suspect (a hand-repaired `"passRate": "n/a"` is what
    stats' unparseable-rate bucket exists for, and a `degraded` row reaches
    here without ever passing numeric_pass_rate's guard). A ValueError out of
    float() here aborts the WHOLE report, destroying the per-reason accounting
    that is the only record of what went missing — the one outcome
    accounting_lines() says must never happen. The bad value is printed
    verbatim so an operator can find who wrote it.
    """
    if x is None:
        return "n/a"
    try:
        rate = float(x)
    except (TypeError, ValueError):
        return f"unparseable ({x!r})"
    return fmt_pct(rate) if math.isfinite(rate) else f"non-finite ({x!r})"


def run_id(r: dict) -> str:
    """Identify a run the way the index now does: version/task/mode/rollout.

    Mode is part of the identity, so an excluded synspec run is
    distinguishable from its direct control rather than reading as one run.
    """
    if not isinstance(r, dict):
        return f"malformed-row={r!r}"
    campaign = ""
    if r.get("experimentId") is not None or r.get("configHash") is not None:
        campaign = (
            f"{r.get('experimentId') or '?'}/{r.get('configHash') or '?'}/"
        )
    return campaign + (
        f"{r.get('version') or '?'}/{r.get('task') or '?'}"
        f"/{r.get('mode') or '?'}/rollout={r.get('rollout', '')}"
    )


# ---- Comparability guards — a table that looks clean must actually be clean ----

def version_warning(versions: list[str]) -> list[str]:
    """Warn when rows span more than one SynergySpec overlay/SUT version."""
    if len(versions) <= 1:
        return []
    named = ", ".join(f"`{v}`" for v in versions)
    return [
        f"> **WARNING — these rows span {len(versions)} overlay/SUT versions: {named}.**",
        "> Each version is reported as its own cell and is never pooled. Rows from "
        "different versions cannot be attributed solely to the SUT because complete "
        "harness provenance is not recorded.",
        "",
    ]


def campaign_identity_note(rows: list[dict]) -> list[str]:
    """Disclose whether experiment/config grouping is fully attributable."""
    missing = [
        row for row in rows
        if not row.get("experimentId") or not row.get("configHash")
    ]
    identities = {
        (row_experiment(row), row_config_hash(row))
        for row in rows
    }
    lines = [
        f"_Campaign grouping: {len(identities)} experiment/config identity "
        "pair(s); cells and paired comparisons never cross those identities._",
        "",
    ]
    if missing:
        lines = [
            f"> **CAMPAIGN IDENTITY UNRECORDED on {len(missing)} of "
            f"{len(rows)} row(s).** Legacy rows are partitioned by source "
            "directory when that context is available; rows without it are "
            "displayed under `legacy/unknown`. Historical campaign identity "
            "cannot be reconstructed after the fact.",
            "",
        ] + lines
    return lines


def schema_warning(rows: list[dict]) -> list[str]:
    """Warn when the loaded rows were graded under more than one rule set.

    `verdict` is computed once, at index time, so a results.jsonl can hold rows
    from before and after a grading change and still look perfectly uniform.
    Rows written before the denominator check carry no `denominatorOk` key and
    were graded "valid" without it: re-running `sseval index` on their run-roots
    can reclassify them `degraded` and silently remove a published cell from the
    aggregate. Stating the split is the only thing that lets a reader tell "the
    data changed" from "the grading rule changed" — provenance_note() cannot,
    because schemaVersion is deliberately not treated as harness provenance
    there.
    """
    schemas = sorted(
        {str(r["schemaVersion"]) for r in rows if r.get("schemaVersion") is not None}
    )
    # Only AGGREGATED rows matter here: an excluded row is already reported by
    # reason, so its vintage cannot quietly move a number.
    stale = [
        r for r in rows
        if exclusion_reason(r) is None and "denominatorOk" not in r
    ]
    if len(schemas) <= 1 and not stale:
        return []
    lines = []
    if len(schemas) > 1:
        named = ", ".join(f"`{s}`" for s in schemas)
        lines.append(
            f"> **SCHEMA MISMATCH — these rows carry {len(schemas)} record "
            f"schemas: {named}.** Record format and verdict rules move together, "
            "so rows of different schemas were not graded the same way."
        )
    if stale:
        lines.append(
            f"> **{len(stale)} of {len(rows)} rows predate the denominator check "
            "and were graded under the previous verdict rules; their inclusion "
            "is not comparable.** Re-indexing their run-roots applies the "
            "denominator check and may drop them from the aggregate — that would "
            "be a change of grading rule, not of data."
        )
    lines.append("")
    return lines


def provenance_note(rows: list[dict]) -> list[str]:
    """State plainly what is known about the harness that produced these rows.

    Emitted even for a single-version report: rollouts within one version can
    still come from different harness builds. Saying "provenance unrecorded" is
    honest; saying nothing implies the comparison was controlled.

    COVERAGE is counted per key, not merely presence. The previous version
    collected the distinct values of each key across the rows that HAD it and
    then treated "some row carries this key" as "provenance is recorded", so a
    single stamped row among N legacy ones suppressed the UNRECORDED paragraph
    entirely and printed "`harnessSha` is uniform across rows" — a uniformity
    claim over rows that record nothing, which is how every legacy cell would
    silently inherit one new row's provenance the day stamping lands.
    """
    # schemaVersion is excluded from the lines below because it would otherwise
    # read as recorded harness provenance and license a comparison it cannot
    # license. A schemaVersion SPLIT is not swallowed: schema_warning() reports
    # it, and more usefully, as a grading-rule split.
    strong_keys = [k for k in PROVENANCE_KEYS if k != "schemaVersion"]
    total = len(rows)
    present = {
        key: [r for r in rows if r.get(key) not in (None, "")]
        for key in strong_keys
    }
    recorded = {k: v for k, v in present.items() if v}
    if not recorded:
        return [
            "Build/harness provenance is UNRECORDED in these rows: no harness "
            "version/commit, builder image identity/version manifest, grading "
            "image digest, scorer version, model, seed, or egress policy is "
            "stored. `schemaVersion` pins only the record format. Differences "
            "across versions remain uncontrolled.",
        ]
    out = []
    for key, rs in recorded.items():
        seen = sorted({str(r[key]) for r in rs})
        if len(rs) == total:
            coverage = f"recorded on all {total} row(s)"
        else:
            coverage = (
                f"recorded on {len(rs)} of {total} row(s); the other "
                f"{total - len(rs)} record none"
            )
        if len(seen) > 1:
            out.append(
                f"PROVENANCE MISMATCH — `{key}` differs across rows: "
                + ", ".join(seen)
                + f" ({coverage})"
            )
        else:
            out.append(f"`{key}` is uniform ({seen[0]}) — {coverage}.")
    # A row carrying none of the strong keys is as unprovenanced as it was
    # before any stamping existed; it must keep saying so in its own right
    # rather than inheriting the line above.
    blank = [
        r for r in rows if not any(r.get(k) not in (None, "") for k in strong_keys)
    ]
    if blank:
        out.append(
            f"Build/harness provenance is UNRECORDED for {len(blank)} of {total} "
            "row(s): they store none of the provenance fields above. The field(s) "
            "above describe only the rows "
            "that carry them and license no comparison with the rest."
        )
    missing = [k for k in strong_keys if not present[k]]
    if missing:
        out.append(
            "Build/harness provenance is partly UNRECORDED: no row records "
            + ", ".join(f"`{k}`" for k in missing)
            + ". Differences across versions remain uncontrolled in those "
            "dimensions."
        )
    return out


# leak_gate.py records "scanned" only when the SQLite leg actually read the
# agent's tool IO. Every other value it can write (transcript-missing,
# transcript-empty, transcript-unverified, not-provided) means that leg did not
# run, and the exemption is deliberate: `transcript:unverified-db` is reported
# at HIGH but never by itself calls a run leaked, because absent coverage is
# not evidence of a cheat.
SCANNED_TRANSCRIPT_STATUS = "scanned"


def transcript_coverage_note(rows: list[dict]) -> list[str]:
    """Name the AGGREGATED rows whose transcript was never scanned.

    PROTOCOL's contamination section states the consequence outright — "a run
    whose transcript was never scanned can still be `clean`, so
    `transcriptStatus` must be read alongside the verdict" — and then the
    report made that impossible to do: `transcriptStatus` was printed only by
    exclusion_detail(), which an aggregated row never reaches. So the one leg
    that catches a hidden-test or foreign-path READ in the agent's own tool IO
    could have been skipped under a `clean` verdict, and the published cell
    said nothing about it.

    Excluded rows are not listed here: they are already reported by reason
    below and contribute to no number.
    """
    aggregated = [r for r in rows if exclusion_reason(r) is None]
    gaps: dict[str, list[dict]] = {}
    for r in aggregated:
        status = r.get("transcriptStatus")
        status = str(status) if status else None
        if status == SCANNED_TRANSCRIPT_STATUS:
            continue
        # A row with no transcriptStatus at all is not "scanned by default":
        # unknown coverage is a gap, and the legacy rows on disk are exactly
        # the ones a reader would otherwise assume were audited.
        gaps.setdefault(status or "unrecorded", []).append(r)
    if not gaps:
        return []
    n = sum(len(rs) for rs in gaps.values())
    lines = [
        f"> **TRANSCRIPT COVERAGE — {n} of {len(aggregated)} aggregated run(s) "
        "are not recorded as transcript-scanned.** A `clean` leak verdict does "
        "not attest transcript coverage: a workspace-only scan still reads "
        "`clean` by design. The transcript leg is the one that sees a "
        "hidden-test or foreign-path READ in the agent's tool IO, so the pass "
        "rates these runs contribute rest on a workspace-only audit.",
        "> Status by aggregated run:",
    ]
    for status in sorted(gaps):
        ids = ", ".join(f"`{run_id(r)}`" for r in gaps[status])
        lines.append(f"> - `{status}` ({len(gaps[status])}): {ids}")
    lines.append("")
    return lines


def unreadable_note(unreadable: dict | None) -> list[str]:
    """Report lines that failed to parse, in the BODY, next to the numbers.

    A dropped line is a deleted run record: it reaches neither the per-cell
    table nor the exclusion list, and accounting_lines() structurally cannot
    see it because it reconciles only the rows that loaded — so the report went
    on certifying "no run left the aggregate without being named below" while a
    rollout had vanished. A stderr WARN is not that visibility; the artifact is.
    """
    items = [(p, n) for p, n in (unreadable or {}).items() if n]
    if not items:
        return []
    total = sum(n for _, n in items)
    lines = [
        f"> **{total} unreadable line(s) in the loaded results files — that "
        "many run records are MISSING from every number below.** The accounting "
        "block cannot see them: it reconciles only rows that loaded, so it will "
        "read as balanced regardless.",
    ]
    lines += [f"> - {n} in `{p}`" for p, n in items]
    lines.append("")
    return lines


def duplicate_ids(rows: list[dict]) -> list[str]:
    """Identity keys that appear more than once across the loaded files.

    load_rows() concatenates every results.jsonl under the root, and archived
    trees often hold a byte-identical copy of a live one — which silently
    doubles a cell's rollouts and collapses its bootstrap CI to zero width.
    Duplicates are surfaced, never dropped: silently dropping on an incomplete
    key is precisely how a mode's row vanished from the index in the first
    place.
    """
    counts: dict[str, int] = {}
    for r in rows:
        key = run_id(r)
        counts[key] = counts.get(key, 0) + 1
    return [k for k, n in counts.items() if n > 1]


def runroot_collisions(rows: list[dict]) -> list[str]:
    """Run roots loaded under MORE THAN ONE identity key.

    duplicate_ids() only sees an exact key repeat. Since mode joined the key,
    the same PHYSICAL run indexed twice under different dimensions — a legacy
    row with no mode beside a re-indexed row with mode='synspec', a renumbered
    rollout, a relabelled version — produces two rows with two distinct keys,
    and both survive dedupe. Surviving is the right default (dropping on an
    incomplete key is what deleted a mode's row in the first place), but
    nothing else on the page says those rows are ONE run, so it is counted
    twice in whatever aggregates it lands in. Bucketing by runRoot catches
    mode-drift, rollout-drift and version-drift in a single check.

    Rows carrying no runRoot are skipped rather than pooled under a shared
    empty key: "no run root recorded" is not evidence of a collision.
    """
    buckets: dict[str, list[str]] = {}
    for r in rows:
        root = r.get("runRoot")
        if not root:
            continue
        keys = buckets.setdefault(str(root), [])
        key = run_id(r)
        if key not in keys:
            keys.append(key)
    out = []
    for root in sorted(buckets):
        keys = buckets[root]
        if len(keys) > 1:
            out.append(
                f"`{root}` — indexed under {len(keys)} identity keys: "
                + ", ".join(f"`{k}`" for k in keys)
            )
    return out


# ---- Accounting integrity — the header's arithmetic, checked instead of claimed ----

def accounting_lines(
    rows: list[dict], cells: list, exclusions: dict[str, list[dict]]
) -> list[str]:
    """Reconcile "rows loaded = aggregated + excluded" and say so in the report.

    The header sentence used to be a bare claim: the three numbers were summed
    from three places and never compared, so the first filter added on ONE side
    — a skip inside summarize_cells(), a bucket quietly dropped by
    count_exclusions() — would remove runs from the report while the sentence
    went on reading as if it balanced. That is the failure this report exists to
    prevent, applied to the report itself.

    Both sides are therefore recomputed here and each is checked against
    stats.exclusion_reason() separately, not just against the total: comparing
    only the sum tells a reader the books are wrong, comparing each side names
    WHICH one drifted, and two offsetting drifts would otherwise cancel.

    Deliberately not an `assert`: it disappears under `python -O`, and a report
    that refuses to render is strictly worse than one that renders carrying a
    visible warning — a mismatch is exactly when the reader most needs the
    per-reason listing below to see what went missing. Deliberately not a bare
    print either: the mismatch belongs in the rendered artifact, next to the
    numbers it discredits, not in a terminal nobody kept.
    """
    aggregated = sum(c.rollouts for c in cells)
    excluded = sum(len(rs) for rs in exclusions.values())
    aggregatable = sum(1 for r in rows if exclusion_reason(r) is None)
    problems = []
    if aggregated != aggregatable:
        problems.append(
            f"the per-cell table holds {aggregated} rollout(s), but "
            f"{aggregatable} of the {len(rows)} loaded row(s) pass the "
            "aggregation predicate — `summarize_cells()` is filtering on "
            "something `exclusion_reason()` does not know about, so the "
            "difference is missing from BOTH the table and the exclusion list"
        )
    if excluded != len(rows) - aggregatable:
        problems.append(
            f"{excluded} row(s) are listed by reason, but "
            f"{len(rows) - aggregatable} row(s) fail the aggregation predicate "
            "— `count_exclusions()` is dropping rows it is supposed to be "
            "naming"
        )
    if aggregated + excluded != len(rows):
        delta = len(rows) - aggregated - excluded
        fate = (
            f"{delta} row(s) are in NEITHER place and vanished from this report"
            if delta > 0
            else f"{-delta} row(s) are counted TWICE"
        )
        problems.append(
            f"{len(rows)} row(s) loaded but {aggregated} + {excluded} = "
            f"{aggregated + excluded} accounted for: {fate}"
        )
    if not problems:
        return [
            f"_Accounting checked: {len(rows)} loaded = {aggregated} aggregated "
            f"+ {excluded} excluded, and both sides agree with the exclusion "
            "predicate — no run left the aggregate without being named below._",
            "",
        ]
    return [
        "> **ACCOUNTING MISMATCH — the run counts in this report do not "
        "reconcile. Every number below is unverified until this is resolved.**",
    ] + [f"> - {p}." for p in problems] + [
        "> The report is rendered anyway, deliberately: refusing to render "
        "would destroy the per-reason accounting a reader needs in order to "
        "find the runs that went missing.",
        "",
    ]


# ---- Exclusion rendering ----

def exclusion_detail(reason: str, r: dict) -> str:
    """Reason-specific evidence, so an operator need not open the run dir."""
    if reason == "malformed-row":
        return f"non-object record: {r.get('_ssevalMalformedRow')!r}"
    if reason == "degraded":
        return (
            f"collected {fmt_num(r.get('total'))} of "
            f"{fmt_num(r.get('reportedCount'))} reported tests in the agent's "
            f"workspace; pass rate {fmt_rate(r.get('passRate'))} sits on that "
            "short denominator — which RAISES it — and is NOT aggregated"
        )
    if reason == "grading-failed":
        return (
            f"the scorer exited {fmt_num(r.get('scoreExitCode'))} having "
            f"collected {fmt_num(r.get('total'))} of "
            f"{fmt_num(r.get('reportedCount'))} reported tests — the GRADING "
            "run failed (container killed, scoring image never built, or the "
            "scorer itself raised), so nothing the agent produced was measured. "
            "This is the harness's shortfall, not the agent's: do not read it "
            "as a result about the system under test."
        )
    if reason == "unscoreable":
        # `r.get('total')` is the COLLECTED count, so falling back to it for
        # the expected count printed "collected 0 of 0 expected tests" — which
        # reads as if the benchmark declared nothing. Say only what the row
        # actually records.
        if r.get("reportedCount") is None:
            counts = (
                f"collected {fmt_num(r.get('total'))} test(s); the count the "
                "benchmark declared is UNRECORDED on this row, so there is "
                "nothing to compare the collection against"
            )
        else:
            counts = (
                f"collected {fmt_num(r.get('total'))} of "
                f"{fmt_num(r.get('reportedCount'))} reported tests"
            )
        return (
            f"{counts} (collection failure or grading hang; see the run's "
            "pytest_output.log). Excluded from the cell mean; listed here so "
            "it is not mistaken for a run that never happened."
        )
    if reason == "unparseable-rate":
        # Print the value verbatim: the operator's next move is to find who
        # wrote it, and "not a number" alone does not distinguish a hand-typed
        # "n/a" from a NaN that json.loads accepted without comment.
        return (
            f"passRate is recorded as {r.get('passRate')!r}, which is not a "
            f"finite rate in [0, 1]; collected {fmt_num(r.get('total'))} "
            "test(s). The "
            "record is corrupt, not the run — excluded rather than coerced, "
            "because coercing it is how one bad row used to abort the whole "
            "report inside float()."
        )
    if reason == "unparseable-count":
        return (
            "one or more count fields are not non-negative whole numbers: "
            f"passed={r.get('passed')!r}, failed={r.get('failed')!r}, "
            f"errors={r.get('errors')!r}, total={r.get('total')!r}"
        )
    if reason == "impossible-counts":
        return (
            "count invariants fail: "
            f"passed={r.get('passed')!r}, failed={r.get('failed')!r}, "
            f"errors={r.get('errors')!r}, total={r.get('total')!r}"
        )
    if reason == "inconsistent-rate":
        return (
            f"passRate={r.get('passRate')!r} disagrees with "
            f"passed={r.get('passed')!r}/total={r.get('total')!r}"
        )
    if reason == "build-failed":
        return (
            f"built={r.get('built')!r} after {fmt_num(r.get('attempts'))} "
            "attempt(s) — nothing was graded"
        )
    return (
        f"verdict={r.get('verdict')!r}, leak={r.get('leakVerdict')}, "
        f"score={r.get('scoreVerdict')}, transcript={r.get('transcriptStatus')}"
    )


def render_exclusions(exclusions: dict[str, list[dict]]) -> list[str]:
    """List every excluded run with its reason.

    An excluded run is never merely absent: the reader has to be able to tell
    "no data" from "data we refuse to trust", and why.
    """
    if not exclusions:
        return ["", "## Excluded runs", "", "_None — every loaded run aggregated._"]
    lines = [
        "",
        "## Excluded runs (not aggregated, reported per protocol)",
        "",
        "| Reason | Runs | Meaning |",
        "|---|---|---|",
    ]
    for reason, rs in exclusions.items():
        meaning = EXCLUSION_REASONS.get(reason, "unrecognized exclusion reason")
        lines.append(f"| {reason} | {len(rs)} | {meaning} |")
    for reason, rs in exclusions.items():
        lines += ["", f"### {reason} ({len(rs)})", ""]
        for r in rs:
            lines.append(f"- {run_id(r)} — {exclusion_detail(reason, r)}")
    return lines


def render_comparisons(cells: list, seed: int = 0) -> list[str]:
    """Paired blocks, one per experiment/config/version identity.

    Never pooled across campaigns or versions: such a delta would conflate the
    configuration/harness with the system under test.
    """
    lines = [
        "",
        "## Paired comparison: synspec − direct "
        "(within experiment, config, and version)",
        "",
    ]
    comparisons = compare_modes(cells)
    if not comparisons:
        lines.append("_No aggregatable cells — nothing to compare._")
        return lines
    for cmp in comparisons:
        lines += [
            f"### Experiment `{cmp.experiment_id}` · config "
            f"`{cmp.config_hash}` · version `{cmp.version}`",
            "",
        ]
        if not cmp.tasks:
            modes = sorted({
                c.mode for c in cells
                if c.version == cmp.version
                and c.experiment_id == cmp.experiment_id
                and c.config_hash == cmp.config_hash
            })
            lines += [
                f"_No task in this version has aggregatable runs in BOTH modes "
                f"(modes present: {', '.join(modes) or 'none'}) — no comparative "
                "claim is supported by the current data._",
                "",
                "_This is a statement about the data on hand, not about the "
                "missing mode's outcome: check the excluded runs above and the "
                "index before concluding a control did not run._",
                "",
            ]
            continue
        lo, hi = cmp.ci(seed=seed)
        sign_p = cmp.sign_test()
        interval_excludes_zero = not (lo <= 0.0 <= hi)
        lines += [
            f"- Tasks paired: {', '.join(cmp.tasks)} (n={len(cmp.tasks)})",
            f"- Mean delta: {fmt_pct(cmp.mean_delta)} "
            "(bootstrap percentile interval, nominal 95%: "
            f"[{fmt_pct(lo)}, {fmt_pct(hi)}])",
            f"- Exact two-sided sign-test p-value: {sign_p:.3f}",
            "- Bootstrap percentile interval excludes zero: "
            f"{'YES' if interval_excludes_zero else 'NO'}",
        ]
        if len(cmp.deltas) < cmp.MIN_PAIRED_TASKS:
            lines.append(
                f"- **Insufficient paired tasks (n={len(cmp.deltas)} < "
                f"{cmp.MIN_PAIRED_TASKS})** — an interval over so few deltas is "
                "degenerate; no comparative claim is supported regardless of "
                "the interval above."
            )
        else:
            supported = cmp.claim_supported(seed=seed)
            lines.append(
                "- Pre-specified comparative criterion "
                "(exact sign-test p < 0.05 and interval excludes zero): "
                f"{'MET' if supported else 'NOT MET'} — a comparative claim "
                f"{'is' if supported else 'is NOT'} supported."
            )
        lines.append("")
    return lines


def render(
    rows: list[dict],
    sources: list[Path],
    seed: int = 0,
    unreadable: dict | None = None,
) -> str:
    rows = [
        row if isinstance(row, dict)
        else {"_ssevalMalformedRow": row}
        for row in rows
    ]
    cells = summarize_cells(rows)
    exclusions = count_exclusions(rows)
    versions = versions_present(rows)
    aggregated = sum(c.rollouts for c in cells)
    excluded = sum(len(rs) for rs in exclusions.values())
    lines = [
        "# Results",
        "",
        f"Generated by `sseval report` from {len(sources)} results.jsonl file(s); "
        f"{len(rows)} run record(s) = {aggregated} aggregated + {excluded} excluded "
        "(every excluded run is listed below with its reason).",
        "",
    ]
    # First, because it is the only failure that removes a run from BOTH sides
    # of the accounting block that follows it.
    lines += unreadable_note(unreadable)
    lines += accounting_lines(rows, cells, exclusions)
    lines += campaign_identity_note(rows)
    lines += version_warning(versions)
    lines += schema_warning(rows)
    lines += transcript_coverage_note(rows)
    lines += [f"_{note}_" for note in provenance_note(rows)] + [""]
    dupes = duplicate_ids(rows)
    if dupes:
        lines += [
            "## Duplicate run records",
            "",
            "These identity keys (version/task/mode/rollout) were loaded more "
            "than once — most likely an archived copy of a live tree under the "
            "same --results root. They are NOT deduped here; every duplicate "
            "inflates its cell's rollout count and narrows its bootstrap interval.",
            "",
        ]
        lines += [f"- `{k}`" for k in dupes]
        lines.append("")
    collisions = runroot_collisions(rows)
    if collisions:
        lines += [
            "## Same run root, different identity keys",
            "",
            "One physical run directory was loaded under more than one "
            "(version/task/mode/rollout) key — mode-, rollout- or version-drift "
            "between indexing passes (e.g. a legacy row with no mode beside a "
            "re-indexed one that has it). Dedupe keys on that tuple, so every "
            "one of these rows survives and the SAME run is counted once per "
            "key in whatever cell it lands in.",
            "",
        ]
        lines += [f"- {c}" for c in collisions]
        lines.append("")
    lines += [
        "## Per-cell summary",
        "",
        "| Experiment | Config hash | Version | Task | Mode | Rollouts "
        "| Mean pass rate | Bootstrap percentile interval (nominal 95%) "
        "| Pooled-test Wilson score interval (nominal 95%) |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for c in cells:
        lo, hi = c.ci(seed=seed)
        wlo, whi = c.wilson()
        bootstrap = (
            "n/a"
            if math.isnan(lo) or math.isnan(hi)
            else f"[{fmt_pct(lo)}, {fmt_pct(hi)}]"
        )
        wilson = (
            "n/a"
            if math.isnan(wlo) or math.isnan(whi)
            else f"[{fmt_pct(wlo)}, {fmt_pct(whi)}]"
        )
        lines.append(
            f"| {c.experiment_id} | {c.config_hash} | {c.version} | "
            f"{c.task} | {c.mode} | {c.rollouts} "
            f"| {fmt_pct(c.mean_pass_rate)} | {bootstrap} | {wilson} |"
        )
    lines += render_exclusions(exclusions)
    lines += render_comparisons(cells, seed=seed)
    lines += ["", "_Sources:_", ""]
    lines += [f"- `{Path(p).as_posix()}`" for p in sources]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--results", default="./results", help="root containing results.jsonl files")
    p.add_argument("--out", default=None, help="write markdown here (default: stdout)")
    p.add_argument("--seed", type=int, default=0, help="bootstrap seed (deterministic reports)")
    args = p.parse_args(argv)

    root = Path(args.results)
    if not root.exists():
        safe_print(f"error: results root not found: {root}", stream=sys.stderr)
        return 2
    rows, sources, unreadable = load_rows(root)
    if not rows:
        safe_print(f"error: no results.jsonl rows under {root}", stream=sys.stderr)
        return 2
    text = render(rows, sources, seed=args.seed, unreadable=unreadable)
    if args.out:
        output = Path(args.out)
        output.parent.mkdir(parents=True, exist_ok=True)
        # Reports are committed artifacts and CI compares them byte-for-byte.
        # Disable platform newline translation so regeneration is identical on
        # Windows and POSIX hosts.
        with output.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        safe_print(f"wrote {args.out}")
    else:
        safe_print(text.rstrip("\n"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
