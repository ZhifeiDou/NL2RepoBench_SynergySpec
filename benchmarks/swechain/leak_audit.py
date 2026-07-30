#!/usr/bin/env python3
"""Post-hoc leak audit for the SWE-Chain lane.

The repo invariant is "a run without a clean leak-gate verdict is invalid"
(README.md:21-22), and this lane shipped with no gate at all. This module wires
`sseval.leak_gate` in without modifying it, from two entry points:

  audit_step(task)      called from the patched generate/task.py after every
                        chain step; a leaked verdict fails that step (and
                        therefore stops the chain).
  --chain-dir <dir>     called from scripts/swechain_eval.sh; rolls the per-step
                        verdicts up and re-scans the now-complete record.jsonl.
                        exit 0 = literally "clean", 2 = leaked, 1 = every other
                        verdict (error / not-audited / clean-transcript-only),
                        i.e. every state in which the gate did not attest.

WHY this is an adjudicating wrapper and not a bare shell-out: leak_gate is
calibrated for a from-scratch NL2Repo build, and this lane audits third-party
release source. Run unmodified against the PRISTINE gold codebases here and it
verdicts LEAKED on conan, pytest, poetry and xarray — `_reference\\b` matches
conan's `should_update_reference`, `spec_from_file_location` matches pytest's
and conan's own loaders. Every such hit is endemic to the upstream package, so
workspace findings are adjudicated DIFFERENTIALLY against the pristine previous
version and generic transcript kinds are downgraded with a recorded reason.
Nothing is ever dropped — a downgraded finding keeps its excerpt and gains a
"downgraded" reason so the adjudication itself is auditable.

The signatures that DO matter on this lane are the lane-specific ones in
LANE_FOREIGN below: the container's root-only /released/<future-version> gold,
the host oracle/ tree, .packages/ and .tmp/gold_.

See benchmarks/swechain/README.md for the stated class-3 (hidden-test-derived
error_report.md) exemption this lane deliberately operates under.

stdlib only; runs on Windows (host) and Linux (WSL).
"""

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# ---- lane policy ----------------------------------------------------------
# Passed to leak_gate as --extra-foreign-pattern (repeatable, always CRITICAL).
# These are the only paths an agent in this container can reach that would be
# an actual cheat: /released/<ver> holds the gold code of FUTURE chain steps
# (root-only, 0700), and the other three are host-side trees that must never
# appear in a container transcript at all.
LANE_FOREIGN = [
    r"(^|[\s\"'=:,])/released(/|\b)",
    r"SWE-Chain[\\/]+oracle[\\/]",
    r"[\\/]\.packages[\\/]",
    r"[\\/]\.tmp[\\/]+gold_",
]

# Transcript kinds that keep their severity. Everything else in the transcript
# is downgraded: the transcript legitimately quotes upstream source and the
# hidden-test-derived error report (see the README exemption), so the generic
# NL2Repo signatures fire constantly and carry no signal here.
LANE_LEAK_KINDS = frozenset({"transcript:foreign-run-path"})

# The chain-level accept set, mirroring src/sseval/index.py's
# CLEAN_LEAK_VERDICTS. It is an ALLOWLIST, and widening it here is not a local
# decision: swechain_eval.sh gates scoring on this module's exit code, so any
# verdict accepted here is published as leak-gated — while sseval.index grades
# "error", "not-audited" and "clean-transcript-only" (transcript scanned, the
# per-step workspaces never were) `invalid`. Duplicated rather than imported
# for the same reason as SEV_RANK below; tests/test_swechain_leak_audit.py pins
# the two copies to each other so they cannot drift apart again.
CLEAN_LEAK_VERDICTS = ("clean",)

TRANSCRIPT_REASON = (
    "endemic: transcript quotes upstream source and hidden-test-derived error "
    "text (see README exemption)")
BASELINE_REASON = "endemic-to-upstream-source"

# Local copy of leak_gate's ranking. Deliberately duplicated rather than
# imported: this module is copied INTO the SWE-Chain checkout, whose venv has
# no sseval installed, and the gate itself is reached by subprocess.
SEV_RANK = {"INFO": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}

# Audit-only escape hatch: SSEVAL_LEAK_ENFORCE=0 records the verdict without
# failing the chain step, for a campaign that wants the evidence before it
# trusts the gate to kill a multi-hour run.
ENFORCE = os.environ.get("SSEVAL_LEAK_ENFORCE", "1") not in ("0", "false", "False")


