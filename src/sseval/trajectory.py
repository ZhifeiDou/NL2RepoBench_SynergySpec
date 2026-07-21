#!/usr/bin/env python3
"""trajectory.py — reconstruct an opencode build trajectory (rec #9).

After a smoke build the agent's session lives in an opencode SQLite database at
`<ocdata>/opencode.db` (plus `-wal` / `-shm` sidecars). This helper opens that
database READ-ONLY (against a temp copy so we never touch the live file or trip
on a WAL lock), inspects the actual schema, and reconstructs an ordered event
list of the conversation: user/assistant messages, model reasoning, and tool
calls + their results.

It is deliberately SCHEMA-AGNOSTIC: it reads `sqlite_master` first and only
queries tables that actually exist, pulling the columns it finds. opencode has
churned its schema across versions, so we degrade gracefully rather than assume
a fixed layout. Whatever rows we manage to extract are also dumped raw into
skeleton.json so nothing is lost even when our interpretation is imperfect.

Outputs (under <out-dir>, default <ocdata-parent>/finalize/trajectory):
  skeleton.json   best-effort ordered event list + raw extracted rows + status
  transcript.md   human-readable rendering of the conversation and tool IO,
                  with the ss_build_logs/*.log folded in for completeness.

Status values (mirrors the missing/locked/empty handling the contract asks for):
  exported       db present and at least partially read
  db-missing     no opencode.db found under <ocdata>
  db-unreadable  db present but could not be opened / queried
  db-empty       db opened but yielded no messages/parts/events

Design notes
------------
* stdlib only (sqlite3, json, shutil, tempfile, argparse, os, sys).
* Cross-platform: mirrors the os.name / WSL conventions used by score.py
  and leak_gate.py. Path handling stays str/os-based so it works on the Windows
  host (py -3.12) and inside WSL Ubuntu (python3) alike.
* Never raises on bad data — every extraction step is best-effort and records a
  note instead of crashing.

CLI:
  python -m sseval.trajectory --ocdata <dir> [--out-dir <dir>] [--json]
"""

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile


# --------------------------------------------------------------------------- #
# Logging helper (stderr so --json on stdout stays clean) — matches score.py.
# --------------------------------------------------------------------------- #
def log(msg):
    print(f"[export_trajectory] {msg}", file=sys.stderr, flush=True)


