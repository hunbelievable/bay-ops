"""Lifecycle for the GSPro session services: start, stop, restart, adopt.

Design rules, in order of how much they matter:

1. A service must never outlive its usefulness by dying with the supervisor.
   Children are spawned detached, with stdout redirected to a FILE rather than
   a pipe. A pipe would tie every collector's life to this process -- kill the
   supervisor and the collector's next print hits a broken pipe and takes it
   down. The one unrecoverable failure in this project is a collector dying
   mid-round, and the supervisor must not become a new way to cause it.

2. Never start a second copy of anything. Two collectors tailing one log share
   one collector_state row, fight over the byte offset, and corrupt raw_events.
   Start always re-scans the live process list first -- the state file is a
   record, not an authority.

3. The supervisor can be restarted freely. On startup it ADOPTS whatever is
   already running, including services someone started from the old bat file,
   and never restarts anything on its own.

4. No auto-restart, by decision: a crash-looping wire_collector deletes its
   pcap archive on every start.

Stopping is a tree kill (taskkill /T), because wire_collector owns dumpcap and
tshark children and bay-tv owns ffmpeg -- killing only the parent orphans them
holding their files. A hard kill is safe for the collectors themselves: each
writes its raw row and its byte offset in one transaction, so a kill either
commits both or neither, and the line is simply re-read next start.
"""
from __future__ import annotations

import json
import subprocess
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import health  # noqa: E402

PROJECT_DIR = health.PROJECT_DIR
LOG_DIR = PROJECT_DIR / "logs" / "services"
STATE_FILE = Path(__file__).resolve().parent / "state.json"

STOP_GRACE_S = 2.0      # polite taskkill first, then force
TAIL_BYTES = 64 * 1024  # how much of a log file the panel may read back


# --------------------------------------------------------------------------
# what each service is launched as
# --------------------------------------------------------------------------

# The script each service is launched as lives in health (SCRIPTS, EXTERNAL), which matches the
# running processes against the same paths: a service is its configured script, not any file of that name.
SCRIPTS = health.SCRIPTS
EXTERNAL = health.EXTERNAL

# Start order: capture first, so that if anything goes wrong while the rest is
# still coming up, the lossless layer is already running.
START_ORDER = [k for k in ("collector", "collector_beta", "round_files", "course", "streamer", "hud", "projector", "context",
                           "wire", "api", "api_v1", "scoreboard", "tv", "ipad", "floor", "cpu") if k in SCRIPTS]

# Stop order: reverse, so the collectors are the last thing standing.
STOP_ORDER = list(reversed(START_ORDER))


def now_iso():
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------
# state file -- a record of what we started, never the authority on what runs
# --------------------------------------------------------------------------

def read_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(state):
    try:
        STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except OSError:
        pass  # losing the record is survivable; it is rebuilt by adoption


def record(key, pid, log_name):
    state = read_state()
    state[key] = {"pid": pid, "started_at": now_iso(), "log": log_name, "managed": True}
    write_state(state)


def forget(key):
    state = read_state()
    state.pop(key, None)
    write_state(state)


def adopt(procs=None):
    """Reconcile the state file against what is actually running.

    Anything running that we have no record of is adopted as unmanaged -- it was
    started by the bat or by hand, is perfectly healthy, and the only difference
    is that we did not capture its output and cannot show its log.
    """
    procs = procs if procs is not None else health.scan_processes()
    state = read_state()
    out = {}
    for key in SCRIPTS:
        pids = health.pids_for(procs, health.SCRIPT_PATHS[key])
        if not pids:
            continue
        prev = state.get(key) or {}
        managed = prev.get("managed") and prev.get("pid") in pids
        out[key] = {
            "pid": prev["pid"] if managed else pids[0],
            "started_at": prev.get("started_at") if managed else None,
            "log": prev.get("log") if managed else None,
            "managed": bool(managed),
        }
    write_state(out)
    return out


# --------------------------------------------------------------------------
# logs
# --------------------------------------------------------------------------

def log_path(key):
    return LOG_DIR / ("%s.log" % key)


