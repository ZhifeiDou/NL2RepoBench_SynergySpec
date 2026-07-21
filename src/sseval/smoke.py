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

Stdlib only. Windows/cp1252 safe. Never throws on missing inputs — it records
them as gaps. Always exits 0; the machine-readable verdict is in the JSON it
writes and prints (use --json for a one-line stdout summary).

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
import shutil
import sqlite3
import subprocess
import sys
import tempfile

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

PYTEST_RE = re.compile(r"\bpytest\b", re.IGNORECASE)


def snapshot_db(ocdata):
    """Copy opencode.db (+ sidecars) to a temp dir; return (db_path, tmpdir) or (None, None)."""
    src = os.path.join(ocdata, "opencode.db")
    if not os.path.isfile(src):
        return None, None
    tmp = tempfile.mkdtemp(prefix="assert_smoke_")
    dst = os.path.join(tmp, "opencode.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(src + ext):
            try:
                shutil.copy2(src + ext, dst + ext)
            except Exception:  # noqa: BLE001
                pass
    return dst, tmp


def read_tool_calls(ocdata):
    """
    Return (tool_calls, note). Each tool_call:
      {tool, command, status, exitCode, durationS, sessionId}
    durationS from state.time.{start,end} (ms). Reads a WAL-safe snapshot of
    opencode.db. Never raises.
    """
    db_path, tmp = snapshot_db(ocdata)
    if not db_path:
        return [], f"opencode.db not found under {ocdata}"
    calls = []
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
        con.row_factory = sqlite3.Row
        cur = con.cursor()
        # tolerate schema skew: only read `part` if present
        names = {r[0] for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "part" not in names:
            con.close()
            return [], "no `part` table in opencode.db"
        cur.execute("SELECT data, session_id, time_created FROM part")
        for row in cur.fetchall():
            d = jload(row["data"])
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
            exit_code = meta.get("exit", meta.get("exitCode")) if isinstance(meta, dict) else None
            calls.append({
                "tool": d.get("tool"),
                "command": cmd,
                "status": st.get("status"),
                "exitCode": exit_code,
                "durationS": dur,
                "sessionId": row["session_id"],
            })
        con.close()
    except Exception as e:  # noqa: BLE001
        return [], f"opencode.db read error: {e}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return calls, None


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
    for name in os.listdir(log_dir):
        p = os.path.join(log_dir, name)
        if not os.path.isfile(p):
            continue
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if pat.search(line):
                        return True, clip(line.strip(), 120)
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
        ok = any((c.get("exitCode") in (0, None) and c.get("status") in ("completed", None))
                 for c in hits)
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

    pytest_hits = [c for c in calls if PYTEST_RE.search(c.get("command") or "")]
    build_pytest = {
        "ran": bool(pytest_hits),
        "ok": any(c.get("exitCode") in (0, None) for c in pytest_hits),
        "count": len(pytest_hits),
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
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec = jload(line)
                if isinstance(rec, dict):
                    out.append(rec)
    except Exception as e:  # noqa: BLE001
        return [], f"events.ndjson read error: {e}"
    return out, None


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


def run_status_json(ss_bin, change, workspace):
    """Run `<ss_bin> status --change <change> --json` in workspace, with the
    dashboard suppressed via env (the `--no-dashboard` FLAG only exists on newer
    SS builds, so the env var is the cross-version-safe opt-out).
    Returns (parsed_dict_or_None, note)."""
    argv = ss_bin + ["status", "--change", change, "--json"]
    env = dict(os.environ)
    env["SYNERGYSPEC_NO_DASHBOARD"] = "1"
    try:
        proc = subprocess.run(argv, cwd=workspace, capture_output=True, text=True,
                              timeout=120, env=env)
    except FileNotFoundError:
        # On Windows a bare global bin is a `.cmd` shim subprocess can't exec
        # directly — retry through the shell (quoting each token).
        try:
            cmd = " ".join(f'"{a}"' if " " in a else a for a in argv)
            proc = subprocess.run(cmd, cwd=workspace, capture_output=True, text=True,
                                  timeout=120, env=env, shell=True)
        except Exception as e:  # noqa: BLE001
            return None, f"status invocation failed (shell): {e}"
    except Exception as e:  # noqa: BLE001
        return None, f"status invocation failed: {e}"
    out = proc.stdout or ""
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


def check_artifacts(workspace, change, status_json):
    se = os.path.join(workspace, ".synergyspec-selfevolving", "self-evolution")
    chdir = os.path.join(workspace, "synergyspec-selfevolving", "changes", change or "")
    learn_report = os.path.join(chdir, "learn-report.md")
    episodes_dir = os.path.join(se, "episodes")
    dream_dir = os.path.join(se, "dream-runs")

    def newest_episode_terminal():
        if not os.path.isdir(episodes_dir):
            return None
        best = None
        for name in os.listdir(episodes_dir):
            ep = os.path.join(episodes_dir, name, "episode.json")
            if os.path.isfile(ep):
                j = jload(open(ep, "r", encoding="utf-8", errors="replace").read())
                if isinstance(j, dict):
                    mt = os.path.getmtime(ep)
                    if best is None or mt > best[0]:
                        best = (mt, name, j)
        return best

    ep = newest_episode_terminal()
    dream_runs = []
    if os.path.isdir(dream_dir):
        dream_runs = [d for d in os.listdir(dream_dir)
                      if os.path.isfile(os.path.join(dream_dir, d, "dream-run.json"))]
    return {
        "learnReportExists": os.path.isfile(learn_report),
        "learnReportPath": learn_report,
        "episodeExists": ep is not None,
        "episodeId": ep[1] if ep else None,
        "episodeStage": (ep[2].get("stage") or ep[2].get("status")) if ep else None,
        "dreamRunCount": len(dream_runs),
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

    def af(feat):  # agent ran ok?
        return agent_feats.get(feat, {}).get("ok", False)

    def cf(feat):  # cli lane ran ok?
        c = cli_feats.get(feat, {})
        return c.get("ok") is True

    ev = (oracle or {}).get("evolution", {}) if isinstance(oracle, dict) else {}
    le = (oracle or {}).get("learnEvidence", {}) if isinstance(oracle, dict) else {}
    obs = (oracle or {}).get("observedVerification", {}) if isinstance(oracle, dict) else {}

    # --- build (green tests) ---
    obs_ok = obs.get("status") == "verified"
    pytest_ok = build_pytest.get("ran") and build_pytest.get("ok")
    if obs_ok or pytest_ok:
        F["build"] = {"status": "PASS", "ranBy": "agent" if build_pytest.get("ran") else "unknown",
                      "detail": {"observed": obs.get("status"), "pytest": build_pytest}}
    elif build_pytest.get("ran"):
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
    if learn_present:
        F["learn"] = {"status": "PASS",
                      "ranBy": "agent" if agent_did else ("harness" if harness_did else "auto"),
                      "detail": {"learnEvidence": le.get("status"), "viaEpisode": af("episode") and not af("learn")}}
    elif learn_bad and (af("learn") or cf("learn")):
        F["learn"] = {"status": "FAIL", "ranBy": ran_by(af("learn"), cf("learn")), "detail": {"learnEvidence": le.get("status")}}
    else:
        F["learn"] = {"status": "WARN", "ranBy": "none", "detail": {"learnEvidence": le.get("status")}}

    # --- episode ---
    ev_status = ev.get("status")
    terminal = ev_status in ("kept", "promoted", "abstained", "rolled-back")
    rb = ran_by(af("episode"), cf("episode"))
    if ev_status == "error":
        F["episode"] = {"status": "FAIL", "ranBy": rb, "detail": {"evolution": ev_status}}
    elif terminal and rb == "agent":
        F["episode"] = {"status": "PASS", "ranBy": "agent", "detail": {"evolution": ev_status,
                        "episodeId": ev.get("episodeId")}}
    elif terminal:
        F["episode"] = {"status": "WARN", "ranBy": rb or "harness", "detail": {"evolution": ev_status}}
    elif ev_status in ("busy",):
        F["episode"] = {"status": "WARN", "ranBy": rb, "detail": {"evolution": ev_status}}
    else:
        F["episode"] = {"status": "WARN", "ranBy": rb, "detail": {"evolution": ev_status}}

    # --- promote (only a real concern if it claims promotion) ---
    if ev.get("promoted"):
        promoted_files = ev.get("promotedFiles") or []
        files_ok = bool(promoted_files)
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
    dream_artifact = artifacts.get("dreamRunCount", 0) > 0
    if af("dream"):
        F["dream"] = {"status": "PASS", "ranBy": "agent", "detail": {"runs": artifacts.get("dreamRunCount")}}
    elif dream_artifact or cf("dream"):
        F["dream"] = {"status": "PASS", "ranBy": "harness", "detail": {"runs": artifacts.get("dreamRunCount")}}
    elif cli_feats.get("dream", {}).get("ok") is False:
        F["dream"] = {"status": "FAIL", "ranBy": "harness", "detail": {"note": "dream CLI failed"}}
    else:
        F["dream"] = {"status": "WARN", "ranBy": "none", "detail": {"note": "dream not exercised (run with -Crosscheck)"}}

    # --- dashboard ran (auto-launch notice in run logs, OR a dashboard CLI event) ---
    dash_event = cli_feats.get("dashboard", {}).get("ran")
    if dash_launched or dash_event:
        F["dashboard"] = {"status": "PASS",
                          "ranBy": "agent" if af("dashboard") else "auto",
                          "detail": {"autoLaunchNotice": bool(dash_launched), "cliEvent": bool(dash_event)}}
    else:
        F["dashboard"] = {"status": "WARN", "ranBy": "none",
                          "detail": {"note": "no dashboard auto-launch notice or event"}}

    # --- dashboard NO-HANG (the headline regression check) ---
    mx = no_hang.get("maxLifecycleS")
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
    for feat, cur in features.items():
        pstat = (prev.get("features", {}).get(feat) or {}).get("status")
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
    os.makedirs(out_dir, exist_ok=True)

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
        oracle = jload(open(args.status_json, "r", encoding="utf-8", errors="replace").read())
        if oracle is None:
            notes.append(f"could not parse --status-json {args.status_json}")
    elif change:
        ss_bin = args.ss_bin.split()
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

    with open(os.path.join(out_dir, "assertions.json"), "w", encoding="utf-8") as fh:
        json.dump(assertions, fh, indent=2)
    with open(os.path.join(out_dir, "defect-map.json"), "w", encoding="utf-8") as fh:
        json.dump(defect_map, fh, indent=2)
    with open(os.path.join(out_dir, "analysis-handoff.json"), "w", encoding="utf-8") as fh:
        json.dump(handoff, fh, indent=2)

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
