#!/usr/bin/env python3
"""Network safety rules for the Kodi backend.

    python3 network-safety.test.py

1. Basic-auth credentials never travel over plain HTTP outside a private or
   loopback address: literal public IPs and hostnames resolving to non-private
   IPs are refused on the connection before any bytes are written.
2. Redirects are refused rather than followed (replaying Authorization or
   escaping destination validation).
3. Responses over MAX_RESPONSE_BYTES / MAX_POSTER_BYTES are refused before
   parsing or rendering.
4. Whole-request deadlines bound slowly streaming RPC and poster responses
   (headers, bodies, chunked transfers, and backend.sh workers).
5. Poster metadata is destination-validated, byte/time-capped, raster-verified,
   and cached locally so QML never fetches arbitrary HTTP(S) destinations.
"""
import http.server
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import kodi  # noqa: E402
import poll  # noqa: E402

# Minimal valid 1x1 PNG (67 bytes).
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    mode = "ok"
    seen_auth = []
    seen_poster_paths = []
    seen_poster_auth = []
    caught_auth = []
    caught_paths = []
    slow_interval = 0.08
    slow_ticks = 40

    def _drain_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)

    def do_POST(self):
        self._drain_body()
        if self.mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:%d/jsonrpc" % CATCH_PORT)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        if self.mode == "big":
            body = b'{"result": {}, "pad": "' + b"x" * (kodi.MAX_RESPONSE_BYTES + 1024) + b'"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if self.mode == "slow_body":
            payload = b'{"jsonrpc":"2.0","id":1,"result":[]}'
            # Pad with whitespace so trickle outlasts the request deadline.
            body = b" " * max(len(payload), self.slow_ticks) + payload
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                for i in range(len(body)):
                    self.wfile.write(body[i : i + 1])
                    self.wfile.flush()
                    time.sleep(self.slow_interval)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        if self.mode == "slow_chunked":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                for _ in range(self.slow_ticks):
                    self.wfile.write(b"1\r\n \r\n")
                    self.wfile.flush()
                    time.sleep(self.slow_interval)
                tail = b'{"jsonrpc":"2.0","id":1,"result":[]}'
                self.wfile.write(("%x\r\n" % len(tail)).encode() + tail + b"\r\n0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return

        Handler.seen_auth.append(self.headers.get("Authorization", ""))
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": []}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        Handler.seen_poster_paths.append(self.path)
        Handler.seen_poster_auth.append(self.headers.get("Authorization", ""))

        if self.path.startswith("/poster/redirect"):
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:%d/poster/ok.png" % CATCH_PORT)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        if self.path.startswith("/poster/big_cl"):
            body = TINY_PNG + b"\x00" * (kodi.MAX_POSTER_BYTES + 1024)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        if self.path.startswith("/poster/big_stream"):
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(TINY_PNG)
                chunk = b"\x00" * 65536
                written = len(TINY_PNG)
                while written <= kodi.MAX_POSTER_BYTES + 65536:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    written += len(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        if self.path.startswith("/poster/slow"):
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(TINY_PNG)))
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                for i in range(len(TINY_PNG)):
                    self.wfile.write(TINY_PNG[i : i + 1])
                    self.wfile.flush()
                    time.sleep(self.slow_interval)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        if self.path.startswith("/poster/svg"):
            body = b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/poster/html"):
            body = b"<html><body>not an image</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/poster/bogus"):
            body = b"NOT_AN_IMAGE_PAYLOAD_1234567890"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(TINY_PNG)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(TINY_PNG)

    def log_message(self, *a):
        pass


class CatchHandler(http.server.BaseHTTPRequestHandler):
    def _record(self):
        Handler.caught_auth.append(self.headers.get("Authorization", ""))
        Handler.caught_paths.append(self.path)
        if self.command == "GET":
            body = TINY_PNG
            ct = "image/png"
        else:
            body = b'{"result": []}'
            ct = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _record

    def log_message(self, *a):
        pass


