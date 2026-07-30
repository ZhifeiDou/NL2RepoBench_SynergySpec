#!/usr/bin/env python3
"""
sseval.smoke — the smoke-test oracle for SynergySpec-SelfEvolving (SS).

Given one host-native smoke run (the opencode session that built a task plus the
SS workspace it wrote), decide — per feature — whether the feature RAN, WHO ran
it (the build agent autonomously vs. the deterministic CLI cross-check lane), and
whether it PASSED. Emit an overall PASS / WARN / FAIL verdict plus a defect map
and an analysis hand-off so the closed loop can feed failures back into the fix
fan-out.

Three independent sources of truth (any one missing degrades gracefully):
  1. opencode.db  — the build agent's session: every bash tool call, its exact
                    wall-clock duration (state.time.start/end) and exit code.
                    This is where "did the AGENT run X" and the dashboard
                    NO-HANG timing check come from.
  2. status --json — the SS readiness oracle (learnEvidence / evolution / ...).
  3. events.ndjson — the SS history log: which CLI actions ran in ANY lane.
  plus on-disk artifacts (learn-report.md, episodes/, dream-runs/).

Stdlib only. Windows/cp1252 safe. Missing inputs are recorded as gaps. Feature
FAIL/WARN remains a machine-readable verdict with exit 0, while failure to
persist the verdict artifacts exits nonzero so callers cannot consume stale or
partial evidence.

Usage:
  python -m sseval.smoke --workspace <dir> --ocdata <dir-with-opencode.db> \
                  --target-repo <ss-repo-dir> \
                  [--change <name>] [--ss-bin "<cmd prefix>"] \
                  [--status-json <path>] [--out-dir <finalize>] \
                  [--no-hang-fail 60] [--no-hang-warn 15] \
                  [--prev-results <results.jsonl>] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile


# Hard resource ceilings for agent-controlled transcript/artifact inputs.
MAX_TOOL_PART_ROWS = 20_000
MAX_TOOL_CELL_CHARS = 256_000
MAX_TOOL_TOTAL_CHARS = 16_000_000
MAX_EVENTS_BYTES = 8_000_000
MAX_BUILD_LOG_FILES = 100
MAX_BUILD_LOG_BYTES = 2_000_000
MAX_ARTIFACT_BYTES = 2_000_000
MAX_ARTIFACT_DIRS = 1_000

# --------------------------------------------------------------------------- #
# stdio / small helpers
# --------------------------------------------------------------------------- #
def configure_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def jload(s):
    if s is None:
        return None
    if isinstance(s, (dict, list)):
        return s
    try:
        return json.loads(s)
    except Exception:  # noqa: BLE001
        return None


def as_dict(value):
    """Return JSON objects unchanged and treat every other shape as absent."""
    return value if isinstance(value, dict) else {}


def as_int(v):
    try:
        return int(v)
    except Exception:  # noqa: BLE001
        return 0


def clip(s, n=240):
    if s is None:
        return None
    s = str(s)
    return s if len(s) <= n else s[: n - 1] + "…"


def read_bounded_bytes(path, limit, *, tail=False):
    """Return ``(bytes, truncated)`` without reading more than ``limit`` bytes."""
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        if tail and size > limit:
            fh.seek(size - limit)
            data = fh.read(limit)
            # The first record/line may begin before the bounded tail.
            newline = data.find(b"\n")
            data = data[newline + 1:] if newline >= 0 else b""
            return data, True
        data = fh.read(limit + 1)
    return data[:limit], len(data) > limit


def read_bounded_text(path, limit=MAX_ARTIFACT_BYTES, *, tail=False):
    """Bounded UTF-8/latin-1 text read; return ``(text, truncated)``."""
    data, truncated = read_bounded_bytes(path, limit, tail=tail)
    if b"\x00" in data:
        return None, truncated
    try:
        return data.decode("utf-8"), truncated
    except UnicodeDecodeError:
        return data.decode("latin-1", "replace"), truncated


# --------------------------------------------------------------------------- #
# 1. opencode.db — the agent session (tool calls + durations)
# --------------------------------------------------------------------------- #
SS_BIN_RE = re.compile(r"synergyspec-selfevolving", re.IGNORECASE)

# Workflow-lifecycle commands that MUST be fast; the dashboard auto-launch hang
# manifests as one of these taking ~256s under opencode on Windows. learn /
# episode / dream legitimately take minutes, so they are excluded here.
LIFECYCLE_RE = re.compile(
    r"\b(new\s+change|status|instructions|init|list|validate|dashboard)\b",
    re.IGNORECASE,
)

FEATURE_CMD_RES = {
    # feature -> regex matched against an SS-CLI command string
    "apply": re.compile(r"\binstructions\b", re.IGNORECASE),
    "learn": re.compile(r"(?<!-)\blearn\b", re.IGNORECASE),  # not --with-learn
    "episode": re.compile(r"self-evolution\s+episode\b", re.IGNORECASE),
    "dream": re.compile(r"self-evolution\s+dream\b", re.IGNORECASE),
    "dashboard": re.compile(r"\bdashboard\b", re.IGNORECASE),
    "new_change": re.compile(r"\bnew\s+change\b", re.IGNORECASE),
    "init": re.compile(r"\binit\b", re.IGNORECASE),
    "status": re.compile(r"\bstatus\b", re.IGNORECASE),
}

# Matching a pytest RUN cannot be `\bpytest\b`: `=` and `-` are word boundaries,
# so that pattern fires inside `pip install pytest==8.4.1` and inside
# `.pytest-venv/bin/pip` — i.e. an INSTALLER used to grade the build PASS while
# every real suite invocation failed. We split the command into shell segments
# and require a segment where pytest is the program actually being run.
PYTEST_SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||;|\||\n")

# Segments that merely provision or probe pytest, never a suite run.
PYTEST_NOT_A_RUN_RE = re.compile(
    r"(?:\bpip3?\b|\buv\b|\bpoetry\b|\bapt(?:-get)?\b|\bconda\b)\s+(?:install|add)\b"
    r"|\bcommand\s+-v\b|\bwhich\b|\bgrep\b|--version|--help",
    re.IGNORECASE,
)

# Tokens that may precede the program name inside one segment without moving it
# out of "command position" (`--` ends any wrapper, e.g. `ss runner ... -- pytest`).
PYTEST_CMD_PREFIXES = {"env", "sudo", "exec", "time", "nohup", "stdbuf", "nice"}
PYTHON_PROGRAM_RE = re.compile(
    r"^(?:python(?:\d+(?:\.\d+)*)?|py)(?:\.exe)?$", re.IGNORECASE
)


def _in_command_position(toks, i):
    """
    Is toks[i] the program being executed in its segment? True when only env
    assignments / wrapper words precede it, or when a `--` separator does.
    """
    for prev in reversed(toks[:i]):
        if prev == "--":
            return True  # everything left of `--` is the wrapper (ss runner, xargs, ...)
        if prev in PYTEST_CMD_PREFIXES:
            continue
        if "=" in prev and not prev.startswith("-"):
            continue  # VAR=VAL prefix
        return False
    return True


def is_pytest_run(command):
    """
    True iff `command` contains at least one real pytest SUITE invocation:
    `pytest ...`, `<path>/bin/pytest ...` or `<python> -m pytest ...` in command
    position, in a segment that is not an install/probe. Deliberately narrower
    than a substring match — see PYTEST_SEGMENT_SPLIT_RE above.
    """
    if not command:
        return False
    for seg in PYTEST_SEGMENT_SPLIT_RE.split(command):
        if not seg.strip() or PYTEST_NOT_A_RUN_RE.search(seg):
            continue
        try:
            toks = shlex.split(seg, posix=True)
        except ValueError:
            toks = seg.split()
        for i, tok in enumerate(toks):
            if tok == "-m" and i + 1 < len(toks) and toks[i + 1] == "pytest":
                if i == 0:
                    continue
                py_i = i - 1
                py_base = toks[py_i].replace("\\", "/").rsplit("/", 1)[-1]
                if (
                    PYTHON_PROGRAM_RE.match(py_base)
                    and _in_command_position(toks, py_i)
                ):
                    return True
            base = tok.replace("\\", "/").rsplit("/", 1)[-1]
            if base in ("pytest", "pytest.exe") and _in_command_position(toks, i):
                return True
    return False


def pytest_result_is_trustworthy(command):
    """Can the shell exit code prove that the detected pytest run succeeded?

    A transcript records the exit code of the *whole* shell command. Constructs
    such as ``pytest missing.py || true`` and ``pytest tests | tee out`` can
    therefore turn a failing pytest process into an exit-zero tool call. Only
    an ordinary invocation/``&&`` chain is accepted as positive evidence.
    """
    if not isinstance(command, str) or not is_pytest_run(command):
        return False
    if "\n" in command or "\r" in command:
        return False
    try:
        lexer = shlex.shlex(
            command,
            posix=True,
            punctuation_chars=";&|",
        )
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return False

    for index, token in enumerate(tokens):
        if token in {"||", "|", "|&", ";", ";;", ";&", ";;&"}:
            return False
        if token == "!":
            return False
        if token == "&":
            # ``2>&1``/``<&3`` are redirections, not background execution.
            previous = tokens[index - 1] if index else ""
            following = tokens[index + 1] if index + 1 < len(tokens) else ""
            if previous.endswith((">", "<")) or following.startswith(">"):
                continue
            return False
        if token not in {"&&"} and token and set(token) <= {"&", "|", ";"}:
            return False
    return True


def snapshot_db(ocdata):
    """Copy opencode.db (+ sidecars) to a temp dir.

    Returns (db_path, tmpdir, sidecar_errors). The -wal sidecar holds the TAIL of
    the session (opencode does not checkpoint on exit), so a sidecar we failed to
    copy means the snapshot is truncated — we report it instead of swallowing it,
    otherwise a short tool-call list reads as a complete session.
    """
    src = os.path.join(ocdata, "opencode.db")
    if not os.path.isfile(src):
        return None, None, []
    tmp = tempfile.mkdtemp(prefix="assert_smoke_")
    dst = os.path.join(tmp, "opencode.db")
    errors = []
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(src + ext):
            try:
                shutil.copy2(src + ext, dst + ext)
            except Exception as e:  # noqa: BLE001
                errors.append(f"opencode.db{ext} not copied ({e}); "
                              "tool-call list may be truncated")
    if not os.path.isfile(dst):
        shutil.rmtree(tmp, ignore_errors=True)
        return None, None, errors
    return dst, tmp, errors


def read_tool_calls(ocdata):
    """
    Return (tool_calls, note). Each tool_call:
      {tool, command, status, exitCode, durationS, sessionId}
    durationS from state.time.{start,end} (ms). Reads a WAL-safe snapshot of
    opencode.db. Never raises.
    """
    db_path, tmp, notes = snapshot_db(ocdata)
    if not db_path:
        notes.append(f"opencode.db not found under {ocdata}" if not notes
                     else f"opencode.db could not be snapshotted from {ocdata}")
        return [], "; ".join(notes)
    calls = []
    con = None
    try:
        # mode=ro (NOT immutable=1) so SQLite replays the -wal snapshot_db just
        # copied: immutable=1 reads only the checkpointed pages, hiding the tail
        # of the session — exactly the lifecycle calls the NO-HANG check needs.
        # Same choice, same reason, as leak_gate._ro_db_uri.
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        except sqlite3.Error as e:
            # A WAL db whose -shm cannot be read/created has no read-only open;
            # fall back to checkpointed pages only and SAY the list is partial.
            notes.append(f"WAL-aware read-only open failed ({e}); reading "
                         "checkpointed pages only, tool-call list may be truncated")
            con = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
        con.row_factory = sqlite3.Row
        cur = con.cursor()
        # tolerate schema skew: only read `part` if present
        names = {r[0] for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "part" not in names:
            con.close()
            notes.append("no `part` table in opencode.db")
            return [], "; ".join(notes)
        cur.execute(
            "SELECT substr(data, 1, ?) AS data, length(data) AS data_length, "
            "session_id, time_created FROM part "
            "ORDER BY time_created DESC LIMIT ?",
            (MAX_TOOL_CELL_CHARS + 1, MAX_TOOL_PART_ROWS + 1),
        )
        rows_seen = 0
        chars_seen = 0
        oversized = 0
        row_limited = False
        budget_limited = False
        for row in cur:
            rows_seen += 1
            if rows_seen > MAX_TOOL_PART_ROWS:
                row_limited = True
                break
            data = row["data"]
            data_length = as_int(row["data_length"])
            if data_length > MAX_TOOL_CELL_CHARS:
                oversized += 1
                continue
            chars_seen += len(data or "")
            if chars_seen > MAX_TOOL_TOTAL_CHARS:
                budget_limited = True
                break
            d = jload(data)
            if not isinstance(d, dict) or d.get("type") != "tool":
                continue
            st = d.get("state") or {}
            inp = st.get("input") or {}
            cmd = ""
            if isinstance(inp, dict):
                cmd = inp.get("command") or inp.get("cmd") or ""
            t = st.get("time") or {}
            dur = None
            if isinstance(t, dict) and t.get("start") and t.get("end"):
                dur = (as_int(t["end"]) - as_int(t["start"])) / 1000.0
            meta = st.get("metadata") or {}
            exit_code = (
                meta.get("exit", meta.get("exitCode"))
                if isinstance(meta, dict)
                else None
            )
            if exit_code is None:
                exit_code = st.get("exit", st.get("exitCode"))
            calls.append({
                "tool": d.get("tool"),
                "command": cmd,
                "status": st.get("status"),
                "exitCode": exit_code,
                "durationS": dur,
                "sessionId": row["session_id"],
            })
        # Rows were read newest-first so the bounded window always contains the
        # session tail. Restore chronological order for feature/event analysis.
        calls.reverse()
        if row_limited:
            notes.append(
                f"opencode.db part scan capped at {MAX_TOOL_PART_ROWS} newest rows"
            )
        if budget_limited:
            notes.append(
                f"opencode.db part scan capped at {MAX_TOOL_TOTAL_CHARS} text chars"
            )
        if oversized:
            notes.append(
                f"skipped {oversized} oversized opencode.db part row(s) "
                f"(>{MAX_TOOL_CELL_CHARS} chars)"
            )
    except Exception as e:  # noqa: BLE001
        return [], f"opencode.db read error: {e}"
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
        shutil.rmtree(tmp, ignore_errors=True)
    return calls, "; ".join(notes) if notes else None


def dashboard_launched(ocdata):
    """
    Did the SS dashboard auto-launch during the agent run? The auto-launch path
    (maybeLaunchDashboard from status/new-change/instructions) spawns the cockpit
    and prints `Dashboard: http://127.0.0.1:7777 ...` to STDERR — it does NOT write
    a `dashboard` action to events.ndjson (the parent command's action is
    status/new:change/instructions). So the faithful signal is the stderr notice
    folded into the opencode run logs. Returns (launched: bool, evidence: str|None).
    """
    log_dir = os.path.join(ocdata, "ss_build_logs")
    if not os.path.isdir(log_dir):
        return False, None
    pat = re.compile(r"Dashboard:\s*http|127\.0\.0\.1:7777|live self-evolution console", re.IGNORECASE)
    for name in sorted(os.listdir(log_dir))[:MAX_BUILD_LOG_FILES]:
        p = os.path.join(log_dir, name)
        if not os.path.isfile(p):
            continue
        try:
            text, _truncated = read_bounded_text(
                p, MAX_BUILD_LOG_BYTES, tail=True
            )
            if text:
                match = pat.search(text)
                if match:
                    start = text.rfind("\n", 0, match.start()) + 1
                    end = text.find("\n", match.end())
                    if end < 0:
                        end = len(text)
                    return True, clip(text[start:end].strip(), 120)
        except Exception:  # noqa: BLE001
            continue
    return False, None


def analyze_agent_session(calls):
    """
    From the agent's tool calls compute:
      featuresAgentRan: {feature: {ran, ok, count, maxDurationS}}
      noHang: {maxLifecycleS, slowest:[...], verdict}
      buildPytest: {ran, ok}
    A feature "ran by agent" iff a successful SS-CLI tool call matches its regex.
    """
    # Only real shell invocations count as the agent "running" an SS command — a
    # patch/edit tool whose payload merely mentions the bin (e.g. an Add-File
    # patchText for learn-report.md) is not an invocation.
    ss_calls = [c for c in calls
                if (c.get("tool") in ("bash", "shell", None))
                and SS_BIN_RE.search(c.get("command") or "")]
    feats = {}
    for feat, rx in FEATURE_CMD_RES.items():
        hits = [c for c in ss_calls if rx.search(c["command"])]
        ok = any(
            c.get("exitCode") == 0 and c.get("status") == "completed"
            for c in hits
        )
        durs = [c["durationS"] for c in hits if isinstance(c.get("durationS"), (int, float))]
        feats[feat] = {
            "ran": bool(hits),
            "ok": ok,
            "count": len(hits),
            "maxDurationS": round(max(durs), 2) if durs else None,
        }

    # NO-HANG: slowest lifecycle SS command.
    life = [c for c in ss_calls
            if LIFECYCLE_RE.search(c["command"]) and isinstance(c.get("durationS"), (int, float))]
    life.sort(key=lambda c: c["durationS"], reverse=True)
    max_life = life[0]["durationS"] if life else None
    no_hang = {
        "maxLifecycleS": round(max_life, 2) if max_life is not None else None,
        "slowest": [
            {"durationS": round(c["durationS"], 2), "command": clip(c["command"], 120),
             "status": c.get("status"), "exit": c.get("exitCode")}
            for c in life[:5]
        ],
        "sampleCount": len(life),
    }

    # A green build has to be MEASURED, not merely un-contradicted. Pre-fix this
    # matched `\bpytest\b` over every tool call and graded ok on
    # `exitCode in (0, None)`, so `pip install pytest==8.4.1` (exit 0) made
    # build_pytest.ok True while every real suite invocation failed — reproduced
    # on runs/3.0.3-dev.sedfix1/unittest-parametrize, where the only exit-0
    # matches were installers. Grading now needs a definite success, and a call
    # whose exit code was never recorded is `unmeasured`, not a pass.
    pytest_hits = [c for c in calls if is_pytest_run(c.get("command") or "")]
    definite_pass = [
        c
        for c in pytest_hits
        if c.get("exitCode") == 0
        and c.get("status") == "completed"
        and pytest_result_is_trustworthy(c.get("command"))
    ]
    unmeasured = [c for c in pytest_hits if c.get("exitCode") is None]
    masked = [
        c
        for c in pytest_hits
        if not pytest_result_is_trustworthy(c.get("command"))
    ]
    build_pytest = {
        "ran": bool(pytest_hits),
        "ok": bool(definite_pass),
        "count": len(pytest_hits),
        "unmeasured": len(unmeasured),
        "masked": len(masked),
    }
    return feats, no_hang, build_pytest, len(ss_calls)


# --------------------------------------------------------------------------- #
# 2. events.ndjson — which CLI actions ran in ANY lane
# --------------------------------------------------------------------------- #
# Exact action strings (verified against src/cli/index.ts getCommandPath: the
# colon-joined commander chain).
EVENT_ACTIONS = {
    "learn": "learn",
    "episode": "self-evolution:episode",
    "dream_preview": "self-evolution:dream:preview",
    "dream_run": "self-evolution:dream:run",
    "dashboard": "dashboard",
    "apply": "instructions",
    "status": "status",
    "new_change": "new:change",
}


def read_events(workspace):
    path = os.path.join(workspace, ".synergyspec-selfevolving", "history", "events.ndjson")
    if not os.path.isfile(path):
        return [], f"events.ndjson not found at {path}"
    out = []
    try:
        text, truncated = read_bounded_text(
            path, MAX_EVENTS_BYTES, tail=True
        )
        if text is None:
            return [], f"events.ndjson contains binary/NUL data: {path}"
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            rec = jload(line)
            if isinstance(rec, dict):
                out.append(rec)
    except Exception as e:  # noqa: BLE001
        return [], f"events.ndjson read error: {e}"
    note = (
        f"events.ndjson scan capped to newest {MAX_EVENTS_BYTES} bytes"
        if truncated
        else None
    )
    return out, note


def cli_lane_ran(events):
    """
    For each logical feature, did an events.ndjson record show the action
    finishing? Returns {feature: {ran, ok, lastOutcome}}.
    """
    by_action = {}
    for ev in events:
        a = ev.get("action")
        by_action.setdefault(a, []).append(ev)

    def status_for(action):
        recs = by_action.get(action, [])
        finishes = [r for r in recs if r.get("phase") in ("finish", "instant")]
        if not finishes:
            return {"ran": bool(recs), "ok": None, "lastOutcome": None}
        last = finishes[-1]
        oc = last.get("outcome")
        return {"ran": True, "ok": (oc == "success"), "lastOutcome": oc}

    res = {}
    res["learn"] = status_for("learn")
    res["episode"] = status_for("self-evolution:episode")
    # dream = preview OR run
    dp, dr = status_for("self-evolution:dream:preview"), status_for("self-evolution:dream:run")
    res["dream"] = {
        "ran": dp["ran"] or dr["ran"],
        "ok": (dp["ok"] if dp["ran"] else None) if not dr["ran"] else dr["ok"],
        "previewOk": dp["ok"] is True,
        "runOk": dr["ok"] is True,
        "lastOutcome": dr["lastOutcome"] if dr["ran"] else dp["lastOutcome"],
    }
    res["apply"] = status_for("instructions")
    res["dashboard"] = status_for("dashboard")
    res["status"] = status_for("status")
    res["new_change"] = status_for("new:change")
    return res


# --------------------------------------------------------------------------- #
# 3. status --json oracle + on-disk artifacts
# --------------------------------------------------------------------------- #
def discover_change(workspace):
    base = os.path.join(workspace, "synergyspec-selfevolving", "changes")
    if not os.path.isdir(base):
        return None
    cands = []
    for name in os.listdir(base):
        d = os.path.join(base, name)
        if os.path.isdir(d):
            if name == "archive":
                continue  # the archived-changes holding dir, not a change
            # de-prioritize throwaway probe changes (e.g. "<task>-probe")
            is_probe = name.endswith("-probe") or name == "probe"
            cands.append((0 if is_probe else 1, os.path.getmtime(d), name))
    if not cands:
        return None
    cands.sort(reverse=True)  # real changes first, then most-recent
    return cands[0][2]


def safe_executable_argv(argv):
    """Resolve an executable without ever falling back to a shell string.

    Native Windows cannot execute ``.cmd`` npm shims with ``CreateProcess``.
    npm also installs a sibling PowerShell shim; invoking that with ``-File``
    preserves every following value as a distinct argument, including hostile
    change names containing ``&``/``|``.
    """
    if not argv:
        return None, "empty SS CLI argv"
    resolved = shutil.which(argv[0])
    if resolved is None and os.path.isfile(argv[0]):
        resolved = os.path.abspath(argv[0])
    executable = resolved or argv[0]
    suffix = os.path.splitext(executable)[1].lower()
    if os.name == "nt" and suffix in (".cmd", ".bat"):
        ps1 = os.path.splitext(executable)[0] + ".ps1"
        powershell = shutil.which("pwsh.exe") or shutil.which("powershell.exe")
        if not os.path.isfile(ps1) or not powershell:
            return (
                None,
                f"cannot safely execute Windows shim {executable!r}: "
                "sibling .ps1 or PowerShell is unavailable",
            )
        return [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            ps1,
            *argv[1:],
        ], None
    return [executable, *argv[1:]], None


def run_status_json(ss_bin, change, workspace):
    """Run `<ss_bin> status --change <change> --json` in workspace, with the
    dashboard suppressed via env (the `--no-dashboard` FLAG only exists on newer
    SS builds, so the env var is the cross-version-safe opt-out).
    Returns (parsed_dict_or_None, note)."""
    requested_argv = ss_bin + ["status", "--change", change, "--json"]
    argv, resolve_note = safe_executable_argv(requested_argv)
    if argv is None:
        return None, resolve_note
    env = dict(os.environ)
    env["SYNERGYSPEC_NO_DASHBOARD"] = "1"
    # encoding is explicit: text=True alone decodes with the host locale, which
    # is cp1252 on the Windows host this harness runs on. The SS CLI emits UTF-8
    # (box-drawing characters, arrows), so any non-ASCII byte raised
    # UnicodeDecodeError, the caller caught it, and the readiness ORACLE silently
    # degraded to None — every feature it would have verified then read as
    # "not observed" rather than "could not be read".
    try:
        proc = subprocess.run(argv, cwd=workspace, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=120, env=env)
    except Exception as e:  # noqa: BLE001
        return None, f"status invocation failed: {e}"
    out = proc.stdout or ""
    if proc.returncode != 0:
        return (
            None,
            f"status invocation exited {proc.returncode}: "
            f"{clip((proc.stderr or '') + out, 200)}",
        )
    # the CLI prints a spinner line before the JSON; grab the JSON object.
    brace = out.find("{")
    if brace < 0:
        return None, f"no JSON in status output (rc={proc.returncode}): {clip(out, 200)}"
    parsed = jload(out[brace:])
    if parsed is None:
        # try last line that parses
        for line in reversed(out.splitlines()):
            p = jload(line)
            if isinstance(p, dict):
                parsed = p
                break
    if parsed is None:
        return None, f"status JSON parse failed (rc={proc.returncode})"
    return parsed, None


def _contained_regular_file(path, root):
    if not os.path.isfile(path) or os.path.islink(path):
        return False
    try:
        return os.path.commonpath(
            [os.path.realpath(path), os.path.realpath(root)]
        ) == os.path.realpath(root)
    except ValueError:
        return False


def _read_json_artifact(path, workspace):
    if not _contained_regular_file(path, workspace):
        return None, "missing, non-regular, symlinked, or outside workspace"
    try:
        text, truncated = read_bounded_text(path, MAX_ARTIFACT_BYTES)
    except OSError as exc:
        return None, f"unreadable: {exc}"
    if text is None:
        return None, "binary/NUL content"
    if truncated:
        return None, f"exceeds {MAX_ARTIFACT_BYTES} byte artifact limit"
    parsed = jload(text)
    if not isinstance(parsed, dict):
        return None, "not a JSON object"
    return parsed, None


def check_artifacts(workspace, change, status_json):
    status_oracle = as_dict(status_json)
    se = os.path.join(workspace, ".synergyspec-selfevolving", "self-evolution")
    chdir = os.path.join(workspace, "synergyspec-selfevolving", "changes", change or "")
    learn_report = os.path.join(chdir, "learn-report.md")
    episodes_dir = os.path.join(se, "episodes")
    dream_dir = os.path.join(se, "dream-runs")
    runner_oracle = as_dict(status_oracle.get("runnerEvidence"))
    evolution_oracle = as_dict(status_oracle.get("evolution"))

    runner_evidence_valid = False
    runner_evidence_problem = "status oracle has no runner evidence path"
    runner_evidence_path = runner_oracle.get("evidencePath")
    if isinstance(runner_evidence_path, str) and runner_evidence_path:
        candidate = os.path.join(
            workspace,
            *runner_evidence_path.replace("\\", "/").split("/"),
        )
        runner_record, runner_evidence_problem = _read_json_artifact(
            candidate, workspace
        )
        if runner_evidence_problem is None:
            runner_command = runner_record.get("command")
            runner_argv = runner_record.get("argv")
            invocation_present = bool(
                isinstance(runner_command, str) and runner_command.strip()
            ) or bool(
                isinstance(runner_argv, list)
                and runner_argv
                and all(
                    isinstance(item, str) and item
                    for item in runner_argv
                )
            )
            pytest_command = (
                runner_command
                if isinstance(runner_command, str)
                else " ".join(runner_argv)
                if isinstance(runner_argv, list)
                and all(isinstance(item, str) for item in runner_argv)
                else ""
            )
            pytest_mentioned = bool(
                re.search(r"\bpytest(?:\.exe)?\b", pytest_command, re.IGNORECASE)
            )
            pytest_evidence_ok = (
                not pytest_mentioned
                or pytest_result_is_trustworthy(pytest_command)
            )
            runner_evidence_valid = bool(
                runner_record.get("exitCode") == 0
                and runner_record.get("startedAt")
                and runner_record.get("finishedAt")
                and invocation_present
                and pytest_evidence_ok
            )
            if not runner_evidence_valid:
                runner_evidence_problem = (
                    "runner artifact lacks an unmasked completed zero-exit "
                    "invocation"
                )

    def newest_episode_terminal():
        if not os.path.isdir(episodes_dir):
            return None
        names = sorted(os.listdir(episodes_dir))[:MAX_ARTIFACT_DIRS]
        expected = evolution_oracle.get("episodeId")
        if (
            isinstance(expected, str)
            and expected in names
            and os.path.basename(expected) == expected
        ):
            names.remove(expected)
            names.insert(0, expected)
        best = None
        for name in names:
            ep_dir = os.path.join(episodes_dir, name)
            if os.path.islink(ep_dir):
                continue
            ep = os.path.join(episodes_dir, name, "episode.json")
            parsed, problem = _read_json_artifact(ep, workspace)
            if problem is None:
                mt = os.path.getmtime(ep)
                candidate = (mt, name, parsed)
                if name == expected:
                    return candidate
                if best is None or mt > best[0]:
                    best = candidate
        return best

    learn_exists = _contained_regular_file(learn_report, workspace)
    learn_valid = False
    learn_problem = None
    if learn_exists:
        try:
            learn_text, learn_truncated = read_bounded_text(
                learn_report, MAX_ARTIFACT_BYTES
            )
            learn_valid = bool(
                learn_text
                and not learn_truncated
                and re.search(r"^##\s+Episode Verdict:", learn_text, re.MULTILINE)
                and re.search(r"^-\s+Outcome:\s*\S", learn_text, re.MULTILINE)
            )
            if not learn_valid:
                learn_problem = "missing required Episode Verdict/Outcome fields"
        except OSError as exc:
            learn_problem = f"unreadable: {exc}"

    ep = newest_episode_terminal()
    episode_valid = bool(
        ep
        and ep[2].get("schemaVersion") == 1
        and ep[2].get("episodeId") == ep[1]
        and ep[2].get("stage") == "closed"
        and isinstance(ep[2].get("stageHistory"), list)
        and any(
            isinstance(item, dict) and item.get("stage") == "closed"
            for item in ep[2].get("stageHistory", [])
        )
    )
    dream_runs = []
    invalid_dream_runs = 0
    if os.path.isdir(dream_dir):
        for name in sorted(os.listdir(dream_dir))[:MAX_ARTIFACT_DIRS]:
            run_dir = os.path.join(dream_dir, name)
            if not os.path.isdir(run_dir) or os.path.islink(run_dir):
                continue
            manifest, manifest_problem = _read_json_artifact(
                os.path.join(run_dir, "dream-run.json"), workspace
            )
            run_status, status_problem = _read_json_artifact(
                os.path.join(run_dir, "status.json"), workspace
            )
            valid = bool(
                manifest_problem is None
                and status_problem is None
                and manifest.get("schemaVersion") == 1
                and manifest.get("mode") == "run"
                and manifest.get("runId") == name
                and isinstance(manifest.get("candidateIds"), list)
                and manifest.get("incomplete") is not True
                and not manifest.get("error")
                and run_status.get("status") == "completed"
            )
            if valid:
                dream_runs.append(name)
            else:
                invalid_dream_runs += 1
    return {
        "learnReportExists": learn_exists,
        "learnReportValid": learn_valid,
        "learnReportProblem": learn_problem,
        "learnReportPath": learn_report,
        "runnerEvidenceValid": runner_evidence_valid,
        "runnerEvidencePath": runner_evidence_path,
        "runnerEvidenceProblem": runner_evidence_problem,
        "episodeExists": ep is not None,
        "episodeValid": episode_valid,
        "episodeId": ep[1] if ep else None,
        "episodeStage": (ep[2].get("stage") or ep[2].get("status")) if ep else None,
        "dreamRunCount": len(dream_runs),
        "invalidDreamRunCount": invalid_dream_runs,
        "dreamRunsDir": dream_dir,
    }


# --------------------------------------------------------------------------- #
# Feature roll-up + verdict
# --------------------------------------------------------------------------- #
SUSPECT_AREA = {
    "build": ["src/core/fitness", "src/commands/workflow/verify-change*"],
    "apply": ["src/commands/workflow/instructions.ts", "src/core/templates/workflows/apply-change.ts"],
    "learn": ["src/core/learn.ts", "src/commands/learn.ts"],
    "episode": ["src/commands/self-evolution-episode.ts", "src/core/self-evolution/episode-orchestrator.ts",
                "src/core/self-evolution/episode-store.ts"],
    "dream": ["src/commands/self-evolution-dream.ts", "src/core/self-evolution/dream-synth*"],
    "dashboard": ["src/dashboard/auto-launch.ts", "src/commands/dashboard.ts"],
    "dashboard_nohang": ["src/dashboard/auto-launch.ts"],
    "oracle": ["src/core/change-readiness.ts", "src/commands/workflow/status.ts"],
}


def ran_by(agent_ok, cli_ok):
    if agent_ok:
        return "agent"
    if cli_ok:
        return "harness"
    return "none"


def roll_up(agent_feats, cli_feats, oracle, artifacts, no_hang, build_pytest,
            no_hang_warn, no_hang_fail, dash_launched=False):
    """Produce per-feature {ranBy, status, detail} + collect FAIL/WARN."""
    F = {}
    agent_feats = as_dict(agent_feats)
    cli_feats = as_dict(cli_feats)
    oracle = as_dict(oracle)
    artifacts = as_dict(artifacts)
    no_hang = as_dict(no_hang)
    build_pytest = as_dict(build_pytest)

    def af(feat):  # agent ran ok?
        return as_dict(agent_feats.get(feat)).get("ok") is True

    def cf(feat):  # cli lane ran ok?
        c = as_dict(cli_feats.get(feat))
        return c.get("ok") is True

    ev = as_dict(oracle.get("evolution"))
    le = as_dict(oracle.get("learnEvidence"))
    obs = as_dict(oracle.get("observedVerification"))
    runner = as_dict(oracle.get("runnerEvidence"))
    dream_cli = as_dict(cli_feats.get("dream"))
    dashboard_cli = as_dict(cli_feats.get("dashboard"))

    # --- build (green tests) ---
    obs_ok = (
        obs.get("status") == "verified"
        and obs.get("ready") is True
        and runner.get("status") == "verified"
        and runner.get("ready") is True
        and runner.get("exitCode") == 0
        and artifacts.get("runnerEvidenceValid") is True
    )
    pytest_ran = build_pytest.get("ran") is True
    pytest_ok = pytest_ran and build_pytest.get("ok") is True
    if obs_ok or pytest_ok:
        F["build"] = {"status": "PASS", "ranBy": "agent" if pytest_ran else "unknown",
                      "detail": {
                          "observed": obs.get("status"),
                          "runnerEvidence": runner.get("status"),
                          "runnerArtifactValid": artifacts.get(
                              "runnerEvidenceValid"
                          ),
                          "pytest": build_pytest,
                      }}
    elif pytest_ran:
        F["build"] = {"status": "WARN", "ranBy": "agent",
                      "detail": {"observed": obs.get("status"), "pytest": build_pytest}}
    else:
        F["build"] = {"status": "FAIL", "ranBy": "none",
                      "detail": {"observed": obs.get("status"), "pytest": build_pytest}}

    # --- apply ---
    if af("apply") or cf("apply"):
        F["apply"] = {"status": "PASS", "ranBy": ran_by(af("apply"), cf("apply")), "detail": {}}
    else:
        F["apply"] = {"status": "WARN", "ranBy": "none", "detail": {}}

    # --- learn ---
    # In loop-v2 the `self-evolution episode` flow subsumes learn and produces the
    # learn-report; a standalone `learn` command is not required. So a present,
    # valid learn-report (the artifact the smoke cares about) is PASS, attributed
    # to whichever lane produced it (explicit learn OR the episode).
    learn_present = le.get("status") == "present"
    learn_bad = le.get("status") in ("missing", "invalid")
    agent_did = af("learn") or af("episode")
    harness_did = cf("learn") or cf("episode")
    learn_artifact_ok = artifacts.get("learnReportValid") is True
    if learn_present and learn_artifact_ok and (agent_did or harness_did):
        F["learn"] = {"status": "PASS",
                      "ranBy": "agent" if agent_did else ("harness" if harness_did else "auto"),
                      "detail": {"learnEvidence": le.get("status"), "viaEpisode": af("episode") and not af("learn")}}
    elif (learn_bad or (learn_present and not learn_artifact_ok)) and (
        agent_did or harness_did
    ):
        F["learn"] = {"status": "FAIL", "ranBy": ran_by(af("learn"), cf("learn")), "detail": {"learnEvidence": le.get("status")}}
    else:
        F["learn"] = {"status": "WARN", "ranBy": "none", "detail": {"learnEvidence": le.get("status")}}

    # --- episode ---
    ev_status = ev.get("status")
    terminal = ev_status in ("kept", "promoted", "abstained", "rolled-back")
    rb = ran_by(af("episode"), cf("episode"))
    episode_artifact_ok = (
        artifacts.get("episodeValid") is True
        and (
            not ev.get("episodeId")
            or artifacts.get("episodeId") == ev.get("episodeId")
        )
    )
    if ev_status == "error":
        F["episode"] = {"status": "FAIL", "ranBy": rb, "detail": {"evolution": ev_status}}
    elif terminal and rb == "agent" and episode_artifact_ok:
        F["episode"] = {"status": "PASS", "ranBy": "agent", "detail": {"evolution": ev_status,
                        "episodeId": ev.get("episodeId")}}
    elif terminal and rb != "none" and not episode_artifact_ok:
        F["episode"] = {
            "status": "FAIL",
            "ranBy": rb,
            "detail": {
                "evolution": ev_status,
                "note": "terminal oracle lacks a matching closed episode artifact",
            },
        }
    elif terminal:
        F["episode"] = {"status": "WARN", "ranBy": rb or "harness", "detail": {"evolution": ev_status}}
    elif ev_status in ("busy",):
        F["episode"] = {"status": "WARN", "ranBy": rb, "detail": {"evolution": ev_status}}
    else:
        F["episode"] = {"status": "WARN", "ranBy": rb, "detail": {"evolution": ev_status}}

    # --- promote (only a real concern if it claims promotion) ---
    if ev.get("promoted") is True:
        promoted_files = ev.get("promotedFiles")
        files_ok = bool(
            isinstance(promoted_files, list)
            and promoted_files
            and all(isinstance(path, str) and path for path in promoted_files)
        )
        verified = obs.get("status") == "verified"
        if files_ok and verified:
            F["promote"] = {"status": "PASS", "ranBy": "agent" if af("episode") else "harness",
                            "detail": {"files": len(promoted_files)}}
        elif files_ok:
            F["promote"] = {"status": "WARN", "ranBy": "n/a",
                            "detail": {"files": len(promoted_files), "note": "promoted on unverified"}}
        else:
            F["promote"] = {"status": "FAIL", "ranBy": "n/a",
                            "detail": {"note": "promoted flag but no files"}}

    # --- dream ---
    # dream is a cross-run batch optimizer the agent does not run during a single
    # build, so the cross-check lane exercises it. A produced dream-run artifact
    # means dream FUNCTIONS (PASS); ranBy distinguishes agent vs cross-check. Only
    # a CLI failure is FAIL; never-exercised is WARN (informational).
    dream_count = artifacts.get("dreamRunCount")
    dream_artifact = (
        isinstance(dream_count, int)
        and not isinstance(dream_count, bool)
        and dream_count > 0
    )
    invalid_dream_count = artifacts.get("invalidDreamRunCount")
    invalid_dream_artifact = (
        isinstance(invalid_dream_count, int)
        and not isinstance(invalid_dream_count, bool)
        and invalid_dream_count > 0
    )
    dream_run_ok = af("dream") or dream_cli.get("runOk") is True
    if dream_artifact and af("dream"):
        F["dream"] = {"status": "PASS", "ranBy": "agent", "detail": {"runs": artifacts.get("dreamRunCount")}}
    elif dream_artifact and dream_cli.get("runOk") is True:
        F["dream"] = {"status": "PASS", "ranBy": "harness", "detail": {"runs": artifacts.get("dreamRunCount")}}
    elif dream_run_ok or invalid_dream_artifact:
        F["dream"] = {
            "status": "FAIL",
            "ranBy": "agent" if af("dream") else "harness",
            "detail": {
                "note": "dream run lacks a valid completed manifest/status artifact",
                "invalidRuns": artifacts.get("invalidDreamRunCount", 0),
            },
        }
    elif dream_cli.get("ok") is False:
        F["dream"] = {"status": "FAIL", "ranBy": "harness", "detail": {"note": "dream CLI failed"}}
    else:
        F["dream"] = {"status": "WARN", "ranBy": "none", "detail": {"note": "dream not exercised (run with -Crosscheck)"}}

    # --- dashboard ran (auto-launch notice in run logs, OR a dashboard CLI event) ---
    dash_event = dashboard_cli.get("ran") is True
    if dash_launched is True or dash_event:
        F["dashboard"] = {"status": "PASS",
                          "ranBy": "agent" if af("dashboard") else "auto",
                          "detail": {"autoLaunchNotice": bool(dash_launched), "cliEvent": bool(dash_event)}}
    else:
        F["dashboard"] = {"status": "WARN", "ranBy": "none",
                          "detail": {"note": "no dashboard auto-launch notice or event"}}

    # --- dashboard NO-HANG (the headline regression check) ---
    mx = no_hang.get("maxLifecycleS")
    if (
        not isinstance(mx, (int, float))
        or isinstance(mx, bool)
    ):
        mx = None
    if mx is None:
        F["dashboard_nohang"] = {"status": "WARN", "ranBy": "n/a",
                                 "detail": {"note": "no lifecycle command timing captured"}}
    elif mx >= no_hang_fail:
        F["dashboard_nohang"] = {"status": "FAIL", "ranBy": "n/a",
                                 "detail": {"maxLifecycleS": mx, "slowest": no_hang.get("slowest"),
                                            "note": "dashboard auto-launch hang regressed"}}
    elif mx >= no_hang_warn:
        F["dashboard_nohang"] = {"status": "WARN", "ranBy": "n/a",
                                 "detail": {"maxLifecycleS": mx, "slowest": no_hang.get("slowest")}}
    else:
        F["dashboard_nohang"] = {"status": "PASS", "ranBy": "n/a", "detail": {"maxLifecycleS": mx}}

    return F


def overall_verdict(features):
    statuses = [f["status"] for f in features.values()]
    if "FAIL" in statuses:
        return "FAIL"
    if "WARN" in statuses:
        return "WARN"
    return "PASS"


# --------------------------------------------------------------------------- #
# Regression compare (optional)
# --------------------------------------------------------------------------- #
def regression_compare(features, prev_results_path, task):
    if not prev_results_path or not os.path.isfile(prev_results_path):
        return None
    prev = None
    try:
        rows = []
        with open(prev_results_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                r = jload(line.strip())
                if isinstance(r, dict) and r.get("task") == task and r.get("features"):
                    rows.append(r)
        if rows:
            prev = rows[-1]
    except Exception:  # noqa: BLE001
        return None
    if not prev:
        return None
    rank = {"PASS": 2, "WARN": 1, "FAIL": 0}
    regressed = []
    previous_features = as_dict(prev.get("features"))
    for feat, cur in features.items():
        pstat = as_dict(previous_features.get(feat)).get("status")
        if pstat and rank.get(cur["status"], 1) < rank.get(pstat, 1):
            regressed.append({"feature": feat, "was": pstat, "now": cur["status"]})
    return {"baselineFromResults": prev_results_path, "regressed": regressed}


# --------------------------------------------------------------------------- #
# Defect map + analysis hand-off
# --------------------------------------------------------------------------- #
def build_defect_map(features, regression, notes):
    defects = []
    for feat, f in features.items():
        if f["status"] in ("FAIL", "WARN"):
            defects.append({
                "feature": feat,
                "status": f["status"],
                "ranBy": f.get("ranBy"),
                "detail": f.get("detail"),
                "suspectedArea": SUSPECT_AREA.get(feat, []),
            })
    # regressions float to the top
    if regression and regression.get("regressed"):
        for r in regression["regressed"]:
            defects.insert(0, {
                "feature": r["feature"], "status": "REGRESSED", "was": r["was"], "now": r["now"],
                "suspectedArea": SUSPECT_AREA.get(r["feature"], []),
            })
    return {"defects": defects, "notes": notes}


def write_json_bundle_atomic(out_dir, documents):
    """Stage every JSON document before replacing any published artifact."""
    stage_dir = None
    try:
        os.makedirs(out_dir, exist_ok=True)
        stage_dir = tempfile.mkdtemp(prefix=".smoke-stage-", dir=out_dir)
        for name, payload in documents.items():
            staged = os.path.join(stage_dir, name)
            with open(staged, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
                fh.write("\n")
        for name in documents:
            os.replace(
                os.path.join(stage_dir, name),
                os.path.join(out_dir, name),
            )
        return None
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    finally:
        if stage_dir:
            shutil.rmtree(stage_dir, ignore_errors=True)


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main(argv=None):
    configure_stdio()
    ap = argparse.ArgumentParser(description="SS smoke-test oracle.")
    ap.add_argument("--workspace", required=True, help="run workspace (holds .synergyspec-selfevolving/ + synergyspec-selfevolving/)")
    ap.add_argument("--ocdata", required=True, help="dir containing opencode.db for this run")
    ap.add_argument("--target-repo", required=True,
                    help="path to the SS repo under test (recorded in analysis-handoff.json)")
    ap.add_argument("--change", default=None, help="change name (auto-discovered if omitted)")
    ap.add_argument("--ss-bin", default="synergyspec-selfevolving",
                    help="SS CLI invocation prefix (space-split). Default: the global bin.")
    ap.add_argument("--status-json", default=None, help="pre-captured status --json file (skips live invocation)")
    ap.add_argument("--out-dir", default=None, help="finalize dir for assertions.json etc. (default <workspace>/../finalize)")
    ap.add_argument("--task", default="aiofiles")
    ap.add_argument("--ss-version", default=None)
    ap.add_argument("--no-hang-warn", type=float, default=15.0)
    ap.add_argument("--no-hang-fail", type=float, default=60.0)
    ap.add_argument("--prev-results", default=None, help="prior results.jsonl for regression compare")
    ap.add_argument("--json", action="store_true", help="emit a one-line machine summary on stdout")
    args = ap.parse_args(argv)

    notes = []
    workspace = os.path.abspath(args.workspace)
    ocdata = os.path.abspath(args.ocdata)
    out_dir = args.out_dir or os.path.join(os.path.dirname(workspace), "finalize")

    change = args.change or discover_change(workspace)
    if not change:
        notes.append("no change directory found under synergyspec-selfevolving/changes/")

    # 1. agent session
    calls, db_note = read_tool_calls(ocdata)
    if db_note:
        notes.append(db_note)
    agent_feats, no_hang, build_pytest, ss_call_count = analyze_agent_session(calls)
    dash_launched, dash_evidence = dashboard_launched(ocdata)

    # 2. events.ndjson
    events, ev_note = read_events(workspace)
    if ev_note:
        notes.append(ev_note)
    cli_feats = cli_lane_ran(events)

    # 3. status --json oracle
    oracle = None
    if args.status_json and os.path.isfile(args.status_json):
        try:
            status_text, status_truncated = read_bounded_text(
                args.status_json, MAX_ARTIFACT_BYTES
            )
        except OSError as exc:
            status_text, status_truncated = None, False
            notes.append(f"could not read --status-json {args.status_json}: {exc}")
        oracle = jload(status_text)
        if status_truncated:
            oracle = None
            notes.append(
                f"--status-json exceeds {MAX_ARTIFACT_BYTES} byte limit"
            )
        if oracle is None:
            notes.append(f"could not parse --status-json {args.status_json}")
    elif change:
        try:
            ss_bin = shlex.split(args.ss_bin, posix=os.name != "nt")
        except ValueError as exc:
            ss_bin = []
            notes.append(f"could not parse --ss-bin: {exc}")
        oracle, st_note = run_status_json(ss_bin, change, workspace)
        if st_note:
            notes.append(st_note)

    artifacts = check_artifacts(workspace, change, oracle)

    features = roll_up(agent_feats, cli_feats, oracle, artifacts, no_hang, build_pytest,
                       args.no_hang_warn, args.no_hang_fail, dash_launched=dash_launched)
    verdict = overall_verdict(features)
    regression = regression_compare(features, args.prev_results, args.task)
    if regression and regression.get("regressed"):
        # any regression forces at least WARN
        if verdict == "PASS":
            verdict = "WARN"

    assertions = {
        "schemaVersion": 1,
        "task": args.task,
        "ssVersion": args.ss_version,
        "change": change,
        "smokeVerdict": verdict,
        "features": features,
        "agentSession": {
            "ssCliCallCount": ss_call_count,
            "featuresAgentRan": agent_feats,
            "noHang": no_hang,
            "buildPytest": build_pytest,
            "toolCallCount": len(calls),
        },
        "cliLane": cli_feats,
        "oracle": {
            "learnEvidence": (oracle or {}).get("learnEvidence") if isinstance(oracle, dict) else None,
            "evolution": (oracle or {}).get("evolution") if isinstance(oracle, dict) else None,
            "observedVerification": (oracle or {}).get("observedVerification") if isinstance(oracle, dict) else None,
            "runnerEvidence": (oracle or {}).get("runnerEvidence") if isinstance(oracle, dict) else None,
            "isArchiveReady": (oracle or {}).get("isArchiveReady") if isinstance(oracle, dict) else None,
        },
        "artifacts": artifacts,
        "regression": regression,
        "notes": notes,
    }
    defect_map = build_defect_map(features, regression, notes)
    handoff = {
        "trajectoryDir": os.path.join(out_dir, "trajectory"),
        "assertionsPath": os.path.join(out_dir, "assertions.json"),
        "defectMapPath": os.path.join(out_dir, "defect-map.json"),
        "smokeVerdict": verdict,
        "targetRepo": args.target_repo,
        "task": args.task,
        "ssVersion": args.ss_version,
        "suspectedAreas": sorted({a for d in defect_map["defects"] for a in d.get("suspectedArea", [])}),
    }

    persistence_error = write_json_bundle_atomic(
        out_dir,
        {
            "assertions.json": assertions,
            "defect-map.json": defect_map,
            "analysis-handoff.json": handoff,
        },
    )
    if persistence_error:
        print(
            f"[assert_smoke] ERROR: could not persist smoke artifacts: "
            f"{persistence_error}",
            file=sys.stderr,
        )
        if args.json:
            print(
                json.dumps(
                    {
                        "smokeVerdict": "FAIL",
                        "change": change,
                        "persistenceError": persistence_error,
                        "outDir": out_dir,
                    }
                )
            )
        return 1

    # human summary
    print(f"[assert_smoke] verdict: {verdict}  (change={change}, task={args.task})")
    for feat, f in features.items():
        print(f"  {feat:18s} {f['status']:6s} ranBy={f.get('ranBy')}  {clip(json.dumps(f.get('detail')), 100)}")
    if regression and regression.get("regressed"):
        print(f"  REGRESSED: {regression['regressed']}")
    if notes:
        print("  notes: " + " | ".join(clip(n, 120) for n in notes))
    print(f"[assert_smoke] wrote {os.path.join(out_dir, 'assertions.json')} (+ defect-map.json, analysis-handoff.json)")

    if args.json:
        print(json.dumps({"smokeVerdict": verdict, "change": change,
                          "features": {k: v["status"] for k, v in features.items()},
                          "noHangMaxS": no_hang.get("maxLifecycleS"),
                          "outDir": out_dir}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