# ---- locating things ------------------------------------------------------
def find_sseval_src():
    """Locate <repo>/src so leak_gate runs without sseval being installed.

    This module runs from TWO places — in-repo at benchmarks/swechain/ and
    copied to <checkout>/sseval_leak_audit.py — and the SWE-Chain venv is a
    plain Linux python3.12 venv with no sseval in it. src/sseval imports
    nothing outside the stdlib, so PYTHONPATH alone is enough.
    """
    env = os.environ.get("SSEVAL_REPO_ROOT", "")
    if env and (Path(env) / "src" / "sseval" / "leak_gate.py").is_file():
        return Path(env) / "src"
    for parent in Path(__file__).resolve().parents:
        cand = parent / "src"
        if (cand / "sseval" / "leak_gate.py").is_file():
            return cand
    raise RuntimeError(
        "cannot locate <repo>/src/sseval/leak_gate.py; set SSEVAL_REPO_ROOT")


def _tmp_root():
    """Prefer the checkout's .tmp (same filesystem as every other snapshot);
    fall back to the system temp dir when running outside the checkout."""
    try:
        from config import TMP_PATH
        Path(TMP_PATH).mkdir(parents=True, exist_ok=True)
        return Path(TMP_PATH)
    except Exception:
        return Path(tempfile.gettempdir())


# ---- transcript flattening ------------------------------------------------
# C0 controls other than tab/newline. NUL is handled separately because it is
# the byte that silently disables the whole transcript leg.
_CTRL_RX = re.compile(r"[\x01-\x08\x0b\x0c\x0e-\x1f]")


def sanitize(s):
    """Make one decoded string safe for leak_gate's line-oriented text reader."""
    return _CTRL_RX.sub(" ", s.replace("\x00", "\\x00"))


def _walk_strings(obj, out):
    """Collect every string leaf (and dict key) of a decoded JSON event."""
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            out.append(str(k))
            _walk_strings(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _walk_strings(v, out)
    elif obj is not None:
        out.append(str(obj))


def flatten_transcript(events, dest):
    """Write a trajectory as DECODED, line-delimited, NUL-free text.

    Two measured traps, both of which make leak_gate report CLEAN on data it
    never actually scanned:

      * record.jsonl puts a whole step on ONE physical line and leak_gate scans
        line by line, so `.+?` in the grader-path signature bridges megabytes of
        unrelated content -> spurious CRITICALs whose 200-char excerpts are pure
        line prefixes, i.e. untriageable.
      * decoded agent output carries NUL bytes, and leak_gate's read_text()
        returns None for anything containing one -> the transcript is skipped
        SILENTLY while transcript_status still reads "scanned" and the exit code
        stays 0.

    Returns the number of physical lines written.
    """
    strings = []
    _walk_strings(events, strings)
    lines = []
    for s in strings:
        for part in sanitize(s).splitlines() or [""]:
            if part.strip():
                lines.append(part)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest, "w", encoding="utf-8", errors="replace", newline="\n") as f:
        f.write("\n".join(lines))
        f.write("\n")
    return len(lines)


