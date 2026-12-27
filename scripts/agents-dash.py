#!/usr/bin/env python3
"""agents-dash: bridge Hermes delegation live-logs -> JSON for the dashboard.

Parses ~/.hermes/cache/delegation/live/deleg_*/ (manifest.json + task-N.log)
and writes agents-state.json into the path given as argv[1] (which must
be served over local HTTP so the dashboard can fetch it). Loops until every
task in every manifest is finished (status != running) and stays quiet after.

Per task it emits full (untruncated) name/goal/last text, counters, the last
~40 parsed transcript events and 30s tool-call buckets for the modal chart.
Transcript timestamps have no date ("HH:MM:SS kind | content"); for bucketing
we only need relative time, so events get a monotone pseudo-epoch: seconds
since midnight, rolling forward a day whenever a timestamp goes backwards
(a transcript crossing midnight).

Bounded by design: last EVENT_CAP events, text previews capped, one fixed
window of BUCKETS bars. The goal/name/last fields are NOT capped — the card
and modal wrap them.
"""
import json, os, re, sys, time, glob, sqlite3, math
from urllib.parse import quote

LIVE = os.environ.get("HERMES_DELEGATION_LIVE", os.path.expanduser("~/.hermes/cache/delegation/live"))
DB_PATH = os.environ.get("HERMES_STATE_DB") or os.path.join(
    os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")), "state.db")
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.expanduser("~/Desktop/dgov.dev/preview/agents-state.json")
POLL = float(sys.argv[2]) if len(sys.argv) > 2 else 1.0
FOREVER = "forever" in sys.argv[3:]  # keep serving after all tasks finish (dashboard UX)

EVENT_CAP = 40      # events kept per task in the state file
TEXT_CAP = 400      # preview cap inside the events array only
BUCKET_S = 30       # chart bucket width (seconds)
BUCKETS = 20        # chart window: 20 * 30s = last 10 min

ROLE = [  # keyword -> short label; FIRST match wins, so order matters:
    # match the task's verb/object (what it does) before incidental nouns (what it touches)
    (("qa", "read-only", "review", "audit"), "reviewer"),
    (("test", "evaluate", "persona", "reader", "usability"), "tester"),
    (("copy", "rewrite", "prose", "voice", "writer"), "writer"),
    (("design", "layout", "css", "theme"), "designer"),
    (("code", "implement", "patch", "fix"), "coder"),
]

# 'HH:MM:SS kind | text' — 'assistant'/'think' pad to a shorter column, so the
# pipe can sit directly after the kind word with no space before it.
LINE_RE = re.compile(r"^(\d\d):(\d\d):(\d\d) ([a-z]+)\s*\| ?(.*)$")
TOOL_RE = re.compile(r"^->\s*([A-Za-z0-9_./-]+)\((.*)\)\s*$", re.S)
RESULT_RE = re.compile(r"^(\S+)\s+(ok|ERROR|error)\s+([\d.]+)s(?:\s|:|$)(.*)$", re.S)
STATUS_RE = re.compile(r"status=(\w+)")
SUMMARY_RE = re.compile(r"summary:\s*(.*)", re.S)
PLAN_PATTERNS = tuple(re.compile(pattern, re.I) for pattern in (
    r"\bplan\s*[:=]\s*(.+)",
    r"\bnext\s+steps?\s*[:=]\s*(.+)",
    r"\bnext\s*[:=]\s*(.+)",
    r"\bnext\s+steps?\s+is\s+(.+)",
    r"\bnext\s+(?:I\s+)?will\s+(.+)",
    r"\b(?:todo|to-do)\s*[:=]\s*(.+)",
))
TRANSCRIPT_PLAN_PATTERNS = tuple(re.compile(r"^\s*(?:" + pattern.pattern + r")", re.I | re.M)
                                 for pattern in PLAN_PATTERNS)

def plain_text(value):
    """Collapse whitespace without inventing or truncating transcript content."""
    return re.sub(r"\s+", " ", value or "").strip()

def explicit_plan(text, anywhere=False):
    """Return only a plan explicitly labelled in source text."""
    if not isinstance(text, str):
        return None
    patterns = PLAN_PATTERNS if anywhere else TRANSCRIPT_PLAN_PATTERNS
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            value = plain_text(match.group(1))
            if value:
                return value
    return None

def read_human_status(path, goal, info):
    """Build a truthful plain-language status from the transcript and goal."""
    current_action = ""
    progress = ""
    plan = None
    plan_source = None
    try:
        with open(path, "r", errors="replace") as handle:
            for raw in handle:
                match = LINE_RE.match(raw.rstrip("\n"))
                if not match:
                    continue
                _, _, _, kind, txt = match.groups()
                text = plain_text(txt)
                if kind == "tool":
                    tool = TOOL_RE.match(txt)
                    current_action = ("using " + tool.group(1)) if tool else "tool activity"
                elif kind == "result":
                    result = RESULT_RE.match(txt)
                    current_action = (result.group(1) + " result: " + result.group(2)) if result else "tool result"
                elif kind in ("assistant", "think", "final", "done", "finish", "summary") and text:
                    current_action = text
                    progress = text
                if kind not in ("tool", "result"):
                    candidate = explicit_plan(txt)
                    if candidate:
                        plan, plan_source = candidate, "transcript"
    except (OSError, TypeError):
        pass
    if not plan:
        plan = explicit_plan(goal, anywhere=True)
        if plan:
            plan_source = "goal"
    return {
        "current_action": current_action or plain_text(info.get("last")) or "no current action reported",
        "latest_progress": progress or "no progress stated yet",
        "plan": plan or "plan not stated yet",
        "plan_source": plan_source,
    }

def one_line(s, cap=TEXT_CAP):
    """Collapse a transcript blob to one capped preview line (events only)."""
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= cap else s[:cap].rstrip() + "…"

def full_name(goal: str, idx: int) -> str:
    """The complete task text after the optional role prefix; never sentence-clamped."""
    g = re.sub(r"^\s*(?:[\w/-]+\s+)*?task:\s*", "", (goal or "").strip(), flags=re.I)
    return g.strip() or "task-" + str(idx)

def short_name(goal: str, idx: int) -> str:
    """Backward-compatible first-sentence name; cards use the full title field."""
    g = re.split(r"(?<=[.!?])\s+", full_name(goal, idx), maxsplit=1)[0].strip()
    return g or "task-" + str(idx)

def label(goal: str, idx: int) -> str:
    """Score each role's keyword hits (word-boundary; /preview/ must not match 'review')."""
    g = goal.lower()
    best, best_n = None, 0
    for keys, name in ROLE:
        n = sum(1 for k in keys if re.search(r"\b" + re.escape(k) + r"\b", g))
        if n > best_n:
            best, best_n = name, n
    return best or "task-" + str(idx)

def parse_log(path):
    """Read one transcript; return counters, final status, event feed, chart buckets."""
    tools = results = fails = 0
    events = []  # {i,t,k,tool?,label,ok?,dur?,e(epoch)} oldest first
    final = None
    epoch_prev, day = None, 0
    try:
        f = open(path, "r", errors="replace")
    except OSError:
        return dict(tools=0, results=0, fails=0, final=None, last="",
                    events=[], buckets=[0] * BUCKETS)
    with f:
        for raw in f:
            m = LINE_RE.match(raw.rstrip("\n"))
            if not m:
                continue  # header block, blank lines
            hh, mm, ss, kind, txt = m.groups()
            sec = int(hh) * 3600 + int(mm) * 60 + int(ss)
            if epoch_prev is not None and sec < epoch_prev - 43200:
                day += 86400  # crossed midnight; keep epochs monotone
            epoch_prev = sec
            epoch = sec + day
            ev = {"i": len(events), "t": f"{hh}:{mm}:{ss}", "k": kind,
                  "label": "", "e": epoch}
            if kind == "tool":
                tm = TOOL_RE.match(txt)
                if tm:
                    ev["k"], ev["tool"], ev["label"] = "tool", tm.group(1), one_line(tm.group(2))
                else:
                    ev["label"] = one_line(txt)
                tools += 1
            elif kind == "result":
                rm = RESULT_RE.match(txt)
                if rm:
                    ev["k"], ev["tool"], ev["dur"] = "result", rm.group(1), float(rm.group(3))
                    ev["ok"] = rm.group(2) == "ok"
                    if not ev["ok"]:
                        fails += 1
                results += 1
            elif kind in ("assistant", "think"):
                ev["k"] = "say" if kind == "assistant" else "think"
                ev["label"] = one_line(txt)
            elif kind == "user":
                ev["label"] = one_line(txt, 240)  # the kickoff line (goal + context)
            elif kind == "final":
                # gateway writes 'final | status=failed …' when a child dies
                # (e.g. 429) without ever updating the manifest status
                sm = STATUS_RE.search(txt)
                if sm:
                    final = sm.group(1)
                gm = SUMMARY_RE.search(txt)
                ev["label"] = one_line(gm.group(1) if gm else txt)
                ev["k"] = "final"
            elif kind in ("done", "finish", "summary"):
                ev["label"] = one_line(txt)
            elif kind == "start":
                events.append(ev)  # thin marker; goal panel shows the text anyway
                continue
            if not ev["label"] and ev["k"] == "result":
                ev["label"] = "ok" if ev.get("ok") else "error"
            events.append(ev)

    # chart: tool calls per BUCKET_S window covering the last BUCKETS of them
    buckets = [0] * BUCKETS
    if events:
        end = events[-1]["e"]
        for ev in events:
            if ev["k"] != "tool":
                continue
            back = (end - ev["e"]) // BUCKET_S
            if 0 <= back < BUCKETS:
                buckets[BUCKETS - 1 - int(back)] += 1

    # 'last': readable one-liner for the card, from the newest say/think/tool/final event.
    # Not capped by us (the transcript writer caps long content itself).
    last = ""
    for ev in reversed(events):
        if ev["k"] in ("say", "think", "final") and ev["label"]:
            last = ev["label"]
            break
        if ev["k"] == "tool":
            last = "-> " + ev.get("tool", "") + "(" + ev["label"] + ")"
            break
    return dict(tools=tools, results=results, fails=fails, final=final,
                last=re.sub(r"\s+", " ", last).strip(),
                events=list(reversed(events[-EVENT_CAP:])), buckets=buckets)

# Only these database columns/JSON keys are ever copied towards the dashboard.
# In particular, do not add endpoint, route, owner, billing URL, or credential fields.
SESSION_COLUMNS = (
    "id", "model", "billing_provider", "cwd", "input_tokens", "output_tokens",
    "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
    "estimated_cost_usd", "actual_cost_usd", "api_call_count",
)
USAGE_COLUMNS = (
    "session_id", "model", "billing_provider", "api_call_count", "input_tokens",
    "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
    "estimated_cost_usd", "actual_cost_usd",
)
USAGE_SOURCES = {
    "api_calls": "api_call_count",
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_tokens": "cache_read_tokens",
    "cache_write_tokens": "cache_write_tokens",
    "reasoning_tokens": "reasoning_tokens",
    "estimated_cost_usd": "estimated_cost_usd",
    "actual_cost_usd": "actual_cost_usd",
}
USAGE_NUMBERS = tuple(USAGE_SOURCES)


def safe_text(value):
    """Return a non-empty string from a whitelisted scalar, or None."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def json_dict(raw):
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return int(value) if value.is_integer() else value


def usage_from_row(row):
    """Normalize numeric usage without retaining any other row data."""
    usage = {}
    for output, source in USAGE_SOURCES.items():
        value = row.get(source)
        if value is None:
            value = row.get(output)
        usage[output] = number(value)
    usage["total_tokens"] = (
        usage["input_tokens"] + usage["output_tokens"]
        if usage["input_tokens"] is not None and usage["output_tokens"] is not None else None
    )
    usage["cost_usd"] = (
        usage["actual_cost_usd"] if usage["actual_cost_usd"] is not None
        else usage["estimated_cost_usd"]
    )
    usage["cost_basis"] = (
        "actual" if usage["actual_cost_usd"] is not None
        else "estimated" if usage["estimated_cost_usd"] is not None else None
    )
    return usage


def merge_usage(rows):
    """Sum per-model rows, retaining nulls when a numeric field was not recorded."""
    rows = list(rows or [])
    if not rows:
        return usage_from_row({})
    merged = {}
    for key in USAGE_NUMBERS:
        values = [number(row.get(key)) for row in rows]
        present = [value for value in values if value is not None]
        merged[key] = sum(present) if present else None
    for key in ("estimated_cost_usd", "actual_cost_usd"):
        if merged[key] is not None:
            merged[key] = round(merged[key], 10)
    merged["total_tokens"] = (
        merged["input_tokens"] + merged["output_tokens"]
        if merged["input_tokens"] is not None and merged["output_tokens"] is not None else None
    )
    merged["cost_usd"] = (
        merged["actual_cost_usd"] if merged["actual_cost_usd"] is not None
        else merged["estimated_cost_usd"]
    )
    merged["cost_basis"] = (
        "actual" if merged["actual_cost_usd"] is not None
        else "estimated" if merged["estimated_cost_usd"] is not None else None
    )
    return merged


def empty_metadata():
    return {"delegations": {}, "records": [], "sessions": {}, "usage": {}}


def id_key(value):
    return value[7:] if value and value.startswith("deleg_") else value


def same_delegation(left, right):
    return bool(left and right and id_key(left) == id_key(right))


def unit_matches(unit, delegation):
    if not unit or not delegation:
        return False
    return same_delegation(unit, delegation) or id_key(unit).startswith(id_key(delegation) + "-")


def query_rows(con, sql, params=()):
    try:
        return con.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []


def select_safe(con, table, columns, where=None, values=()):
    """Select an allowlist, tolerating older databases with fewer columns."""
    try:
        info = con.execute("PRAGMA table_info(" + table + ")").fetchall()
    except sqlite3.Error:
        return []
    available = {row[1] for row in info}
    selected = [column for column in columns if column in available]
    if not selected or (where and where not in available):
        return []
    sql = "SELECT " + ",".join(selected) + " FROM " + table
    params = ()
    if where:
        if not values:
            return []
        sql += " WHERE " + where + " IN (" + ",".join("?" for _ in values) + ")"
        params = tuple(values)
    return [dict(zip(selected, row)) for row in query_rows(con, sql, params)]


def read_metadata(delegation_ids):
    """Read only the safe metadata needed by the current live manifests."""
    result = empty_metadata()
    ids = sorted({value for value in (safe_text(item) for item in delegation_ids) if value})
    if not ids or not DB_PATH or not os.path.exists(DB_PATH):
        return result
    con = None
    try:
        uri = "file:" + quote(os.path.abspath(DB_PATH), safe="/") + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=0.5)
        con.execute("PRAGMA query_only = ON")
    except (OSError, ValueError, sqlite3.Error):
        if con is not None:
            con.close()
        return result
    try:
        for row in select_safe(con, "async_delegations", ("delegation_id", "task_json"),
                               "delegation_id", ids):
            delegation_id = safe_text(row.get("delegation_id"))
            if not delegation_id:
                continue
            doc = json_dict(row.get("task_json"))
            goals = doc.get("goals") if isinstance(doc.get("goals"), list) else []
            indexes = doc.get("task_indexes") if isinstance(doc.get("task_indexes"), list) else []
            result["delegations"][delegation_id] = {
                "model": safe_text(doc.get("model")),
                "provider": safe_text(doc.get("provider")),
                "session_id": safe_text(doc.get("session_id")),
                "cwd": safe_text(doc.get("cwd")),
                "goal": safe_text(doc.get("goal")),
                "goals": [safe_text(goal) for goal in goals if safe_text(goal)],
                "task_indexes": [index for index in indexes if isinstance(index, int) and not isinstance(index, bool)],
            }

        # The durable record is useful for identity, but its endpoint/route blobs are
        # deliberately reduced to a small allowlist before they leave this function.
        for row in select_safe(con, "resumable_subagents", ("subagent_id", "record_json")):
            doc = json_dict(row.get("record_json"))
            record = {
                "subagent_id": safe_text(row.get("subagent_id")) or safe_text(doc.get("subagent_id")),
                "delegation_id": safe_text(doc.get("delegation_id")),
                "unit_id": safe_text(doc.get("unit_id")),
                "goal": safe_text(doc.get("goal")),
                "model": safe_text(doc.get("model")),
                "provider": safe_text(doc.get("provider")),
                "session_id": safe_text(doc.get("session_id")),
                "cwd": safe_text(doc.get("cwd")),
                "run_origin": safe_text(doc.get("run_origin")),
                "outcome": safe_text(doc.get("outcome")),
                "task_index": doc.get("task_index") if isinstance(doc.get("task_index"), int)
                              and not isinstance(doc.get("task_index"), bool) else None,
                "_goals": [safe_text(goal) for goal in doc.get("goals", []) if isinstance(goal, str)] if isinstance(doc.get("goals"), list) else [],
            }
            related = any(
                same_delegation(record["delegation_id"], live) or unit_matches(record["unit_id"], live)
                for live in ids
            )
            if related:
                result["records"].append(record)

        session_ids = {record["session_id"] for record in result["records"] if record["session_id"]}
        session_ids.update(item["session_id"] for item in result["delegations"].values() if item["session_id"])
        session_ids = sorted(session_ids)
        for row in select_safe(con, "sessions", SESSION_COLUMNS, "id", session_ids):
            session_id = safe_text(row.get("id"))
            if session_id:
                result["sessions"][session_id] = {
                    "model": safe_text(row.get("model")),
                    "provider": safe_text(row.get("billing_provider")),
                    "cwd": safe_text(row.get("cwd")),
                    "usage": usage_from_row(row),
                }
        for row in select_safe(con, "session_model_usage", USAGE_COLUMNS, "session_id", session_ids):
            session_id = safe_text(row.get("session_id"))
            if session_id:
                result["usage"].setdefault(session_id, []).append({
                    "model": safe_text(row.get("model")),
                    "provider": safe_text(row.get("billing_provider")),
                    "usage": usage_from_row(row),
                })
    except (OSError, ValueError, TypeError, sqlite3.Error):
        # A metadata outage must never take down transcript polling.
        return empty_metadata()
    finally:
        con.close()
    return result


def matching_record(records, delegation_id, task, tasks):
    """Choose a durable child record, preferring explicit index and goal matches."""
    goal = task.get("goal") if isinstance(task.get("goal"), str) else ""
    goals = [item.get("goal") for item in tasks if isinstance(item, dict)]
    index = task.get("index")
    candidates = []
    for record in records:
        if record["delegation_id"] and not same_delegation(record["delegation_id"], delegation_id):
            continue
        if not same_delegation(record["delegation_id"], delegation_id) and not unit_matches(record["unit_id"], delegation_id):
            continue
        score = 0
        if record["task_index"] is not None:
            if record["task_index"] != index:
                continue
            score += 8
        if unit_matches(record["unit_id"], delegation_id):
            score += 1
            suffix = id_key(record["unit_id"])[len(id_key(delegation_id)) + 1:]
            if suffix in (str(index), "task-" + str(index)):
                score += 4
        record_goals = record["_goals"]
        if record["goal"]:
            if record["goal"] == goal:
                score += 16
            elif not goal and (record["goal"] in goals or record["goal"] in record_goals):
                score += 4
            else:
                continue
        if not record["goal"] and len(tasks) > 1 and record["task_index"] is None \
                and record["unit_id"] not in (delegation_id + "-" + str(index),
                                               "deleg_" + id_key(delegation_id) + "-" + str(index)):
            continue
        candidates.append((score, record))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
        return None  # ambiguous fan-out: never attach the wrong child's identity
    return candidates[0][1]


def task_metadata(man, task, delegation, records, metadata):
    """Build the public, null-friendly metadata object for one manifest task."""
    delegation_id = safe_text(man.get("delegation_id"))
    record = matching_record(records, delegation_id, task, man.get("tasks", []))
    session_id = (
        (record or {}).get("session_id") or delegation.get("session_id")
        or safe_text(task.get("session_id")) or safe_text(man.get("session_id"))
    )
    session = metadata["sessions"].get(session_id, {})
    usage_rows = metadata["usage"].get(session_id, [])
    if usage_rows:
        usage = merge_usage([row["usage"] for row in usage_rows])
        usage_model = next((row["model"] for row in usage_rows if row["model"]), None)
        usage_provider = next((row["provider"] for row in usage_rows if row["provider"]), None)
    elif session:
        usage = session.get("usage") or usage_from_row({})
        usage_model = usage_provider = None
    else:
        usage = usage_from_row({})
        usage_model = usage_provider = None
    usage_source = "session_model_usage" if usage_rows else "sessions" if session else None
    model = next((value for value in (
        (record or {}).get("model"), delegation.get("model"), session.get("model"),
        usage_model, safe_text(task.get("model")), safe_text(man.get("model")),
    ) if value), None)
    provider = next((value for value in (
        (record or {}).get("provider"), delegation.get("provider"), usage_provider,
        session.get("provider"), safe_text(task.get("provider")), safe_text(man.get("provider")),
    ) if value), None)
    cwd = next((value for value in (
        (record or {}).get("cwd"), session.get("cwd"), delegation.get("cwd"),
        safe_text(task.get("cwd")), safe_text(man.get("cwd")),
    ) if value), None)
    return {
        "delegation_id": delegation_id,
        "usage_source": usage_source,
        "usage_model": usage_model,
        "usage_provider": usage_provider,
        "model": model,
        "provider": provider,
        "subagent_id": (record or {}).get("subagent_id"),
        "session_id": session_id,
        "cwd": cwd,
        "run_origin": (record or {}).get("run_origin"),
        "outcome": (record or {}).get("outcome"),
        "usage": usage,
        # Flat summaries are convenient for small consumers; usage keeps the detail.
        "tokens": usage.get("total_tokens"),
        "cost": usage.get("cost_usd"),
        "cost_basis": usage.get("cost_basis"),
    }


def scan():
    runs = []
    logdir = os.path.join(os.path.dirname(os.path.abspath(OUT)), "logs")
    os.makedirs(logdir, exist_ok=True)
    now = time.time()
    manifests = []
    for mf in sorted(glob.glob(os.path.join(LIVE, "deleg_*", "manifest.json"))):
        try:
            with open(mf, "r", errors="replace") as handle:
                man = json.load(handle)
            if isinstance(man, dict):
                manifests.append(man)
        except (OSError, json.JSONDecodeError):
            continue

    delegation_ids = [man.get("delegation_id") for man in manifests]
    try:
        metadata = read_metadata(delegation_ids)
    except Exception:
        # Metadata is additive; a broken optional DB must not stop live logs.
        metadata = empty_metadata()

    for man in manifests:
        delegation_id = safe_text(man.get("delegation_id")) or "?"
        manifest_tasks = man.get("tasks", [])
        if not isinstance(manifest_tasks, list):
            continue
        delegation = metadata["delegations"].get(delegation_id, {})
        records = [
            record for record in metadata["records"]
            if same_delegation(record["delegation_id"], delegation_id)
            or unit_matches(record["unit_id"], delegation_id)
        ]
        tasks = []
        for t in manifest_tasks:
            if not isinstance(t, dict):
                continue
            idx = t.get("index", 0)
            if idx is None:
                idx = 0
            log = t.get("log", "")
            if not isinstance(log, str):
                log = ""
            goal = t.get("goal", "")
            if not isinstance(goal, str):
                goal = ""
            info = parse_log(log)
            info["human"] = read_human_status(log, goal, info)
            status = t.get("status", "running")
            if info["final"] in ("failed", "completed"):
                status = info["final"]  # trust the transcript over a stale manifest
            age = None
            try:
                age = int(time.time() - os.path.getmtime(log))
            except OSError:
                pass
            elapsed = None  # manifest 'started' carries a full date, so we can do real math
            try:
                elapsed = max(0, int(now - time.mktime(time.strptime(man.get("started", ""), "%Y-%m-%d %H:%M:%S"))))
            except (ValueError, TypeError, OverflowError):
                pass
            # expose the raw transcript for the dashboard modal's raw-log fallback (copy, not symlink)
            log_url = None
            try:
                dst = os.path.join(logdir, f"{delegation_id}-task{idx}.log")
                if (not os.path.exists(dst)
                        or os.path.getsize(log) != os.path.getsize(dst)
                        or os.path.getmtime(log) > os.path.getmtime(dst) + 0.5):
                    import shutil
                    shutil.copyfile(log, dst + ".tmp")
                    os.replace(dst + ".tmp", dst)
                log_url = f"logs/{os.path.basename(dst)}"
            except OSError:
                pass
            meta = task_metadata(man, t, delegation, records, metadata)
            tasks.append({
                "id": t.get("index"),
                "label": label(goal, idx),
                "title": full_name(goal, idx),  # complete task text; UI never clamps it
                "name": short_name(goal, idx),  # backward-compatible first-sentence name
                "status": status,
                "tools": info["tools"], "results": info["results"], "fails": info["fails"],
                "age": age, "elapsed": elapsed, "log": log_url,
                "goal": goal,          # full text, no clamp
                "last": info["last"],  # full text, no clamp
                "events": info["events"],
                "human": info["human"],
                "buckets": info["buckets"],
                "bucket_s": BUCKET_S,
                **meta,
            })
        # prune the board: keep a card only while it moves, or up to ~30 min after
        # it finished; a "running" card whose log is that old is from a dead session
        fresh = [x for x in tasks if x["age"] is not None and x["age"] < 1800]
        if not fresh:
            continue
        runs.append({"deleg": delegation_id, "started": man.get("started", ""),
                     "running": sum(1 for x in fresh if x["status"] == "running"),
                     "hidden": len(tasks) - len(fresh), "tasks": fresh})
    return runs

def write(state):
    os.makedirs(os.path.dirname(os.path.abspath(OUT)), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, OUT)

def main():
    idle_ticks = 0
    while True:
        runs = scan()
        any_run = any(r["running"] for r in runs)
        write({"updated": int(time.time()), "running": any_run, "units": runs})
        if not any_run:
            idle_ticks += 1
            if idle_ticks >= 60 and not FOREVER:  # keep serving ~60s after finish, unless forever
                break
        else:
            idle_ticks = 0
        time.sleep(POLL)

if __name__ == "__main__":
    main()
