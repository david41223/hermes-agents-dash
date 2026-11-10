#!/usr/bin/env python3
"""agents-dash: bridge Hermes delegation live-logs -> JSON for the dashboard.

Parses the delegation gateway's live dir — default
$HERMES_HOME/cache/delegation/live/deleg_*/ (manifest.json + task-N.log),
with HERMES_HOME defaulting to ~/.hermes — and writes agents-state.json
into the path given as argv[1] (default: agents-state.json next to this
script; which must be served over local HTTP so the dashboard can fetch
it). Loops until every task in every manifest is finished (status !=
running) and stays quiet after.

usage: agents-dash.py [out.json] [poll_secs] [forever|once] [--live-dir DIR]
  forever  keep serving after all tasks finish (dashboard UX)
  once     write a single snapshot and exit (the instant demo; also skips
           the age filter, since a fixture snapshot is the whole point)
  --live-dir DIR   read transcripts from DIR instead of the default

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
import json, os, re, sys, time, glob

def _take_opt(args, name):
    """Tiny flag parse: pull '--name value' out of args and return the value."""
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            val = args[i + 1]
            del args[i:i + 2]
            return val
    return None

_args = sys.argv[1:]
LIVE_OPT = _take_opt(_args, "--live-dir")
# never hardcode anyone's home: an explicit --live-dir wins, then $HERMES_HOME,
# then ~/.hermes
HERMES_HOME = os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes")
LIVE = os.path.expanduser(LIVE_OPT) if LIVE_OPT else os.path.join(HERMES_HOME, "cache", "delegation", "live")
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = _args[0] if len(_args) > 0 else os.path.join(HERE, "agents-state.json")
POLL = float(_args[1]) if len(_args) > 1 else 1.0
MODES = _args[2:]
FOREVER = "forever" in MODES  # keep serving after all tasks finish (dashboard UX)
ONCE = "once" in MODES        # single snapshot, then exit (instant demo)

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

def one_line(s, cap=TEXT_CAP):
    """Collapse a transcript blob to one capped preview line (events only)."""
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= cap else s[:cap].rstrip() + "…"

def short_name(goal: str, idx: int) -> str:
    """Card title = the real task, not the role word: strip the '<role> [..] task:'
    prefix and keep the first sentence, in full. The card wraps it; no clamping."""
    g = re.sub(r"^\s*(?:[\w/-]+\s+)*?task:\s*", "", goal.strip(), flags=re.I)
    g = re.split(r"(?<=[.!?])\s+", g, maxsplit=1)[0].strip()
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

def scan():
    runs = []
    logdir = os.path.join(os.path.dirname(os.path.abspath(OUT)), "logs")
    os.makedirs(logdir, exist_ok=True)
    now = time.time()
    for mf in sorted(glob.glob(os.path.join(LIVE, "deleg_*", "manifest.json"))):
        try:
            man = json.load(open(mf))
        except (OSError, json.JSONDecodeError):
            continue
        tasks = []
        for t in man.get("tasks", []):
            log = t.get("log", "")
            if log and not os.path.isabs(log):
                # the gateway writes absolute paths; a relative log is taken
                # against the manifest's dir so sample fixtures stay portable
                log = os.path.join(os.path.dirname(mf), log)
            info = parse_log(log)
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
                dst = os.path.join(logdir, f"{man.get('delegation_id','x')}-task{t.get('index',0)}.log")
                if (not os.path.exists(dst)
                        or os.path.getsize(log) != os.path.getsize(dst)
                        or os.path.getmtime(log) > os.path.getmtime(dst) + 0.5):
                    import shutil
                    shutil.copyfile(log, dst + ".tmp")
                    os.replace(dst + ".tmp", dst)
                log_url = f"logs/{os.path.basename(dst)}"
            except OSError:
                pass
            goal = t.get("goal", "")
            tasks.append({
                "id": t.get("index"),
                "label": label(goal, t.get("index", 0)),
                "name": short_name(goal, t.get("index", 0)),  # full first sentence; UI wraps
                "status": status,
                "tools": info["tools"], "results": info["results"], "fails": info["fails"],
                "age": age, "elapsed": elapsed, "log": log_url,
                "goal": goal,          # full text, no clamp
                "last": info["last"],  # full text, no clamp
                "events": info["events"],
                "buckets": info["buckets"],
                "bucket_s": BUCKET_S,
            })
        running = sum(1 for x in tasks if x["status"] == "running")
        # prune the board: keep a card only while it moves, or up to ~30 min after
        # it finished; a "running" card whose log is that old is from a dead session
        # (a `once` snapshot skips the filter so fixture demos age gracefully)
        fresh = tasks if ONCE else [x for x in tasks if x["age"] is not None and x["age"] < 1800]
        if not fresh:
            continue
        runs.append({"deleg": man.get("delegation_id", "?"), "started": man.get("started", ""),
                     "running": sum(1 for x in fresh if x["status"] == "running"),
                     "hidden": len(tasks) - len(fresh), "tasks": fresh})
    return runs

def write(state):
    d = os.path.dirname(OUT)
    if d:
        os.makedirs(d, exist_ok=True)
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
        if ONCE:
            break
        if not any_run:
            idle_ticks += 1
            if idle_ticks >= 60 and not FOREVER:  # keep serving ~60s after finish, unless forever
                break
        else:
            idle_ticks = 0
        time.sleep(POLL)

if __name__ == "__main__":
    main()