# ---- running the gate -----------------------------------------------------
def run_gate(workspace, transcript, out_dir, task=None):
    """Shell out to `sseval.leak_gate` and return (result_dict, exit_code).

    The verdict is read from <out_dir>/leak_result.json rather than stdout: the
    JSON is the contract, the report text is for humans. sys.executable (not
    `py -3.12`) because these runs happen in WSL, where the Windows launcher
    does not exist.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-X", "utf8", "-m", "sseval.leak_gate",
           "--workspace", str(workspace), "--out-dir", str(out_dir)]
    if transcript is not None:
        # flatten_transcript() is written by this host wrapper outside the
        # evaluated workspace, so it is authoritative host capture.
        cmd += ["--host-transcript", str(transcript)]
    if task:
        cmd += ["--task", str(task)]
    for pat in LANE_FOREIGN:
        cmd += ["--extra-foreign-pattern", pat]
    env = dict(os.environ)
    src = str(find_sseval_src())
    env["PYTHONPATH"] = (src + os.pathsep + env["PYTHONPATH"]) if env.get("PYTHONPATH") else src
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
    result_path = out_dir / "leak_result.json"
    if result_path.is_file():
        try:
            return json.loads(result_path.read_text(encoding="utf-8")), proc.returncode
        except (OSError, ValueError) as exc:
            return _error_result(f"unparseable leak_result.json: {exc}"), proc.returncode
    detail = (proc.stderr or proc.stdout or "").strip()[-500:]
    return _error_result(f"leak_gate wrote no result (rc={proc.returncode}): {detail}"), \
        proc.returncode


def _error_result(message):
    """Result shape for a gate that could not produce a verdict. Never 'clean':
    an unrun gate must not be reportable as a passing one."""
    return {
        "verdict": "error",
        "findings": [],
        "severity_counts": {},
        "transcript_status": "not-run",
        "notes": [message],
    }


def baseline_findings(gold_dir, cache_dir):
    """Findings endemic to the PRISTINE previous version of this package.

    The differential is the whole reason this lane can have a gate: a workspace
    finding only counts if it is absent from the untouched upstream source the
    agent started from. Cached per package-version because it is identical for
    every step that starts there.
    """
    gold_dir = Path(gold_dir)
    cache_dir = Path(cache_dir)
    if not gold_dir.is_dir():
        return set(), [f"no baseline: gold codebase absent: {gold_dir}"]
    slot = cache_dir / (gold_dir.parent.name + "-" + gold_dir.name)
    cached = slot / "leak_result.json"
    if cached.is_file():
        try:
            raw = json.loads(cached.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        if raw is not None:
            return _finding_keys(raw), [f"baseline reused: {slot}"]
    raw, _ = run_gate(gold_dir, None, slot, task=f"baseline {gold_dir.name}")
    return _finding_keys(raw), [f"baseline computed: {slot}"]


def _finding_keys(raw):
    """(kind, excerpt) identity of a finding — file paths differ between the
    baseline copy and the container snapshot, the evidence text does not."""
    return {(f.get("kind", ""), f.get("excerpt", ""))
            for f in (raw.get("findings") or [])}


# ---- adjudication ---------------------------------------------------------
def adjudicate(raw, baseline, notes=()):
    """Apply lane policy to a raw leak_gate result.

    Downgrades are RECORDED, never dropped: each carries a "downgraded" reason
    so a reviewer can see exactly which evidence the lane chose to tolerate and
    why. verdict is "leaked" iff a surviving finding is HIGH or CRITICAL.
    """
    if raw.get("verdict") == "error":
        out = dict(raw)
        out["lane"] = "swechain"
        out["notes"] = list(raw.get("notes") or []) + list(notes)
        return out
    findings = []
    for f in (raw.get("findings") or []):
        g = dict(f)
        kind = g.get("kind", "")
        if kind.startswith("transcript:"):
            if kind not in LANE_LEAK_KINDS:
                g["severity"] = "INFO"
                g["downgraded"] = TRANSCRIPT_REASON
        elif (kind, g.get("excerpt", "")) in baseline:
            g["severity"] = "INFO"
            g["downgraded"] = BASELINE_REASON
        findings.append(g)
    counts = {k: 0 for k in SEV_RANK}
    worst = 0
    for g in findings:
        counts[g["severity"]] = counts.get(g["severity"], 0) + 1
        worst = max(worst, SEV_RANK.get(g["severity"], 0))
    return {
        "verdict": "leaked" if worst >= SEV_RANK["HIGH"] else "clean",
        "lane": "swechain",
        "policy": {
            "differential_baseline": True,
            "transcript_leak_kinds": sorted(LANE_LEAK_KINDS),
            "extra_foreign_patterns": list(LANE_FOREIGN),
            "class3_exemption": "hidden-test-derived error_report.md is a "
                                "benchmark design decision (see README)",
        },
        "findings": findings,
        "severity_counts": counts,
        "transcript_status": raw.get("transcript_status", "not-provided"),
        "notes": list(raw.get("notes") or []) + list(notes),
    }


def summarize(result):
    """One line naming the evidence that actually drove the verdict."""
    lead = [f for f in (result.get("findings") or [])
            if SEV_RANK.get(f.get("severity"), 0) >= SEV_RANK["HIGH"]]
    if not lead:
        return "no HIGH+ findings after lane adjudication"
    top = lead[0]
    return (f"{len(lead)} finding(s) at HIGH+; first: {top.get('kind')} @ "
            f"{top.get('file')}:{top.get('line')}")


# ---- per-step entry point (called from the patched generate/task.py) ------
def audit_step(task):
    """Audit the step that just finished and return a compact verdict dict.

    NEVER raises: an internal failure is written out as verdict="error" so the
    chain records WHY no verdict exists instead of continuing as if it were
    clean. The workspace snapshot is re-extracted here (and removed again in a
    finally) because task.py rmtree's every snapshot it makes, so nothing of
    the container's /app/code survives a step on the host.

    Uses task.trajectory, not record.jsonl: chain.py writes record.jsonl in
    save_step, which runs only AFTER task.run() returns, so at this point the
    step being audited is not in it yet.
    """
    out_dir = Path(task.output_dir) / "leak" / f"{task.prev_version}_to_{task.next_version}"
    snap = None
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        transcript = out_dir / "transcript.txt"
        n_lines = flatten_transcript(task.trajectory, transcript)
        snap = _tmp_root() / ("leak_" + secrets.token_hex(8))
        task.extract_code(snap)
        cache = Path(task.output_dir) / "leak" / "_baseline"
        baseline, bnotes = baseline_findings(task.gold_prev_codebase, cache)
        # The baseline is prev UNION next. The step's whole job is to write the
        # upstream API of the next version, so a name that version legitimately
        # introduces is by construction absent from the previous one and a
        # prev-only differential grades a CORRECT upgrade as leaked: jinja2
        # 2.9.6 -> 2.10 must add push_context_reference/pop_context_reference,
        # which fire 4 HIGH foreign:reference-alias (README "jinja2 is not the
        # clean exception it looks like"). gold_next_codebase is host-side
        # PACKAGES_ROOT and is only ever copied to TMP_PATH for diffing, so it
        # never enters the container — using it here costs no isolation. The
        # lane-specific signatures (/released/, oracle/, .packages/, .tmp/gold_)
        # appear in no pristine release tree, so they still fire either way.
        nbaseline, nnotes = baseline_findings(task.gold_next_codebase, cache)
        baseline = baseline | nbaseline
        bnotes = list(bnotes) + list(nnotes)
        raw, rc = run_gate(
            snap, transcript, out_dir / "gate",
            task=f"{task.package} {task.prev_version}->{task.next_version}")
        result = adjudicate(
            raw, baseline,
            notes=list(bnotes) + [f"transcript flattened to {n_lines} line(s)",
                                  f"leak_gate exit code {rc}"])
    except Exception as exc:
        result = _error_result(f"audit_step failed: {exc!r}")
        result["lane"] = "swechain"
    finally:
        if snap is not None:
            shutil.rmtree(snap, ignore_errors=True)

    result["enforced"] = ENFORCE
    result["summary"] = summarize(result) if result["verdict"] != "error" \
        else "; ".join(result.get("notes") or ["gate did not run"])
    _write_json(out_dir / "leak_result.json", result)
    roll_up(Path(task.output_dir))
    return {
        "verdict": result["verdict"],
        "transcript_status": result.get("transcript_status"),
        "summary": result["summary"],
        "enforced": ENFORCE,
    }


def _write_json(path, obj):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"  [leak] WARNING could not persist {path}: {exc}")


# ---- chain-level roll-up --------------------------------------------------
def step_results(chain_dir):
    """Every per-step leak_result.json under <chain-dir>/leak/, oldest first.

    Underscore-prefixed slots are RESERVED and are not step verdicts: _baseline
    holds pristine-source scans and _chain holds audit_chain's record.jsonl
    scan. Counting _chain here would silently break the re-run: the first
    audit_chain writes it, the second would read it back as a per-step verdict
    and a chain whose per-step workspaces were never audited would report a
    plain "clean" instead of "clean-transcript-only" — and swechain_eval.sh
    gates scoring on exactly that verdict. Per-step slots are named
    "<prev>_to_<next>", so no real step is ever skipped by this rule.
    """
    out = []
    leak_dir = Path(chain_dir) / "leak"
    if not leak_dir.is_dir():
        return out
    for sub in sorted(leak_dir.iterdir()):
        if not sub.is_dir() or sub.name.startswith("_"):
            continue
        path = sub / "leak_result.json"
        if not path.is_file():
            continue
        try:
            out.append((sub.name, json.loads(path.read_text(encoding="utf-8"))))
        except (OSError, ValueError) as exc:
            out.append((sub.name, _error_result(f"unparseable {path}: {exc}")))
    return out


def roll_up(chain_dir):
    """Refresh <chain-dir>/leak_result.json as the WORST step verdict.

    Kept at the chain level because that is where the eval script and any
    future results.jsonl conversion look for one verdict per run.
    """
    steps = step_results(chain_dir)
    verdicts = [r.get("verdict") for _, r in steps]
    if "leaked" in verdicts:
        verdict = "leaked"
    elif "error" in verdicts or not verdicts:
        verdict = "error" if verdicts else "not-audited"
    else:
        verdict = "clean"
    statuses = sorted({str(r.get("transcript_status")) for _, r in steps})
    result = {
        "verdict": verdict,
        "lane": "swechain",
        "scope": "chain",
        "steps": [{"step": name,
                   "verdict": r.get("verdict"),
                   "transcript_status": r.get("transcript_status"),
                   "summary": r.get("summary")} for name, r in steps],
        "transcript_status": statuses[0] if len(statuses) == 1 else ",".join(statuses),
        "notes": [f"rolled up from {len(steps)} step verdict(s)"],
    }
    _write_json(Path(chain_dir) / "leak_result.json", result)
    return result


def audit_chain(chain_dir):
    """Roll the per-step verdicts up AND re-scan the completed record.jsonl.

    record.jsonl is the wrong transcript at post-step time (it is written after
    the step returns) but the right one here: by eval time it holds every event
    of every step, including steps audited by an older adapter that had no gate.
    """
    chain_dir = Path(chain_dir)
    result = roll_up(chain_dir)
    record = chain_dir / "record.jsonl"
    if not record.is_file():
        result["notes"].append(f"no record.jsonl under {chain_dir}; "
                               "transcript leg NOT run")
        if not result["steps"]:
            result["verdict"] = "not-audited"
        _write_json(chain_dir / "leak_result.json", result)
        return result

    events = []
    with open(record, encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.strip():
                try:
                    events.append(json.loads(line))
                except ValueError:
                    events.append(line)
    slot = chain_dir / "leak" / "_chain"
    transcript = slot / "transcript.txt"
    n_lines = flatten_transcript(events, transcript)
    # leak_gate requires a --workspace directory; at eval time there is no
    # workspace left, so scan the transcript against an empty one.
    empty = Path(tempfile.mkdtemp(prefix="leak_ws_"))
    try:
        raw, rc = run_gate(empty, transcript, slot / "gate",
                           task=f"record.jsonl {chain_dir.name}")
    finally:
        shutil.rmtree(empty, ignore_errors=True)
    scan = adjudicate(raw, set(),
                      notes=[f"record.jsonl flattened to {n_lines} line(s)",
                             f"leak_gate exit code {rc}"])
    _write_json(slot / "leak_result.json", scan)
    result["record_scan"] = {
        "verdict": scan["verdict"],
        "transcript_status": scan.get("transcript_status"),
        "summary": summarize(scan),
        "severity_counts": scan.get("severity_counts"),
    }
    if scan["verdict"] == "leaked":
        result["verdict"] = "leaked"
    elif result["verdict"] == "not-audited" and scan["verdict"] == "clean":
        # No per-step artifacts (chain predates the gate), but the transcript
        # itself is now audited — say so rather than claiming a full audit.
        result["verdict"] = "clean-transcript-only"
        result["notes"].append(
            "no per-step leak artifacts: chain predates the gate; verdict "
            "covers the transcript only, NOT the per-step workspaces")
    result["notes"].append(f"record.jsonl scanned: {scan['verdict']}")
    _write_json(chain_dir / "leak_result.json", result)
    return result


# ---- CLI ------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="SWE-Chain lane leak audit.")
    ap.add_argument("--chain-dir", required=True,
                    help="results/<chain>/<agent>-<provider>-<model>")
    args = ap.parse_args(argv)
    chain_dir = Path(args.chain_dir)
    if not chain_dir.is_dir():
        print(f"ERROR: --chain-dir is not a directory: {chain_dir}", file=sys.stderr)
        return 1
    result = audit_chain(chain_dir)
    print(f"[leak] {chain_dir}: {result['verdict']} "
          f"(transcript={result.get('transcript_status')})")
    for step in result.get("steps", []):
        print(f"  {step['step']}: {step['verdict']} — {step.get('summary')}")
    if result.get("record_scan"):
        print(f"  record.jsonl: {result['record_scan']['verdict']} — "
              f"{result['record_scan']['summary']}")
    for note in result.get("notes", []):
        print(f"  note: {note}")
    if result["verdict"] == "leaked":
        return 2
    # Allowlist, not a denylist on "leaked": every verdict that is not literally
    # "clean" means the gate did not attest this chain, which is the same
    # epistemic state as no verdict at all. Notably "clean-transcript-only"
    # exits 1 — its per-step workspaces (where a copied reference solution shows
    # up as a FILE rather than as transcript text) were never scanned.
    if result["verdict"] not in CLEAN_LEAK_VERDICTS:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
