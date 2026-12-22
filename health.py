"""Health model for the GSPro session services.

Phase 1 is read-only: it observes the processes start_session.ps1 launches and
answers "is data flowing?", not just "is the process up?". Nothing is
instrumented into the collectors -- every service already leaves a progress
signal in the DB or on disk, and this module reads those.

A process can be alive and capturing nothing (Uneekor launcher not reconnected
is the standard case), so a PID-only green light would be actively misleading.
Each service resolves to one of four states:

    flowing  -- its progress counter moved within PROGRESS_FRESH_S
    idle     -- nothing is moving upstream either; normal between shots
    stalled  -- upstream IS moving and this one is not; the only alarm state
    down     -- no process running

"Idle" and "stalled" are only separable against a master clock, so GSPro's own
log mtime decides whether anything should be happening at all.

Everything here is computed on demand, when the panel asks. Nothing polls in
the background -- the sim PC is CPU-bound and an unattended monitor should cost
nothing while nobody is looking at it.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import re
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))      # ops_config, cpu_logger
import ops_config  # noqa: E402
PROJECT_DIR = ops_config.DC_ROOT        # the bay-capture folder: services run from it, logs go in it

import cpu_logger  # noqa: E402  -- reuse its ctypes process enumeration (stdlib only)
import ops_config as sim_config  # noqa: E402  (bay-capture's settings overlaid by Ops's)

DB_PATH = sim_config.path("paths.db")
GSPRO_DIR = sim_config.path("paths.gspro_data")
RELEASE_LOG = GSPRO_DIR / "output_log.txt"
BETA_LOG = GSPRO_DIR / "Player.log"
CURRENT_ROUND = GSPRO_DIR / "currentRound.dat"
CPU_LOG_DIR = PROJECT_DIR / "logs" / "cpu"

API_PORT = sim_config.get("ports.api")
IPAD_PORT = sim_config.get("ports.ipad")
SCOREBOARD_PORT = sim_config.get("ports.scoreboard")
TV_PORT = sim_config.get("ports.tv")
FLOOR_PORT = sim_config.get("ports.floor")
API_V1_PORT = sim_config.get("services.external.api_v1.port", 7486)   # bay-api
LAUNCHER_NAME = sim_config.get("launch_monitor.name")
LAUNCHER_PROCESS = sim_config.get("launch_monitor.process").lower()

PROGRESS_FRESH_S = 20     # counter moved this recently -> flowing
GSPRO_ACTIVE_S = 90       # GSPro log written this recently -> a session is live
ROUND_FILE_STALE_S = 60   # currentRound.dat newer than our snapshot by this -> a miss
COLLECTOR_BACKLOG = 4096  # bytes behind the log before "behind" means anything
PROJECTOR_BACKLOG = 200   # raw rows behind before it counts as a real backlog

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
AF_INET = 2
TCP_TABLE_OWNER_PID_LISTENER = 3
TCP_TABLE_OWNER_PID_ALL = 5
MIB_TCP_STATE_ESTAB = 5
WIRE_PORT = sim_config.get("ports.open_connect")  # GSPconnect's Open Connect port on the loopback
# GSPro's Streamer API (4.2.2 and later), on the loopback. The game fixes the port; a bay-capture from before the
# streamer collector has no setting for it, and the panel must still come up beside one.
STREAMER_PORT = sim_config.get("ports.streamer", 8095)


# --------------------------------------------------------------------------
# service registry -- single source of truth, shared with the phase 2 controls
# --------------------------------------------------------------------------

@dataclass
class Service:
    key: str
    label: str
    script: str          # the script's file name; what is matched is its configured path (SCRIPT_PATHS)
    role: str            # what it does, in one sentence a stranger can act on
    loss: str            # what is lost for good while it is down
    critical: bool       # down == unrecoverable data loss
    restart_cost: str    # plain-English consequence, used by the phase 2 confirm


REGISTRY = [
    Service("collector", "Log collector (before GSPro 4)", "collector.py",
            "Copies every line a GSPro older than version 4 writes to output_log.txt into the database. With GSPro 4 it only stands by.",
            "Nothing is lost while GSPro keeps running -- it re-reads the log from its stored position when it starts again. But if GSPro is relaunched while it is down, the log is overwritten and everything not yet captured is gone for good.",
            True,
            "Safe. It resumes from its stored byte offset, so nothing already in the log is missed."),
    Service("collector_beta", "Log collector (GSPro 4)", "collector_beta.py",
            "Copies every line GSPro 4 writes to Player.log into the database.",
            "Nothing is lost while GSPro keeps running -- it resumes from its stored position. If GSPro is relaunched while it is down, the log is overwritten and everything not yet captured is gone.",
            True,
            "Safe. It resumes from its stored byte offset, so nothing already in the log is missed."),
    Service("round_files", "Round file collector", "round_file_collector.py",
            "Snapshots GSPro's currentRound.dat and Settings.vgs each time GSPro rewrites them.",
            "Snapshots missed while it is down. currentRound.dat holds the whole round, so the next snapshot usually recovers the earlier shots -- unless the round ends or a new one starts while it is down.",
            True,
            "Safe. It re-reads the current files as soon as it starts."),
    Service("course", "Course file collector", "course_collector.py",
            "Keeps each course's small data files (.GKD, par and handicap tables) as they are, once per distinct content, so a round is always read against the course it was played on.",
            "A course update that lands while it is down: the file is overwritten and the old version is gone. Rounds already stored are unaffected.",
            False,
            "Safe. It rescans the Courses folder as soon as it starts and stores anything it has not seen."),
    Service("streamer", "Streamer collector", "streamer_collector.py",
            "Keeps every message of GSPro's own Streamer API, which 4.2.2 introduced and 4.2.4 added wind to. Earlier builds have none, so this only stands by.",
            "Every message sent while it is down: GSPro keeps no history of them.",
            False,
            "Safe. It reconnects as soon as it starts; messages sent meanwhile are not repeated."),
    Service("hud", "HUD collector", "hud_collector.py",
            "Saves the ball-lie slope and wind strips off the GSPro screen whenever they change.",
            "The lie slope and wind for shots hit while it is down. Nothing else records them.",
            True,
            "Safe. It grabs the current strips as soon as it starts."),
    Service("projector", "Projector", "projector.py",
            "Turns the captured raw lines into rounds, shots and scores for the dashboard.",
            "Nothing permanently -- it catches up from the raw events when it comes back.",
            False,
            "Safe. Projections are rebuilt from raw events; it resumes from its cursor."),
    Service("wire", "Wire collector (club data)", "wire_collector.py",
            "Listens to the launch-monitor link for club speed and path, and GSPro's pre-shot club and lie.",
            "Club data for shots hit while it is down; the log still records the shots themselves.",
            False,
            "Deletes this session's wire_capture.pcapng archive and starts a new one."),
    Service("context", "Context (bay-rules)", "context_service.py",
            "Works out scorecards, skins, statistics, pace of play, the turn in play and the event log from what the projector wrote. A separate repo and process.",
            "Nothing permanently -- it catches up from the projected tables when it comes back, and the event log keeps its numbers.",
            False,
            "Safe. It recomputes whatever changed while it was down."),
    Service("api", "Dashboard API", "api.py",
            "Serves the data the dashboard pages read (/api/*): rounds, shots, scores, live turn.",
            "Nothing -- the displays go blank but no data is lost.",
            False,
            "Safe. Viewers reconnect on their own; the TV stream restarts."),
    Service("api_v1", "Read-only API (bay-api)", "api_server.py",
            "Serves /v1 (rounds, shots, scorecards, statistics, the turn in play) and the live event stream to other apps. Read-only, loopback by default. A separate repo and process.",
            "Nothing -- other apps lose their feed until it is back. No data is lost.",
            False,
            "Safe. Event listeners reconnect and resume from the last event they saw."),
    Service("scoreboard", "Dashboard pages (bay-scoreboard)", "scoreboard_server.py",
            "Serves the Scoreboard, Shot List, History, TV tab, Ops tab and Verify pages to every device. A separate repo and process.",
            "Nothing -- every display loses its page until it is back (their data and the TV picture are other services).",
            False,
            "Safe. Pages reload on their own or with a refresh; they poll, so no data is lost."),
    Service("tv", "TV picture (bay-tv)", "tv_server.py",
            "Serves GSPro's screen to the TV tab, encoded on the GPU. A separate repo and process.",
            "Nothing -- the TV tab loses its picture. It encodes only while a viewer is connected.",
            False,
            "Safe. The TV tab reconnects on its own within a few seconds."),
    Service("ipad", "iPad remote (bay-remote)", "ipad_server.py",
            "Serves the iPad page and turns its button presses into keystrokes and clicks in GSPro. A separate repo and process.",
            "Nothing. It is independent of every capture process.",
            False,
            "Safe. Reload the iPad page afterwards."),
    Service("floor", "Floor projection (bay-floor)", "floor_server.py",
            "Serves the floor projection page and what the iPad's FLOOR tab picked. The page draws the lie and wind from the api's /api/live. A separate repo and process.",
            "Nothing -- the projection goes blank if the page is closed.",
            False,
            "Safe. The floor page reloads itself after a few failed polls; reload it if it does not."),
    Service("cpu", "CPU logger", "cpu_logger.py",
            "Records which processes are using the CPU, every 5 seconds.",
            "The CPU record for the time it was down, used to diagnose freezes.",
            False,
            "Safe. It starts a new log file."),
]

BY_KEY = {s.key: s for s in REGISTRY}

# The optional features the panel has switches for: a name, what it gives, and what it needs before it can work.
FEATURE_TEXT = {
    "tv": ("TV picture", "GSPro's screen on the dashboard's TV page.",
           "ffmpeg, and a graphics card that can encode video."),
    "floor": ("Floor projection", "The golfer, the last shot, wind and aids drawn on the floor.",
              "A projector over the hitting mat."),
    "ipad": ("Tablet remote", "Control GSPro from a tablet.",
             "The tablet remote's Python packages."),
    "hud": ("Lie slope and wind", "Reads the ball's slope and the wind off GSPro's screen.",
            "A GSPro screen size it has been measured for."),
    "wire": ("Club data", "Club speed and path from the launch monitor's link to GSPro.",
             "Wireshark and Npcap."),
    "cpu": ("CPU log", "Records what is using the PC's processor, to explain a freeze or stutter.", ""),
}


def features():
    """Each optional feature with its switch: on in a play session or not, and whether its app is on this PC."""
    play = sim_config.play_services()
    return [{"key": k, "label": FEATURE_TEXT[k][0], "gives": FEATURE_TEXT[k][1], "needs": FEATURE_TEXT[k][2],
             "on": k in play, "installed": k in SCRIPT_PATHS and Path(SCRIPT_PATHS[k]).exists()}
            for k in sim_config.FEATURES]

# What each service is launched as: a path from the bay-capture folder. manager.py starts exactly these,
# and a process is a service only if it runs this file (SCRIPT_PATHS), not merely one of the same name.
SCRIPTS = {
    "collector":      "mcp/collector.py",
    "collector_beta": "mcp/collector_beta.py",
    "round_files":    "mcp/round_file_collector.py",
    "course":         "mcp/course_collector.py",
    "streamer":       "mcp/streamer_collector.py",
    "projector":      "mcp/projector.py",
    "wire":           "mcp/wire_collector.py",
    "hud":            "mcp/hud_collector.py",
    "api":            "dashboard/api.py",
}

# The CPU logger is this repo's own script; the others are bay-capture's (paths from its folder).
SCRIPTS["cpu"] = os.path.relpath(Path(__file__).resolve().parent / "cpu_logger.py", PROJECT_DIR)

# Services that live in their own repo ([services.external.KEY] script = "../Repo/x.py"):
# started like any other, but from the script's own folder, so its config and imports
# resolve there.
EXTERNAL = {k: v["script"] for k, v in sim_config.get("services.external", {}).items()}
SCRIPTS.update(EXTERNAL)

SCRIPT_PATHS = {k: (PROJECT_DIR / v).resolve() for k, v in SCRIPTS.items()}


# --------------------------------------------------------------------------
# process discovery
# --------------------------------------------------------------------------

def scan_processes():
    """[(pid, image_name, command_line)] for every process we are allowed to open.

    Command lines are only read for python processes -- that is all we match on,
    and reading the PEB of every process on the box is wasted work.
    """
    out = []
    for pid in cpu_logger.list_pids():
        h = cpu_logger.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            continue
        try:
            name = cpu_logger.image_name(h) or ""
            cmd = ""
            if name.lower() in ("python.exe", "pythonw.exe"):
                cmd = cpu_logger.command_line(h) or ""
            out.append((pid, name, cmd))
        finally:
            cpu_logger.kernel32.CloseHandle(h)
    return out


_TOKEN = re.compile(r'"([^"]*)"|(\S+)')
_OPTS_WITH_VALUE = ("-X", "-W")     # python options whose value is the next token


def _script_and_args(cmd):
    """(script, [its arguments]) for a python command line, or (None, []) when it runs no script
    file (-m module, -c code, the REPL)."""
    tokens = [a if a else b for a, b in _TOKEN.findall(cmd)]
    i = 1                                                   # tokens[0] is the interpreter
    while i < len(tokens) and tokens[i].startswith("-"):
        if tokens[i] in ("-m", "-c", "-"):
            return None, []
        i += 2 if tokens[i] in _OPTS_WITH_VALUE else 1
    if i >= len(tokens):
        return None, []
    return tokens[i], tokens[i + 1:]


def _norm(path):
    return os.path.normcase(os.path.normpath(str(path)))


def _runs_script(cmd, script):
    """True if this command line runs the service's own script the way Ops starts it.

    `script` is the service's configured path. A copy of the file elsewhere (a test folder, a
    worktree) is not the service, and nor is the real file run with arguments (projector.py
    --replay, --once): a service is started bare, so arguments mean a one-off job. A relative script
    path is read from the folders services start in (bay-capture's, or the script's own). A bare file
    name (no folder) matches that file anywhere, still without arguments.
    """
    found, args = _script_and_args(cmd.replace("/", "\\"))
    if found is None or args:
        return False
    target = Path(script)
    if os.path.basename(found).lower() != target.name.lower():
        return False                                        # the cheap test first: most never get here
    if not target.parent.parts:
        return True
    seen = Path(found)
    cands = [seen] if seen.is_absolute() else [PROJECT_DIR / seen, target.parent / seen]
    for cand in cands:
        if _norm(cand) == _norm(target):
            return True
        try:
            if os.path.samefile(cand, target):              # short 8.3 names, links
                return True
        except OSError:
            pass
    return False


class _ProcessEntry(ctypes.Structure):
    """PROCESSENTRY32W, for each process's parent."""
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
                ("th32ProcessID", wt.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", wt.LONG),
                ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]


