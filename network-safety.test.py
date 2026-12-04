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
   dimension/allocation-bounded, and cached locally so QML never fetches
   arbitrary HTTP(S) destinations or decodes oversized images.
"""
import http.server
import json
import os
import pathlib
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import quote
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import artwork  # noqa: E402
import kodi  # noqa: E402
import poll  # noqa: E402

# Minimal valid 1x1 PNG (67 bytes).
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _png_chunk(chunk_type, payload):
    crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)


def _make_png(width, height, bit_depth=8, color_type=2, extra_chunks=()):
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00\x00\x00")
    parts = [b"\x89PNG\r\n\x1a\n", _png_chunk(b"IHDR", ihdr)]
    parts.extend(extra_chunks)
    parts.append(_png_chunk(b"IDAT", idat))
    parts.append(_png_chunk(b"IEND", b""))
    return b"".join(parts)


def _make_jpeg(width, height, sof_marker=0xC0, precision=8, app1_payload=None):
    parts = [b"\xff\xd8"]
    if app1_payload is not None:
        parts.append(b"\xff\xe1" + struct.pack(">H", len(app1_payload) + 2) + app1_payload)
    # 3-component SOF segment (length = 8 + 3*3 = 17)
    sof_body = struct.pack(">BHHB", precision, height, width, 3) + (
        b"\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    )
    parts.append(bytes([0xFF, sof_marker]) + struct.pack(">H", len(sof_body) + 2) + sof_body)
    # Minimal SOS + EOI
    sos_body = b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00"
    parts.append(b"\xff\xda" + struct.pack(">H", len(sos_body) + 2) + sos_body)
    parts.append(b"\x00\xff\xd9")
    return b"".join(parts)


def _make_gif(ls_w, ls_h, frame_w=None, frame_h=None, left=0, top=0):
    fw = ls_w if frame_w is None else frame_w
    fh = ls_h if frame_h is None else frame_h
    return (
        b"GIF89a"
        + struct.pack("<HHBBB", ls_w, ls_h, 0x00, 0, 0)
        + b"\x2c"
        + struct.pack("<HHHHB", left, top, fw, fh, 0x00)
        + b"\x02\x02\x4c\x01\x00\x3b"
    )


def _make_webp_vp8(width, height):
    vp8 = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", width, height)
    body = b"WEBP" + b"VP8 " + struct.pack("<I", len(vp8)) + vp8
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _make_webp_vp8l(width, height):
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
    vp8l = b"\x2f" + struct.pack("<I", bits)
    pad = b"\x00" if (len(vp8l) & 1) else b""
    body = b"WEBP" + b"VP8L" + struct.pack("<I", len(vp8l)) + vp8l + pad
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _make_webp_vp8x(canvas_w, canvas_h, inner_chunk_fourcc, inner_payload):
    cw = canvas_w - 1
    ch = canvas_h - 1
    vp8x = bytes([
        0x00, 0x00, 0x00, 0x00,
        cw & 0xFF, (cw >> 8) & 0xFF, (cw >> 16) & 0xFF,
        ch & 0xFF, (ch >> 8) & 0xFF, (ch >> 16) & 0xFF,
    ])
    pad = b"\x00" if (len(inner_payload) & 1) else b""
    body = (
        b"WEBP"
        + b"VP8X" + struct.pack("<I", len(vp8x)) + vp8x
        + inner_chunk_fourcc + struct.pack("<I", len(inner_payload)) + inner_payload + pad
    )
    return b"RIFF" + struct.pack("<I", len(body)) + body


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    mode = "ok"
    rpc_item = None
    rpc_volume = 65
    rpc_muted = False
    rpc_paused = False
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
            return self.rfile.read(n)
        return b""

    def do_POST(self):
        raw_req = self._drain_body()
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
        result = []
        if self.mode == "playing":
            try:
                req_json = json.loads(raw_req.decode("utf-8") or "{}")
            except Exception:
                req_json = {}
            method = req_json.get("method")
            if method == "Player.GetActivePlayers":
                result = [{"playerid": 1, "type": "video"}]
            elif method == "Player.GetItem":
                result = {"item": dict(Handler.rpc_item or {})}
            elif method == "Player.GetProperties":
                result = {
                    "speed": 0 if Handler.rpc_paused else 1,
                    "time": {"hours": 0, "minutes": 5, "seconds": 12},
                    "totaltime": {"hours": 1, "minutes": 30, "seconds": 0},
                }
            elif method == "Application.GetProperties":
                result = {"volume": Handler.rpc_volume, "muted": Handler.rpc_muted}
            elif method == "Settings.GetSettingValue":
                result = {"value": False}
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode()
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
        if self.path.startswith("/poster/bomb_png"):
            body = _make_png(5000, 5000)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/poster/bomb_jpg"):
            body = _make_jpeg(4000, 3000)
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/poster/bomb_gif"):
            body = _make_gif(16, 16, frame_w=3000, frame_h=3000)
            self.send_response(200)
            self.send_header("Content-Type", "image/gif")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/poster/bomb_webp"):
            body = _make_webp_vp8l(4000, 4000)
            self.send_response(200)
            self.send_header("Content-Type", "image/webp")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/poster/ok_jpg"):
            body = _make_jpeg(120, 180)
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/poster/ok_gif"):
            body = _make_gif(120, 180)
            self.send_response(200)
            self.send_header("Content-Type", "image/gif")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/poster/ok_webp"):
            body = _make_webp_vp8(120, 180)
            self.send_response(200)
            self.send_header("Content-Type", "image/webp")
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
        Handler.rpc_item = None
        Handler.rpc_volume = 65
        Handler.rpc_muted = False
        Handler.rpc_paused = False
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

    def test_poster_bounded_raster_formats_are_accepted_and_cached(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        for path, expected_ext in (
            ("/poster/ok.png", ".png"),
            ("/poster/ok_jpg", ".jpg"),
            ("/poster/ok_gif", ".gif"),
            ("/poster/ok_webp", ".webp"),
        ):
            uri = kodi.fetch_poster(ctl, BASE + path, cache_dir=self.cache_dir)
            self.assertTrue(uri.startswith("file:///"), uri)
            self.assertTrue(uri.endswith(expected_ext), uri)
            _key, cached = kodi.cached_poster(ctl, BASE + path, cache_dir=self.cache_dir)
            self.assertEqual(cached, uri)

    def test_poster_oversized_dimensions_are_refused_before_caching(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        for path in (
            "/poster/bomb_png",
            "/poster/bomb_jpg",
            "/poster/bomb_gif",
            "/poster/bomb_webp",
        ):
            with self.assertRaises(kodi.EndpointRefused, msg=path) as cm:
                kodi.fetch_poster(ctl, BASE + path, cache_dir=self.cache_dir)
            self.assertIn("poster dimensions too large", str(cm.exception))
        self.assertEqual(os.listdir(self.cache_dir), [])

    def test_poster_image_validator_catches_tricky_containers_and_depth(self):
        # 1. Exact boundary 2048x2048 @ 8-bit (16 MiB RGBA) passes, 2049 fails.
        self.assertEqual(
            kodi._validate_poster_image(_make_png(2048, 2048)),
            (".png", 2048, 2048),
        )
        with self.assertRaises(kodi.EndpointRefused) as cm:
            kodi._validate_poster_image(_make_png(2049, 1))
        self.assertIn("poster dimensions too large", str(cm.exception))

        # 2. 16-bit PNG doubles decoded bytes/pixel: 2048x2048 -> 32 MiB > 16 MiB.
        with self.assertRaises(kodi.EndpointRefused) as cm:
            kodi._validate_poster_image(_make_png(2048, 2048, bit_depth=16, color_type=6))
        self.assertIn("poster dimensions too large", str(cm.exception))
        self.assertEqual(
            kodi._validate_poster_image(_make_png(1024, 2048, bit_depth=16, color_type=6)),
            (".png", 1024, 2048),
        )

        # 3. APNG fcTL frame larger than small IHDR must not bypass bounds.
        big_fctl = _png_chunk(b"fcTL", struct.pack(">IIIIIHHBB", 0, 3000, 3000, 0, 0, 1, 30, 0, 0))
        with self.assertRaises(kodi.EndpointRefused) as cm:
            kodi._validate_poster_image(_make_png(16, 16, extra_chunks=(big_fctl,)))
        self.assertIn("poster dimensions too large", str(cm.exception))

        # 4. JPEG with small EXIF thumbnail inside APP1 cannot mask oversized main SOF.
        thumb = _make_jpeg(16, 16)
        big_with_thumb = _make_jpeg(3000, 100, app1_payload=b"Exif\x00\x00" + thumb)
        with self.assertRaises(kodi.EndpointRefused) as cm:
            kodi._validate_poster_image(big_with_thumb)
        self.assertIn("poster dimensions too large", str(cm.exception))
        # And valid JPEG with APP1 thumbnail passes with main image dims.
        ok_with_thumb = _make_jpeg(180, 270, app1_payload=b"Exif\x00\x00" + thumb)
        self.assertEqual(kodi._validate_poster_image(ok_with_thumb), (".jpg", 180, 270))

        # 5. WebP VP8X with tiny canvas cannot hide oversized embedded VP8L or ANMF frame.
        big_vp8l_payload = b"\x2f" + struct.pack("<I", (3000 - 1) | ((3000 - 1) << 14))
        vp8x_big_vp8l = _make_webp_vp8x(16, 16, b"VP8L", big_vp8l_payload)
        with self.assertRaises(kodi.EndpointRefused) as cm:
            kodi._validate_poster_image(vp8x_big_vp8l)
        self.assertIn("poster dimensions too large", str(cm.exception))

        fw, fh = 2500 - 1, 100 - 1
        anmf_hdr = bytes([
            0, 0, 0, 0, 0, 0,
            fw & 0xFF, (fw >> 8) & 0xFF, (fw >> 16) & 0xFF,
            fh & 0xFF, (fh >> 8) & 0xFF, (fh >> 16) & 0xFF,
            0, 0, 0, 0,
        ])
        small_vp8l = b"\x2f" + struct.pack("<I", 0)
        anmf_payload = anmf_hdr + b"VP8L" + struct.pack("<I", len(small_vp8l)) + small_vp8l + b"\x00"
        vp8x_big_anmf = _make_webp_vp8x(16, 16, b"ANMF", anmf_payload)
        with self.assertRaises(kodi.EndpointRefused) as cm:
            kodi._validate_poster_image(vp8x_big_anmf)
        self.assertIn("poster dimensions too large", str(cm.exception))

        # 6. Truncated/corrupt headers with valid magic bytes are refused.
        for malformed in (
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 16,
            b"\xff\xd8\xff\xe0\x00\x10JFIF",
            b"GIF89a\x01\x00\x01\x00\x00\x00\x00",
            b"RIFF\x10\x00\x00\x00WEBP",
        ):
            with self.assertRaises(kodi.EndpointRefused, msg=malformed) as cm:
                kodi._validate_poster_image(malformed)
            self.assertIn("unsupported poster format", str(cm.exception))

    def test_cached_poster_refuses_preexisting_oversized_or_corrupt_cache_file(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        url = "%s/poster/ok.png" % BASE
        key = kodi.poster_key(url)
        os.makedirs(self.cache_dir, mode=0o700, exist_ok=True)
        poisoned = os.path.join(self.cache_dir, key + ".png")

        # Pre-existing oversized PNG in cache must never be handed to Qt.
        with open(poisoned, "wb") as fh:
            fh.write(_make_png(5000, 5000))
        os.chmod(poisoned, 0o600)
        self.assertEqual(
            kodi.cached_poster(ctl, url, cache_dir=self.cache_dir), (key, "")
        )

        # Even if renamed with a mismatched extension (JPEG bytes in .png), refuse it.
        with open(poisoned, "wb") as fh:
            fh.write(_make_jpeg(120, 180))
        self.assertEqual(
            kodi.cached_poster(ctl, url, cache_dir=self.cache_dir), (key, "")
        )

        # artwork worker also ignores oversized responses without caching anything.
        orig_env = os.environ.get("OMARCHY_KODI_CACHE_DIR")
        os.environ["OMARCHY_KODI_CACHE_DIR"] = self.cache_dir
        try:
            os.unlink(poisoned)
            Handler.mode = "playing"
            Handler.rpc_item = {
                "title": "Example Film",
                "art": {
                    "poster": "image://%s/" % quote("%s/poster/bomb_png" % BASE, safe=""),
                },
            }
            self.assertEqual(
                artwork.fetch_active_posters(ctl, deadline=time.monotonic() + 2.0), {}
            )
            self.assertEqual(os.listdir(self.cache_dir), [])
        finally:
            if orig_env is None:
                os.environ.pop("OMARCHY_KODI_CACHE_DIR", None)
            else:
                os.environ["OMARCHY_KODI_CACHE_DIR"] = orig_env

    def test_poll_poster_state_never_fetches_network_and_degrades_disallowed(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        orig_env = os.environ.get("OMARCHY_KODI_CACHE_DIR")
        os.environ["OMARCHY_KODI_CACHE_DIR"] = self.cache_dir
        try:
            wrapped_ok = "image://%s/" % quote("%s/Items/1/Images/Primary/0" % BASE, safe="")
            uri, key, pending = poll._poster_state(ctl, {"art": {"poster": wrapped_ok}})
            self.assertEqual(uri, "")
            self.assertEqual(len(key), 32)
            self.assertTrue(pending)
            self.assertEqual(Handler.seen_poster_paths, [])

            wrapped_bad = "image://%s/" % quote("https://evil.example.com/tracker.png", safe="")
            self.assertEqual(
                poll._poster_state(ctl, {"art": {"poster": wrapped_bad}}),
                ("", "", False),
            )
            self.assertEqual(Handler.seen_poster_paths, [])
        finally:
            if orig_env is None:
                os.environ.pop("OMARCHY_KODI_CACHE_DIR", None)
            else:
                os.environ["OMARCHY_KODI_CACHE_DIR"] = orig_env

    def test_poll_publishes_playback_and_volume_without_waiting_for_slow_artwork(self):
        Handler.mode = "playing"
        Handler.rpc_volume = 42
        Handler.rpc_muted = True
        Handler.rpc_paused = True
        Handler.slow_interval = 0.15
        Handler.rpc_item = {
            "title": "Example Film",
            "year": 1968,
            "file": "%s/Videos/1/stream.mkv?ApiKey=secret-test-key" % BASE,
            "art": {
                "poster": "image://%s/" % quote("%s/poster/slow" % BASE, safe=""),
            },
        }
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
            timeout=5,
        )
        elapsed = time.monotonic() - start
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertLess(elapsed, 1.0, "poll waited on slow artwork: %.2fs" % elapsed)
        self.assertEqual(Handler.seen_poster_paths, [])
        self.assertNotIn("secret-test-key", proc.stdout)
        self.assertNotIn("http://", proc.stdout)

        data = json.loads(proc.stdout.strip())
        self.assertTrue(data["ok"])
        self.assertEqual(data["volume"], 42)
        self.assertTrue(data["muted"])
        self.assertEqual(len(data["players"]), 1)
        p = data["players"][0]
        self.assertEqual(p["title"], "Example Film")
        self.assertTrue(p["paused"])
        self.assertEqual(p["poster_url"], "")
        self.assertTrue(p["poster_pending"])
        self.assertEqual(len(p["poster_key"]), 32)

    def test_artwork_worker_caches_poster_for_subsequent_polls_independently(self):
        Handler.mode = "playing"
        Handler.rpc_volume = 77
        Handler.rpc_muted = False
        Handler.rpc_paused = False
        Handler.rpc_item = {
            "title": "Example Film",
            "year": 1968,
            "file": "%s/Videos/1/stream.mkv?ApiKey=secret-test-key" % BASE,
            "art": {
                "poster": "image://%s/" % quote("%s/Items/1/Images/Primary/0" % BASE, safe=""),
            },
        }
        cfg_path = os.path.join(self.tmp.name, "config.json")
        with open(cfg_path, "w") as fh:
            json.dump({"url": BASE, "user": "u", "password": "p"}, fh)
        os.chmod(cfg_path, 0o600)

        env = os.environ.copy()
        env["OMARCHY_KODI_CONFIG"] = cfg_path
        env["OMARCHY_KODI_CACHE_DIR"] = self.cache_dir

        # 1. Initial poll publishes playback/volume immediately with zero poster fetches.
        poll1 = subprocess.run(
            ["bash", os.path.join(HERE, "backend.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(poll1.returncode, 0, poll1.stderr)
        d1 = json.loads(poll1.stdout.strip())
        self.assertTrue(d1["ok"])
        self.assertEqual(d1["players"][0]["poster_url"], "")
        self.assertTrue(d1["players"][0]["poster_pending"])
        key = d1["players"][0]["poster_key"]
        self.assertEqual(Handler.seen_poster_paths, [])

        # 2. Separate bounded artwork worker fetches, verifies, and caches locally.
        art_proc = subprocess.run(
            ["bash", os.path.join(HERE, "backend.sh"), "artwork"],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(art_proc.returncode, 0, art_proc.stderr)
        self.assertNotIn("secret-test-key", art_proc.stdout)
        self.assertNotIn("http://", art_proc.stdout)
        art_data = json.loads(art_proc.stdout.strip())
        self.assertTrue(art_data["ok"])
        self.assertIn(key, art_data["posters"])
        local_uri = art_data["posters"][key]
        self.assertTrue(local_uri.startswith("file:///"), local_uri)
        self.assertEqual(Handler.seen_poster_auth, [""])
        self.assertEqual(len(Handler.seen_poster_paths), 1)

        # 3. Subsequent poll hits the local cache directly with zero poster network I/O.
        poll2 = subprocess.run(
            ["bash", os.path.join(HERE, "backend.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(poll2.returncode, 0, poll2.stderr)
        d2 = json.loads(poll2.stdout.strip())
        self.assertEqual(d2["players"][0]["poster_url"], local_uri)
        self.assertFalse(d2["players"][0]["poster_pending"])
        self.assertEqual(len(Handler.seen_poster_paths), 1)

    def test_artwork_worker_bounds_slow_and_refuses_disallowed_posters(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        orig_env = os.environ.get("OMARCHY_KODI_CACHE_DIR")
        os.environ["OMARCHY_KODI_CACHE_DIR"] = self.cache_dir
        try:
            Handler.mode = "playing"
            Handler.slow_interval = 0.08
            Handler.rpc_item = {
                "title": "Example Film",
                "art": {
                    "poster": "image://%s/" % quote("%s/poster/slow" % BASE, safe=""),
                },
            }
            start = time.monotonic()
            posters = artwork.fetch_active_posters(ctl, deadline=time.monotonic() + 0.45)
            elapsed = time.monotonic() - start
            self.assertEqual(posters, {})
            self.assertLess(elapsed, 1.5, "artwork worker escaped deadline: %.2fs" % elapsed)

            Handler.seen_poster_paths.clear()
            Handler.rpc_item = {
                "title": "Example Film",
                "art": {
                    "poster": "image://%s/" % quote("https://evil.example.com/tracker.png", safe=""),
                },
            }
            self.assertEqual(
                artwork.fetch_active_posters(ctl, deadline=time.monotonic() + 2.0), {}
            )
            self.assertEqual(Handler.seen_poster_paths, [])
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
        self.assertIn("sourceSize.width:", qml)
        self.assertIn("sourceSize.height:", qml)
        self.assertNotIn("source: modelData.poster_url", qml)

    def test_kodi_service_qml_decouples_artwork_and_queues_post_control_refresh(self):
        with open(os.path.join(HERE, "KodiService.qml")) as fh:
            qml = fh.read()
        self.assertIn('import "PollState.js" as PollState', qml)
        self.assertIn('"/backend.sh", "artwork"', qml)
        self.assertIn('svc.requestPoll("settle")', qml)
        self.assertIn("PollState.pollExited(", qml)
        self.assertIn("PollState.pollStreamFinished(", qml)
        self.assertIn("PollState.artworkExited(", qml)
        self.assertIn("PollState.artworkStreamFinished(", qml)
        self.assertNotIn("if (!poll.running) poll.running = true", qml.split("function refresh")[1].split("function control")[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
