# bay-ops

Runs and watches the sim session: the health panel, service start/stop, the start-of-session
checklist, session profiles, the Chrome windows on the right screens, and the CPU logger. Every
other part of the system (bay-capture's collectors, projector and API, and the sibling
services bay-scoreboard, bay-tv, bay-remote, bay-floor) is a service this starts and judges.

Split out of bay-capture (`ops/`, `cpu_logger.py`, `dashboard/open_windows.py`) on
2026-11-18.

**Setting up:** with an AI agent, following [SETUP.md](../bay-capture/SETUP.md) in bay-capture.

## Run a session

```
start_managed.bat              # the play profile: the panel, then every enabled service, then the windows
start_managed.bat recording    # another profile from [services.profiles]
python manager.py --plan       # what a start would run, nothing started (exit 1 if a script is missing,
                               # or the apps' settings disagree)
python suite_check.py          # do the apps agree: every port, and every copied file
python supervisor.py --detach  # just the panel, on http://<this PC>:7481/
python cpu_logger.py --report <csv> --from 13:30 --to 15:45
python ops_config.py           # what settings are in effect
python -m unittest discover -s tests -t .
```

`bay-capture\ops\start_managed.bat` forwards here. Setup makes no desktop shortcut: for one, right-click
`start_managed.bat` and send it to the desktop.
Nothing leaves a window you can close by accident: the panel and every service are detached, with
output in `bay-capture\logs\services\<key>.log`.

## What it knows about the others

| | |
|---|---|
| **Services** | `manager.py` `SCRIPTS` (bay-capture's collectors, projector, API, wire, hud) and `[services.external.KEY]` in the config (a script in a sibling repo, started from its own folder) |
| **What each is for** | `health.py` `REGISTRY`: role, what is lost while it is down, what a restart costs |
| **How each is judged** | collectors by stored byte offset vs the log; projector by cursor vs newest row; round files and HUD by stored timestamps; wire by its socket; sibling services by their port and their own `/health`. Never by a quiet period alone. |
| **Settings** | bay-capture's config (ports, `paths.db`, GSPro's log folder, the launch monitor), read-only, overlaid by this repo's (which services run, profiles, browser windows, checklist, Chrome's path). See `ops_config.py`. |

## Features

The optional parts (TV picture, floor projection, tablet remote, lie slope and wind, club data, CPU log) have a
switch each in the health panel. A switch starts or stops the service at once while a session is running, and is
remembered for later sessions. It shows what the feature needs first, and an app that is not on the PC cannot be
switched on. The choice is kept in `local/switches.json` beside `config.toml` and wins over `[services] enabled`.

## Configure

`config.example.toml` has the documented defaults, `config.toml` (git-ignored) this machine's
(browser windows by monitor ID, the checklist). `[datacollect] dir` says where the bay-capture folder
is (default `..\bay-capture`; `GSPRO_DC_HOME` overrides). A new service: add it to the config,
`SCRIPTS` or `[services.external]`, and `REGISTRY`; then `python manager.py --plan`.

## Network

Listens on your home network, with no password: anything on that network can start and stop the session's services. Do not
forward the port or use guest or public Wi-Fi. Web pages outside the suite are refused
(`webguard.py`); see "Your home network only" in
[bay-capture](../bay-capture/README.md).

## Used by

Everything, as the thing that starts it. The dashboard's Ops tab (bay-scoreboard) reads the panel's
`/api/health` and posts start/stop to it; it accepts cross-origin requests only from the scoreboard's port
and its own.

## Licence

Copyright (C) 2026 hunbelievable.

Code: [GNU AGPL-3.0-or-later](LICENSE). Writing and measurements (this README and `docs/`): [CC BY-SA 4.0](LICENSE-DOCS).
Use it, change it, share it. Anything built from it must be released under the same terms, with its source,
including a modified copy that is run as a hosted service.

GSPro, Uneekor and SGT are trademarks of their respective owners. This project is
independent and not affiliated with or endorsed by any of them.