def _start_slow_header_server():
    """Raw TCP server that trickles HTTP response headers line by line."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    stop_ev = threading.Event()

    def _serve():
        srv.settimeout(0.2)
        while not stop_ev.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=_handle, args=(conn,), daemon=True).start()

    def _handle(conn):
        try:
            conn.settimeout(1.0)
            try:
                conn.recv(4096)
            except OSError:
                pass
            conn.sendall(b"HTTP/1.1 200 OK\r\n")
            for i in range(40):
                if stop_ev.is_set():
                    break
                conn.sendall(("X-Pad-%d: trickle\r\n" % i).encode())
                time.sleep(0.08)
            conn.sendall(b"Content-Length: 2\r\n\r\n{}")
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    return srv, stop_ev, port


def setUpModule():
    global SERVER, CATCH, PORT, CATCH_PORT, BASE, CATCH_BASE
    global SLOW_HDR_SOCK, SLOW_HDR_STOP, SLOW_HDR_PORT
    SERVER = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    CATCH = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CatchHandler)
    PORT = SERVER.server_address[1]
    CATCH_PORT = CATCH.server_address[1]
    BASE = "http://127.0.0.1:%d" % PORT
    CATCH_BASE = "http://127.0.0.1:%d" % CATCH_PORT
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()
    threading.Thread(target=CATCH.serve_forever, daemon=True).start()
    SLOW_HDR_SOCK, SLOW_HDR_STOP, SLOW_HDR_PORT = _start_slow_header_server()


def tearDownModule():
    SLOW_HDR_STOP.set()
    SLOW_HDR_SOCK.close()
    SERVER.shutdown()
    SERVER.server_close()
    CATCH.shutdown()
    CATCH.server_close()


class KodiNetworkSafety(unittest.TestCase):
    def setUp(self):
        Handler.mode = "ok"
        Handler.slow_interval = 0.08
        Handler.slow_ticks = 40
        Handler.seen_auth.clear()
        Handler.seen_poster_paths.clear()
        Handler.seen_poster_auth.clear()
        Handler.caught_auth.clear()
        Handler.caught_paths.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.cache_dir = os.path.join(self.tmp.name, "posters")

    def tearDown(self):
        self.tmp.cleanup()

    def test_loopback_http_works(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        res = kodi.rpc(ctl, "Player.GetActivePlayers", timeout=2)
        self.assertEqual(res["result"], [])
        self.assertEqual(Handler.seen_auth, ["Basic dTpw"])

    def test_public_literal_ip_over_http_is_refused(self):
        for bad in (
            "http://203.0.113.10:8080",
            "http://8.8.8.8:8080",
            "http://0.0.0.0:8080",
            "http://[::ffff:8.8.8.8]:8080",
            "file:///etc/passwd",
            "kodi.local:8080",
        ):
            with self.assertRaises(kodi.EndpointRefused, msg=bad):
                kodi.rpc(
                    {"url": bad, "user": "u", "password": "p"},
                    "Player.GetActivePlayers",
                    timeout=2,
                )

    def test_dns_enforces_private_boundary_before_sending_auth(self):
        orig = socket.getaddrinfo
        try:
            for fake in (
                [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.5", PORT))],
                [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", PORT)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.5", PORT)),
                ],
                [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:8.8.8.8", PORT, 0, 0))],
            ):
                Handler.seen_auth.clear()
                socket.getaddrinfo = lambda h, p, *a, **kw: fake
                with self.assertRaises(kodi.EndpointRefused):
                    kodi.rpc(
                        {"url": "http://kodi.local:%d" % PORT, "user": "u", "password": "p"},
                        "Player.GetActivePlayers",
                        timeout=2,
                    )
                self.assertEqual(Handler.seen_auth, [])

            socket.getaddrinfo = lambda h, p, *a, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", PORT))
            ]
            res = kodi.rpc(
                {"url": "http://kodi.local:%d" % PORT, "user": "u", "password": "p"},
                "Player.GetActivePlayers",
                timeout=2,
            )
            self.assertEqual(res["result"], [])
            self.assertEqual(Handler.seen_auth, ["Basic dTpw"])
        finally:
            socket.getaddrinfo = orig

    def test_redirect_is_refused_and_target_never_gets_auth(self):
        Handler.mode = "redirect"
        with self.assertRaises(kodi.Unreachable) as cm:
            kodi.rpc(
                {"url": BASE, "user": "u", "password": "p"},
                "Player.GetActivePlayers",
                timeout=2,
            )
        self.assertIn("http 302", str(cm.exception))
        self.assertEqual(Handler.caught_auth, [])

    def test_oversized_response_is_refused(self):
        Handler.mode = "big"
        with self.assertRaises(kodi.EndpointRefused) as cm:
            kodi.rpc(
                {"url": BASE, "user": "u", "password": "p"},
                "Player.GetActivePlayers",
                timeout=5,
            )
        self.assertIn("response too large", str(cm.exception))

    def test_slow_streaming_rpc_body_enforces_whole_request_deadline(self):
        Handler.mode = "slow_body"
        start = time.monotonic()
        with self.assertRaises(kodi.Unreachable) as cm:
            kodi.rpc(
                {"url": BASE, "user": "u", "password": "p"},
                "Player.GetActivePlayers",
                timeout=0.45,
            )
        elapsed = time.monotonic() - start
        self.assertEqual(str(cm.exception), "timed out")
        self.assertLess(elapsed, 1.5, "slow body escaped whole-request deadline: %.2fs" % elapsed)

    def test_slow_streaming_chunked_rpc_enforces_whole_request_deadline(self):
        Handler.mode = "slow_chunked"
        start = time.monotonic()
        with self.assertRaises(kodi.Unreachable) as cm:
            kodi.rpc(
                {"url": BASE, "user": "u", "password": "p"},
                "Player.GetActivePlayers",
                timeout=0.45,
            )
        elapsed = time.monotonic() - start
        self.assertEqual(str(cm.exception), "timed out")
        self.assertLess(elapsed, 1.5, "slow chunked body escaped deadline: %.2fs" % elapsed)

    def test_slow_streaming_rpc_headers_enforce_whole_request_deadline(self):
        start = time.monotonic()
        with self.assertRaises(kodi.Unreachable) as cm:
            kodi.rpc(
                {"url": "http://127.0.0.1:%d" % SLOW_HDR_PORT, "user": "u", "password": "p"},
                "Player.GetActivePlayers",
                timeout=0.45,
            )
        elapsed = time.monotonic() - start
        self.assertEqual(str(cm.exception), "timed out")
        self.assertLess(elapsed, 1.5, "slow headers escaped deadline: %.2fs" % elapsed)

    def test_shared_deadline_caps_rpc_even_with_long_timeout(self):
        Handler.mode = "slow_body"
        start = time.monotonic()
        with self.assertRaises(kodi.Unreachable) as cm:
            kodi.rpc(
                {"url": BASE, "user": "u", "password": "p"},
                "Player.GetActivePlayers",
                timeout=10.0,
                deadline=time.monotonic() + 0.35,
            )
        elapsed = time.monotonic() - start
        self.assertEqual(str(cm.exception), "timed out")
        self.assertLess(elapsed, 1.2)

    def test_backend_sh_enforces_deadline_on_slow_rpc_stream(self):
        Handler.mode = "slow_body"
        Handler.slow_interval = 0.25
        Handler.slow_ticks = 40
        cfg_path = os.path.join(self.tmp.name, "config.json")
        with open(cfg_path, "w") as fh:
            json.dump({"url": BASE, "user": "u", "password": "p"}, fh)
        os.chmod(cfg_path, 0o600)

        env = os.environ.copy()
        env["OMARCHY_KODI_CONFIG"] = cfg_path
        env["OMARCHY_KODI_CACHE_DIR"] = self.cache_dir

        start = time.monotonic()
        proc = subprocess.run(
            ["bash", os.path.join(HERE, "backend.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=12,
        )
        elapsed = time.monotonic() - start
        self.assertNotEqual(proc.returncode, 0)
        data = json.loads(proc.stdout.strip())
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "timed out")
        self.assertLess(elapsed, 8.0, "backend.sh hung past deadline: %.2fs" % elapsed)

    def test_poster_same_origin_as_kodi_is_fetched_without_auth_and_cached(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        poster_url = "%s/Items/1/Images/Primary/0?maxHeight=180" % BASE

        uri1 = kodi.fetch_poster(ctl, poster_url, cache_dir=self.cache_dir)
        self.assertTrue(uri1.startswith("file:///"), uri1)
        path = pathlib.Path(uri1[len("file://") :])
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), TINY_PNG)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(Handler.seen_poster_auth, [""])
        self.assertEqual(len(Handler.seen_poster_paths), 1)

        # Second fetch hits the local cache without hitting the network again.
        uri2 = kodi.fetch_poster(ctl, poster_url, cache_dir=self.cache_dir)
        self.assertEqual(uri2, uri1)
        self.assertEqual(len(Handler.seen_poster_paths), 1)

    def test_poster_same_origin_as_stream_allowed_when_kodi_local(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        stream_url = "%s/Videos/1/stream.mkv" % CATCH_BASE
        poster_url = "%s/Items/1/Images/Primary/0" % CATCH_BASE

        uri = kodi.fetch_poster(ctl, poster_url, stream_url=stream_url, cache_dir=self.cache_dir)
        self.assertTrue(uri.startswith("file:///"))
        self.assertEqual(Handler.caught_paths, ["/Items/1/Images/Primary/0"])
        self.assertEqual(Handler.caught_auth, [""])

    def test_poster_disallowed_destinations_are_refused(self):
        local_ctl = {"url": BASE, "user": "u", "password": "p"}
        lan_ctl = {"url": "http://10.20.30.10:8080", "user": "u", "password": "p"}

        # 1. Arbitrary external HTTP/HTTPS and unrelated local origins.
        for bad in (
            "https://evil.example.com/poster.png",
            "http://evil.example.com/poster.png",
            "%s/poster/ok.png" % CATCH_BASE,
            "http://user:pass@127.0.0.1:%d/poster/ok.png" % PORT,
            "file:///etc/passwd",
            "javascript:alert(1)",
            "http://127.0.0.1:%d/poster/ok.png\r\nX-Injected: 1" % PORT,
        ):
            with self.assertRaises(kodi.EndpointRefused, msg=bad):
                kodi.fetch_poster(local_ctl, bad, cache_dir=self.cache_dir)
        self.assertEqual(Handler.caught_paths, [])

        # 2. Remote LAN Kodi must NOT allow stream-matched poster SSRF to
        #    desktop loopback or link-local cloud metadata.
        for target in (
            "%s/poster/ok.png" % CATCH_BASE,
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]:8096/poster.png",
            "http://203.0.113.5:8096/poster.png",
        ):
            with self.assertRaises(kodi.EndpointRefused, msg=target):
                kodi.fetch_poster(
                    lan_ctl, target, stream_url=target, cache_dir=self.cache_dir
                )
        self.assertEqual(Handler.caught_paths, [])

        # 3. Even over HTTPS, a stream-matched hostname resolving to a public IP
        #    must be refused (prevents a compromised Kodi from beaconing out).
        orig = socket.getaddrinfo
        try:
            socket.getaddrinfo = lambda h, p, *a, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.5", 443))
            ]
            with self.assertRaises(kodi.EndpointRefused):
                kodi.fetch_poster(
                    lan_ctl,
                    "https://evil.example.com/poster.png",
                    stream_url="https://evil.example.com/stream.mkv",
                    cache_dir=self.cache_dir,
                )
        finally:
            socket.getaddrinfo = orig

    def test_poster_explicit_poster_origins_config(self):
        ctl = {
            "url": BASE,
            "user": "u",
            "password": "p",
            "poster_origins": [CATCH_BASE],
        }
        uri = kodi.fetch_poster(
            ctl, "%s/poster/ok.png" % CATCH_BASE, cache_dir=self.cache_dir
        )
        self.assertTrue(uri.startswith("file:///"))
        self.assertEqual(Handler.caught_paths, ["/poster/ok.png"])

        # Malformed poster_origins in config.json is rejected.
        bad_cfg = os.path.join(self.tmp.name, "bad.json")
        with open(bad_cfg, "w") as fh:
            json.dump({"url": BASE, "poster_origins": ["file:///etc/passwd"]}, fh)
        with self.assertRaises(kodi.ConfigError):
            kodi.load_config(bad_cfg)

    def test_poster_redirect_is_refused(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        with self.assertRaises(kodi.Unreachable) as cm:
            kodi.fetch_poster(
                ctl, "%s/poster/redirect" % BASE, cache_dir=self.cache_dir
            )
        self.assertIn("http 302", str(cm.exception))
        self.assertEqual(Handler.caught_paths, [])

    def test_poster_oversized_download_is_refused(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        for path in ("/poster/big_cl", "/poster/big_stream"):
            with self.assertRaises(kodi.EndpointRefused, msg=path) as cm:
                kodi.fetch_poster(ctl, BASE + path, cache_dir=self.cache_dir)
            self.assertIn("response too large", str(cm.exception))
        self.assertEqual(os.listdir(self.cache_dir), [])

    def test_poster_slow_stream_enforces_whole_request_deadline(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        start = time.monotonic()
        with self.assertRaises(kodi.Unreachable) as cm:
            kodi.fetch_poster(
                ctl, "%s/poster/slow" % BASE, timeout=0.45, cache_dir=self.cache_dir
            )
        elapsed = time.monotonic() - start
        self.assertEqual(str(cm.exception), "timed out")
        self.assertLess(elapsed, 1.5)
        self.assertEqual(os.listdir(self.cache_dir), [])

    def test_poster_non_raster_payloads_are_refused(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        for path in ("/poster/svg", "/poster/html", "/poster/bogus"):
            with self.assertRaises(kodi.EndpointRefused, msg=path) as cm:
                kodi.fetch_poster(ctl, BASE + path, cache_dir=self.cache_dir)
            self.assertIn("unsupported poster format", str(cm.exception))
        self.assertEqual(os.listdir(self.cache_dir), [])

    def test_poll_poster_returns_local_file_and_degrades_on_disallowed_url(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        orig_env = os.environ.get("OMARCHY_KODI_CACHE_DIR")
        os.environ["OMARCHY_KODI_CACHE_DIR"] = self.cache_dir
        try:
            wrapped_ok = "image://%s/" % quote("%s/Items/1/Images/Primary/0" % BASE, safe="")
            local_uri = poll._poster(ctl, {"art": {"poster": wrapped_ok}})
            self.assertTrue(local_uri.startswith("file:///"), local_uri)
            self.assertFalse(local_uri.startswith(("http://", "https://")))

            wrapped_bad = "image://%s/" % quote("https://evil.example.com/tracker.png", safe="")
            self.assertEqual(poll._poster(ctl, {"art": {"poster": wrapped_bad}}), "")
        finally:
            if orig_env is None:
                os.environ.pop("OMARCHY_KODI_CACHE_DIR", None)
            else:
                os.environ["OMARCHY_KODI_CACHE_DIR"] = orig_env

    def test_panel_qml_guards_poster_source_to_local_file_scheme(self):
        with open(os.path.join(HERE, "Panel.qml")) as fh:
            qml = fh.read()
        self.assertIn("function safePosterUrl(", qml)
        self.assertIn('u.indexOf("file:///") === 0', qml)
        self.assertIn("root.safePosterUrl(modelData.poster_url)", qml)
        self.assertNotIn("source: modelData.poster_url", qml)


if __name__ == "__main__":
    unittest.main(verbosity=2)
