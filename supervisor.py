"""Session health panel and service control for the GSPro capture pipeline.

Runs as its own process on its own port deliberately: the monitor must not be
one of the monitored. A control panel served by dashboard/api.py would be a
blank page in exactly the case where api.py is the thing that needs restarting.

    python supervisor.py           http://localhost:7481
    python supervisor.py --port N
    python supervisor.py --start   start the session's services, then serve
    python supervisor.py --detach  run in the background, no window to close

Observation lives in health.py, lifecycle in manager.py; this file is only the
wiring. It adopts whatever is already running at startup and never restarts
anything on its own -- every start, stop and restart is a click by a human.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import health  # noqa: E402
import manager  # noqa: E402
import webguard  # noqa: E402

PANEL_HTML = Path(__file__).resolve().parent / "panel.html"
PORT = health.sim_config.get("ports.ops")

class Handler(webguard.Guard, BaseHTTPRequestHandler):
    # The dashboard's Ops tab is served by bay-scoreboard (its own port) on the same
    # machine, so it is a different origin. Only it and the panel's own page may call this:
    # a page on the open internet must not start or stop services.
    PEER_PORTS = (health.sim_config.get("ports.scoreboard"),)
    server_version = "GSProOps/1.0"

    # ---- plumbing --------------------------------------------------------

    def _headers(self, code, content_type, length):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.cors_headers()
        if self.headers.get("Origin"):
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def _send(self, body, content_type="application/json", code=200):
        self._headers(code, content_type, len(body))
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(json.dumps(obj, default=str).encode(), "application/json", code)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, OSError):
            return {}

    def do_OPTIONS(self):
        self._headers(204, "text/plain", 0)

    # ---- reads -----------------------------------------------------------

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/ops", "/health", "/panel.html"):
            self._send(PANEL_HTML.read_bytes(), "text/html; charset=utf-8")
            return

        if path == "/api/health":
            try:
                snap = health.snapshot()
                state = manager.read_state()
                for svc in snap["services"]:
                    entry = state.get(svc["key"]) or {}
                    # "Managed" only means we started it and therefore kept its
                    # output. An adopted service is just as healthy.
                    svc["managed"] = bool(entry.get("managed"))
                    svc["started_at"] = entry.get("started_at")
                    svc["can_start"] = svc["key"] in manager.SCRIPTS
                self._json(snap)
            except Exception as e:
                self._json({"error": "%s: %s" % (type(e).__name__, e)}, 500)
            return

        if path == "/api/logs":
            key = (parse_qs(parsed.query).get("key") or [""])[0]
            if key not in manager.SCRIPTS:
                self._json({"error": "unknown service"}, 404)
                return
            self._json(manager.tail(key))
            return

        self.send_error(404)

    # ---- actions ---------------------------------------------------------

    def do_POST(self):
        path = urlparse(self.path).path
        body = self._body()
        key = body.get("key")

        try:
            if path == "/api/service/start":
                self._json({"ok": True, "detail": "started as PID %d" % manager.start(key)})
            elif path == "/api/service/stop":
                manager.stop(key)
                self._json({"ok": True, "detail": "stopped"})
            elif path == "/api/service/restart":
                self._json({"ok": True, "detail": "restarted as PID %d" % manager.restart(key)})
            elif path == "/api/service/switch":
                if not isinstance(body.get("on"), bool):
                    self._json({"ok": False, "detail": "Say on: true or false."}, 400)
                    return
                self._json({"ok": True, "detail": manager.switch(key, body["on"])})
            elif path == "/api/session/start":
                self._json({"ok": True, "results": manager.start_session()})
            elif path == "/api/session/stop":
                self._json({"ok": True, "results": manager.stop_session()})
            else:
                self.send_error(404)
        except manager.ActionError as e:
            self._json({"ok": False, "detail": str(e)}, 409)
        except Exception as e:
            self._json({"ok": False, "detail": "%s: %s" % (type(e).__name__, e)}, 500)

    def log_message(self, fmt, *args):
        pass  # a health poll every 3 s would bury anything worth reading


def detach(args):
    """Re-spawn without a console and exit.

    The panel used to die whenever its window was closed -- an entirely
    reasonable thing to do to a window whose own banner says the services do
    not need it. It now survives the same way the services it manages do:
    detached, no window to close, output to logs/services/supervisor.log.
    """
    log = manager.rotate_log("supervisor")
    argv = [a for a in sys.argv[1:] if a != "--detach"]
    with log.open("ab") as f:
        f.write(("\n=== panel started %s ===\n" % manager.now_iso()).encode())
        f.flush()
        subprocess.Popen(
            [sys.executable, "-u", str(Path(__file__).resolve())] + argv,
            cwd=str(manager.PROJECT_DIR), stdout=f, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
            close_fds=True)

    # Starting the services takes a few seconds before the port opens, so wait
    # long enough to tell the difference between "still coming up" and "failed".
    for _ in range(40):
        if health.port_listening(args.port):
            print("Session health panel running in the background.")
            print("  http://localhost:%d/   and   http://%s:%d/"
                  % (args.port, health.lan_ip(), args.port))
            print("\nIt has no window: closing this one cannot stop it.")
            print("Its output goes to logs\\services\\supervisor.log")
            return 0
        time.sleep(0.5)

    print("The panel did not come up on port %d. Its log says:\n" % args.port)
    for line in manager.tail("supervisor")["lines"][-15:]:
        print("   " + line)
    return 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--start", action="store_true",
                    help="start the session's services before serving")
    ap.add_argument("--detach", action="store_true",
                    help="re-spawn in the background with no window, then exit")
    args = ap.parse_args()

    if args.detach:
        return detach(args)

    if health.port_listening(args.port):
        # Double-clicking the shortcut has to do the obvious thing even when a
        # panel was left running from earlier: hand the request to it rather
        # than exiting, or the services stay down and nothing says why.
        if args.start:
            try:
                req = urllib.request.Request(
                    "http://127.0.0.1:%d/api/session/start" % args.port, data=b"{}",
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=120) as r:
                    for res in json.load(r).get("results", []):
                        print("  %-14s %s" % (res["key"], res["detail"]))
                print("\nThe panel was already running: http://localhost:%d/" % args.port)
                return 0
            except OSError as e:
                print("Something holds port %d but is not answering: %s" % (args.port, e))
                return 1
        print("Port %d is already in use -- the panel is probably already open." % args.port)
        print("Browse to http://localhost:%d/ instead of starting a second one." % args.port)
        return 1

    adopted = manager.adopt()
    if adopted:
        print("Adopted %d already-running service(s): %s" % (len(adopted), ", ".join(adopted)))

    if args.start:
        for r in manager.start_session():
            print("  %-14s %s" % (r["key"], r["detail"]))

    server = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    lan = health.lan_ip()
    print("\nSession health panel")
    print("  http://localhost:%d/" % args.port)
    print("  http://%s:%d/   (phone, iPad, second PC)" % (lan, args.port))
    print("\nThe services run detached: stopping this panel does not stop them.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped serving (services keep running)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
