"""Who may call this service over HTTP (webguard.py): its own pages and its siblings', and
programs that send no Origin. Never another web site, nor this PC under a foreign name.

    python -m unittest discover -s tests -t .
"""
import http.client
import socket
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import supervisor  # noqa: E402



class Guarded(unittest.TestCase):
    PATH = "/"                 # a harmless GET
    PEERS = (7485,)     # the other pages that call this service

    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), supervisor.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def ask(self, method="GET", path=None, origin=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            c.putrequest(method, path or self.PATH, skip_host=True)
            c.putheader("Host", host or "127.0.0.1:%d" % self.port)
            if origin:
                c.putheader("Origin", origin)
            c.putheader("Content-Length", "0")
            c.endheaders()
            r = c.getresponse()
            r.read()
            return r.status, r.headers
        finally:
            c.close()

    def test_a_request_with_no_origin_is_served(self):
        status, headers = self.ask()
        self.assertEqual(status, 200)
        self.assertIsNone(headers["Access-Control-Allow-Origin"])

    def test_its_own_page_and_its_siblings_are_served(self):
        for port in (self.port,) + self.PEERS:
            origin = "http://127.0.0.1:%d" % port
            status, headers = self.ask(origin=origin)
            self.assertEqual(status, 200, origin)
            self.assertIn(headers["Access-Control-Allow-Origin"], (origin, None))   # never "*"

    def test_this_pc_by_its_other_names(self):
        for name in ("localhost", "192.168.1.20", "10.0.0.5", socket.gethostname()):
            self.assertEqual(self.ask(host="%s:%d" % (name, self.port))[0], 200, name)

    def test_a_foreign_origin_is_refused_whatever_the_method(self):
        # A path that does nothing, so a broken guard could not start or stop anything here.
        for method in ("GET", "POST", "OPTIONS"):
            for origin in ("http://evil.example", "http://evil.example:%d" % self.port,
                           "http://127.0.0.1:9", "null"):
                status, headers = self.ask(method, "/no-such-path", origin=origin)
                self.assertEqual(status, 403, (method, origin))
                self.assertIsNone(headers["Access-Control-Allow-Origin"])
        self.assertEqual(self.ask(origin="http://evil.example")[0], 403)

    def test_a_foreign_host_is_refused(self):
        for host in ("evil.example:%d" % self.port, "8.8.8.8"):
            self.assertEqual(self.ask(host=host)[0], 403, host)
            self.assertEqual(self.ask(host=host, origin="http://" + host)[0], 403, host)


if __name__ == "__main__":
    unittest.main()
