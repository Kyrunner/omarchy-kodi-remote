#!/usr/bin/env python3
"""Network safety rules for the Kodi backend.

    python3 network-safety.test.py

1. Basic-auth credentials never travel over plain HTTP outside a loopback
   address (`127.0.0.0/8`, `::1`): literal non-loopback IPs (including RFC 1918
   and public IPs) and hostnames resolving to non-loopback IPs are refused on
   the connection before any bytes are written; unauthenticated plain HTTP is
   limited to RFC 1918 LAN, IPv6 ULA, and loopback (no link-local or CGNAT).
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

# Minimal valid 1x1 red RGB PNG (67 bytes, verified CRC32 on every chunk).
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _png_chunk(chunk_type, payload):
    crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)


def _make_png(
    width,
    height,
    bit_depth=8,
    color_type=2,
    interlace=0,
    extra_chunks=(),
    post_idat_chunks=(),
    valid_idat=True,
    idat_raw=None,
    trailing=b"",
):
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, interlace)
    if idat_raw is not None:
        raw_scanlines = idat_raw
    elif valid_idat:
        expected = kodi._png_expected_raw_bytes(width, height, bit_depth, color_type, interlace)
        raw_scanlines = b"\x00" * expected
    else:
        raw_scanlines = b"\x00\x00\x00\x00"
    idat = zlib.compress(raw_scanlines, level=1)
    parts = [b"\x89PNG\r\n\x1a\n", _png_chunk(b"IHDR", ihdr)]
    if color_type == 3 and not any(c[4:8] == b"PLTE" for c in extra_chunks):
        parts.append(_png_chunk(b"PLTE", b"\x00\x00\x00\xff\xff\xff"))
    parts.extend(extra_chunks)
    parts.append(_png_chunk(b"IDAT", idat))
    parts.extend(post_idat_chunks)
    parts.append(_png_chunk(b"IEND", b""))
    if trailing:
        parts.append(trailing)
    return b"".join(parts)


def _make_jpeg(
    width,
    height,
    sof_marker=0xC0,
    precision=8,
    components=3,
    app1_payload=None,
    extra_segments=(),
    scans=1,
    scan_data=b"\x00",
    trailing=b"",
):
    parts = [b"\xff\xd8"]
    if app1_payload is not None:
        parts.append(b"\xff\xe1" + struct.pack(">H", len(app1_payload) + 2) + app1_payload)
    for seg in extra_segments:
        parts.append(seg)
    comp_bytes = b"".join(bytes((i + 1, 0x11, 0)) for i in range(components))
    sof_body = struct.pack(">BHHB", precision, height, width, components) + comp_bytes
    parts.append(bytes([0xFF, sof_marker]) + struct.pack(">H", len(sof_body) + 2) + sof_body)
    sos_comps = b"".join(bytes((i + 1, 0x00)) for i in range(components))
    sos_body = bytes([components]) + sos_comps + b"\x00\x3f\x00"
    sos_hdr = b"\xff\xda" + struct.pack(">H", len(sos_body) + 2) + sos_body
    for _ in range(scans):
        parts.append(sos_hdr)
        parts.append(scan_data)
    parts.append(b"\xff\xd9")
    if trailing:
        parts.append(trailing)
    return b"".join(parts)


def _make_gif(
    ls_w,
    ls_h,
    frame_w=None,
    frame_h=None,
    left=0,
    top=0,
    extensions=(),
    frames=1,
    lzw_min=2,
    trailing=b"",
):
    fw = ls_w if frame_w is None else frame_w
    fh = ls_h if frame_h is None else frame_h
    parts = [b"GIF89a", struct.pack("<HHBBB", ls_w, ls_h, 0x00, 0, 0)]
    parts.extend(extensions)
    frame = (
        b"\x2c"
        + struct.pack("<HHHHB", left, top, fw, fh, 0x00)
        + bytes([lzw_min])
        + b"\x02\x4c\x01\x00"
    )
    for _ in range(frames):
        parts.append(frame)
    parts.append(b"\x3b")
    if trailing:
        parts.append(trailing)
    return b"".join(parts)


def _make_webp_vp8(width, height, trailing=b""):
    vp8 = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", width, height)
    body = b"WEBP" + b"VP8 " + struct.pack("<I", len(vp8)) + vp8
    return b"RIFF" + struct.pack("<I", len(body)) + body + trailing


def _make_webp_vp8l(width, height, trailing=b""):
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
    vp8l = b"\x2f" + struct.pack("<I", bits)
    pad = b"\x00" if (len(vp8l) & 1) else b""
    body = b"WEBP" + b"VP8L" + struct.pack("<I", len(vp8l)) + vp8l + pad
    return b"RIFF" + struct.pack("<I", len(body)) + body + trailing


def _make_webp_vp8x(
    canvas_w,
    canvas_h,
    inner_chunk_fourcc=None,
    inner_payload=None,
    *,
    flags=0x00,
    extra_chunks=(),
    trailing=b"",
):
    cw = canvas_w - 1
    ch = canvas_h - 1
    vp8x = bytes([
        flags, 0x00, 0x00, 0x00,
        cw & 0xFF, (cw >> 8) & 0xFF, (cw >> 16) & 0xFF,
        ch & 0xFF, (ch >> 8) & 0xFF, (ch >> 16) & 0xFF,
    ])
    parts = [b"WEBP", b"VP8X" + struct.pack("<I", len(vp8x)) + vp8x]
    all_chunks = list(extra_chunks)
    if inner_chunk_fourcc is not None and inner_payload is not None:
        all_chunks.append((inner_chunk_fourcc, inner_payload))
    for fourcc, payload in all_chunks:
        pad = b"\x00" if (len(payload) & 1) else b""
        parts.append(fourcc + struct.pack("<I", len(payload)) + payload + pad)
    body = b"".join(parts)
    return b"RIFF" + struct.pack("<I", len(body)) + body + trailing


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
            body = _make_png(5000, 5000, valid_idat=False)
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

    def test_remote_uses_only_the_validated_base_url(self):
        cfg = pathlib.Path(self.tmp.name) / "config.json"
        for url, expected in (
            ("http://kodi.local:8080", "http://kodi.local:8080/#remote"),
            ("https://example.org:8443/kodi/", "https://example.org:8443/kodi/#remote"),
            ("https://user:secret@example.org", ""),
            ("https://example.org/?token=secret", ""),
            ("file:///tmp/remote", ""),
        ):
            with self.subTest(url=url):
                cfg.write_text(json.dumps({"url": url, "user": "test", "password": "secret"}))
                result = subprocess.run(
                    [sys.executable, "-B", os.path.join(HERE, "remote.py")],
                    env=dict(os.environ, OMARCHY_KODI_CONFIG=str(cfg)),
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.returncode, 0 if expected else 1)
                self.assertEqual(result.stdout.strip(), expected)
                self.assertEqual(result.stderr, "")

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
            kodi._validate_poster_image(_make_png(2049, 1, valid_idat=False))
        self.assertIn("poster dimensions too large", str(cm.exception))

        # 2. 16-bit PNG doubles decoded bytes/pixel: 2048x2048 -> 32 MiB > 16 MiB.
        with self.assertRaises(kodi.EndpointRefused) as cm:
            kodi._validate_poster_image(_make_png(2048, 2048, bit_depth=16, color_type=6, valid_idat=False))
        self.assertIn("poster dimensions too large", str(cm.exception))
        self.assertEqual(
            kodi._validate_poster_image(_make_png(1024, 2048, bit_depth=16, color_type=6)),
            (".png", 1024, 2048),
        )

        # 3. APNG chunks (fcTL/acTL/fdAT) are rejected outright (static-only).
        big_fctl = _png_chunk(b"fcTL", struct.pack(">IIIIIHHBB", 0, 3000, 3000, 0, 0, 1, 30, 0, 0))
        with self.assertRaises(kodi.EndpointRefused) as cm:
            kodi._validate_poster_image(_make_png(16, 16, extra_chunks=(big_fctl,)))
        self.assertIn("unsupported poster format", str(cm.exception))

        # 4. JPEG with small EXIF thumbnail inside APP1 cannot mask oversized main SOF.
        thumb = _make_jpeg(16, 16)
        big_with_thumb = _make_jpeg(3000, 100, app1_payload=b"Exif\x00\x00" + thumb)
        with self.assertRaises(kodi.EndpointRefused) as cm:
            kodi._validate_poster_image(big_with_thumb)
        self.assertIn("poster dimensions too large", str(cm.exception))
        # And valid JPEG with APP1 thumbnail passes with APP1 stripped.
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
        self.assertIn("unsupported poster format", str(cm.exception))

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
            fh.write(_make_png(5000, 5000, valid_idat=False))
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

        # Pre-existing oversized PNG was evicted, and artwork worker ignores oversized responses.
        orig_env = os.environ.get("OMARCHY_KODI_CACHE_DIR")
        os.environ["OMARCHY_KODI_CACHE_DIR"] = self.cache_dir
        try:
            if os.path.exists(poisoned):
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
        self.assertIn(r"/^file:\/\/\/[^\x00-\x1f?#]+\/[0-9a-f]{32}\.(jpg|png|webp|gif)$/", qml)
        self.assertIn('lower.indexOf("..")', qml)
        self.assertIn('lower.indexOf("%2e")', qml)
        self.assertIn('lower.indexOf("%2f")', qml)
        self.assertIn('lower.indexOf("%5c")', qml)
        self.assertIn("root.safePosterUrl(modelData.poster_url)", qml)
        self.assertIn("sourceSize.width:", qml)
        self.assertIn("sourceSize.height:", qml)
        self.assertIn("text: modelData.title || \"\"", qml)
        self.assertIn("elide: Text.ElideRight", qml)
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
        self.assertIn("id: pollWatchdog", qml)
        self.assertIn("id: artworkWatchdog", qml)
        self.assertIn("id: actionWatchdog", qml)
        self.assertIn("id: actionExitRecovery", qml)
        self.assertIn("PollState.pollTimedOut(", qml)
        self.assertIn("PollState.artworkTimedOut(", qml)
        self.assertIn("PollState.controlTimedOut(", qml)
        self.assertIn(".replace(/[<>]/g, \"\")", qml)
        self.assertNotIn("if (!poll.running) poll.running = true", qml.split("function refresh")[1].split("function control")[0])

    def test_png_sanitization_strips_metadata_and_rejects_bombs_apng_and_corruption(self):
        # 1. Ancillary metadata chunks (tEXt, zTXt, iTXt, iCCP, eXIf, pHYs) are stripped completely.
        meta_chunks = (
            _png_chunk(b"tEXt", b"Comment\x00secret-meta"),
            _png_chunk(b"zTXt", b"Author\x00\x00" + zlib.compress(b"A" * 8192)),
            _png_chunk(b"iTXt", b"XML\x00\x00\x00\x00\x00<script/>"),
            _png_chunk(b"iCCP", b"ICC\x00\x00" + zlib.compress(b"B" * 8192)),
            _png_chunk(b"eXIf", b"Exif\x00\x00GPS"),
            _png_chunk(b"pHYs", struct.pack(">IIB", 2835, 2835, 1)),
        )
        dirty = _make_png(4, 4, extra_chunks=meta_chunks)
        res = kodi._sanitize_poster_image(dirty)
        self.assertIsNotNone(res)
        ext, clean = res
        self.assertEqual(ext, ".png")
        for tag in (b"tEXt", b"zTXt", b"iTXt", b"iCCP", b"eXIf", b"pHYs"):
            self.assertNotIn(tag, clean)
        self.assertEqual(kodi._sanitize_poster_image(clean), (".png", clean))

        # 2. Valid Adam7 interlaced PNGs (various odd/small sizes) pass.
        for w, h in ((1, 1), (7, 5), (13, 9), (16, 16)):
            interlaced = _make_png(w, h, interlace=1)
            out = kodi._sanitize_poster_image(interlaced)
            self.assertIsNotNone(out, (w, h))
            self.assertEqual(out[1], interlaced)

        # 3. Valid indexed PNG keeps PLTE + tRNS and strips tEXt.
        plte = _png_chunk(b"PLTE", b"\x00\x00\x00\x11\x22\x33\x44\x55\x66")
        trns = _png_chunk(b"tRNS", b"\x00\xff")
        idx_png = _make_png(
            4, 4, bit_depth=2, color_type=3,
            extra_chunks=(plte, trns, _png_chunk(b"tEXt", b"k\x00v")),
        )
        out = kodi._sanitize_poster_image(idx_png)
        self.assertIsNotNone(out)
        self.assertIn(b"PLTE", out[1])
        self.assertIn(b"tRNS", out[1])
        self.assertNotIn(b"tEXt", out[1])

        # 4. Invalid PLTE / tRNS placement or sizing is rejected.
        self.assertIsNone(kodi._sanitize_poster_image(
            _make_png(4, 4, color_type=0, extra_chunks=(plte,))
        ))
        self.assertIsNone(kodi._sanitize_poster_image(
            _make_png(4, 4, color_type=6, extra_chunks=(trns,))
        ))
        self.assertIsNone(kodi._sanitize_poster_image(
            _make_png(4, 4, bit_depth=2, color_type=3, extra_chunks=(trns, plte))
        ))

        # 5. IDAT decompression bomb (16x16 header, IDAT expands to 256 KiB) is rejected.
        idat_bomb = _make_png(16, 16, idat_raw=b"\x00" * (256 * 1024))
        self.assertIsNone(kodi._sanitize_poster_image(idat_bomb))

        # 6. Truncated IDAT (too few scanline bytes) is rejected.
        short_idat = _make_png(16, 16, idat_raw=b"\x00" * 10)
        self.assertIsNone(kodi._sanitize_poster_image(short_idat))

        # 7. Non-contiguous IDAT (chunk between two IDATs) is rejected.
        raw_1x1 = zlib.compress(b"\x00\x00\x00\x00")
        non_contig = (
            b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + _png_chunk(b"IDAT", raw_1x1[:5])
            + _png_chunk(b"tEXt", b"a\x00b")
            + _png_chunk(b"IDAT", raw_1x1[5:])
            + _png_chunk(b"IEND", b"")
        )
        self.assertIsNone(kodi._sanitize_poster_image(non_contig))

        # 8. Corrupted CRC32 on kept chunk is rejected.
        bad_crc = bytearray(TINY_PNG)
        bad_crc[-1] ^= 0xFF
        self.assertIsNone(kodi._sanitize_poster_image(bytes(bad_crc)))

        # 9. APNG chunks (acTL, fcTL, fdAT) and trailing bytes after IEND are rejected.
        for apng_chunk in (
            _png_chunk(b"acTL", struct.pack(">II", 2, 0)),
            _png_chunk(b"fcTL", struct.pack(">IIIIIHHBB", 0, 4, 4, 0, 0, 1, 30, 0, 0)),
            _png_chunk(b"fdAT", struct.pack(">I", 1) + b"\x00"),
        ):
            self.assertIsNone(kodi._sanitize_poster_image(_make_png(4, 4, extra_chunks=(apng_chunk,))))
        self.assertIsNone(kodi._sanitize_poster_image(_make_png(4, 4, trailing=b"PK\x03\x04")))

    def test_jpeg_sanitization_strips_metadata_and_enforces_scan_and_marker_rules(self):
        # 1. APP0..APP15 and COM segments are stripped completely.
        app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
        app1 = b"\xff\xe1" + struct.pack(">H", 14) + b"Exif\x00\x00SECRET"
        app13 = b"\xff\xed" + struct.pack(">H", 10) + b"IPTC1234"
        com = b"\xff\xfe" + struct.pack(">H", 12) + b"comment123"
        dirty = _make_jpeg(64, 64, extra_segments=(app0, app1, app13, com))
        out = kodi._sanitize_poster_image(dirty)
        self.assertIsNotNone(out)
        ext, clean = out
        self.assertEqual(ext, ".jpg")
        for needle in (b"JFIF", b"Exif", b"SECRET", b"IPTC", b"comment123"):
            self.assertNotIn(needle, clean)
        self.assertEqual(kodi._sanitize_poster_image(clean), (".jpg", clean))

        # 2. Progressive JPEG (0xC2) with stuffed 0xFF 0x00 and RST0 (0xFF 0xD0) passes up to 16 scans.
        prog_ok = _make_jpeg(
            64, 64, sof_marker=0xC2, scans=16, scan_data=b"\x12\xff\x00\x34\xff\xd0\x56"
        )
        self.assertIsNotNone(kodi._sanitize_poster_image(prog_ok))
        # > 16 scans rejected.
        prog_too_many = _make_jpeg(64, 64, sof_marker=0xC2, scans=17)
        self.assertIsNone(kodi._sanitize_poster_image(prog_too_many))

        # 3. DNL (0xDC), SOF after SOS, lossless/arithmetic SOF, 12-bit precision, trailing bytes rejected.
        dnl = b"\xff\xdc\x00\x04\x00\x40"
        self.assertIsNone(kodi._sanitize_poster_image(_make_jpeg(64, 64, extra_segments=(dnl,))))
        self.assertIsNone(kodi._sanitize_poster_image(_make_jpeg(64, 64, sof_marker=0xC3)))
        self.assertIsNone(kodi._sanitize_poster_image(_make_jpeg(64, 64, sof_marker=0xC9)))
        self.assertIsNone(kodi._sanitize_poster_image(_make_jpeg(64, 64, precision=12)))
        self.assertIsNone(kodi._sanitize_poster_image(_make_jpeg(64, 64, trailing=b"\x00")))

        # SOF after SOS rejected.
        base = _make_jpeg(64, 64)[:-2]
        sof_dup = b"\xff\xc0\x00\x11\x08\x00\x40\x00\x40\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00"
        self.assertIsNone(kodi._sanitize_poster_image(base + sof_dup + b"\xff\xd9"))

    def test_webp_sanitization_strips_metadata_and_rejects_animated_and_mismatch(self):
        vp8_64 = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", 64, 64)
        vp8l_64 = b"\x2f" + struct.pack("<I", (64 - 1) | ((64 - 1) << 14))

        # 1. VP8X + ICCP + EXIF + XMP + VP8 -> rebuilt as clean simple VP8 container.
        dirty_vp8 = _make_webp_vp8x(
            64, 64, b"VP8 ", vp8_64,
            flags=0x2C,  # ICCP + EXIF + XMP
            extra_chunks=((b"ICCP", b"icc-prof"), (b"EXIF", b"exif-data"), (b"XMP ", b"<xmp/>")),
        )
        out = kodi._sanitize_poster_image(dirty_vp8)
        self.assertIsNotNone(out)
        self.assertEqual(out[0], ".webp")
        self.assertEqual(out[1], _make_webp_vp8(64, 64))
        for tag in (b"VP8X", b"ICCP", b"EXIF", b"XMP "):
            self.assertNotIn(tag, out[1])

        # 2. VP8X + EXIF + VP8L -> rebuilt as clean simple VP8L container.
        dirty_vp8l = _make_webp_vp8x(
            64, 64, b"VP8L", vp8l_64,
            flags=0x08,
            extra_chunks=((b"EXIF", b"exif-data"),),
        )
        out_l = kodi._sanitize_poster_image(dirty_vp8l)
        self.assertIsNotNone(out_l)
        self.assertEqual(out_l[1], _make_webp_vp8l(64, 64))

        # 3. VP8X (alpha + EXIF) + ALPH + VP8 -> rebuilt as VP8X(0x10 alpha-only) + ALPH + VP8.
        dirty_alpha = _make_webp_vp8x(
            64, 64, b"VP8 ", vp8_64,
            flags=0x18,  # Alpha + EXIF
            extra_chunks=((b"ALPH", b"\x00\x01\x02\x03"), (b"EXIF", b"secret")),
        )
        out_a = kodi._sanitize_poster_image(dirty_alpha)
        self.assertIsNotNone(out_a)
        self.assertIn(b"VP8X", out_a[1])
        self.assertIn(b"ALPH", out_a[1])
        self.assertNotIn(b"EXIF", out_a[1])
        self.assertEqual(out_a[1][20], 0x10)
        self.assertEqual(kodi._sanitize_poster_image(out_a[1]), out_a)

        # 4. Animated WebP (VP8X anim bit 0x02 or ANIM chunk), reserved bits, dim mismatch, trailing bytes rejected.
        self.assertIsNone(kodi._sanitize_poster_image(
            _make_webp_vp8x(64, 64, b"VP8 ", vp8_64, flags=0x02)
        ))
        self.assertIsNone(kodi._sanitize_poster_image(
            _make_webp_vp8x(64, 64, b"VP8 ", vp8_64, extra_chunks=((b"ANIM", b"\x00" * 6),))
        ))
        self.assertIsNone(kodi._sanitize_poster_image(
            _make_webp_vp8x(64, 64, b"VP8 ", vp8_64, flags=0x80)
        ))
        self.assertIsNone(kodi._sanitize_poster_image(
            _make_webp_vp8x(32, 32, b"VP8 ", vp8_64)  # bitstream 64x64 != canvas 32x32
        ))
        self.assertIsNone(kodi._sanitize_poster_image(_make_webp_vp8(64, 64, trailing=b"\x00")))

    def test_gif_sanitization_strips_extensions_and_rejects_animated_and_bad_lzw(self):
        gce = b"\x21\xf9\x04\x01\x00\x00\x00\x00"
        comment = b"\x21\xfe\x06secret\x00"
        netscape = b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"
        dirty = _make_gif(32, 32, extensions=(comment, netscape, gce))
        out = kodi._sanitize_poster_image(dirty)
        self.assertIsNotNone(out)
        ext, clean = out
        self.assertEqual(ext, ".gif")
        self.assertNotIn(b"secret", clean)
        self.assertNotIn(b"NETSCAPE", clean)
        self.assertIn(gce, clean)
        self.assertEqual(kodi._sanitize_poster_image(clean), (".gif", clean))

        # Multi-frame animated GIF rejected.
        self.assertIsNone(kodi._sanitize_poster_image(_make_gif(32, 32, frames=2)))
        # Malformed GCE (size != 4) rejected.
        bad_gce = b"\x21\xf9\x03\x01\x00\x00\x00"
        self.assertIsNone(kodi._sanitize_poster_image(_make_gif(32, 32, extensions=(bad_gce,))))
        # Invalid LZW min code size (<2 or >8) rejected.
        self.assertIsNone(kodi._sanitize_poster_image(_make_gif(32, 32, lzw_min=1)))
        self.assertIsNone(kodi._sanitize_poster_image(_make_gif(32, 32, lzw_min=9)))
        # Trailing bytes after 0x3B rejected.
        self.assertIsNone(kodi._sanitize_poster_image(_make_gif(32, 32, trailing=b"junk")))

    def test_bounded_dns_and_bounded_tls_handshake(self):
        # 1. Hanging DNS lookup is bounded by deadline.
        orig = socket.getaddrinfo
        unblock = threading.Event()
        try:
            def _slow_dns(host, port, *a, **kw):
                unblock.wait(5.0)
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

            socket.getaddrinfo = _slow_dns
            start = time.monotonic()
            with self.assertRaises(kodi.Unreachable) as cm:
                kodi.rpc(
                    {"url": "http://slow-dns.local:%d" % PORT, "user": "u", "password": "p"},
                    "Player.GetActivePlayers",
                    timeout=0.35,
                )
            elapsed = time.monotonic() - start
            self.assertEqual(str(cm.exception), "timed out")
            self.assertLess(elapsed, 1.2, "DNS hang escaped deadline: %.2fs" % elapsed)
        finally:
            unblock.set()
            socket.getaddrinfo = orig

        # 2. Hanging TLS handshake is bounded by _DeadlineHTTPSConnection.
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        tls_port = srv.getsockname()[1]
        stop_ev = threading.Event()

        def _stall_tls():
            srv.settimeout(0.2)
            while not stop_ev.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                # Accept TCP and read ClientHello, then stall without sending ServerHello.
                try:
                    conn.settimeout(0.5)
                    conn.recv(4096)
                    stop_ev.wait(5.0)
                except OSError:
                    pass
                finally:
                    conn.close()

        t = threading.Thread(target=_stall_tls, daemon=True)
        t.start()
        try:
            start = time.monotonic()
            with self.assertRaises(kodi.Unreachable) as cm:
                kodi.rpc(
                    {"url": "https://127.0.0.1:%d" % tls_port, "user": "u", "password": "p"},
                    "Player.GetActivePlayers",
                    timeout=0.35,
                )
            elapsed = time.monotonic() - start
            self.assertEqual(str(cm.exception), "timed out")
            self.assertLess(elapsed, 1.2, "TLS handshake escaped deadline: %.2fs" % elapsed)
        finally:
            stop_ev.set()
            srv.close()

    def test_link_local_cgnat_and_url_config_hardening(self):
        # 1. Link-local and CGNAT are refused for BOTH RPC and posters (literal & DNS).
        for bad in (
            "http://169.254.169.254:8080",
            "http://[fe80::1]:8080",
            "http://100.64.0.1:8080",
            "http://100.100.100.100:8080",
            "http://u:p@127.0.0.1:%d" % PORT,
            "http://127.0.0.1:%d?foo=1" % PORT,
            "http://127.0.0.1:%d#frag" % PORT,
            "http://127.0.0.1:99999",
            "http://127.0.0.1:%d\r\nX-Hdr: 1" % PORT,
        ):
            with self.assertRaises(kodi.EndpointRefused, msg=bad):
                kodi.rpc(
                    {"url": bad, "user": "u", "password": "p"},
                    "Player.GetActivePlayers",
                    timeout=2,
                )

        lan_ctl = {"url": "http://10.20.30.10:8080", "user": "u", "password": "p"}
        for target in (
            "http://169.254.169.254/poster.png",
            "http://[fe80::1]/poster.png",
            "http://100.64.0.1:8096/poster.png",
        ):
            with self.assertRaises(kodi.EndpointRefused, msg=target):
                kodi.fetch_poster(lan_ctl, target, stream_url=target, cache_dir=self.cache_dir)

        orig = socket.getaddrinfo
        try:
            for ip in ("169.254.169.254", "fe80::1", "100.64.0.10"):
                af = socket.AF_INET6 if ":" in ip else socket.AF_INET
                sa = (ip, PORT, 0, 0) if af == socket.AF_INET6 else (ip, PORT)
                socket.getaddrinfo = lambda h, p, *a, _af=af, _sa=sa, **kw: [
                    (_af, socket.SOCK_STREAM, 6, "", _sa)
                ]
                with self.assertRaises(kodi.EndpointRefused, msg=ip):
                    kodi.rpc(
                        {"url": "http://kodi.local:%d" % PORT, "user": "u", "password": "p"},
                        "Player.GetActivePlayers",
                        timeout=2,
                    )
        finally:
            socket.getaddrinfo = orig

        # 2. load_config rejects malformed URLs, control chars in creds, oversized files, and FIFOs.
        for bad_obj in (
            {"url": "http://u:p@127.0.0.1:8080"},
            {"url": "http://127.0.0.1:8080?x=1"},
            {"url": "http://127.0.0.1:8080#frag"},
            {"url": "http://127.0.0.1:99999"},
            {"url": BASE, "user": "u\r\nX: 1"},
            {"url": BASE, "password": "p\n"},
        ):
            p = os.path.join(self.tmp.name, "bad_cfg.json")
            with open(p, "w") as fh:
                json.dump(bad_obj, fh)
            with self.assertRaises(kodi.ConfigError, msg=str(bad_obj)):
                kodi.load_config(p)

        big_cfg = os.path.join(self.tmp.name, "big_cfg.json")
        with open(big_cfg, "wb") as fh:
            fh.write(b" " * (kodi.MAX_CONFIG_BYTES + 10))
        with self.assertRaises(kodi.ConfigError):
            kodi.load_config(big_cfg)

        fifo_cfg = os.path.join(self.tmp.name, "fifo_cfg.json")
        os.mkfifo(fifo_cfg)
        with self.assertRaises(kodi.ConfigError):
            kodi.load_config(fifo_cfg)

    def test_rpc_envelope_active_players_and_control_validation(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        orig_rpc = kodi.rpc

        # 1. rpc() envelope checks via custom HTTP server.
        responses = []

        class EnvHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                body = responses.pop(0)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        env_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), EnvHandler)
        env_port = env_srv.server_address[1]
        threading.Thread(target=env_srv.serve_forever, daemon=True).start()
        env_ctl = {"url": "http://127.0.0.1:%d" % env_port, "user": "u", "password": "p"}
        try:
            for bad_body, expected in (
                (b"[]", "bad response"),
                (b'{"jsonrpc":"2.0","id":1}', "bad response"),
                (b'{"jsonrpc":"2.0","id":1,"error":"NonDict\\nError"}', "nondict error"),
                (b'{"jsonrpc":"2.0","id":1,"error":42}', "rpc error"),
                (
                    json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"message": "X" * 300}}).encode(),
                    "x" * kodi.MAX_ERROR_LEN,
                ),
            ):
                responses.append(bad_body)
                with self.assertRaises(kodi.Unreachable) as cm:
                    kodi.rpc(env_ctl, "Player.GetActivePlayers", timeout=2)
                self.assertEqual(str(cm.exception), expected)
        finally:
            env_srv.shutdown()
            env_srv.server_close()

        # 2. active_players() filters bad entries and caps at MAX_PLAYERS.
        try:
            kodi.rpc = lambda *a, **kw: {"result": "not-a-list"}
            with self.assertRaises(kodi.Unreachable):
                kodi.active_players(ctl)

            kodi.rpc = lambda *a, **kw: {
                "result": [
                    "bad",
                    {"playerid": True},
                    {"playerid": "1"},
                    {"playerid": 1, "type": "video"},
                    {"playerid": 2, "type": "audio"},
                    {"playerid": 3, "type": "video"},
                    {"playerid": 4, "type": "video"},
                    {"playerid": 5, "type": "video"},
                ]
            }
            players = kodi.active_players(ctl)
            self.assertEqual([p["playerid"] for p in players], [1, 2, 3, 4])

            # 3. control() verifies return shape and never echoes unknown actions.
            with self.assertRaises(ValueError) as cm:
                kodi.control(ctl, "evil\n<script>action")
            self.assertEqual(str(cm.exception), "unknown action")
            self.assertNotIn("evil", str(cm.exception))

            kodi.rpc = lambda *a, **kw: {"result": "NOT_OK"}
            with self.assertRaises(RuntimeError) as cm:
                kodi.control(ctl, "volup")
            self.assertEqual(str(cm.exception), "command rejected")

            kodi.rpc = lambda *a, **kw: {"result": "OK"}
            self.assertEqual(kodi.control(ctl, "volup")["result"], "OK")

            def _mock_rpc(_ctl, method, params=None, **kw):
                if method == "Player.GetActivePlayers":
                    return {"result": [{"playerid": 1, "type": "video"}]}
                if method == "Player.PlayPause":
                    return {"result": {"speed": 0}}
                if method == "Player.Seek":
                    return {"result": {"percentage": 12.5}}
                return {"result": "OK"}

            kodi.rpc = _mock_rpc
            self.assertEqual(kodi.control(ctl, "playpause")["result"], {"speed": 0})
            self.assertEqual(kodi.control(ctl, "stop")["result"], "OK")
            self.assertEqual(kodi.control(ctl, "next")["result"], "OK")
            self.assertEqual(kodi.control(ctl, "previous")["result"], "OK")
            self.assertEqual(kodi.control(ctl, "back30")["result"], {"percentage": 12.5})
            self.assertEqual(kodi.control(ctl, "fwd30")["result"], {"percentage": 12.5})

            def _bad_playpause(_ctl, method, params=None, **kw):
                if method == "Player.GetActivePlayers":
                    return {"result": [{"playerid": 1, "type": "video"}]}
                return {"result": {}}  # missing "speed"

            kodi.rpc = _bad_playpause
            with self.assertRaises(RuntimeError) as cm:
                kodi.control(ctl, "playpause")
            self.assertEqual(str(cm.exception), "command rejected")
        finally:
            kodi.rpc = orig_rpc

    def test_poll_data_bounds_and_parser_hardening(self):
        # _source handles invalid ports safely and strips credentials + caps length.
        self.assertEqual(poll._source("http://host:99999/stream.mkv"), "")
        self.assertEqual(poll._source("http://user:pass@media.example.lan:8096/v?ApiKey=secret"), "media.example.lan:8096")
        self.assertLessEqual(len(poll._source("http://%s.example.lan:8096/v" % ("a" * 200))), kodi.MAX_SOURCE_LEN)

        # _secs clamps negative and extreme durations.
        self.assertEqual(poll._secs({"hours": -5, "minutes": 0, "seconds": 0}), 0)
        self.assertEqual(poll._secs({"hours": 999999, "minutes": 0, "seconds": 0}), kodi.MAX_DURATION_SECS)
        self.assertEqual(poll._secs({"hours": "bad", "minutes": True, "seconds": 12}), 12)

        # _subtitle caps artist list, clamps season/episode, strips newlines, caps length.
        sub_tv = poll._subtitle({"showtitle": "Show\nName", "season": 99999, "episode": 123456})
        self.assertEqual(sub_tv, "Show Name · S9999E9999")
        sub_music = poll._subtitle({
            "artist": ["A%d" % i for i in range(20)],
            "album": "Album\r\nName",
        })
        self.assertNotIn("A8", sub_music)
        self.assertIn("A7", sub_music)
        self.assertNotIn("\n", sub_music)
        self.assertLessEqual(len(poll._subtitle({"showtitle": "X" * 500})), kodi.MAX_SUBTITLE_LEN)

        # poster_url_from_item handles non-dict art, length cap, and only unquotes image:// URLs.
        self.assertEqual(poll._poster_url({"art": "not-a-dict"}), "")
        plain_url = "http://127.0.0.1:8080/poster?name=foo%20bar%26baz=1"
        self.assertEqual(kodi.poster_url_from_item({"art": {"poster": plain_url}}), plain_url)
        too_long = "http://127.0.0.1:8080/" + ("a" * (kodi.MAX_POSTER_URL_LEN + 10))
        self.assertEqual(kodi.poster_url_from_item({"art": {"poster": too_long}}), "")

    def test_cache_evicts_legacy_unstripped_enforces_byte_quota_and_cleans_siblings(self):
        ctl = {"url": BASE, "user": "u", "password": "p"}
        url = "%s/poster/ok_jpg" % BASE
        key = kodi.poster_key(url)
        os.makedirs(self.cache_dir, mode=0o700, exist_ok=True)

        # 1. Legacy unstripped PNG (has tEXt metadata) is refused AND evicted from disk.
        legacy_png = os.path.join(self.cache_dir, key + ".png")
        with open(legacy_png, "wb") as fh:
            fh.write(_make_png(4, 4, extra_chunks=(_png_chunk(b"tEXt", b"k\x00legacy"),)))
        os.chmod(legacy_png, 0o600)
        self.assertEqual(kodi.cached_poster(ctl, url, cache_dir=self.cache_dir), (key, ""))
        self.assertFalse(os.path.exists(legacy_png))

        # 2. Sibling key + other_ext is removed after fetch_poster replaces with a different format.
        sibling_png = os.path.join(self.cache_dir, key + ".png")
        with open(sibling_png, "wb") as fh:
            fh.write(TINY_PNG)
        os.chmod(sibling_png, 0o600)
        # Make sibling expired so fetch_poster re-fetches .jpg from /poster/ok_jpg and removes sibling .png.
        old = time.time() - (kodi.POSTER_CACHE_TTL + 60)
        os.utime(sibling_png, (old, old))
        uri = kodi.fetch_poster(ctl, url, cache_dir=self.cache_dir)
        self.assertTrue(uri.endswith(key + ".jpg"), uri)
        self.assertFalse(os.path.exists(sibling_png))

        # 3. _prune_poster_cache enforces max_bytes quota, TTL expiry, and stale .*.tmp cleanup.
        prune_dir = os.path.join(self.tmp.name, "prune_test")
        os.makedirs(prune_dir, mode=0o700, exist_ok=True)
        now = time.time()
        f1 = os.path.join(prune_dir, "1" * 32 + ".png")
        f2 = os.path.join(prune_dir, "2" * 32 + ".png")
        f_exp = os.path.join(prune_dir, "3" * 32 + ".png")
        f_tmp = os.path.join(prune_dir, ".stale.tmp")
        for path, size, mtime in (
            (f1, 600, now - 10),
            (f2, 600, now - 2),
            (f_exp, 100, now - (kodi.POSTER_CACHE_TTL + 100)),
            (f_tmp, 100, now - 120),
        ):
            with open(path, "wb") as fh:
                fh.write(b"x" * size)
            os.utime(path, (mtime, mtime))

        kodi._prune_poster_cache(prune_dir, max_files=16, max_bytes=800)
        self.assertTrue(os.path.exists(f2))      # newest fits in 800 bytes
        self.assertFalse(os.path.exists(f1))     # older exceeds 800-byte cap
        self.assertFalse(os.path.exists(f_exp))  # expired by TTL
        self.assertFalse(os.path.exists(f_tmp))  # stale .*.tmp cleaned

        # 4. Symlink cache dir is refused by _ensure_private_dir.
        real_dir = os.path.join(self.tmp.name, "real_target")
        os.makedirs(real_dir, mode=0o700)
        sym_dir = os.path.join(self.tmp.name, "symlink_cache")
        os.symlink(real_dir, sym_dir)
        with self.assertRaises(OSError):
            kodi._ensure_private_dir(sym_dir)

    def test_credentialed_plain_http_requires_loopback(self):
        # 1. Credentialed plain HTTP to literal RFC 1918 / ULA IPs must be refused before any network I/O.
        Handler.seen_auth.clear()
        for bad_lan in (
            "http://192.168.50.20:8080",
            "http://10.0.0.5:8080",
            "http://172.16.0.5:8080",
            "http://[fd00::1]:8080",
        ):
            with self.assertRaises(kodi.EndpointRefused, msg=bad_lan) as cm:
                kodi.rpc(
                    {"url": bad_lan, "user": "u", "password": "p"},
                    "Player.GetActivePlayers",
                    timeout=2,
                )
            self.assertIn("must be https", str(cm.exception))
        self.assertEqual(Handler.seen_auth, [])

        # 2. Credentialed plain HTTP to a hostname resolving to RFC 1918 or mixed loopback+RFC 1918
        #    must fail at socket connect before writing any Authorization header.
        orig = socket.getaddrinfo
        try:
            for fake in (
                [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.50.20", PORT))],
                [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", PORT))],
                [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", PORT)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.50.20", PORT)),
                ],
            ):
                Handler.seen_auth.clear()
                socket.getaddrinfo = lambda h, p, *a, **kw: fake
                with self.assertRaises(kodi.EndpointRefused) as cm:
                    kodi.rpc(
                        {"url": "http://kodi.local:%d" % PORT, "user": "u", "password": "p"},
                        "Player.GetActivePlayers",
                        timeout=2,
                    )
                self.assertIn("must be https", str(cm.exception))
                self.assertEqual(Handler.seen_auth, [])

            # Credentialed loopback via DNS succeeds.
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

        # 3. Positive and negative URL validation cases:
        #    - credentialed HTTPS allowed
        kodi._validate_url("https://192.168.50.20:8443/jsonrpc", require_loopback=True)
        #    - credentialed loopback HTTP allowed
        kodi._validate_url(BASE + "/jsonrpc", require_loopback=True)
        #    - unauthenticated RFC 1918 HTTP allowed
        kodi._validate_url("http://192.168.50.20:8080/jsonrpc", require_loopback=False)
        #    - link-local, CGNAT, and public IPs refused even without credentials
        for bad_anon in (
            "http://169.254.169.254:8080",
            "http://[fe80::1]:8080",
            "http://100.64.0.1:8080",
            "http://203.0.113.5:8080",
        ):
            with self.assertRaises(kodi.EndpointRefused, msg=bad_anon):
                kodi.rpc({"url": bad_anon}, "Player.GetActivePlayers", timeout=2)

    def test_music_only_config_and_filtering(self):
        import io

        cfg_path = os.path.join(self.tmp.name, "music_cfg.json")
        # 1. Default False, accepts True/False, rejects non-boolean values.
        with open(cfg_path, "w") as fh:
            json.dump({"url": BASE}, fh)
        self.assertFalse(kodi.load_config(cfg_path)["music_only"])

        for bval in (True, False):
            with open(cfg_path, "w") as fh:
                json.dump({"url": BASE, "music_only": bval}, fh)
            self.assertIs(kodi.load_config(cfg_path)["music_only"], bval)

        for bad_val in ("true", 1, 0, []):
            with open(cfg_path, "w") as fh:
                json.dump({"url": BASE, "music_only": bad_val}, fh)
            with self.assertRaises(kodi.ConfigError, msg=repr(bad_val)):
                kodi.load_config(cfg_path)

        # 2. poll.main() and artwork.fetch_active_posters() skip video/picture when music_only=True.
        orig_cfg_path = kodi.CONFIG_PATH
        orig_active = kodi.active_players
        orig_rpc = kodi.rpc
        orig_passthrough = kodi.passthrough
        orig_cached = kodi.cached_poster
        orig_fetch = kodi.fetch_poster
        orig_stdout = sys.stdout

        kodi.CONFIG_PATH = cfg_path
        mixed_players = [
            {"playerid": 1, "type": "video"},
            {"playerid": 2, "type": "picture"},
            {"playerid": 3, "type": "audio"},
        ]
        get_item_pids = []
        fetch_urls = []

        def fake_rpc(_ctl, method, params=None, **kw):
            if method == "Application.GetProperties":
                return {"result": {"volume": 50, "muted": False}}
            if method == "Player.GetItem":
                pid = params["playerid"]
                get_item_pids.append(pid)
                return {
                    "result": {
                        "item": {
                            "title": "Item %d" % pid,
                            "type": "song" if pid == 3 else "movie",
                            "art": {"poster": "%s/poster_%d.png" % (BASE, pid)},
                        }
                    }
                }
            if method == "Player.GetProperties":
                return {"result": {"speed": 1, "time": {}, "totaltime": {}}}
            return {"result": {}}

        try:
            kodi.active_players = lambda *a, **kw: list(mixed_players)
            kodi.rpc = fake_rpc
            kodi.passthrough = lambda *a, **kw: False
            kodi.cached_poster = lambda _ctl, url, **kw: (kodi.poster_key(url), "")
            kodi.fetch_poster = lambda _ctl, url, **kw: (
                fetch_urls.append(url) or ("file:///tmp/%s.png" % kodi.poster_key(url))
            )

            # music_only=True -> only audio player (3) is described and fetched
            with open(cfg_path, "w") as fh:
                json.dump({"url": BASE, "music_only": True}, fh)
            buf = io.StringIO()
            sys.stdout = buf
            rc = poll.main()
            sys.stdout = orig_stdout
            self.assertEqual(rc, 0)
            out_true = json.loads(buf.getvalue())
            self.assertEqual([p["playerid"] for p in out_true["players"]], [3])
            self.assertEqual(get_item_pids, [3])

            get_item_pids.clear()
            fetch_urls.clear()
            posters = artwork.fetch_active_posters(kodi.load_config(cfg_path), deadline=time.monotonic() + 2)
            self.assertEqual(get_item_pids, [3])
            self.assertEqual(fetch_urls, ["%s/poster_3.png" % BASE])
            self.assertEqual(list(posters.keys()), [kodi.poster_key("%s/poster_3.png" % BASE)])

            # music_only=False -> all players returned
            get_item_pids.clear()
            with open(cfg_path, "w") as fh:
                json.dump({"url": BASE, "music_only": False}, fh)
            buf = io.StringIO()
            sys.stdout = buf
            rc = poll.main()
            sys.stdout = orig_stdout
            self.assertEqual(rc, 0)
            out_false = json.loads(buf.getvalue())
            self.assertEqual([p["playerid"] for p in out_false["players"]], [1, 2, 3])
            self.assertEqual(get_item_pids, [1, 2, 3])
        finally:
            sys.stdout = orig_stdout
            kodi.CONFIG_PATH = orig_cfg_path
            kodi.active_players = orig_active
            kodi.rpc = orig_rpc
            kodi.passthrough = orig_passthrough
            kodi.cached_poster = orig_cached
            kodi.fetch_poster = orig_fetch


if __name__ == "__main__":
    unittest.main(verbosity=2)