def parent_pids():
    """{pid: parent pid} for every process, or {} if Windows will not say."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)      # our own handle: argtypes stay local
    k.CreateToolhelp32Snapshot.restype = wt.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    for fn in (k.Process32FirstW, k.Process32NextW):
        fn.argtypes = [wt.HANDLE, ctypes.POINTER(_ProcessEntry)]
    k.CloseHandle.argtypes = [wt.HANDLE]
    snap = k.CreateToolhelp32Snapshot(0x00000002, 0)         # TH32CS_SNAPPROCESS
    if snap in (None, wt.HANDLE(-1).value):
        return {}
    out = {}
    try:
        entry = _ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        more = k.Process32FirstW(snap, ctypes.byref(entry))
        while more:
            out[entry.th32ProcessID] = entry.th32ParentProcessID
            more = k.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k.CloseHandle(snap)
    return out


def pids_for(procs, script):
    """The PIDs running a service's script (its path, see _runs_script), one per running copy. A
    virtual environment's python.exe
    starts the real interpreter as its child with the same command line: that pair is one
    copy, listed by the parent (stopping it takes the child too)."""
    pids = [pid for pid, _name, cmd in procs if cmd and _runs_script(cmd, script)]
    if len(pids) < 2:
        return pids
    parents = parent_pids()
    return [pid for pid in pids if parents.get(pid) not in pids]


def gspro_running(procs):
    return any(name.lower() == "gspro.exe" for _pid, name, _cmd in procs)


# --------------------------------------------------------------------------
# cheap probes
# --------------------------------------------------------------------------

_conn = None


def db():
    """One long-lived read connection. Never writes; waits rather than failing
    when the collectors have the DB busy."""
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(DB_PATH, timeout=5, check_same_thread=False)
        _conn.execute("PRAGMA busy_timeout=5000;")
    return _conn


def q1(sql, params=()):
    """First column of the first row, or None if the query cannot be answered."""
    try:
        row = db().execute(sql, params).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def qrow(sql, params=()):
    try:
        return db().execute(sql, params).fetchone()
    except sqlite3.Error:
        return None


def iso_age(stamp):
    """Seconds since an ISO timestamp written by the collectors, or None.

    Absolute, unlike the panel-relative progress tracker: it still means
    something for a panel that was opened ten seconds ago.
    """
    if not stamp:
        return None
    try:
        ts = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts).total_seconds()


def mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def size(path):
    try:
        return path.stat().st_size
    except OSError:
        return None


class MIB_TCPROW_OWNER_PID(ctypes.Structure):
    _fields_ = [("dwState", wt.DWORD), ("dwLocalAddr", wt.DWORD), ("dwLocalPort", wt.DWORD),
                ("dwRemoteAddr", wt.DWORD), ("dwRemotePort", wt.DWORD), ("dwOwningPid", wt.DWORD)]


def listening_ports():
    """{port: owning pid} for every IPv4 listening socket.

    Reads the OS table rather than binding or connecting. A bind test can lose a
    microsecond race against a service that is starting up and make its own bind
    fail, and a connect test puts a stray connection into the WebSocket server --
    this observes without touching either.
    """
    size = wt.DWORD(0)
    iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, AF_INET,
                                 TCP_TABLE_OWNER_PID_LISTENER, 0)
    buf = ctypes.create_string_buffer(size.value)
    if iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, AF_INET,
                                    TCP_TABLE_OWNER_PID_LISTENER, 0) != 0:
        return {}
    count = ctypes.cast(buf, ctypes.POINTER(wt.DWORD))[0]
    rows = ctypes.cast(ctypes.byref(buf, ctypes.sizeof(wt.DWORD)),
                       ctypes.POINTER(MIB_TCPROW_OWNER_PID))
    out = {}
    for i in range(count):
        row = rows[i]
        out.setdefault(socket.ntohs(row.dwLocalPort & 0xFFFF), row.dwOwningPid)
    return out


_lan_ip = None


def lan_ip():
    """The address other devices should use to reach this machine.

    socket.gethostbyname(gethostname()) can return the launch monitor's
    private subnet address, which no phone or iPad can reach.
    Connecting a UDP socket sends no packets but picks
    the interface holding the default route: the house LAN.
    """
    global _lan_ip
    if _lan_ip:
        return _lan_ip
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        _lan_ip = s.getsockname()[0]
    except OSError:
        _lan_ip = "127.0.0.1"
    finally:
        s.close()
    return _lan_ip


def connected_to(port):
    """True if any ESTABLISHED TCP connection involves this port.

    The definitive test for the Uneekor link. GSPro only sends Code 201 when the
    club, lie or distance CHANGES, so silence proves nothing -- between shots it
    is normal, and a threshold long enough to avoid false alarms is too long to
    catch a real disconnect. The socket either exists or it does not.
    """
    size = wt.DWORD(0)
    iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, AF_INET,
                                 TCP_TABLE_OWNER_PID_ALL, 0)
    buf = ctypes.create_string_buffer(size.value)
    if iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, AF_INET,
                                    TCP_TABLE_OWNER_PID_ALL, 0) != 0:
        return False
    count = ctypes.cast(buf, ctypes.POINTER(wt.DWORD))[0]
    rows = ctypes.cast(ctypes.byref(buf, ctypes.sizeof(wt.DWORD)),
                       ctypes.POINTER(MIB_TCPROW_OWNER_PID))
    for i in range(count):
        row = rows[i]
        if row.dwState != MIB_TCP_STATE_ESTAB:
            continue
        if port in (socket.ntohs(row.dwLocalPort & 0xFFFF),
                    socket.ntohs(row.dwRemotePort & 0xFFFF)):
            return True
    return False


def port_owner(port):
    """PID holding the port, or None."""
    return listening_ports().get(port)


def port_listening(port):
    return port_owner(port) is not None


_api_cache = {"ts": 0.0, "ok": False, "detail": ""}


def api_live_ok():
    """GET /api/live, at most every 15 s -- it runs a real query on a 500 MB DB."""
    now = time.time()
    if _api_cache["ts"] and now - _api_cache["ts"] < 15:
        return _api_cache["ok"], _api_cache["detail"]
    ok, detail = False, ""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/live" % API_PORT, timeout=3) as r:
            ok = r.status == 200
            detail = "" if ok else "HTTP %s" % r.status
    except urllib.error.URLError as e:
        detail = str(getattr(e, "reason", e))
    except OSError as e:
        detail = str(e)
    _api_cache.update(ts=now, ok=ok, detail=detail)
    return ok, detail


def newest_cpu_log():
    try:
        files = list(CPU_LOG_DIR.glob("cpu_*.csv"))
    except OSError:
        return None
    return max((f.stat().st_mtime for f in files), default=None)


# --------------------------------------------------------------------------
# progress tracking: has this counter moved since we last looked?
# --------------------------------------------------------------------------

_progress = {}



def seconds_since_change(key, counter):
    """Seconds since we watched this counter change, or None if we never have.

    None means "not known yet", and is deliberately not treated as movement: a
    service whose counter sits still has to read idle, not flowing, however long
    the panel has been open. So a first sighting records the value with no
    change time, and only an actual change starts the clock. Everything reads
    idle for the first few seconds after the panel opens, then corrects itself
    as soon as something really moves.
    """
    now = time.time()
    prev = _progress.get(key)
    if prev is None:
        _progress[key] = (counter, None)
        return None
    value, changed_at = prev
    if value != counter:
        _progress[key] = (counter, now)
        return 0.0
    return None if changed_at is None else now - changed_at


def _state(moved_s, has_backlog, upstream_moving):
    """Never alarm from an ignorance.

    moved_s is None means "we have not yet watched this counter change", which
    is the normal state for the first seconds after the panel opens and says
    nothing about the service. Calling that stalled produced a confident,
    entirely false "not captured" alarm against a collector that was in fact
    working perfectly. A stall must be positively observed: the counter sat
    still while we were watching, with work waiting and GSPro playing.
    Services that hold an absolute timestamp of their own (the wire link, the
    round files) prove stillness that way instead and set their state directly.
    """
    if moved_s is not None and moved_s <= PROGRESS_FRESH_S:
        return "flowing"
    if has_backlog and upstream_moving and moved_s is not None:
        return "stalled"
    return "idle"


def ago(seconds):
    if seconds is None:
        return "never"
    seconds = int(seconds)
    if seconds < 60:
        return "%ds ago" % seconds
    if seconds < 3600:
        return "%dm ago" % (seconds // 60)
    if seconds < 86400:
        return "%dh %dm ago" % (seconds // 3600, seconds % 3600 // 60)
    return "%dd ago" % (seconds // 86400)


# --------------------------------------------------------------------------
# the snapshot
# --------------------------------------------------------------------------

def active_log():
    """Whichever GSPro log was written last -- that decides the build in play."""
    cands = [p for p in (RELEASE_LOG, BETA_LOG) if p.exists()]
    if not cands:
        return None
    return max(cands, key=lambda p: p.stat().st_mtime)


def snapshot():
    now = time.time()
    procs = scan_processes()

    log = active_log()
    log_mtime = mtime(log) if log else None
    log_age = (now - log_mtime) if log_mtime else None
    gspro_up = gspro_running(procs)
    gspro_live = log_age is not None and log_age <= GSPRO_ACTIVE_S
    expected_collector = "collector_beta" if (log and log.name == "Player.log") else "collector"

    gspro = {
        "running": gspro_up,
        "live": gspro_live,
        "build": "GSPro 4" if expected_collector == "collector_beta" else "pre-4 GSPro",
        "log_name": log.name if log else None,
        "log_age_s": log_age,
        "log_written": ago(log_age),
        "summary": ("GSPro is playing" if gspro_live else
                    "GSPro is open but quiet" if gspro_up else
                    "GSPro is not running"),
    }

    # Both collectors run every session, each judged against its own log: which
    # build is in play is only known once GSPro writes, and a session usually
    # starts before GSPro does.
    collectors = {}
    for key, path in (("collector", RELEASE_LOG), ("collector_beta", BETA_LOG)):
        offset = q1("SELECT byte_offset FROM collector_state WHERE source=?", (path.name,))
        collectors[key] = {
            "log": path,
            "offset": offset,
            "size": size(path),
            "moved": seconds_since_change("collector_offset:" + path.name, offset),
            "active": key == expected_collector,
        }

    # The active collector's progress is the upstream clock for everything downstream.
    coll_moved = collectors[expected_collector]["moved"]
    upstream_moving = (coll_moved is not None and coll_moved <= PROGRESS_FRESH_S) or gspro_live

    services = []
    for svc in REGISTRY:
        pids = pids_for(procs, SCRIPT_PATHS.get(svc.key, svc.script))
        h = {
            "key": svc.key, "label": svc.label, "role": svc.role, "loss": svc.loss,
            "critical": svc.critical, "restart_cost": svc.restart_cost,
            "pids": pids, "state": "down", "headline": "Not running",
            "detail": [], "expected": True,
        }

        # Nothing turned off (config.toml, or the panel's switch) is expected at all.
        if not sim_config.enabled(svc.key):
            h["expected"] = False
            h["disabled"] = True

        if pids:
            if svc.key in ("collector", "collector_beta"):
                _collector_health(h, collectors[svc.key], gspro_live, gspro["build"])
            elif svc.key == "round_files":
                _round_files_health(h, now, gspro_live)
            elif svc.key == "projector":
                _projector_health(h, upstream_moving)
            elif svc.key == "wire":
                _wire_health(h, gspro_live, gspro_up)
            elif svc.key == "hud":
                _hud_health(h)
            elif svc.key == "course":
                _course_health(h)
            elif svc.key == "streamer":
                _streamer_health(h)
            elif svc.key == "context":
                _context_health(h)
            elif svc.key == "cpu":
                _cpu_health(h, now)

        # These two are judged by their port, which is the thing that matters to
        # every other device, so they are checked whether or not we found a PID.
        if svc.key == "api":
            _api_health(h)
        elif svc.key == "ipad":
            _ipad_health(h)
        elif svc.key == "api_v1":
            _api_v1_health(h)
        elif svc.key == "tv":
            _tv_health(h)
        elif svc.key == "scoreboard":
            _scoreboard_health(h)
        elif svc.key == "floor":
            _floor_health(h)

        if h.get("disabled") and not pids:
            h["left_off"] = _captured_before(svc.key)

        if not pids and h["state"] == "down":
            if not h.get("disabled"):
                h["headline"] = "Not running"
            elif sim_config.profile() == sim_config.DEFAULT_PROFILE:
                h["headline"] = "Turned off"
            else:
                h["headline"] = "Off in the %s profile" % sim_config.profile()
        services.append(h)

    return {
        "now": now,
        "gspro": gspro,
        "expected_collector": expected_collector,
        "profile": sim_config.profile(),
        "services": services,
        "features": features(),
        "outage": outage(services, gspro),
        "problems": problems(services, gspro),
        "startup": startup_checklist(procs, services),
    }


# --------------------------------------------------------------------------
# startup checklist
# --------------------------------------------------------------------------
#
# The session routine is more than the services: HWiNFO logging, GSPro itself,
# reconnecting the Uneekor launcher, the TV display, the floor projection.
# Someone unfamiliar has no way to know any of it. Almost every one of those
# steps leaves a trace a process list can see, so the checklist verifies itself
# rather than just listing instructions -- and an item we cannot verify says so
# instead of showing a green tick it has not earned.

# Empty in config drops the HWiNFO item for sims that do not use it.
HWINFO_CSV = sim_config.path("checklist.hwinfo_csv") if sim_config.get("checklist.hwinfo_csv") else None
HWINFO_FRESH_S = 120
TV_SCREEN = sim_config.get("checklist.tv_screen")


def _proc_names(procs):
    out = {}
    for pid, name, _cmd in procs:
        out.setdefault((name or "").lower(), []).append(pid)
    return out


def startup_checklist(procs, services):
    names = _proc_names(procs)
    items = []

    def add(key, label, state, detail, action=""):
        items.append({"key": key, "label": label, "state": state,
                      "detail": detail, "action": action})

    # 1. HWiNFO -- the record used to diagnose a freeze, and easy to forget.
    # Its process running is not enough: HWiNFO can sit open with logging off,
    # so the CSV's mtime is what actually proves it.
    hwinfo = names.get("hwinfo64.exe") or names.get("hwinfo.exe")
    csv_age = None
    try:
        csv_age = time.time() - HWINFO_CSV.stat().st_mtime
    except (OSError, AttributeError):
        pass
    if HWINFO_CSV is None:
        pass
    elif hwinfo and csv_age is not None and csv_age < HWINFO_FRESH_S:
        add("hwinfo", "HWiNFO logging", "ok", "Writing to %s, last %s." % (HWINFO_CSV.name, ago(csv_age)))
    elif hwinfo:
        add("hwinfo", "HWiNFO logging", "pending",
            "HWiNFO is open but its log was last written %s." % ago(csv_age),
            "Start logging in HWiNFO. It overwrites %s on every start, "
            "so copy the old one first if you still need it." % HWINFO_CSV)
    else:
        add("hwinfo", "HWiNFO logging", "pending", "HWiNFO is not running.",
            "Start HWiNFO and start its logging before you play. After a freeze it is the "
            "only record of what the machine was doing.")

    # 2. The capture services themselves.
    expected = [s for s in services if s["expected"]]
    missing = [s["label"] for s in expected if not s["pids"]]
    if missing:
        add("services", "Capture services", "pending",
            "%d of %d not running: %s" % (len(missing), len(expected), ", ".join(missing)),
            "Press Start session at the top of this page.")
    else:
        add("services", "Capture services", "ok", "All %d running." % len(expected))

    # 3. GSPro.
    if names.get("gspro.exe"):
        add("gspro", "GSPro", "ok", "Running.")
    else:
        add("gspro", "GSPro", "pending", "GSPro is not running.",
            "Start GSPro. The collectors are already waiting for it and will pick it up "
            "on their own.")

    # 4. The launch-monitor launcher (Uneekor here), in two parts: open, and
    # actually connected. It does not reconnect to GSPconnect by itself after
    # GSPro restarts, and until it does no shots reach GSPro at all -- the
    # classic lost evening. Only checked when the wire collector is in use: the
    # socket test is what proves it, and that port is the wire collector's.
    launcher = names.get(LAUNCHER_PROCESS)
    linked = connected_to(WIRE_PORT)
    if not sim_config.enabled("wire"):
        pass
    elif launcher and linked:
        add("uneekor", LAUNCHER_NAME, "ok", "Open and connected on 127.0.0.1:%d." % WIRE_PORT)
    elif not names.get("gspro.exe"):
        # GSPconnect only exists while GSPro runs, so "reconnect it" is useless
        # advice here -- there is nothing to connect to yet. Order matters.
        add("uneekor", LAUNCHER_NAME, "pending",
            "The launcher is open but GSPro is not running." if launcher
            else "Neither GSPro nor the launcher is running.",
            "Start GSPro first, then connect the launcher. GSPconnect only exists while "
            "GSPro is running.")
    elif launcher:
        add("uneekor", LAUNCHER_NAME, "pending",
            "The launcher is open but not connected to GSPconnect.",
            "Reconnect it in the launcher. Until you do, no shots reach GSPro at all.")
    else:
        add("uneekor", LAUNCHER_NAME, "pending", "The launcher is not running.",
            "Start the %s and connect it, now that GSPro is up." % LAUNCHER_NAME)

    # 5. The TV display. ffmpeg only runs while a viewer is connected, so its
    # presence is proof that something is actually watching the stream.
    # A profile without the screens (recording) wants the opposite: no viewer,
    # since the encoder and the watching tab both cost CPU.
    if not sim_config.enabled("tv") and sim_config.profile_setting("open_windows", True):
        pass            # no TV picture on this sim
    elif not sim_config.profile_setting("open_windows", True):
        if names.get("ffmpeg.exe"):
            add("tv", "TV display", "pending",
                "Something is watching the GSPro stream during a %s session." % sim_config.profile(),
                "Close the TV tab (or the device showing /tv): the encoder runs only while it is open.")
    elif names.get("ffmpeg.exe"):
        add("tv", "TV display", "ok", "A viewer is connected and the stream is encoding.")
    else:
        add("tv", "TV display", "pending", "Nothing is watching the GSPro stream.",
            "Open http://%s:%d/tv on %s. The encoder only runs while a viewer is "
            "connected, which is why this is blank until you do." % (lan_ip(), SCOREBOARD_PORT, TV_SCREEN))

    # 6. The floor projection page is drawn on the projector, which leaves no trace here,
    # so it is listed honestly as unverified rather than given a tick it has not earned.
    if sim_config.enabled("floor"):
        add("floor_cast", "Floor projection", "manual",
            "Cannot be checked from here.",
            "Open http://%s:%d/ (or the bay-floor open_floor.bat), cast the tab to the projector, "
            "then Go Fullscreen." % (lan_ip(), FLOOR_PORT))

    done = sum(1 for i in items if i["state"] == "ok")
    checkable = sum(1 for i in items if i["state"] != "manual")
    return {"items": items, "done": done, "checkable": checkable,
            "ready": done == checkable}


def _collector_health(h, c, gspro_live, build):
    log, offset, log_size, moved_s = c["log"], c["offset"], c["size"], c["moved"]
    if not c["active"]:
        # The other build's log: nothing to capture until GSPro switches to it,
        # and when it does the collector starts that log from byte 0.
        h["state"] = "idle"
        h["headline"] = "Standing by -- the build in play is %s" % build
        h["detail"] = ["Captures %s as soon as GSPro writes to it." % log.name]
        return
    behind = (log_size - offset) if (log_size is not None and offset is not None) else None
    if behind is not None and behind < 0:
        h["state"] = "idle"
        h["headline"] = "GSPro restarted -- resets on the next line"
        h["detail"] = ["Stored position is past the end of %s; the collector detects this and starts over." % log.name]
        return
    has_backlog = behind is not None and behind > COLLECTOR_BACKLOG
    h["state"] = _state(moved_s, has_backlog, gspro_live)
    h["headline"] = {"flowing": "Capturing",
                     "stalled": "Not keeping up with the log",
                     "idle": "Waiting for GSPro to write"}[h["state"]]
    h["detail"] = ["Last captured %s." % ago(moved_s) if moved_s is not None
                   else "Nothing captured since this panel opened."]
    if behind is not None and log is not None:
        h["detail"].append("%s bytes behind %s." % (format(behind, ","), log.name) if behind > 0
                           else "Level with %s." % log.name)


def _round_files_health(h, now, gspro_live):
    last_id = q1("SELECT MAX(id) FROM raw_round_files")
    moved_s = seconds_since_change("round_files", last_id)
    src = mtime(CURRENT_ROUND)
    file_age = (now - src) if src is not None else None
    # Newest row by id, never MAX(created_at): created_at is stored after the
    # snapshot blob, so an aggregate over it reads every snapshot in the table
    # (tens of GB, over a minute, and it starves GSPro's disk while it runs).
    snap_age = iso_age(q1("SELECT created_at FROM raw_round_files WHERE name='currentRound.dat' "
                          "ORDER BY id DESC LIMIT 1"))
    # GSPro rewrites currentRound.dat on every shot, so a file newer than our
    # newest snapshot by a clear margin is a real miss. Compared absolutely,
    # snapshot age against file age: a panel that opened ten seconds ago knows
    # nothing about whether the counter has moved, but it can still read both
    # of these timestamps and tell whether a capture was skipped.
    stale = (file_age is not None and file_age < ROUND_FILE_STALE_S
             and (snap_age is None or snap_age - file_age > ROUND_FILE_STALE_S))
    h["state"] = "stalled" if stale else _state(moved_s, False, gspro_live)
    h["headline"] = {"flowing": "Snapshotting round files",
                     "stalled": "currentRound.dat changed but was not captured",
                     "idle": "Waiting for GSPro to rewrite the files"}[h["state"]]
    h["detail"] = ["Last snapshot %s." % ago(moved_s) if moved_s is not None
                   else "No snapshot since this panel opened."]
    if file_age is not None:
        h["detail"].append("currentRound.dat last changed %s." % ago(file_age))
    if snap_age is not None:
        h["detail"].append("Newest stored snapshot is %s." % ago(snap_age))


def _projector_health(h, upstream_moving):
    max_rel = q1("SELECT MAX(id) FROM raw_events") or 0
    max_beta = q1("SELECT MAX(id) FROM raw_events_beta") or 0
    cur = qrow("SELECT last_release_event_id, last_beta_event_id FROM projection_cursor WHERE id=1") or (0, 0)
    backlog = max(0, max_rel - (cur[0] or 0)) + max(0, max_beta - (cur[1] or 0))
    moved_s = seconds_since_change("projector", (cur[0], cur[1]))
    h["state"] = _state(moved_s, backlog > PROJECTOR_BACKLOG, upstream_moving)
    h["headline"] = {"flowing": "Up to date",
                     "stalled": "%s lines behind and not moving" % format(backlog, ","),
                     "idle": "Nothing new to process"}[h["state"]]
    h["detail"] = ["%s raw lines waiting." % format(backlog, ",") if backlog else "Level with the collector.",
                   "Cursor last moved %s." % ago(moved_s) if moved_s is not None
                   else "Cursor has not moved since this panel opened."]
    shots = q1("SELECT MAX(id) FROM shots")
    if shots:
        h["detail"].append("%s shots projected in total." % format(shots, ","))


def _wire_health(h, gspro_live, gspro_up):
    last_info = q1("SELECT MAX(id) FROM wire_player_info")
    last_club = q1("SELECT MAX(id) FROM club_readings")
    stored_age = iso_age(q1("SELECT created_at FROM wire_player_info ORDER BY id DESC LIMIT 1"))
    moved_s = seconds_since_change("wire", (last_info, last_club))

    # The socket, not the silence. Code 201 only fires when the club, lie or
    # distance CHANGES, so quiet means nothing: any threshold short enough to
    # catch a real disconnect also fires during an ordinary slow stretch, and
    # the state flapped between idle and stalled as GSPro's log went quiet.
    linked = connected_to(WIRE_PORT)

    if not linked and not gspro_up:
        # GSPconnect exits with GSPro, so an absent link is simply what the end
        # of a session looks like. Alarming here would mean the panel sat red
        # every night after play finished, which teaches people to ignore it.
        h["state"] = "idle"
        h["headline"] = "Waiting for GSPro"
    elif not linked:
        h["state"] = "stalled"
        h["headline"] = "%s is not connected" % LAUNCHER_NAME
        h["hint"] = ("Open the %s and reconnect it. It does not reconnect to GSPconnect "
                     "by itself after GSPro restarts, and until it does no shots reach GSPro at all."
                     % LAUNCHER_NAME)
    else:
        h["state"] = _state(moved_s, False, gspro_live)
        h["headline"] = ("Receiving club data" if h["state"] == "flowing"
                         else "Linked, waiting for the next club change")

    h["detail"] = ["Launch-monitor link on 127.0.0.1:%d is %s." % (WIRE_PORT, "up" if linked else "not connected")]
    if moved_s is not None:
        h["detail"].append("Last message %s." % ago(moved_s))
    if stored_age is not None:
        h["detail"].append("Newest stored message is %s." % ago(stored_age))


def _api_health(h):
    owner = port_owner(API_PORT)
    if not h["pids"] and owner is None:
        return
    ok, detail = api_live_ok() if owner else (False, "nothing listening on port %d" % API_PORT)
    h["state"] = "flowing" if ok else "stalled"
    h["headline"] = "Serving the dashboard" if ok else "Running but not answering"
    h["detail"] = ["http://%s:%d/api/live -- the data the dashboard pages read." % (lan_ip(), API_PORT)]
    if not ok and detail:
        h["detail"].append("/api/live: %s" % detail)
    _note_port_owner(h, API_PORT, owner)


def _ipad_health(h):
    """bay-remote is judged by its page port; its own /health says whether the WebSocket
    server is up and whether bay-capture answers (it has no database of its own)."""
    owner = port_owner(IPAD_PORT)
    if not h["pids"] and owner is None:
        return
    if not owner:
        h["state"] = "stalled"
        h["headline"] = "Running but port %d is not open" % IPAD_PORT
        _note_port_owner(h, IPAD_PORT, owner)
        return
    h["state"] = "flowing"
    h["headline"] = "Ready for the iPad"
    h["detail"] = ["http://%s:%d/ -- buttons on the iPad page become keystrokes in GSPro." % (lan_ip(), IPAD_PORT)]
    try:
        import json as _json
        import urllib.request as _rq
        with _rq.urlopen("http://127.0.0.1:%d/health" % IPAD_PORT, timeout=1.5) as r:
            t = _json.loads(r.read())
        if not t.get("ws_listening"):
            h["state"] = "stalled"
            h["headline"] = "Page up but the WebSocket is not listening"
            h["detail"].append("The iPad would load the page and never connect. Restart the service.")
        else:
            api = t.get("api_ok")      # None until an iPad connects: it is only asked then
            h["detail"].append("%d iPad%s connected; the API %s." % (
                t.get("clients", 0), "" if t.get("clients", 0) == 1 else "s",
                "not asked yet (no iPad connected)" if api is None else "answering" if api else "not answering"))
    except Exception:
        pass            # the port is open; its health page not answering is not a stall by itself
    _note_port_owner(h, IPAD_PORT, owner)


def _scoreboard_health(h):
    """bay-scoreboard serves static pages: judged by its port."""
    owner = port_owner(SCOREBOARD_PORT)
    if not h["pids"] and owner is None:
        return
    h["state"] = "flowing" if owner else "stalled"
    h["headline"] = "Serving the dashboard pages" if owner else "Running but port %d is not open" % SCOREBOARD_PORT
    h["detail"] = ["http://%s:%d/ -- scoreboard, shot list, history, tv, ops, verify." % (lan_ip(), SCOREBOARD_PORT)]
    _note_port_owner(h, SCOREBOARD_PORT, owner)


def _tv_health(h):
    """bay-tv is judged by its port, and its own /health says whether anyone is watching
    (ffmpeg only runs then, so "idle" is the normal state, never a stall)."""
    owner = port_owner(TV_PORT)
    if not h["pids"] and owner is None:
        return
    if not owner:
        h["state"] = "stalled"
        h["headline"] = "Running but port %d is not open" % TV_PORT
        _note_port_owner(h, TV_PORT, owner)
        return
    h["state"] = "flowing"
    h["headline"] = "Ready for the TV tab"
    h["detail"] = ["http://%s:%d/ -- /video (GPU), /stream (CPU fallback), /health." % (lan_ip(), TV_PORT)]
    try:
        import json as _json
        import urllib.request as _rq
        with _rq.urlopen("http://127.0.0.1:%d/health" % TV_PORT, timeout=1.5) as r:
            t = _json.loads(r.read())
        watching = t.get("video_viewers", 0) + t.get("mjpeg_viewers", 0)
        h["detail"].append("%d viewer%s; encoder %s." % (
            watching, "" if watching == 1 else "s",
            "running" if t.get("video_encoding") or t.get("mjpeg_capturing") else "idle"))
    except Exception:
        pass            # the port is open; its health page not answering is not a stall by itself
    _note_port_owner(h, TV_PORT, owner)


def _note_port_owner(h, port, owner):
    """Name the process holding the port when it is not the one we found.

    A crashed service can leave its port held, and "running but not answering"
    with no PID of our own is a dead end without knowing who has it.
    """
    if owner is None or owner in h["pids"]:
        return
    if parent_pids().get(owner) in h["pids"]:
        return              # a virtual environment: the interpreter, child of the PID listed, holds it
    h["detail"].append("Port %d is held by PID %d, not by %s." % (port, owner, h["label"].lower()))


def _floor_health(h):
    """bay-floor is judged by its port: it reads no screen (the lie and wind come from the
    api's /api/live `hud`, read by the hud collector, which has its own check), so there is
    nothing in it that can quietly stop."""
    owner = port_owner(FLOOR_PORT)
    if not h["pids"] and owner is None:
        return
    if not owner:
        h["state"] = "stalled"
        h["headline"] = "Running but port %d is not open" % FLOOR_PORT
        _note_port_owner(h, FLOOR_PORT, owner)
        return
    h["state"] = "flowing"
    h["headline"] = "Serving the floor projection"
    h["detail"] = ["http://%s:%d/ -- the page; /config, /state, /health." % (lan_ip(), FLOOR_PORT)]
    _note_port_owner(h, FLOOR_PORT, owner)


def _hud_health(h):
    # Newest row by id: png is a blob, never aggregate over this table.
    row = None
    try:
        row = q1("SELECT created_at FROM raw_hud_frames ORDER BY id DESC LIMIT 1")
    except Exception:
        pass
    age = iso_age(row) if row else None
    # A strip is stored only when it changes and holds still, so between shots
    # nothing is written. Never called stalled -- just reported.
    h["state"] = "flowing" if (age is not None and age <= PROGRESS_FRESH_S) else "idle"
    h["headline"] = "Saving HUD strips" if h["state"] == "flowing" else "No change on screen"
    h["detail"] = ["Last strip saved %s." % ago(age) if age is not None else "No strip saved yet.",
                   "It saves only when the lie or wind changes, so quiet is normal. "
                   "Nothing is saved while GSPro runs at a size with no [hud.regions] "
                   "(configured: %s)." % (", ".join(sim_config.get("hud.regions", {})) or "none")]


def _course_health(h):
    """Course files change only when GSPro updates a course, so quiet is the normal state: never stalled."""
    files = q1("SELECT COUNT(*) FROM raw_course_files")
    courses = q1("SELECT COUNT(DISTINCT course) FROM raw_course_files")
    newest = q1("SELECT created_at FROM raw_course_files ORDER BY id DESC LIMIT 1")
    if not files:
        h["state"] = "idle"
        h["headline"] = "Nothing captured yet"
        h["detail"] = ["It rescans the course folder every minute and stores what it finds."]
        _course_folder(h)
        return
    h["state"] = "flowing"
    h["headline"] = "Watching the course files"
    h["detail"] = ["%d file version%s across %d course%s; the newest was captured %s." % (
        files, "" if files == 1 else "s", courses, "" if courses == 1 else "s", ago(iso_age(newest)))]
    _course_folder(h)


def _course_folder(h):
    """Which folder the courses are read from, as the course collector last found it (it follows GSPro's log). A
    folder that is not there means rounds without par, so it is said; the setting merely differing is not a fault."""
    row = qrow("SELECT folder, source, found, named, configured FROM course_folder")
    if not row:
        return              # a bay-capture from before it kept this
    folder, source, found, named, configured = tuple(row)
    if source == "log":
        h["detail"].append("Reading %s, the folder GSPro's log names." % folder)
        if _norm(folder) != _norm(configured):
            h["detail"].append("The setting says %s; GSPro's log is followed." % configured)
    elif named:
        h["detail"].append("GSPro's log names %s." % named)
        h["notice"] = ("warn", "GSPro's course folder cannot be reached: %s." % named,
                       "New rounds may have no par. Check that its drive is connected. It is looked for again every minute.")
    elif not found:
        h["notice"] = ("info", "GSPro's course folder is not known yet.",
                       "Load any course in GSPro once, and it is found from GSPro's log.")
    else:
        h["detail"].append("Reading %s, from the settings, until GSPro loads a course." % folder)


def _streamer_health(h):
    """Judged by the socket, never by silence: an older GSPro has no Streamer API, and a quiet hole is normal.
    The stored rows cannot say whether it is connected: imported recordings have no `closed` row, nor does a
    collector that was stopped while connected."""
    last = qrow("SELECT received_at FROM raw_streamer_events WHERE kind='msg' ORDER BY id DESC LIMIT 1")
    if connected_to(STREAMER_PORT):
        h["state"] = "flowing"
        h["headline"] = "Listening to GSPro"
    else:
        h["state"] = "idle"
        h["headline"] = "Waiting for a GSPro with the Streamer API"
    h["detail"] = ["Last message %s." % ago(iso_age(last[0])) if last else "Nothing received yet."]


def _context_health(h):
    """Judged against the projected data it derives from: a stall is a shot stored well after the newest
    thing it computed, not mere quiet. Until the projector has stored anything there is nothing to do."""
    computed = q1("SELECT computed_at FROM context_rounds ORDER BY computed_at DESC LIMIT 1")
    rounds = q1("SELECT COUNT(*) FROM context_rounds")
    shot = q1("SELECT created_at FROM shots ORDER BY id DESC LIMIT 1")
    if computed is None:
        h["state"] = "idle"
        h["headline"] = "Waiting for projected rounds"
        h["detail"] = ["It needs the projector to have run once with round ids (mcp/identity.py)."]
        return
    behind = None
    if shot and computed:
        # event time against compute time: only a shot that is both recent and newer than the last
        # computation counts as the context layer being behind
        shot_age, computed_age = iso_age(shot), iso_age(computed)
        if shot_age is not None and computed_age is not None and shot_age < PROGRESS_FRESH_S:
            behind = computed_age - shot_age
    stalled = behind is not None and behind > 30
    h["state"] = "stalled" if stalled else "flowing"
    h["headline"] = "A shot was stored but not worked out" if stalled else "Up to date"
    h["detail"] = ["%d round%s worked out; newest computation %s." % (
        rounds, "" if rounds == 1 else "s", ago(iso_age(computed)))]


def _api_v1_health(h):
    """bay-api is judged by its port; its own /v1/health says whether it has data."""
    owner = port_owner(API_V1_PORT)
    if not h["pids"] and owner is None:
        return
    if not owner:
        h["state"] = "stalled"
        h["headline"] = "Running but port %d is not open" % API_V1_PORT
        _note_port_owner(h, API_V1_PORT, owner)
        return
    h["state"] = "flowing"
    h["headline"] = "Serving /v1"
    h["detail"] = ["http://127.0.0.1:%d/v1/health -- loopback unless its own config sets a token." % API_V1_PORT]
    try:
        import json as _json
        import urllib.error as _err
        import urllib.request as _rq
        try:
            with _rq.urlopen("http://127.0.0.1:%d/v1/health" % API_V1_PORT, timeout=1.5) as r:
                v = _json.loads(r.read())
            c = v.get("capabilities", {})
            h["detail"].append("%d shots in %d rounds; GSPro %s (%s); ids %s, scorecards %s, events %s." % (
                v["data"]["shots"], v["data"]["rounds"], v["gspro"].get("latest_seen") or "build unknown",
                v["gspro"]["compatibility"], "yes" if c.get("ids") else "no",
                "yes" if c.get("scorecards") else "no", "yes" if c.get("events") else "no"))
        except _err.HTTPError as e:
            if e.code == 401:
                h["detail"].append("A token is set, so /v1/health was not read here.")
            else:
                raise
    except Exception:
        pass            # the port is open; its health answer not arriving is not a stall by itself
    _note_port_owner(h, API_V1_PORT, owner)


def _cpu_health(h, now):
    m = newest_cpu_log()
    moved_s = (now - m) if m else None
    stale = moved_s is None or moved_s > 30
    h["state"] = "stalled" if stale else "flowing"
    h["headline"] = "Recording CPU use" if not stale else "Running but not writing"
    h["detail"] = ["Log written %s." % ago(moved_s) if moved_s is not None else "No CPU log file yet."]


# --------------------------------------------------------------------------
# problems: what a stranger should do, in order
# --------------------------------------------------------------------------

# Optional capture services and a table each has filled if it ever ran here.
_CAPTURE_TRACES = {"wire": "club_readings", "hud": "raw_hud_frames"}


def _captured_before(key):
    """True when this database holds captures from an optional capture service: switching it off
    loses data from now on, which nothing can bring back, so it is worth saying once."""
    table = _CAPTURE_TRACES.get(key)
    return bool(table) and q1("SELECT 1 FROM %s LIMIT 1" % table) is not None


def outage(services, gspro):
    """Whether the services themselves are down, said plainly: with everything down, a list of faults hides the one thing that matters. Nothing restarts
    itself, by decision, so this only warns. `text` is None while every expected service runs and no capture service is down."""
    expected = [h for h in services if h["expected"] and not h.get("remote")]   # what Start session can bring back
    down = [h for h in expected if h["state"] == "down"]
    critical = [h for h in down if h["critical"]]
    all_down = bool(expected) and len(down) == len(expected)
    text = hint = None
    if all_down:
        text = "Every Ops service is down (%d of %d): nothing is being captured." % (len(down), len(expected))
    elif critical:
        text = "%d capture service%s down: %s." % (len(critical), " is" if len(critical) == 1 else "s are",
                                                   ", ".join(h["label"] for h in critical))
    if text:
        hint = ("Nothing restarts itself. Press Start session on the Ops page (or run start_managed.bat)"
                + (" before the next shot: GSPro is running and rewrites its log on every launch."
                   if gspro.get("running") else ", then start GSPro."))
    return {"expected": len(expected), "down": [h["key"] for h in down],
            "critical_down": [h["key"] for h in critical], "all_down": all_down, "text": text, "hint": hint}


def problems(services, gspro):
    out = []
    o = outage(services, gspro)
    if o["text"]:
        # One plain line first. With everything down the per-service lines below would only repeat it.
        out.append({"level": "critical", "service": None, "outage": True, "text": o["text"], "hint": o["hint"]})
    for h in services:
        if h.get("left_off"):
            # Switched off in the panel is a choice somebody made: noted, not a fault.
            chosen = sim_config.switches().get(h["key"]) is False
            out.append({"level": "info" if chosen else "warn", "service": h["key"],
                        "text": "%s is turned off, but this database has data from it." % h["label"],
                        "hint": "Nothing is being captured by it. Turn on \"%s\" under Features in the health "
                                "panel to run it." % FEATURE_TEXT[h["key"]][0]})
        if h.get("notice") and h["pids"]:
            level, text, hint = h["notice"]
            out.append({"level": level, "service": h["key"], "text": text, "hint": hint})
    for h in services:
        if h["state"] == "down" and h["expected"]:
            if o["all_down"]:
                continue
            out.append({"level": "critical" if h["critical"] else "warn", "service": h["key"],
                        "text": "%s is not running." % h["label"], "hint": h["loss"]})
        elif h["state"] == "stalled":
            out.append({"level": "critical" if h["critical"] else "warn", "service": h["key"],
                        "text": "%s: %s." % (h["label"], h["headline"].lower()),
                        "hint": h.get("hint") or h["loss"]})

    # Running the bat twice starts a second copy of everything.
    for h in services:
        if len(h["pids"]) > 1:
            out.append({"level": "warn", "service": h["key"],
                        "text": "%s is running %d times (PIDs %s)." % (
                            h["label"], len(h["pids"]), ", ".join(str(p) for p in h["pids"])),
                        "hint": "Re-running Start GSPro Session while the processes are already up starts "
                                "duplicates. Close the extra window."})

    if not gspro["running"]:
        out.append({"level": "info", "service": None,
                    "text": "GSPro is not running.",
                    "hint": "The collectors wait for it. Nothing below is expected to be moving."})

    order = {"critical": 0, "warn": 1, "info": 2}
    out.sort(key=lambda p: order[p["level"]])
    return out


if __name__ == "__main__":
    import json
    if "--lan-ip" in sys.argv:
        print(lan_ip())  # for the .bat launchers, which need the address other devices use
    else:
        print(json.dumps(snapshot(), indent=2, default=str))
