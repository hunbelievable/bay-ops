"""Refuse web pages that are not part of this suite.

These services listen on the home network so that an iPad, a TV or a phone can use them. A
browser on that network will also send them requests on behalf of whatever page it has open,
so every request is checked:

    Host    must name this PC: localhost, its own name, or a private IP address. A web site
            that points its own domain at this PC (DNS rebinding) fails here.
    Origin  sent by browsers for cross-site requests and WebSockets. When present it must be
            the same host as Host, on one of the suite's ports.

A request with no Origin passes: that is a program (the swing bot, the recorder, a script) or
a page loading from this service itself. This is not authentication: anything on the network
can still talk to these services. It asks nothing of the user.

Reaching this PC by some other name (a VPN's, say)? List the names, comma separated, in the
GSPRO_ALLOWED_HOSTS environment variable.

Standard library only. This file is copied unchanged into each sibling repo that serves HTTP
or a WebSocket; change every copy together.
"""
import ipaddress
import json
import os
import socket
from urllib.parse import urlsplit

_HOME_SUFFIXES = ("local", "lan", "home", "home.arpa", "localdomain")
_SHARED_SPACE = ipaddress.ip_network("100.64.0.0/10")     # carrier NAT, and Tailscale


def _own_names():
    names = {"localhost"}
    for name in (socket.gethostname(), socket.getfqdn()):
        name = (name or "").lower().rstrip(".")
        if name:
            short = name.split(".")[0]
            names.update([name, short] + ["%s.%s" % (short, s) for s in _HOME_SUFFIXES])
    return frozenset(names)


OWN_NAMES = _own_names()


def _is_this_pc(name):
    if name in OWN_NAMES:
        return True
    extra = os.environ.get("GSPRO_ALLOWED_HOSTS", "")
    if name in {n.strip().lower().rstrip(".") for n in extra.split(",") if n.strip()}:
        return True
    try:
        ip = ipaddress.ip_address(name.split("%")[0])
    except ValueError:
        return False
    # An address typed as numbers cannot be rebound; a public one means the port was
    # forwarded to the internet, which is not supported.
    return ip.is_private or ip.is_loopback or ip.is_link_local or (ip.version == 4 and ip in _SHARED_SPACE)


def _split(url):
    """(hostname, port or None) of a URL, or None if it cannot be read."""
    try:
        u = urlsplit(url)
        if not u.hostname or u.username is not None:
            return None
        return u.hostname.rstrip("."), u.port
    except ValueError:
        return None


def refusal(hosts, origins, ports):
    """Why a request is refused, or None to serve it.

    hosts, origins: every Host and Origin header sent (a list, or None for none).
    ports: the ports of the pages allowed to call this service. None checks Host only.
    """
    if not hosts or len(hosts) != 1:
        return "one Host header is required"
    host = _split("//" + hosts[0].strip())
    if host is None or not _is_this_pc(host[0]):
        return "Host %r is not this PC" % hosts[0]
    if ports is None or not origins:
        return None
    if len(origins) != 1:
        return "more than one Origin header"
    origin = origins[0].strip()
    parts = _split(origin)
    scheme = origin.split(":", 1)[0].lower()
    if parts is None or scheme not in ("http", "https"):
        return "Origin %r is not a page of this suite" % origin
    port = parts[1] or (443 if scheme == "https" else 80)
    if parts[0] != host[0] or port not in ports:
        return "Origin %r is not a page of this suite" % origin
    return None


class Guard:
    """Mix in before BaseHTTPRequestHandler: a refused request never reaches a do_ method.

    PEER_PORTS: the ports of the other services whose pages call this one. The port this
    service is listening on is always allowed. CHECK_ORIGIN = False checks Host only, for a
    service with its own list of allowed origins.
    """
    PEER_PORTS = ()
    CHECK_ORIGIN = True

    def parse_request(self):
        if not super().parse_request():
            return False
        why = self.guard_refusal()
        if why is None:
            return True
        print("[webguard] refused %s %r: %s" % (self.command, self.path, why), flush=True)
        # Read a small body first: closing on unread data can reset the connection
        # before the client sees the answer.
        length = self.headers.get("Content-Length", "")
        if length.isdigit() and int(length) <= 65536:
            self.rfile.read(int(length))
        body = json.dumps({"error": {"code": "forbidden", "message": "Refused: " + why}}).encode()
        self.send_response(403)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True
        return False

    def guard_refusal(self):
        ports = None
        if self.CHECK_ORIGIN:
            ports = (self.server.server_address[1],) + tuple(self.PEER_PORTS)
        return refusal(self.headers.get_all("Host"), self.headers.get_all("Origin"), ports)

    def cors_headers(self):
        """Let the calling page, already checked, read the answer. Never a wildcard."""
        origin = self.headers.get("Origin")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin")
