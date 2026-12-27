# Hermes Agent Dashboard — AI Instructions

This folder contains a self-contained live dashboard for Hermes subagent progress.

## Start with systemd

```sh
systemctl --user daemon-reload
systemctl --user restart agents-dash agents-dash-http
```

Open `http://127.0.0.1:8777/dashboard.html`.

## Start manually

Use two terminals.

Terminal 1 — bridge:

```sh
cd ~/Desktop/hermes-agents-dash
python3 scripts/agents-dash.py dashboard/agents-state.json 1 forever
```

Terminal 2 — static server:

```sh
cd ~/Desktop/hermes-agents-dash
python3 -m http.server 8777 --directory dashboard --bind 127.0.0.1
```

Open `http://127.0.0.1:8777/dashboard.html`.

## Files

- `scripts/agents-dash.py` — reads Hermes delegation transcripts and writes dashboard state.
- `dashboard/dashboard.html` — the dashboard UI and all JavaScript.
- `dashboard/assets/` — local fonts and hero artwork. Keep these with the HTML.
- `dashboard/agents-state.json` — generated state; safe to regenerate.
- `dashboard/logs/` — generated raw-log mirrors used by the modal.
- `systemd/` — user-service templates.
- `README.md` — project overview and limitations.

## Data and security

- The bridge reads `~/.hermes/cache/delegation/live/` by default. `$HERMES_DELEGATION_LIVE` can override that directory.
- Optional session metadata comes from `$HERMES_HOME/state.db`, defaulting to `~/.hermes/state.db`.
- The HTTP server has no authentication. Keep it on `127.0.0.1` and do not expose port 8777 publicly.
- Raw logs can contain task text and file paths. Treat them as private local data.

## Verification

```sh
python3 -m py_compile scripts/agents-dash.py
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8777/dashboard.html
curl -s http://127.0.0.1:8777/agents-state.json | python3 -m json.tool >/dev/null
systemctl --user is-active agents-dash agents-dash-http
```

## Troubleshooting

- Check `systemctl --user status agents-dash agents-dash-http`.
- Check `journalctl --user -u agents-dash -u agents-dash-http -n 50 --no-pager`.
- Do not start a second server on port 8777 while the existing unit is running.
- After editing the bridge or HTML, restart the relevant unit and recheck the served files.

## Rules for AI edits

- Read `README.md` and this file first.
- Keep `dashboard.html` and `dashboard/assets/` together.
- Preserve the dashboard functions and dxvidak/dgov attribution unless the owner asks to change them.
- Do not commit, push, stash, or expose the dashboard without explicit owner approval.
- Verify any change with the commands above and a browser smoke test.