def configure_stdio():
    """Keep printing from crashing on Windows console encodings (cp1252)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def jload(raw):
    """Parse a JSON blob; return None on failure (never raises)."""
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001 — best-effort; raw is kept regardless
        return None


def as_int(val):
    """Coerce a sqlite value to int for ordering; non-numeric -> 0."""
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def clip(text, limit):
    """Truncate text to `limit` chars with an explicit elision marker."""
    if text is None:
        return ""
    s = str(text)
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n...[truncated {len(s) - limit} chars]"


# --------------------------------------------------------------------------- #
# DB copy + read-only open
# --------------------------------------------------------------------------- #
def find_db(ocdata):
    """Return the path to opencode.db under <ocdata>, or None if absent."""
    cand = os.path.join(ocdata, "opencode.db")
    if os.path.isfile(cand):
        return cand
    return None


def copy_db(db_path, tmpdir):
    """
    Copy opencode.db (+ -wal, -shm sidecars when present) into `tmpdir`.

    We snapshot to a temp file so we open a stable, unlocked copy: the live db
    may be WAL-journalled and held open by another process. Returns the temp db
    path, or None if even the main file could not be copied.
    """
    dest = os.path.join(tmpdir, "opencode.db")
    try:
        shutil.copy2(db_path, dest)
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING could not copy db {db_path}: {exc}")
        return None
    for ext in ("-wal", "-shm"):
        side = db_path + ext
        if os.path.isfile(side):
            try:
                shutil.copy2(side, dest + ext)
            except Exception as exc:  # noqa: BLE001
                log(f"WARNING could not copy sidecar {side}: {exc}")
    return dest


def open_ro(db_path):
    """
    Open a SQLite db read-only via a file: URI. Falls back to a plain connect
    if URI mode is unavailable. Returns a connection or None.
    """
    try:
        # immutable=1 tells SQLite the file won't change, avoiding WAL replay
        # against sidecars we may or may not have copied successfully.
        uri = "file:" + db_path.replace("?", "%3f").replace("#", "%23") + "?mode=ro&immutable=1"
        con = sqlite3.connect(uri, uri=True)
        con.row_factory = sqlite3.Row
        return con
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING read-only URI open failed ({exc}); retrying plain connect")
    try:
        con = sqlite3.connect(db_path)
        con.row_factory = sqlite3.Row
        return con
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING plain connect failed: {exc}")
        return None


def list_tables(con):
    """Return a set of table/view names present in the db."""
    try:
        cur = con.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
        )
        return {r[0] for r in cur.fetchall()}
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING could not read sqlite_master: {exc}")
        return set()


def table_columns(con, table):
    """Return the column names for `table` (empty list on failure)."""
    try:
        cur = con.execute(f'PRAGMA table_info("{table}")')
        return [r[1] for r in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING could not read columns of {table}: {exc}")
        return []


def fetch_rows(con, table):
    """SELECT * from a table as a list of plain dicts (best-effort)."""
    try:
        cur = con.execute(f'SELECT * FROM "{table}"')
        cols = [d[0] for d in cur.description]
        out = []
        for row in cur.fetchall():
            out.append({c: row[i] for i, c in enumerate(cols)})
        return out
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING could not read rows of {table}: {exc}")
        return []


# --------------------------------------------------------------------------- #
# Event reconstruction
# --------------------------------------------------------------------------- #
def pick_col(cols, *candidates):
    """Return the first candidate column name that exists in `cols`, else None."""
    for c in candidates:
        if c in cols:
            return c
    return None


def build_message_index(message_rows):
    """
    Map message id -> {role, agent, model, time_created} from `message` rows.

    Each message row carries a `data` JSON blob with role/agent/model. We tolerate
    its absence (older schemas may put these in dedicated columns).
    """
    index = {}
    for r in message_rows:
        mid = r.get("id")
        if mid is None:
            continue
        data = jload(r.get("data")) or {}
        model = data.get("model") or {}
        if isinstance(model, dict):
            model_id = model.get("modelID") or model.get("id")
        else:
            model_id = model
        index[mid] = {
            "role": data.get("role") or r.get("role"),
            "agent": data.get("agent") or r.get("agent"),
            "model": model_id or data.get("modelID") or r.get("model"),
            "time_created": as_int(r.get("time_created")),
        }
    return index


def part_to_events(part_row, msg_meta, session_id, ordinal_box, tool_box):
    """
    Translate one `part` row into zero or more ordered events.

    Returns a list of event dicts. We mirror the reference skeleton.json shape
    where reasonable: tool events carry `kind`, `ordinal`, `tool`, `command`,
    `sessionId`, `exitCode` — but we also attach the richer fields (role, text,
    timestamp, input/output) that a smoke transcript benefits from. We never fail
    on an unexpected `type`; unknown parts become a generic event.
    """
    data = jload(part_row.get("data"))
    role = (msg_meta or {}).get("role") or "assistant"
    ts = as_int(part_row.get("time_created")) or (msg_meta or {}).get("time_created", 0)
    base = {
        "ordinal": None,  # filled by caller via ordinal_box
        "sessionId": session_id or part_row.get("session_id"),
        "messageId": part_row.get("message_id"),
        "role": role,
        "timestamp": ts,
    }
    if not isinstance(data, dict):
        # Unparseable part body — keep it as an opaque event so nothing is lost.
        ev = dict(base, kind="unknown", type=None, text=clip(part_row.get("data"), 2000))
        return [ev]

    ptype = data.get("type")

    if ptype in ("text", "reasoning"):
        ev = dict(
            base,
            kind="message" if ptype == "text" else "reasoning",
            type=ptype,
            synthetic=bool(data.get("synthetic")),
            text=data.get("text", ""),
        )
        return [ev]

    if ptype == "file":
        ev = dict(
            base,
            kind="file-attachment",
            type="file",
            filename=data.get("filename"),
            mime=data.get("mime"),
            url=data.get("url"),
        )
        return [ev]

    if ptype == "tool":
        tool_box[0] += 1
        state = data.get("state") or {}
        status = state.get("status")
        tinput = state.get("input")
        toutput = state.get("output")
        terror = state.get("error")
        # Derive a "command" string for read-alikes of the reference shape: prefer
        # an explicit bash/shell command, else the filePath, else json of input.
        command = None
        if isinstance(tinput, dict):
            command = (
                tinput.get("command")
                or tinput.get("cmd")
                or tinput.get("filePath")
                or tinput.get("path")
            )
        if command is None and tinput is not None:
            try:
                command = json.dumps(tinput)
            except Exception:  # noqa: BLE001
                command = str(tinput)
        # Exit code if the tool surfaced one (bash tools often do via metadata).
        exit_code = None
        meta = state.get("metadata") or {}
        if isinstance(meta, dict):
            exit_code = meta.get("exit") if "exit" in meta else meta.get("exitCode")
        ev = dict(
            base,
            kind="tool-call",
            type="tool",
            tool=data.get("tool"),
            callID=data.get("callID"),
            status=status,
            command=command,
            input=tinput,
            output=toutput,
            error=terror,
            exitCode=exit_code,
        )
        return [ev]

    if ptype in ("step-start", "step-finish"):
        ev = dict(
            base,
            kind=ptype,
            type=ptype,
            reason=data.get("reason"),
            tokens=data.get("tokens"),
            cost=data.get("cost"),
        )
        return [ev]

    # Any other / future part type: keep it generically.
    ev = dict(base, kind="other", type=ptype, raw=data)
    return [ev]


def reconstruct(con, tables):
    """
    Reconstruct an ordered event list from whatever tables are present.

    Returns (events, raw, stats) where:
      events = ordered list of event dicts (ordinals assigned)
      raw    = {table_name: [rows...]} of the source tables we read
      stats  = {totalToolCalls, sessions[...], counts}
    """
    raw = {}
    # Pull the core tables if present.
    message_rows = fetch_rows(con, "message") if "message" in tables else []
    part_rows = fetch_rows(con, "part") if "part" in tables else []
    session_rows = fetch_rows(con, "session") if "session" in tables else []
    todo_rows = fetch_rows(con, "todo") if "todo" in tables else []
    sess_msg_rows = (
        fetch_rows(con, "session_message") if "session_message" in tables else []
    )
    event_rows = fetch_rows(con, "event") if "event" in tables else []

    raw["message"] = message_rows
    raw["part"] = part_rows
    raw["session"] = session_rows
    raw["todo"] = todo_rows
    raw["session_message"] = sess_msg_rows
    # event table can be very large; keep a bounded raw copy so the file stays sane.
    raw["event_count"] = len(event_rows)
    raw["event_sample"] = event_rows[:200]

    msg_index = build_message_index(message_rows)

    # Primary path: parts ordered by their owning message time, then part time.
    # Fall back to part time alone when message metadata is missing.
    def sort_key(p):
        mid = p.get("message_id")
        m = msg_index.get(mid, {})
        return (
            m.get("time_created", 0),
            as_int(p.get("time_created")),
            str(p.get("id")),
        )

    ordered_parts = sorted(part_rows, key=sort_key)

    events = []
    ordinal_box = [0]
    tool_box = [0]
    # Determine a primary session id for the reference-shaped fields.
    primary_session = None
    if session_rows:
        primary_session = session_rows[0].get("id")

    for p in ordered_parts:
        msg_meta = msg_index.get(p.get("message_id"))
        sid = p.get("session_id") or primary_session
        for ev in part_to_events(p, msg_meta, sid, ordinal_box, tool_box):
            ev["ordinal"] = ordinal_box[0]
            ordinal_box[0] += 1
            events.append(ev)

    # If there were no parts at all (e.g. very old schema), synthesize events
    # from session_message rows so the transcript is not totally empty.
    if not events and sess_msg_rows:
        for r in sorted(sess_msg_rows, key=lambda x: as_int(x.get("seq"))):
            d = jload(r.get("data")) or {}
            events.append({
                "ordinal": ordinal_box[0],
                "kind": "session-event",
                "type": r.get("type"),
                "sessionId": r.get("session_id"),
                "timestamp": as_int(r.get("time_created")),
                "raw": d,
            })
            ordinal_box[0] += 1

    stats = {
        "totalToolCalls": tool_box[0],
        "messageCount": len(message_rows),
        "partCount": len(part_rows),
        "sessionCount": len(session_rows),
        "todoCount": len(todo_rows),
        "primarySession": primary_session,
    }
    return events, raw, stats


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def render_skeleton(events, raw, stats, status, tables, notes):
    """
    Build the skeleton.json object. Mirrors the reference episode skeleton keys
    (harness, events, totalToolCalls, truncated, preTruncationEventCount,
    statedPlanPresent) and ADDS the raw extracted rows + status so nothing is
    lost and downstream joins stay stable.
    """
    stated_plan = stats.get("todoCount", 0) > 0 or any(
        e.get("kind") == "tool-call" and e.get("tool") == "todowrite" for e in events
    )
    return {
        "harness": "opencode",
        "status": status,
        "events": events,
        "totalToolCalls": stats.get("totalToolCalls", 0),
        "truncated": False,
        "preTruncationEventCount": len(events),
        "statedPlanPresent": bool(stated_plan),
        "stats": stats,
        "tablesPresent": sorted(tables),
        "notes": notes,
        # Raw rows kept verbatim so the export is lossless even if our event
        # interpretation misses something. event table is bounded to a sample.
        "raw": raw,
    }


def session_header_lines(session_rows):
    """Render a short markdown header describing the session(s)."""
    lines = []
    for s in session_rows:
        data = jload(s.get("metadata"))
        model = s.get("model")
        model_id = None
        mj = jload(model)
        if isinstance(mj, dict):
            model_id = mj.get("id") or mj.get("modelID")
        else:
            model_id = model
        lines.append(f"- session `{s.get('id')}` — title: {s.get('title')!r}")
        lines.append(
            f"  - agent: `{s.get('agent')}`  model: `{model_id}`  "
            f"dir: `{s.get('directory')}`  version: `{s.get('version')}`"
        )
        _ = data  # metadata reserved for future use
    return lines


def render_transcript(events, raw, stats, status, build_logs, notes):
    """Render the human-readable transcript.md content as a string."""
    out = []
    out.append("# opencode build transcript")
    out.append("")
    out.append(f"- status: **{status}**")
    out.append(f"- total tool calls: {stats.get('totalToolCalls', 0)}")
    out.append(f"- messages: {stats.get('messageCount', 0)}  "
               f"parts: {stats.get('partCount', 0)}  "
               f"sessions: {stats.get('sessionCount', 0)}")
    out.append("")

    session_rows = raw.get("session", [])
    if session_rows:
        out.append("## Session(s)")
        out.extend(session_header_lines(session_rows))
        out.append("")

    todo_rows = raw.get("todo", [])
    if todo_rows:
        out.append("## Plan / todos")
        for t in sorted(todo_rows, key=lambda x: as_int(x.get("position"))):
            out.append(
                f"- [{t.get('status')}] ({t.get('priority')}) {t.get('content')}"
            )
        out.append("")

    out.append("## Conversation")
    out.append("")
    if not events:
        out.append("_(no events extracted)_")
        out.append("")
    for ev in events:
        kind = ev.get("kind")
        ordn = ev.get("ordinal")
        role = ev.get("role", "")
        if kind == "message":
            tag = "user" if role == "user" else "assistant"
            synth = " (synthetic)" if ev.get("synthetic") else ""
            out.append(f"### [{ordn}] {tag} message{synth}")
            out.append("")
            out.append(clip(ev.get("text", ""), 8000))
            out.append("")
        elif kind == "reasoning":
            out.append(f"### [{ordn}] reasoning")
            out.append("")
            out.append("> " + clip(ev.get("text", ""), 6000).replace("\n", "\n> "))
            out.append("")
        elif kind == "tool-call":
            tool = ev.get("tool")
            status_s = ev.get("status")
            out.append(f"### [{ordn}] tool call: `{tool}`  (status: {status_s})")
            cmd = ev.get("command")
            if cmd:
                out.append("")
                out.append("**input/command:**")
                out.append("")
                out.append("```")
                out.append(clip(cmd, 4000))
                out.append("```")
            if ev.get("exitCode") is not None:
                out.append(f"exit code: {ev.get('exitCode')}")
            outp = ev.get("output")
            if outp:
                out.append("")
                out.append("**output:**")
                out.append("")
                out.append("```")
                out.append(clip(outp, 4000))
                out.append("```")
            err = ev.get("error")
            if err:
                out.append("")
                out.append("**error:**")
                out.append("")
                out.append("```")
                out.append(clip(err, 2000))
                out.append("```")
            out.append("")
        elif kind == "file-attachment":
            out.append(
                f"### [{ordn}] file attached: `{ev.get('filename')}` "
                f"({ev.get('mime')}) {ev.get('url')}"
            )
            out.append("")
        elif kind in ("step-start", "step-finish"):
            # keep the transcript readable; steps are structural noise.
            continue
        else:
            out.append(f"### [{ordn}] {kind} (type={ev.get('type')})")
            txt = ev.get("text")
            if txt:
                out.append("")
                out.append(clip(txt, 2000))
            out.append("")

    # ---- Fold in the ss_build_logs/*.log files for completeness ----
    if build_logs:
        out.append("")
        out.append("## ss_build_logs")
        out.append("")
        for name, content in build_logs:
            out.append(f"### {name}")
            out.append("")
            out.append("```")
            out.append(clip(content, 20000))
            out.append("```")
            out.append("")

    if notes:
        out.append("## notes")
        out.append("")
        for n in notes:
            out.append(f"- {n}")
        out.append("")

    return "\n".join(out)


def read_build_logs(ocdata):
    """Read <ocdata>/ss_build_logs/*.log -> list of (name, content)."""
    logs = []
    log_dir = os.path.join(ocdata, "ss_build_logs")
    if not os.path.isdir(log_dir):
        return logs
    try:
        names = sorted(os.listdir(log_dir))
    except OSError:
        return logs
    for name in names:
        if not name.endswith(".log"):
            continue
        path = os.path.join(log_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "rb") as fh:
                data = fh.read()
            if b"\x00" in data:
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = data.decode("latin-1", "replace")
            logs.append((name, text))
        except Exception as exc:  # noqa: BLE001
            log(f"WARNING could not read build log {path}: {exc}")
    return logs


# --------------------------------------------------------------------------- #
# JSON serialization safety
# --------------------------------------------------------------------------- #
def to_jsonable(obj):
    """
    Make `obj` JSON-serializable. sqlite Row dicts already hold str/int/float/
    bytes/None. We convert bytes to a decoded string and leave the rest. Used so
    a stray bytes column in raw rows can never break json.dump.
    """
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(v) for v in obj]
    if isinstance(obj, bytes):
        try:
            return obj.decode("utf-8")
        except UnicodeDecodeError:
            return obj.decode("latin-1", "replace")
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="sseval.trajectory",
        description="Reconstruct an opencode build trajectory from "
        "<ocdata>/opencode.db into skeleton.json + transcript.md (stdlib only).",
    )
    p.add_argument(
        "--ocdata",
        required=True,
        help="opencode data directory containing opencode.db (+ ss_build_logs/).",
    )
    p.add_argument(
        "--out-dir",
        help="Output directory (default: <ocdata-parent>/finalize/trajectory).",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit a machine-readable status object on stdout.",
    )
    return p.parse_args(argv)


def default_out_dir(ocdata):
    """<ocdata-parent>/finalize/trajectory — the canonical artifact location."""
    parent = os.path.dirname(os.path.abspath(ocdata))
    return os.path.join(parent, "finalize", "trajectory")


def main(argv=None):
    configure_stdio()
    args = parse_args(argv)

    ocdata = os.path.abspath(args.ocdata)
    out_dir = os.path.abspath(args.out_dir) if args.out_dir else default_out_dir(ocdata)

    notes = []
    status = "exported"
    events = []
    raw = {}
    stats = {
        "totalToolCalls": 0,
        "messageCount": 0,
        "partCount": 0,
        "sessionCount": 0,
        "todoCount": 0,
        "primarySession": None,
    }
    tables = set()

    if not os.path.isdir(ocdata):
        notes.append(f"ocdata directory not found: {ocdata}")
        status = "db-missing"

    db_path = find_db(ocdata) if os.path.isdir(ocdata) else None
    if db_path is None and status != "db-missing":
        notes.append(f"opencode.db not found under {ocdata}")
        status = "db-missing"

    tmpdir = None
    if db_path is not None:
        tmpdir = tempfile.mkdtemp(prefix="ss_traj_")
        try:
            tmp_db = copy_db(db_path, tmpdir)
            if tmp_db is None:
                status = "db-unreadable"
                notes.append(f"could not snapshot db: {db_path}")
            else:
                con = open_ro(tmp_db)
                if con is None:
                    status = "db-unreadable"
                    notes.append("sqlite could not open the db copy")
                else:
                    try:
                        tables = list_tables(con)
                        if not tables:
                            status = "db-unreadable"
                            notes.append("db has no tables / unreadable schema")
                        else:
                            events, raw, stats = reconstruct(con, tables)
                            if not events and stats.get("messageCount", 0) == 0:
                                status = "db-empty"
                                notes.append("db opened but no messages/parts/events found")
                    finally:
                        try:
                            con.close()
                        except Exception:  # noqa: BLE001
                            pass
        finally:
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)

    # ---- read build logs regardless of db state ----
    build_logs = read_build_logs(ocdata) if os.path.isdir(ocdata) else []
    if build_logs:
        notes.append(f"folded {len(build_logs)} ss_build_logs/*.log file(s) into transcript")

    # ---- write outputs ----
    os.makedirs(out_dir, exist_ok=True)
    skeleton = render_skeleton(events, raw, stats, status, tables, notes)
    skeleton_path = os.path.join(out_dir, "skeleton.json")
    transcript_path = os.path.join(out_dir, "transcript.md")

    try:
        with open(skeleton_path, "w", encoding="utf-8") as fh:
            json.dump(to_jsonable(skeleton), fh, indent=2)
            fh.write("\n")
        log(f"wrote {skeleton_path}")
    except Exception as exc:  # noqa: BLE001
        log(f"ERROR writing skeleton.json: {exc}")
        notes.append(f"skeleton write failed: {exc}")

    try:
        transcript = render_transcript(events, raw, stats, status, build_logs, notes)
        with open(transcript_path, "w", encoding="utf-8") as fh:
            fh.write(transcript)
        log(f"wrote {transcript_path}")
    except Exception as exc:  # noqa: BLE001
        log(f"ERROR writing transcript.md: {exc}")
        notes.append(f"transcript write failed: {exc}")

    result = {
        "status": status,
        "ocdata": ocdata,
        "out_dir": out_dir,
        "skeleton": skeleton_path,
        "transcript": transcript_path,
        "events": len(events),
        "totalToolCalls": stats.get("totalToolCalls", 0),
        "notes": notes,
    }

    log("=" * 60)
    log(f"trajectory export status : {status}")
    log(f"events                   : {len(events)}")
    log(f"tool calls               : {stats.get('totalToolCalls', 0)}")
    log(f"out dir                  : {out_dir}")
    log("=" * 60)

    if args.json:
        print(json.dumps(result))

    # exit 0 even when db missing/empty: the caller (smoke.py finalize) must
    # always proceed; a non-export is signalled via the status field, not $?.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
