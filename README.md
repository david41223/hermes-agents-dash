# hermes-agents-dash

a live progress dashboard for the subagents that the [hermes agent](https://github.com/NousResearch/hermes-agent) cli delegates through its gateway: one dark, self-refreshing page, a card per agent, and a click-through modal with what it is doing right now.

zero dependencies. python3 stdlib and vanilla html. no build step, no npm, nothing to install.

## why

when hermes fans work out to subagents, the only feedback in the terminal is a spinner and a wall of ids. you end up guessing who is stuck, who is done, and who has been silently failing for ten minutes.

the delegation gateway already writes a full transcript per task to disk. this reads those transcripts and puts them on one page: tool-call and error counters, the latest thought, an activity timeline, and a cadence chart of tool calls over the last ten minutes. watching them actually work beats guessing.

## how it works

data flows one way, in three hops:

```
gateway transcripts  ->  python bridge  ->  static html polling json
(~/.hermes/cache/...)    (agents-dash.py)   (dashboard.html, every 1.5s)
```

- the gateway appends transcripts to `$HERMES_HOME/cache/delegation/live/deleg_*/` — a `manifest.json` plus `task-N.log` files with `HH:MM:SS kind | content` lines.
- `scripts/agents-dash.py` parses them into `dashboard/agents-state.json` and copies each raw transcript into `dashboard/logs/` (for the modal's raw-log view).
- `dashboard/dashboard.html` polls that json and repaints. the page never touches your files directly; if the bridge dies, you see a "bridge offline" light.

## quickstart

two terminals, from the repo root at `~/Desktop/hermes-agents-dash`. this assumes hermes is delegating something right now:

```sh
# terminal 1: the bridge (poll every 1s, keep serving after the last agent finishes)
python3 scripts/agents-dash.py dashboard/agents-state.json 1 forever

# terminal 2: serve the dashboard, loopback only
python3 -m http.server 8777 --directory dashboard --bind 127.0.0.1
```

then open `http://127.0.0.1:8777/dashboard.html`.

args: `argv[1]` = where to write the state json (the repo quickstart uses `dashboard/agents-state.json`), `argv[2]` = poll seconds. mode words: `forever` keeps serving after everything finishes, `once` writes a single snapshot and exits. `--live-dir DIR` reads transcripts from DIR; `$HERMES_HOME` moves the `~/.hermes` default. the bridge writes nothing outside the state file, its `logs/` copy dir, and reading transcripts.

## see it work immediately

there is a synthetic fixture in `samples/live/` — one finished run ("add retry with backoff to the http client") that includes a tool error mid-run — so you can see the whole thing without running hermes at all:

```sh
python3 scripts/agents-dash.py dashboard/agents-state.json 1 once --live-dir samples/live
cd dashboard && python3 -m http.server 8777 --bind 127.0.0.1
```

open `http://127.0.0.1:8777/dashboard.html` and click the card. you get the full task text, a "right now" panel, the timeline with the failed `cargo test` highlighted red, and the cadence chart. `once` exits after one snapshot; the page keeps serving the file. the elapsed counter counts from the fixture's own date, so on a fresh clone it will look enormous — that is the timestamp thing from the limits section, not a bug.

## running it 24/7 with systemd

`systemd/` has two `--user` unit templates: `TEMPLATE-agents-dash.service` (the bridge, `forever` mode) and `TEMPLATE-agents-dash-http.service` (the static server, bound to `127.0.0.1:8777`).

```sh
mkdir -p ~/.config/systemd/user
for t in agents-dash agents-dash-http; do
  sed "s/__USER__/$USER/" systemd/TEMPLATE-$t.service > ~/.config/systemd/user/$t.service
done
systemctl --user daemon-reload
systemctl --user enable --now agents-dash.service agents-dash-http.service
```

why user units: the bridge reads *your* `~/.hermes` transcripts, so it should run as you, without root. a system unit under `/etc/systemd/system` would run as root and read root's (nonexistent) transcripts.

one gotcha: user units die when your last login session ends. keep them running over logout with lingering:

```sh
loginctl enable-linger $USER
```

the templates assume the repo lives at `~/Desktop/hermes-agents-dash`. adjust the `ExecStart` / `WorkingDirectory` paths if yours does not.

## limits

all of these are true, on purpose or by nature. read them before depending on this.

- **local files only.** the bridge reads the hermes transcript dir on the machine it runs on. there is no agent, no shipping, nothing across machines. if hermes runs somewhere else, this does not see it. (rsync or mount the live dir and point `--live-dir` at it if you must.)
- **no auth, none.** the server is `python -m http.server`: no auth, no tls, and the state file plus the copied transcripts contain your raw task text and file paths. every example here binds `127.0.0.1`. do not expose `8777` publicly without something in front of it (Cloudflare Access or similar). treat anything you do expose as leaking.
- **timestamps are best-effort.** transcript lines carry `HH:MM:SS` with no date. the bridge builds a monotone pseudo-clock for the chart and rolls a day when time goes backwards, but `elapsed` depends on the manifest's `started` field and is only as good as that field is.
- **cards age out.** a card disappears about 30 minutes after its log stops moving. deliberate: dead sessions should not haunt the board. a `once` snapshot skips the filter so the fixture demo works whenever you clone.
- **coupled to the log format.** the parser expects the gateway's current `kind | content` layout. if upstream hermes-agent changes it, parsing goes quiet or wrong until this catches up. the fix is a few regexes.
- **the role tag is guessing.** reviewer/coder/writer comes from keywords in the goal text. decoration, not truth.
- **single browser, single machine, no history.** it is a polling status board, not a product. past runs leave the board once they age out; the transcripts stay on disk if you want them.

## layout

```
scripts/agents-dash.py       the bridge (stdlib only)
dashboard/dashboard.html     the page (vanilla html + js)
dashboard/assets/            local fonts and hero artwork used by the page
dashboard/agents-state.json  runtime state (generated; ignored by git)
dashboard/logs/              raw transcript mirrors (generated; ignored by git)
systemd/                     template --user units
samples/live/                one fixture delegation for the instant demo
```

## license

mit, see `LICENSE`.