def rotate_log(key):
    """Keep one previous run. Rotating on start is the only safe moment: the
    child holds the handle for its whole life and Windows will not rename it.
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = log_path(key)
    if path.exists():
        prev = LOG_DIR / ("%s.1.log" % key)
        try:
            if prev.exists():
                prev.unlink()
            path.rename(prev)
        except OSError:
            pass  # a locked previous log is not worth refusing to start over
    return path


def tail(key, max_bytes=TAIL_BYTES):
    """Last few KB of a captured log, newest last. Empty for an adopted service,
    whose output went to its own console window and was never ours to keep."""
    path = log_path(key)
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()  # drop the partial first line
            data = f.read()
    except OSError:
        return {"lines": [], "bytes": 0, "exists": False}
    text = data.decode("utf-8", "replace")
    return {"lines": text.splitlines(), "bytes": size, "exists": True}


# --------------------------------------------------------------------------
# start / stop
# --------------------------------------------------------------------------

class ActionError(Exception):
    pass


def running_pids(key, procs=None):
    procs = procs if procs is not None else health.scan_processes()
    return health.pids_for(procs, health.SCRIPT_PATHS[key])


def start(key, procs=None):
    if key not in SCRIPTS:
        raise ActionError("Unknown service: %s" % key)

    # Rule 2: the live process list decides, not the state file.
    existing = running_pids(key, procs)
    if existing:
        raise ActionError("%s is already running (PID %s). Starting a second copy "
                          "would corrupt its data." % (key, ", ".join(map(str, existing))))

    script = PROJECT_DIR / SCRIPTS[key]
    if not script.exists():
        raise ActionError("Missing script: %s" % script)

    path = rotate_log(key)
    # -u: unbuffered, or a redirected child's output would sit in a 8 KB buffer
    # and the panel's log tail would lag minutes behind.
    cmd = [sys.executable, "-u", str(script)]
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    with path.open("ab") as f:
        f.write(("\n=== started %s ===\n" % now_iso()).encode())
        f.flush()
        proc = subprocess.Popen(
            cmd, cwd=str(script.resolve().parent if key in EXTERNAL else PROJECT_DIR),
            stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            creationflags=flags, close_fds=True,
        )

    # Record before the liveness wait, not after: a health snapshot taken inside
    # that window sees the new PID from the process scan but no state entry, and
    # labels a service you just started "adopted".
    record(key, proc.pid, path.name)

    # A script that dies immediately (bad path, import error) must not be
    # reported as started -- its log already holds the traceback.
    time.sleep(0.6)
    if proc.poll() is not None:
        forget(key)
        raise ActionError("%s exited immediately (code %s). See its log." % (key, proc.returncode))

    return proc.pid


def stop(key, procs=None):
    pids = running_pids(key, procs)
    if not pids:
        forget(key)
        raise ActionError("%s is not running." % key)

    for pid in pids:
        # /T: take the children too -- wire_collector owns dumpcap and tshark,
        # bay-tv owns ffmpeg, and orphaned children keep holding their files.
        # The polite form only lands on a service with a real console window
        # (one the bat started); our own hidden children always need the force
        # pass below, which is safe: collector.py writes the raw row and its
        # byte offset in ONE transaction, so a kill commits both or neither and
        # the line is re-read on the next start. No duplicate, no gap.
        subprocess.run(["taskkill", "/PID", str(pid), "/T"],
                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)

    deadline = time.time() + STOP_GRACE_S
    while time.time() < deadline:
        if not running_pids(key):
            forget(key)
            return {"stopped": pids, "forced": False}
        time.sleep(0.3)

    for pid in running_pids(key):
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    time.sleep(0.4)
    forget(key)
    return {"stopped": pids, "forced": True}


def restart(key):
    try:
        stop(key)
    except ActionError:
        pass  # not running is a fine state to start from
    time.sleep(0.5)
    return start(key)


_switching = threading.Lock()       # two clicks must not start one service twice


def switch(key, on):
    """Turn an optional feature on or off. The choice is kept for every later session; when a session is
    running the service starts or stops now. Returns what happened, in words."""
    cfg = health.sim_config
    if key not in cfg.FEATURES or key not in SCRIPTS:
        raise ActionError("There is no switch for %s." % key)
    label = health.FEATURE_TEXT[key][0]
    if on and not (PROJECT_DIR / SCRIPTS[key]).exists():
        raise ActionError("%s is not installed on this PC." % label)
    with _switching:
        cfg.set_switch(key, on)
        procs = health.scan_processes()
        running = bool(running_pids(key, procs))
        if not on:
            if running:
                stop(key, procs)
            return "%s is off%s." % (label, " and stopped" if running else "")
        if running:
            return "%s is on." % label
        if not cfg.enabled(key):
            return "%s is on, but the %s profile leaves it out." % (label, cfg.profile())
        if not any(running_pids(k, procs) for k in expected_keys() if k != key):
            return "%s is on. It starts with the session." % label
        try:
            start(key, procs)
        except ActionError as e:
            raise ActionError("%s is switched on, but it did not start: %s" % (label, e)) from None
        return "%s is on and running." % label


def plan():
    """What a session start would run, without running anything: for each expected service its
    key, the script it would start, the folder it would start it from, and whether the script
    exists. The check to run after touching the config or moving a repo: a wrong path here
    means no capture on league night."""
    out = []
    for key in expected_keys():
        script = PROJECT_DIR / SCRIPTS[key]
        out.append({"key": key, "script": str(script.resolve()), "exists": script.exists(),
                    "cwd": str(script.resolve().parent if key in EXTERNAL else PROJECT_DIR),
                    "external": key in EXTERNAL})
    return out


def expected_keys():
    """Everything that should run: [services] enabled and the panel's switches. Both log collectors run: each tails its own build's
    log, and which build is in play cannot be known before GSPro starts."""
    return [k for k in START_ORDER if health.sim_config.enabled(k)]


def start_session():
    """Bring the services in line with the session profile in use: stop any
    running service it leaves out (switching play -> recording frees the CPU at
    once), then start what it expects. Capture services are never stopped here:
    every profile runs play's, and this is the second guard."""
    cfg = health.sim_config
    profile = cfg.profile()
    results = []
    procs = health.scan_processes()
    for key in STOP_ORDER:
        if cfg.enabled(key) or key in cfg.CAPTURE_SERVICES or not running_pids(key, procs):
            continue
        try:
            stop(key)
            results.append({"key": key, "ok": True, "detail": "stopped (off in the %s profile)" % profile})
        except ActionError as e:
            results.append({"key": key, "ok": False, "detail": str(e)})
    procs = health.scan_processes()
    for key in expected_keys():
        try:
            pid = start(key, procs)
            results.append({"key": key, "ok": True, "detail": "started as PID %d" % pid})
        except ActionError as e:
            results.append({"key": key, "ok": False, "detail": str(e)})
        procs = health.scan_processes()  # re-scan: the guard must see what we just started
    return results


def stop_session():
    results = []
    for key in STOP_ORDER:
        try:
            stop(key)
            results.append({"key": key, "ok": True, "detail": "stopped"})
        except ActionError as e:
            results.append({"key": key, "ok": False, "detail": str(e)})
    return results


if __name__ == "__main__":
    # python manager.py --plan : what a session start would run, nothing started. Exit 1 if any
    # script is missing, or the siblings' ports or copied files disagree (suite_check.py): run it
    # after touching the config or moving a repo.
    if sys.argv[1:] == ["--plan"]:
        base = PROJECT_DIR.parent
        bad = 0
        for p in plan():
            ok = p["exists"]
            bad += not ok
            where = p["script"][len(str(base)) + 1:] if p["script"].startswith(str(base)) else p["script"]
            print("%s %-15s %s" % ("ok     " if ok else "MISSING", p["key"], where))
        # The siblings' ports and copied files must agree too (suite_check.py; reads configs only).
        import suite_check
        print()
        bad += suite_check.main(["--root", str(base)])
        raise SystemExit(1 if bad else 0)
    raise SystemExit("usage: python manager.py --plan")
