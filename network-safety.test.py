#!/usr/bin/env python3
"""Network safety rules for the Kodi backend.

    python3 network-safety.test.py

1. Basic-auth credentials never travel over plain HTTP outside a private or
   loopback address: literal public IPs and hostnames resolving to non-private
   IPs are refused on the connection before any bytes are written.
2. Redirects are refused rather than followed (replaying Authorization).
3. Responses over MAX_RESPONSE_BYTES are refused before parsing.
"""
import http.server
import json
import os
import socket
import sys
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import kodi  # noqa: E402


class Handler(http.server.BaseHTTPRequestHandler):
    mode = "ok"
    seen_auth = []
    caught_auth = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        if self.mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:%d/jsonrpc" % CATCH_PORT)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.mode == "big":
            body = b'{"result": {}, "pad": "' + b"x" * (kodi.MAX_RESPONSE_BYTES + 1024) + b'"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        Handler.seen_auth.append(self.headers.get("Authorization", ""))
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": []}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class CatchHandler(http.server.BaseHTTPRequestHandler):
    def _record(self):
        Handler.caught_auth.append(self.headers.get("Authorization", ""))
        body = b'{"result": []}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _record

    def log_message(self, *a):
        pass


def setUpModule():
    global SERVER, CATCH, PORT, CATCH_PORT, BASE
    SERVER = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    CATCH = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CatchHandler)
    PORT = SERVER.server_address[1]
    CATCH_PORT = CATCH.server_address[1]
    BASE = "http://127.0.0.1:%d" % PORT
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()
    threading.Thread(target=CATCH.serve_forever, daemon=True).start()


def tearDownModule():
    SERVER.shutdown()
    CATCH.shutdown()


class KodiNetworkSafety(unittest.TestCase):
    def setUp(self):
        Handler.mode = "ok"
        Handler.seen_auth.clear()
        Handler.caught_auth.clear()

    def test_loopback_http_works(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        res = kodi.rpc(ctl, "Player.GetActivePlayers", timeout=2)
        self.assertEqual(res["result"], [])
        self.assertEqual(Handler.seen_auth, ["Basic dTpw"])

    def test_public_literal_ip_over_http_is_refused(self):
        for bad in ("http://203.0.113.10:8080", "http://8.8.8.8:8080",
                    "http://0.0.0.0:8080", "http://[::ffff:8.8.8.8]:8080",
                    "file:///etc/passwd", "kodi.local:8080"):
            with self.assertRaises(kodi.EndpointRefused, msg=bad):
                kodi.rpc({"url": bad, "user": "u", "password": "p"}, "Player.GetActivePlayers", timeout=2)

    def test_dns_enforces_private_boundary_before_sending_auth(self):
        orig = socket.getaddrinfo
        try:
            for fake in (
                [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.5", PORT))],
                [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", PORT)),
                 (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.5", PORT))],
                [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:8.8.8.8", PORT, 0, 0))],
            ):
                Handler.seen_auth.clear()
                socket.getaddrinfo = lambda h, p, *a, **kw: fake
                with self.assertRaises(kodi.EndpointRefused):
                    kodi.rpc({"url": "http://kodi.local:%d" % PORT, "user": "u", "password": "p"},
                             "Player.GetActivePlayers", timeout=2)
                self.assertEqual(Handler.seen_auth, [])

            socket.getaddrinfo = lambda h, p, *a, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", PORT))
            ]
            res = kodi.rpc({"url": "http://kodi.local:%d" % PORT, "user": "u", "password": "p"},
                           "Player.GetActivePlayers", timeout=2)
            self.assertEqual(res["result"], [])
            self.assertEqual(Handler.seen_auth, ["Basic dTpw"])
        finally:
            socket.getaddrinfo = orig

    def test_redirect_is_refused_and_target_never_gets_auth(self):
        Handler.mode = "redirect"
        with self.assertRaises(kodi.Unreachable) as cm:
            kodi.rpc({"url": BASE, "user": "u", "password": "p"}, "Player.GetActivePlayers", timeout=2)
        self.assertIn("http 302", str(cm.exception))
        self.assertEqual(Handler.caught_auth, [])

    def test_oversized_response_is_refused(self):
        Handler.mode = "big"
        with self.assertRaises(kodi.EndpointRefused) as cm:
            kodi.rpc({"url": BASE, "user": "u", "password": "p"}, "Player.GetActivePlayers", timeout=5)
        self.assertIn("response too large", str(cm.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
