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
a fixed layout. Bounded raw row windows are included in skeleton.json; explicit
truncation metadata records whenever resource ceilings prevent a complete dump.

Outputs (under <out-dir>, default <ocdata-parent>/finalize/trajectory):
  skeleton.json   best-effort ordered event list + raw extracted rows + status
  transcript.md   human-readable rendering of the conversation and tool IO,
                  with the ss_build_logs/*.log folded in for completeness.

Status values (mirrors the missing/locked/empty handling the contract asks for):
  exported       db present and at least partially read
  exported-partial resource/WAL/log limits made the export incomplete
  db-missing     no opencode.db found under <ocdata>
  db-unreadable  db present but could not be opened / queried
  db-empty       db opened but yielded no messages/parts/events
  write-failed   output artifacts could not be persisted (exit nonzero)

Design notes
------------
* stdlib only (sqlite3, json, shutil, tempfile, argparse, os, sys).
* Cross-platform: mirrors the os.name / WSL conventions used by score.py
  and leak_gate.py. Path handling stays str/os-based so it works on the Windows
  host (py -3.12) and inside WSL Ubuntu (python3) alike.
* Bad input data degrades to an explicit status/note. Output persistence
  failures exit nonzero so stale trajectory artifacts cannot masquerade as new.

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


MAX_DB_ROWS_PER_TABLE = 10_000
MAX_DB_CELL_CHARS = 256_000
MAX_DB_TABLE_CHARS = 8_000_000
MAX_BUILD_LOG_FILES = 100
MAX_BUILD_LOG_BYTES = 2_000_000
MAX_BUILD_LOG_TOTAL_BYTES = 16_000_000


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
    ``(path, sidecar_errors)``; path is None if the main file could not be
    copied. Sidecar failures mean the snapshot may be incomplete and must be
    reflected in the exported status.
    """
    dest = os.path.join(tmpdir, "opencode.db")
    try:
        shutil.copy2(db_path, dest)
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING could not copy db {db_path}: {exc}")
        return None, [f"main database copy failed: {exc}"]
    errors = []
    for ext in ("-wal", "-shm"):
        side = db_path + ext
        if os.path.isfile(side):
            try:
                shutil.copy2(side, dest + ext)
            except Exception as exc:  # noqa: BLE001
                log(f"WARNING could not copy sidecar {side}: {exc}")
                errors.append(f"could not copy {os.path.basename(side)}: {exc}")
    return dest, errors


def open_ro(db_path):
    """
    Open a SQLite db read-only via a file: URI. Falls back to a plain connect
    if URI mode is unavailable. Returns (connection or None, wal_replayed).

    `wal_replayed` is False when the connection reads CHECKPOINTED PAGES ONLY,
    which means the tail of the session — everything still in the -wal sidecar —
    is invisible. copy_db deliberately copies that sidecar, and immutable=1 then
    tells SQLite to ignore it, so the export silently lost the end of the
    trajectory while reporting `"truncated": false`. mode=ro (no immutable) is
    tried first for exactly that reason; same choice, same reason, as
    smoke.read_tool_calls and leak_gate._ro_db_uri.
    """
    safe = db_path.replace("?", "%3f").replace("#", "%23")
    try:
        con = sqlite3.connect("file:" + safe + "?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        return con, True
    except Exception as exc:  # noqa: BLE001
        # A WAL db whose -shm cannot be read/created has no WAL-aware read-only
        # open. Fall back, but SAY the read is partial rather than implying it
        # is complete.
        log(f"WARNING WAL-aware read-only open failed ({exc}); "
            f"reading checkpointed pages only — the trajectory tail may be missing")
    try:
        uri = "file:" + safe + "?mode=ro&immutable=1"
        con = sqlite3.connect(uri, uri=True)
        con.row_factory = sqlite3.Row
        return con, False
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING read-only URI open failed ({exc}); retrying plain connect")
    try:
        # A plain connect DOES replay the -wal sidecar (it is a read-write open
        # of a copy in a temp dir, so this is safe and complete).
        con = sqlite3.connect(db_path)
        con.row_factory = sqlite3.Row
        return con, True
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING plain connect failed: {exc}")
        return None, False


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


def quote_identifier(identifier):
    """Safely quote one SQLite identifier."""
    if not isinstance(identifier, str):
        raise TypeError("SQLite identifier must be text")
    return '"' + identifier.replace('"', '""') + '"'


def table_columns(con, table):
    """Return the column names for `table` (empty list on failure)."""
    try:
        cur = con.execute(f"PRAGMA table_info({quote_identifier(table)})")
        return [r[1] for r in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING could not read columns of {table}: {exc}")
        return []


def fetch_rows(con, table):
    """Read a bounded newest window from a table.

    Returns ``(rows, info)``. Agent-controlled text/blob cells are clipped in
    SQLite before crossing into Python, and both row and per-table character
    budgets are hard limits.
    """
    info = {
        "truncated": False,
        "rowLimit": False,
        "cellLimit": False,
        "charLimit": False,
        "error": None,
    }
    try:
        cols = table_columns(con, table)
        if not cols:
            raise sqlite3.DatabaseError(f"table {table!r} has no readable columns")
        expressions = []
        flags = []
        for idx, col in enumerate(cols):
            quoted = quote_identifier(col)
            expressions.append(
                f"CASE WHEN typeof({quoted}) IN ('text','blob') "
                f"AND length({quoted}) > {MAX_DB_CELL_CHARS} "
                f"THEN substr({quoted},1,{MAX_DB_CELL_CHARS}) "
                f"ELSE {quoted} END AS {quoted}"
            )
            flags.append(
                f"CASE WHEN typeof({quoted}) IN ('text','blob') "
                f"AND length({quoted}) > {MAX_DB_CELL_CHARS} "
                f'THEN 1 ELSE 0 END AS "__sseval_truncated_{idx}"'
            )
        order = (
            f" ORDER BY {quote_identifier('time_created')} DESC"
            if "time_created" in cols
            else ""
        )
        sql = (
            f"SELECT {', '.join(expressions + flags)} "
            f"FROM {quote_identifier(table)}{order} "
            f"LIMIT {MAX_DB_ROWS_PER_TABLE + 1}"
        )
        cur = con.execute(sql)
        out = []
        chars = 0
        for row_number, row in enumerate(cur, 1):
            if row_number > MAX_DB_ROWS_PER_TABLE:
                info["rowLimit"] = True
                info["truncated"] = True
                break
            if any(bool(row[len(cols) + idx]) for idx in range(len(cols))):
                info["cellLimit"] = True
                info["truncated"] = True
            record = {col: row[idx] for idx, col in enumerate(cols)}
            row_chars = sum(
                len(value)
                if isinstance(value, (str, bytes, bytearray))
                else 16
                for value in record.values()
                if value is not None
            )
            if chars + row_chars > MAX_DB_TABLE_CHARS:
                info["charLimit"] = True
                info["truncated"] = True
                break
            chars += row_chars
            out.append(record)
        if order:
            out.reverse()
        return out, info
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING could not read rows of {table}: {exc}")
        info["error"] = str(exc)
        info["truncated"] = True
        return [], info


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
    read_info = {}

    def read_table(name):
        if name not in tables:
            return []
        rows, info = fetch_rows(con, name)
        read_info[name] = info
        return rows

    # Pull the core tables if present.
    message_rows = read_table("message")
    part_rows = read_table("part")
    session_rows = read_table("session")
    todo_rows = read_table("todo")
    sess_msg_rows = read_table("session_message")
    event_rows = read_table("event")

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
        "tableReads": read_info,
        "truncatedTables": sorted(
            name for name, info in read_info.items() if info.get("truncated")
        ),
        "tableReadErrors": {
            name: info["error"]
            for name, info in read_info.items()
            if info.get("error")
        },
    }
    return events, raw, stats


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def render_skeleton(events, raw, stats, status, tables, notes, truncated=False):
    """
    Build the skeleton.json object. Mirrors the reference episode skeleton keys
    (harness, events, totalToolCalls, truncated, preTruncationEventCount,
    statedPlanPresent) and ADDS the raw extracted rows + status so nothing is
    lost and downstream joins stay stable.

    `truncated` was previously hardcoded False, which made the export assert
    completeness it had not established: when the db was opened with
    immutable=1 the -wal tail was dropped and the file still said
    `"truncated": false`. A consumer cannot tell a short session from a
    truncated read unless this field is real.
    """
    stated_plan = stats.get("todoCount", 0) > 0 or any(
        e.get("kind") == "tool-call" and e.get("tool") == "todowrite" for e in events
    )
    return {
        "harness": "opencode",
        "status": status,
        "events": events,
        "totalToolCalls": stats.get("totalToolCalls", 0),
        "truncated": bool(truncated),
        "preTruncationEventCount": len(events),
        "statedPlanPresent": bool(stated_plan),
        "stats": stats,
        "tablesPresent": sorted(tables),
        "notes": notes,
        # Bounded raw rows preserve interpretation context without allowing an
        # agent-controlled database to make the export consume unbounded memory.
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
    """Read bounded tails of ``ss_build_logs/*.log``.

    Returns ``(logs, notes, truncated)``.
    """
    logs = []
    notes = []
    truncated = False
    log_dir = os.path.join(ocdata, "ss_build_logs")
    if not os.path.isdir(log_dir):
        return logs, notes, truncated
    try:
        names = sorted(os.listdir(log_dir))
    except OSError as exc:
        return logs, [f"could not list build logs: {exc}"], True
    log_names = [name for name in names if name.endswith(".log")]
    if len(log_names) > MAX_BUILD_LOG_FILES:
        truncated = True
        notes.append(
            f"build log scan capped at {MAX_BUILD_LOG_FILES} file(s)"
        )
    total_bytes = 0
    for name in log_names[-MAX_BUILD_LOG_FILES:]:
        path = os.path.join(log_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            remaining = MAX_BUILD_LOG_TOTAL_BYTES - total_bytes
            if remaining <= 0:
                truncated = True
                notes.append(
                    f"build log scan capped at {MAX_BUILD_LOG_TOTAL_BYTES} bytes"
                )
                break
            limit = min(MAX_BUILD_LOG_BYTES, remaining)
            with open(path, "rb") as fh:
                size = os.path.getsize(path)
                if size > limit:
                    fh.seek(size - limit)
                data = fh.read(limit)
            total_bytes += len(data)
            file_truncated = size > limit
            if file_truncated:
                truncated = True
                newline = data.find(b"\n")
                data = data[newline + 1:] if newline >= 0 else b""
                notes.append(
                    f"{name} truncated to newest {limit} bytes"
                )
            if b"\x00" in data:
                notes.append(f"{name} skipped: binary/NUL content")
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = data.decode("latin-1", "replace")
            if file_truncated:
                text = "[...bounded log tail...]\n" + text
            logs.append((name, text))
        except Exception as exc:  # noqa: BLE001
            log(f"WARNING could not read build log {path}: {exc}")
            notes.append(f"could not read build log {name}: {exc}")
            truncated = True
    return logs, notes, truncated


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


def persist_outputs_atomic(out_dir, skeleton, transcript):
    """Stage both trajectory artifacts before publishing either one."""
    stage_dir = None
    try:
        os.makedirs(out_dir, exist_ok=True)
        stage_dir = tempfile.mkdtemp(prefix=".trajectory-stage-", dir=out_dir)
        staged_skeleton = os.path.join(stage_dir, "skeleton.json")
        staged_transcript = os.path.join(stage_dir, "transcript.md")
        with open(staged_skeleton, "w", encoding="utf-8") as fh:
            json.dump(to_jsonable(skeleton), fh, indent=2)
            fh.write("\n")
        with open(staged_transcript, "w", encoding="utf-8") as fh:
            fh.write(transcript)
        os.replace(staged_skeleton, os.path.join(out_dir, "skeleton.json"))
        os.replace(staged_transcript, os.path.join(out_dir, "transcript.md"))
        return None
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    finally:
        if stage_dir:
            shutil.rmtree(stage_dir, ignore_errors=True)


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
    wal_tail_lost = False
    if db_path is not None:
        tmpdir = tempfile.mkdtemp(prefix="ss_traj_")
        try:
            tmp_db, sidecar_errors = copy_db(db_path, tmpdir)
            if tmp_db is None:
                status = "db-unreadable"
                notes.append(f"could not snapshot db: {db_path}")
            else:
                if sidecar_errors:
                    wal_tail_lost = True
                    notes.extend(sidecar_errors)
                con, wal_replayed = open_ro(tmp_db)
                if not wal_replayed and os.path.isfile(tmp_db + "-wal"):
                    # The sidecar was copied and then not read: the tail of the
                    # session is genuinely missing from this export.
                    wal_tail_lost = True
                    notes.append(
                        "read checkpointed pages only: the -wal sidecar was "
                        "snapshotted but could not be replayed, so the end of "
                        "the session is NOT in this export")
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
                            if stats.get("truncatedTables"):
                                notes.append(
                                    "bounded database extraction truncated table(s): "
                                    + ", ".join(stats["truncatedTables"])
                                )
                                if status == "exported":
                                    status = "exported-partial"
                            if stats.get("tableReadErrors") and not events:
                                status = "db-unreadable"
                                notes.append(
                                    "core trajectory table read failed: "
                                    + ", ".join(
                                        sorted(stats["tableReadErrors"])
                                    )
                                )
                            elif not events and stats.get("messageCount", 0) == 0:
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
    if os.path.isdir(ocdata):
        build_logs, log_notes, logs_truncated = read_build_logs(ocdata)
        notes.extend(log_notes)
    else:
        build_logs, logs_truncated = [], False
    if build_logs:
        notes.append(f"folded {len(build_logs)} ss_build_logs/*.log file(s) into transcript")
    if (wal_tail_lost or logs_truncated) and status == "exported":
        status = "exported-partial"

    # ---- write outputs ----
    skeleton = render_skeleton(events, raw, stats, status, tables, notes,
                               truncated=(
                                   wal_tail_lost
                                   or logs_truncated
                                   or bool(stats.get("truncatedTables"))
                               ))
    skeleton_path = os.path.join(out_dir, "skeleton.json")
    transcript_path = os.path.join(out_dir, "transcript.md")
    transcript = render_transcript(events, raw, stats, status, build_logs, notes)
    persistence_error = persist_outputs_atomic(
        out_dir, skeleton, transcript
    )
    if persistence_error:
        status = "write-failed"
        notes.append(f"trajectory persistence failed: {persistence_error}")
        log(f"ERROR writing trajectory artifacts: {persistence_error}")
    else:
        log(f"wrote {skeleton_path}")
        log(f"wrote {transcript_path}")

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

    # Missing/empty input remains a persisted diagnostic. Failure to persist the
    # diagnostic itself is different: callers must not consume stale artifacts.
    return 1 if persistence_error else 0


if __name__ == "__main__":
    raise SystemExit(main())
