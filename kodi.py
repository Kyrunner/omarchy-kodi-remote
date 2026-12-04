#!/usr/bin/env python3
"""Kodi JSON-RPC adapter — the only thing here that speaks to Kodi.

Deliberately self-contained rather than importing ky.navidrome-remote's copy:
plugins are installed and updated independently, so a cross-plugin import turns
uninstalling one into a silent break of the other.

Config lives OUTSIDE the plugin directory so credentials never sit in the repo,
and is passed to helpers by PATH rather than argv so it never appears in `ps`
for every other user on the box.
"""

import base64
import hashlib
import http.client
import io
import ipaddress
import json
import os
import pathlib
import socket
import stat
import struct
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

# Short on purpose: a sleeping Kodi must not wedge the widget's poll. The bar
# polls every few seconds, so a long timeout would stack requests.
POLL_TIMEOUT = 4.0
POLL_TOTAL_TIMEOUT = 10.0
COMMAND_TIMEOUT = 8.0
CONTROL_TOTAL_TIMEOUT = 12.0
POSTER_TIMEOUT = 3.0
POSTER_TOTAL_TIMEOUT = 6.0

# 180px tall is ~2x the rendered thumbnail on a HiDPI bar. Kodi hands out art
# URLs with Format=original; appending maxHeight fetches a scaled copy.
POSTER_MAX_HEIGHT = 180

# A JSON-RPC reply is a few hundred bytes to a few KB; refuse anything larger
# before parsing so a hostile endpoint cannot exhaust memory.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024

# Scaled posters are ~23 KiB (originals ~250 KiB); cap poster downloads,
# decoded raster geometry, and the local cache tightly before anything reaches
# Qt's image loader.
MAX_POSTER_BYTES = 1 * 1024 * 1024
MAX_POSTER_DIMENSION = 2048
MAX_POSTER_PIXELS = 4 * 1024 * 1024
MAX_POSTER_DECODED_BYTES = 16 * 1024 * 1024
POSTER_CACHE_TTL = 3600
MAX_CACHED_POSTERS = 16

CONFIG_PATH = os.environ.get(
    "OMARCHY_KODI_CONFIG", os.path.expanduser("~/.config/omarchy-kodi/config.json")
)


class ConfigError(Exception):
    """The config file is missing, unreadable, or missing a required field."""


class Unreachable(Exception):
    """Kodi did not answer. Never the same as 'nothing is playing'."""


class AuthFailed(Exception):
    """Kodi answered, and refused the credentials."""


class EndpointRefused(Exception):
    """The endpoint is not one credentials may be sent to, or its reply is not
    one we will parse."""


# Loopback, RFC 1918, link-local, carrier-grade NAT (overlay VPNs) and IPv6 ULA.
# Spelled out rather than ipaddress.is_private, which also covers reserved,
# unspecified and documentation ranges.
_LOOPBACK_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
)
_LINK_LOCAL_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
)
_LAN_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fc00::/7"),
)
_PRIVATE_NETS = _LOOPBACK_NETS + _LAN_NETS + _LINK_LOCAL_NETS

_HTTP_PRIVATE_MSG = "url must be https unless it is a private or loopback address"
_POSTER_DEST_MSG = "poster destination is not allowed"

_DISALLOWED_POSTER_CT_PREFIXES = (
    "text/",
    "application/json",
    "application/xml",
    "application/javascript",
    "application/xhtml",
    "image/svg",
)


def _parse_ip(addr):
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0]) if isinstance(addr, str) else addr
    except ValueError:
        return None
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return ip


def _in_nets(addr, nets):
    ip = _parse_ip(addr)
    if ip is None:
        return False
    return any(ip.version == net.version and ip in net for net in nets)


def _is_private_ip(addr):
    """True when addr is a private, link-local, or loopback IP address."""
    return _in_nets(addr, _PRIVATE_NETS)


def _is_lan_ip(addr):
    """True when addr is an RFC 1918, CGNAT, or IPv6 ULA address (excludes
    loopback and link-local metadata ranges)."""
    return _in_nets(addr, _LAN_NETS)


def _is_loopback_ip(addr):
    return _in_nets(addr, _LOOPBACK_NETS)


def _is_loopback_host(host):
    if not host:
        return False
    return host.lower() == "localhost" or _is_loopback_ip(host)


def _remaining(deadline):
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise TimeoutError("request timed out")
    return rem


def _effective_deadline(timeout, deadline=None):
    req_deadline = time.monotonic() + float(timeout)
    if deadline is not None:
        req_deadline = min(req_deadline, float(deadline))
    return req_deadline


class _DeadlineSocket:
    """Wraps a connected socket or SSLSocket so every send/recv re-arms the
    socket timeout from one monotonic deadline rather than resetting per op."""

    def __init__(self, sock, deadline):
        self._sock = sock
        self._deadline = deadline
        self._io_refs = 0
        self._closed = False

    def _arm(self):
        self._sock.settimeout(_remaining(self._deadline))

    def recv(self, *args, **kwargs):
        self._arm()
        return self._sock.recv(*args, **kwargs)

    def recv_into(self, *args, **kwargs):
        self._arm()
        return self._sock.recv_into(*args, **kwargs)

    def send(self, *args, **kwargs):
        self._arm()
        return self._sock.send(*args, **kwargs)

    def sendall(self, data, *args, **kwargs):
        view = memoryview(data).cast("B")
        total = len(view)
        sent = 0
        while sent < total:
            self._arm()
            n = self._sock.send(view[sent:])
            if n == 0:
                raise ConnectionError("socket connection broken")
            sent += n

    def makefile(self, mode="r", buffering=None, *, encoding=None, errors=None, newline=None):
        if not set(mode) <= {"r", "w", "b"}:
            raise ValueError("invalid mode %r (only r, w, b allowed)" % (mode,))
        writing = "w" in mode
        reading = "r" in mode or not writing
        binary = "b" in mode
        rawmode = ("r" if reading else "") + ("w" if writing else "")
        raw = socket.SocketIO(self, rawmode)
        self._io_refs += 1
        if buffering is None:
            buffering = -1
        if buffering < 0:
            buffering = io.DEFAULT_BUFFER_SIZE
        if buffering == 0:
            if not binary:
                raise ValueError("unbuffered streams must be binary")
            return raw
        if reading and writing:
            buf = io.BufferedRWPair(raw, raw, buffering)
        elif reading:
            buf = io.BufferedReader(raw, buffering)
        else:
            buf = io.BufferedWriter(raw, buffering)
        if binary:
            return buf
        text = io.TextIOWrapper(buf, encoding, errors, newline)
        text.mode = mode
        return text

    def _decref_socketios(self):
        if self._io_refs > 0:
            self._io_refs -= 1
        if self._closed and self._io_refs <= 0:
            self._sock.close()

    def close(self):
        self._closed = True
        if self._io_refs <= 0:
            self._sock.close()

    def settimeout(self, value):
        rem = _remaining(self._deadline)
        if value is None or value > rem:
            value = rem
        self._sock.settimeout(value)

    def __getattr__(self, name):
        return getattr(self._sock, name)


def _connect_with_deadline(
    host,
    port,
    deadline,
    source_address=None,
    ip_validator=None,
    ip_error_msg=_HTTP_PRIVATE_MSG,
):
    """Resolve once, validate every returned IP, connect directly to the
    verified sockaddr (no DNS-rebinding TOCTOU), verify getpeername(), and bound
    every attempt by `deadline`."""
    _remaining(deadline)
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if not infos:
        raise EndpointRefused(ip_error_msg)
    if ip_validator is not None and not all(ip_validator(info[4][0]) for info in infos):
        raise EndpointRefused(ip_error_msg)

    last_err = None
    for af, socktype, proto, _canonname, sockaddr in infos:
        sock = None
        try:
            rem = _remaining(deadline)
            sock = socket.socket(af, socktype, proto)
            sock.settimeout(rem)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            if ip_validator is not None and not ip_validator(sock.getpeername()[0]):
                raise EndpointRefused(ip_error_msg)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            return sock
        except (EndpointRefused, TimeoutError):
            if sock is not None:
                sock.close()
            raise
        except OSError as e:
            last_err = e
            if sock is not None:
                sock.close()
    if last_err is not None:
        raise last_err
    raise EndpointRefused(ip_error_msg)


class _PrivateHTTPConnection(http.client.HTTPConnection):
    """Plain HTTP connection restricted by an IP validator and a single
    whole-request deadline."""

    def __init__(
        self,
        host,
        port=None,
        timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address=None,
        blocksize=8192,
        *,
        deadline=None,
        ip_validator=_is_private_ip,
        ip_error_msg=_HTTP_PRIVATE_MSG,
    ):
        super().__init__(
            host, port=port, timeout=timeout, source_address=source_address, blocksize=blocksize
        )
        self._deadline = (
            deadline
            if deadline is not None
            else time.monotonic() + (timeout if isinstance(timeout, (int, float)) else COMMAND_TIMEOUT)
        )
        self._ip_validator = ip_validator
        self._ip_error_msg = ip_error_msg

    def connect(self):
        if self._tunnel_host:
            raise EndpointRefused("http proxy tunnel is not allowed")
        sock = _connect_with_deadline(
            self.host,
            self.port,
            self._deadline,
            source_address=self.source_address,
            ip_validator=self._ip_validator,
            ip_error_msg=self._ip_error_msg,
        )
        self.sock = _DeadlineSocket(sock, self._deadline)


class _DeadlineHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection enforcing a single whole-request deadline and optional
    IP-boundary validation before TLS handshake."""

    def __init__(
        self,
        host,
        port=None,
        timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address=None,
        *,
        context=None,
        blocksize=8192,
        deadline=None,
        ip_validator=None,
        ip_error_msg=_POSTER_DEST_MSG,
    ):
        super().__init__(
            host,
            port=port,
            timeout=timeout,
            source_address=source_address,
            context=context,
            blocksize=blocksize,
        )
        self._deadline = (
            deadline
            if deadline is not None
            else time.monotonic() + (timeout if isinstance(timeout, (int, float)) else COMMAND_TIMEOUT)
        )
        self._ip_validator = ip_validator
        self._ip_error_msg = ip_error_msg

    def connect(self):
        if self._tunnel_host and self._ip_validator is not None:
            raise EndpointRefused("proxy tunnel is not allowed")
        raw_sock = _connect_with_deadline(
            self.host,
            self.port,
            self._deadline,
            source_address=self.source_address,
            ip_validator=self._ip_validator,
            ip_error_msg=self._ip_error_msg,
        )
        try:
            if self._tunnel_host:
                self.sock = _DeadlineSocket(raw_sock, self._deadline)
                self._tunnel()
                server_hostname = self._tunnel_host
            else:
                server_hostname = self.host
            raw_sock.settimeout(_remaining(self._deadline))
            tls_sock = self._context.wrap_socket(raw_sock, server_hostname=server_hostname)
            self.sock = _DeadlineSocket(tls_sock, self._deadline)
        except Exception:
            try:
                raw_sock.close()
            except OSError:
                pass
            self.sock = None
            raise


class _PrivateHTTPHandler(urllib.request.HTTPHandler):
    """Enforce the IP boundary and whole-request deadline on every plain-HTTP
    connection."""

    def __init__(self, deadline, ip_validator=_is_private_ip, ip_error_msg=_HTTP_PRIVATE_MSG):
        super().__init__()
        self._deadline = deadline
        self._ip_validator = ip_validator
        self._ip_error_msg = ip_error_msg

    def http_open(self, req):
        if req.has_proxy():
            raise EndpointRefused("http cannot use a proxy")
        return self.do_open(
            _PrivateHTTPConnection,
            req,
            deadline=self._deadline,
            ip_validator=self._ip_validator,
            ip_error_msg=self._ip_error_msg,
        )


class _DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
    """Enforce the whole-request deadline and optional IP boundary on HTTPS."""

    def __init__(self, deadline, ip_validator=None, ip_error_msg=_POSTER_DEST_MSG):
        super().__init__()
        self._deadline = deadline
        self._ip_validator = ip_validator
        self._ip_error_msg = ip_error_msg

    def https_open(self, req):
        if self._ip_validator is not None and req.has_proxy():
            raise EndpointRefused("proxy is not allowed")
        return self.do_open(
            _DeadlineHTTPSConnection,
            req,
            context=self._context,
            deadline=self._deadline,
            ip_validator=self._ip_validator,
            ip_error_msg=self._ip_error_msg,
        )


class _HttpsOnlyProxyHandler(urllib.request.ProxyHandler):
    """Never send plain-HTTP LAN traffic through an environment HTTP proxy."""

    def __init__(self):
        proxies = {
            k: v for k, v in urllib.request.getproxies().items()
            if k.lower() == "https"
        }
        super().__init__(proxies)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """urllib copies request headers onto a redirected request, so following a
    3xx would replay Basic-auth credentials or escape destination checks."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _build_opener(
    deadline,
    *,
    http_ip_validator=_is_private_ip,
    https_ip_validator=None,
    ip_error_msg=_HTTP_PRIVATE_MSG,
    allow_https_proxy=True,
):
    proxy_handler = _HttpsOnlyProxyHandler() if allow_https_proxy else urllib.request.ProxyHandler({})
    return urllib.request.build_opener(
        proxy_handler,
        _PrivateHTTPHandler(deadline, ip_validator=http_ip_validator, ip_error_msg=ip_error_msg),
        _DeadlineHTTPSHandler(deadline, ip_validator=https_ip_validator, ip_error_msg=ip_error_msg),
        _NoRedirects(),
    )


def _origin(url):
    """Normalized (scheme, hostname_lower, port) for an http(s) URL, or None.

    Rejects control characters, non-http(s) schemes, embedded credentials
    (user:pass@), missing hostnames, and invalid ports.
    """
    if not isinstance(url, str) or not url:
        return None
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in url):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, parts.hostname.lower(), port)


def _validate_url(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise EndpointRefused(_HTTP_PRIVATE_MSG)
    if parts.scheme == "http":
        ip = _parse_ip(parts.hostname)
        if ip is not None and not _is_private_ip(ip):
            raise EndpointRefused(_HTTP_PRIVATE_MSG)


def _read_bounded(resp, max_bytes, deadline):
    """Read an HTTP response body enforcing both `max_bytes` and `deadline`."""
    headers = getattr(resp, "headers", None)
    if headers is not None:
        cl = headers.get("Content-Length")
        if cl is not None:
            try:
                if int(cl) > max_bytes:
                    raise EndpointRefused("response too large")
            except ValueError:
                pass
    chunks = []
    total = 0
    while True:
        _remaining(deadline)
        want = min(65536, max_bytes - total + 1)
        chunk = resp.read1(want)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise EndpointRefused("response too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _is_timeout_error(err):
    if isinstance(err, TimeoutError):
        return True
    if isinstance(err, urllib.error.URLError) and isinstance(err.reason, TimeoutError):
        return True
    return False


def load_config(path=None):
    path = path or CONFIG_PATH
    try:
        with open(path) as fh:
            cfg = json.load(fh)
    except FileNotFoundError:
        raise ConfigError("not configured")
    except Exception:
        raise ConfigError("bad config")

    if not isinstance(cfg, dict):
        raise ConfigError("bad config")

    # Stripped because a value pasted out of Kodi's settings screen often carries
    # trailing whitespace, which lands in the Basic-auth header verbatim.
    url = str(cfg.get("url") or "").strip().rstrip("/")
    if not url:
        raise ConfigError("bad config")

    raw_origins = cfg.get("poster_origins")
    poster_origins = []
    if raw_origins is not None:
        if not isinstance(raw_origins, list):
            raise ConfigError("bad config")
        for entry in raw_origins:
            if not isinstance(entry, str) or _origin(entry.strip()) is None:
                raise ConfigError("bad config")
            poster_origins.append(entry.strip())

    return {
        "url": url,
        "user": str(cfg.get("user") or "").strip(),
        "password": str(cfg.get("password") or "").strip(),
        "poster_origins": poster_origins,
    }


def rpc(ctl, method, params=None, timeout=COMMAND_TIMEOUT, deadline=None):
    req_deadline = _effective_deadline(timeout, deadline)
    url = ctl["url"].rstrip("/") + "/jsonrpc"
    _validate_url(url)
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params:
        body["params"] = params
    headers = {"Content-Type": "application/json"}
    if ctl.get("user") or ctl.get("password"):
        cred = "%s:%s" % (ctl.get("user", ""), ctl.get("password", ""))
        headers["Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()

    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers=headers,
    )
    opener = _build_opener(req_deadline)
    try:
        with opener.open(req, timeout=_remaining(req_deadline)) as r:
            if r.geturl() != url:
                raise EndpointRefused("redirected")
            raw = _read_bounded(r, MAX_RESPONSE_BYTES, req_deadline)
            payload = json.loads(raw)
    except EndpointRefused:
        raise
    except urllib.error.HTTPError as e:
        code = e.code
        e.close()
        if code in (401, 403):
            raise AuthFailed("auth failed")
        raise Unreachable("http %d" % code)
    except Exception as e:
        if _is_timeout_error(e):
            raise Unreachable("timed out")
        raise Unreachable("unreachable")

    # A JSON-RPC error is a 200 with an `error` member, so it has to be checked
    # separately or a rejected method reads as success with no result.
    if isinstance(payload, dict) and payload.get("error"):
        msg = payload["error"].get("message") or "rpc error"
        raise Unreachable(str(msg).lower())

    return payload


def _poster_policy(poster_url, ctl, stream_url=None):
    """Validate that `poster_url` targets an allowed origin and return
    (http_ip_validator, https_ip_validator, allow_https_proxy).

    Allowed destinations:
    1. Exact origin of the configured Kodi server (`ctl["url"]`).
    2. Exact origin of an entry in `ctl["poster_origins"]` (explicit opt-in).
       Plain `http://` in (1) and (2) still requires private/loopback IPs.
    3. Exact origin of the currently playing stream (`stream_url`, e.g. a LAN
       Jellyfin server), restricted to non-link-local LAN IPs (or loopback only
       when Kodi itself is configured on loopback) on BOTH http and https, with
       all proxies disabled.
    """
    poster_orig = _origin(poster_url)
    if poster_orig is None:
        raise EndpointRefused(_POSTER_DEST_MSG)

    kodi_orig = _origin(ctl.get("url") or "")
    extra_origs = {
        orig for orig in (_origin(o) for o in (ctl.get("poster_origins") or [])) if orig is not None
    }
    poster_scheme, poster_host, _poster_port = poster_orig
    literal_ip = _parse_ip(poster_host)

    if poster_orig == kodi_orig or poster_orig in extra_origs:
        if poster_scheme == "http":
            if literal_ip is not None and not _is_private_ip(literal_ip):
                raise EndpointRefused(_HTTP_PRIVATE_MSG)
            return (_is_private_ip, None, False)
        return (_is_private_ip, None, True)

    stream_orig = _origin(stream_url)
    if stream_orig is not None and poster_orig == stream_orig:
        kodi_is_loopback = kodi_orig is not None and _is_loopback_host(kodi_orig[1])

        def _stream_ip_allowed(addr):
            if _is_lan_ip(addr):
                return True
            if kodi_is_loopback and _is_loopback_ip(addr):
                return True
            return False

        if literal_ip is not None and not _stream_ip_allowed(literal_ip):
            raise EndpointRefused(_POSTER_DEST_MSG)
        return (_stream_ip_allowed, _stream_ip_allowed, False)

    raise EndpointRefused(_POSTER_DEST_MSG)


_PNG_COLOR_BIT_DEPTHS = {
    0: (1, 2, 4, 8, 16),
    2: (8, 16),
    3: (1, 2, 4, 8),
    4: (8, 16),
    6: (8, 16),
}
_JPEG_SOF_MARKERS = frozenset((0xC0, 0xC1, 0xC2, 0xC3, 0xC9, 0xCA, 0xCB))
_JPEG_UNSUPPORTED_SOF_MARKERS = frozenset((0xC5, 0xC6, 0xC7, 0xCD, 0xCE, 0xCF, 0xDE))


def _detect_image_ext(data):
    """Identify supported raster image formats by magic bytes; refuse everything
    else (HTML, SVG/XML, JSON, scripts)."""
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def _parse_png_info(data):
    """Return (max_width, max_height, bytes_per_pixel) for a valid PNG, or None."""
    if len(data) < 33 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    ihdr_len = struct.unpack_from(">I", data, 8)[0]
    if ihdr_len != 13 or data[12:16] != b"IHDR":
        return None
    width, height, bit_depth, color_type, compression, filt, interlace = (
        struct.unpack_from(">IIBBBBB", data, 16)
    )
    if width <= 0 or height <= 0:
        return None
    if bit_depth not in _PNG_COLOR_BIT_DEPTHS.get(color_type, ()):
        return None
    if compression != 0 or filt != 0 or interlace not in (0, 1):
        return None
    expected_crc = zlib.crc32(data[12:29]) & 0xFFFFFFFF
    actual_crc = struct.unpack_from(">I", data, 29)[0]
    if actual_crc != expected_crc:
        return None

    # Walk chunk framing without decompressing IDAT so truncated files or
    # oversized APNG fcTL frames cannot slip past IHDR.
    max_w, max_h = width, height
    pos = 33
    saw_idat = False
    n = len(data)
    while pos + 12 <= n:
        chunk_len = struct.unpack_from(">I", data, pos)[0]
        chunk_type = data[pos + 4 : pos + 8]
        chunk_end = pos + 12 + chunk_len
        if chunk_end > n:
            return None
        if chunk_type == b"IHDR":
            return None
        if chunk_type == b"IDAT":
            saw_idat = True
        elif chunk_type == b"fcTL":
            if chunk_len != 26:
                return None
            _seq, fw, fh, fx, fy = struct.unpack_from(">IIIII", data, pos + 8)
            if fw <= 0 or fh <= 0:
                return None
            max_w = max(max_w, fw, fx + fw)
            max_h = max(max_h, fh, fy + fh)
        elif chunk_type == b"IEND":
            if chunk_len != 0 or not saw_idat:
                return None
            return (max_w, max_h, 8 if bit_depth == 16 else 4)
        pos = chunk_end
    return None


def _parse_jpeg_info(data):
    """Return (width, height, bytes_per_pixel) for a valid JPEG, or None."""
    if len(data) < 4 or not data.startswith(b"\xff\xd8"):
        return None
    pos = 2
    dims = None
    bpp = 4
    saw_sos = False
    n = len(data)
    while pos < n:
        if data[pos] != 0xFF:
            return None
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            return None
        marker = data[pos]
        pos += 1
        if marker == 0x00 or marker == 0xD8:
            return None
        if marker == 0xD9:
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if pos + 2 > n:
            return None
        seg_len = struct.unpack_from(">H", data, pos)[0]
        if seg_len < 2 or pos + seg_len > n:
            return None
        if marker == 0xDA:
            if dims is None:
                return None
            saw_sos = True
            break
        if marker in _JPEG_UNSUPPORTED_SOF_MARKERS:
            return None
        if marker in _JPEG_SOF_MARKERS:
            if dims is not None or seg_len < 8:
                return None
            precision, height, width, components = struct.unpack_from(
                ">BHHB", data, pos + 2
            )
            if (
                not (2 <= precision <= 16)
                or width <= 0
                or height <= 0
                or components < 1
                or seg_len != 8 + 3 * components
            ):
                return None
            dims = (width, height)
            bpp = 8 if precision > 8 else 4
        pos += seg_len
    if dims is None or not saw_sos:
        return None
    return (dims[0], dims[1], bpp)


def _skip_gif_subblocks(data, pos):
    n = len(data)
    while pos < n:
        size = data[pos]
        pos += 1
        if size == 0:
            return pos
        pos += size
        if pos > n:
            return None
    return None


def _parse_gif_info(data):
    """Return (max_width, max_height, bytes_per_pixel) for a valid GIF, or None."""
    if len(data) < 13 or not data.startswith((b"GIF87a", b"GIF89a")):
        return None
    ls_w, ls_h, packed = struct.unpack_from("<HHB", data, 6)
    if ls_w <= 0 or ls_h <= 0:
        return None
    max_w, max_h = ls_w, ls_h
    pos = 13
    n = len(data)
    if packed & 0x80:
        pos += 3 * (1 << ((packed & 0x07) + 1))
        if pos > n:
            return None
    frames = 0
    while pos < n:
        sentinel = data[pos]
        pos += 1
        if sentinel == 0x3B:
            break
        if sentinel == 0x21:
            if pos >= n:
                return None
            pos += 1  # extension label
            pos = _skip_gif_subblocks(data, pos)
            if pos is None:
                return None
        elif sentinel == 0x2C:
            if pos + 9 > n:
                return None
            left, top, iw, ih, ipacked = struct.unpack_from("<HHHHB", data, pos)
            pos += 9
            if iw <= 0 or ih <= 0:
                return None
            frames += 1
            max_w = max(max_w, iw, left + iw)
            max_h = max(max_h, ih, top + ih)
            if ipacked & 0x80:
                pos += 3 * (1 << ((ipacked & 0x07) + 1))
                if pos > n:
                    return None
            if pos >= n:
                return None
            pos += 1  # LZW minimum code size
            pos = _skip_gif_subblocks(data, pos)
            if pos is None:
                return None
        else:
            return None
    if frames < 1:
        return None
    return (max_w, max_h, 4)


def _parse_vp8_dims(chunk):
    if len(chunk) < 10:
        return None
    if (chunk[0] & 1) != 0 or chunk[3:6] != b"\x9d\x01\x2a":
        return None
    w = struct.unpack_from("<H", chunk, 6)[0] & 0x3FFF
    h = struct.unpack_from("<H", chunk, 8)[0] & 0x3FFF
    if w <= 0 or h <= 0:
        return None
    return (w, h)


def _parse_vp8l_dims(chunk):
    if len(chunk) < 5 or chunk[0] != 0x2F:
        return None
    bits = struct.unpack_from("<I", chunk, 1)[0]
    w = (bits & 0x3FFF) + 1
    h = ((bits >> 14) & 0x3FFF) + 1
    return (w, h)


def _parse_webp_info(data):
    """Return (max_width, max_height, bytes_per_pixel) for a valid WebP, or None."""
    if len(data) < 20 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    riff_size = struct.unpack_from("<I", data, 4)[0]
    end = 8 + riff_size
    if riff_size < 12 or end > len(data):
        return None
    fourcc = data[12:16]
    chunk_size = struct.unpack_from("<I", data, 16)[0]
    payload_end = 20 + chunk_size
    if payload_end > end:
        return None

    if fourcc == b"VP8 ":
        dims = _parse_vp8_dims(data[20:payload_end])
        return (dims[0], dims[1], 4) if dims is not None else None
    if fourcc == b"VP8L":
        dims = _parse_vp8l_dims(data[20:payload_end])
        return (dims[0], dims[1], 4) if dims is not None else None
    if fourcc != b"VP8X" or chunk_size != 10:
        return None
    if data[21:24] != b"\x00\x00\x00":
        return None

    max_w = 1 + (data[24] | (data[25] << 8) | (data[26] << 16))
    max_h = 1 + (data[27] | (data[28] << 8) | (data[29] << 16))
    pos = payload_end + (chunk_size & 1)
    saw_image = False

    def _scan_chunks(start, limit, allow_anmf):
        nonlocal max_w, max_h, saw_image
        cur = start
        while cur < limit:
            if cur + 8 > limit:
                return False
            c_fourcc = data[cur : cur + 4]
            c_size = struct.unpack_from("<I", data, cur + 4)[0]
            c_start = cur + 8
            c_end = c_start + c_size
            if c_end > limit:
                return False
            if c_fourcc == b"VP8 ":
                d = _parse_vp8_dims(data[c_start:c_end])
                if d is None:
                    return False
                max_w = max(max_w, d[0])
                max_h = max(max_h, d[1])
                saw_image = True
            elif c_fourcc == b"VP8L":
                d = _parse_vp8l_dims(data[c_start:c_end])
                if d is None:
                    return False
                max_w = max(max_w, d[0])
                max_h = max(max_h, d[1])
                saw_image = True
            elif c_fourcc == b"ANMF":
                if not allow_anmf or c_size < 16:
                    return False
                fx = 2 * (data[c_start] | (data[c_start + 1] << 8) | (data[c_start + 2] << 16))
                fy = 2 * (data[c_start + 3] | (data[c_start + 4] << 8) | (data[c_start + 5] << 16))
                fw = 1 + (data[c_start + 6] | (data[c_start + 7] << 8) | (data[c_start + 8] << 16))
                fh = 1 + (data[c_start + 9] | (data[c_start + 10] << 8) | (data[c_start + 11] << 16))
                max_w = max(max_w, fw, fx + fw)
                max_h = max(max_h, fh, fy + fh)
                if not _scan_chunks(c_start + 16, c_end, False):
                    return False
            cur = c_end + (c_size & 1)
        return True

    if not _scan_chunks(pos, end, True) or not saw_image:
        return None
    return (max_w, max_h, 4)


def _inspect_image(data):
    """Identify supported raster format and decoded pixel geometry from headers
    without decompressing pixel data.

    Returns `(ext, width, height, bytes_per_pixel)` or `None`.
    """
    ext = _detect_image_ext(data)
    if ext is None:
        return None
    if ext == ".png":
        info = _parse_png_info(data)
    elif ext == ".jpg":
        info = _parse_jpeg_info(data)
    elif ext == ".gif":
        info = _parse_gif_info(data)
    elif ext == ".webp":
        info = _parse_webp_info(data)
    else:
        return None
    if info is None:
        return None
    return (ext, info[0], info[1], info[2])


def _validate_poster_image(
    data,
    max_dim=MAX_POSTER_DIMENSION,
    max_pixels=MAX_POSTER_PIXELS,
    max_decoded_bytes=MAX_POSTER_DECODED_BYTES,
):
    """Verify raster format and bound decoded pixel allocation before Qt ever
    opens the cached file. Returns `(ext, width, height)` or raises
    `EndpointRefused`."""
    inspected = _inspect_image(data)
    if inspected is None:
        raise EndpointRefused("unsupported poster format")
    ext, width, height, bpp = inspected
    pixels = width * height
    if (
        width > max_dim
        or height > max_dim
        or pixels > max_pixels
        or pixels * bpp > max_decoded_bytes
    ):
        raise EndpointRefused("poster dimensions too large")
    return (ext, width, height)


def _default_poster_cache_dir():
    override = os.environ.get("OMARCHY_KODI_CACHE_DIR")
    if override:
        return override
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        try:
            st = os.lstat(runtime_dir)
            if stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid():
                return os.path.join(runtime_dir, "omarchy-kodi", "posters")
        except OSError:
            pass
    cache_home = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(cache_home, "omarchy-kodi", "posters")


def _ensure_private_dir(path):
    """Create `path` (and its immediate parent if needed) with 0700 permissions,
    refusing symlinks or directories owned by another user."""
    uid = os.getuid()
    p = pathlib.Path(path)
    parent = p.parent
    if not parent.exists():
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    # Only enforce ownership on our own cache leaf (and parent if it's omarchy-kodi).
    if parent.name == "omarchy-kodi":
        pst = os.lstat(parent)
        if not stat.S_ISDIR(pst.st_mode) or pst.st_uid != uid:
            raise OSError("unsafe cache parent directory")
        if pst.st_mode & 0o077:
            os.chmod(parent, 0o700)

    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
        raise OSError("unsafe cache directory")
    if st.st_mode & 0o077:
        os.chmod(path, 0o700)
    return str(p.resolve())


def _lookup_cached_poster(
    cache_dir,
    key,
    max_bytes=MAX_POSTER_BYTES,
    max_dim=MAX_POSTER_DIMENSION,
    max_pixels=MAX_POSTER_PIXELS,
    max_decoded_bytes=MAX_POSTER_DECODED_BYTES,
):
    uid = os.getuid()
    now = time.time()
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    for ext in (".jpg", ".png", ".webp", ".gif"):
        candidate = os.path.join(cache_dir, key + ext)
        fd = -1
        try:
            fd = os.open(candidate, open_flags)
            st = os.fstat(fd)
            if not (
                stat.S_ISREG(st.st_mode)
                and st.st_uid == uid
                and 0 < st.st_size <= max_bytes
                and (now - st.st_mtime) < POSTER_CACHE_TTL
            ):
                continue
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                raw = fh.read(max_bytes + 1)
        except OSError:
            continue
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if not raw or len(raw) > max_bytes:
            continue
        try:
            validated_ext, _w, _h = _validate_poster_image(
                raw,
                max_dim=max_dim,
                max_pixels=max_pixels,
                max_decoded_bytes=max_decoded_bytes,
            )
        except EndpointRefused:
            continue
        if validated_ext == ext:
            return pathlib.Path(candidate).as_uri()
    return None


def _prune_poster_cache(cache_dir):
    entries = []
    now = time.time()
    try:
        with os.scandir(cache_dir) as it:
            for entry in it:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                if entry.name.startswith(".tmp-"):
                    if now - st.st_mtime > 60:
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
                    continue
                entries.append((st.st_mtime, entry.path))
    except OSError:
        return
    entries.sort(reverse=True)
    for _mtime, stale_path in entries[MAX_CACHED_POSTERS:]:
        try:
            os.unlink(stale_path)
        except OSError:
            pass


def poster_url_from_item(item):
    """Unwrapped http(s) poster candidate URL from Kodi item art, or "".

    Kodi wraps every art path in its own `image://` proxy with the real location
    percent-encoded inside, e.g.
        image://http%3a%2f%2fhost%2fItems%2f<id>%2fImages%2fPrimary%2f0/
    so it has to be unwrapped before anything but Kodi can fetch it.

    `poster` is preferred over `thumb`: for an episode Kodi's `poster` is the
    SERIES poster while `thumb` is a still from that episode.

    Only http(s) survives. Local paths, `smb://`, or bare `DefaultVideo.png`
    return "" so the panel shows no thumbnail rather than a broken one.
    """
    art = item.get("art") or {}
    raw = art.get("poster") or art.get("thumb") or item.get("thumbnail") or ""
    url = str(raw).strip()

    if url.startswith("image://"):
        url = url[len("image://"):]
    # Trailing slash is Kodi's, added outside the encoding — strip before
    # decoding or it becomes part of the query string.
    url = urllib.parse.unquote(url.rstrip("/")).strip()

    if not url.lower().startswith(("http://", "https://")):
        return ""

    # Media-server image routes honour maxHeight even alongside Format=original.
    # Guarded on /Images/ so non-matching sources pass through untouched.
    if "/Images/" in url and "maxHeight=" not in url:
        sep = "&" if "?" in url else "?"
        url = "%s%smaxHeight=%d" % (url, sep, POSTER_MAX_HEIGHT)

    return url


def poster_key(poster_url):
    """Stable 32-hex-char cache key for an unwrapped poster URL."""
    return hashlib.sha256(poster_url.encode("utf-8")).hexdigest()[:32]


def cached_poster(
    ctl,
    poster_url,
    stream_url=None,
    max_bytes=MAX_POSTER_BYTES,
    cache_dir=None,
    max_dim=MAX_POSTER_DIMENSION,
    max_pixels=MAX_POSTER_PIXELS,
    max_decoded_bytes=MAX_POSTER_DECODED_BYTES,
):
    """Validate `poster_url` against destination policy (without network I/O)
    and check the local poster cache. Returns `(key, local_file_uri_or_empty)`."""
    _poster_policy(poster_url, ctl, stream_url=stream_url)
    key = poster_key(poster_url)
    target_dir = cache_dir or _default_poster_cache_dir()
    uid = os.getuid()
    p = pathlib.Path(target_dir)
    parent = p.parent
    if parent.name == "omarchy-kodi":
        try:
            pst = os.lstat(parent)
        except OSError:
            return (key, "")
        if not stat.S_ISDIR(pst.st_mode) or pst.st_uid != uid:
            return (key, "")
    try:
        st = os.lstat(target_dir)
    except OSError:
        return (key, "")
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
        return (key, "")
    resolved_cache_dir = str(p.resolve())
    cached = _lookup_cached_poster(
        resolved_cache_dir,
        key,
        max_bytes=max_bytes,
        max_dim=max_dim,
        max_pixels=max_pixels,
        max_decoded_bytes=max_decoded_bytes,
    )
    return (key, cached or "")


def fetch_poster(
    ctl,
    poster_url,
    stream_url=None,
    timeout=POSTER_TIMEOUT,
    deadline=None,
    max_bytes=MAX_POSTER_BYTES,
    cache_dir=None,
    max_dim=MAX_POSTER_DIMENSION,
    max_pixels=MAX_POSTER_PIXELS,
    max_decoded_bytes=MAX_POSTER_DECODED_BYTES,
):
    """Validate, download (with strict destination/byte/time caps), verify
    raster format and decoded pixel dimensions, and locally cache a poster.
    Returns a local `file:///` URI."""
    req_deadline = _effective_deadline(timeout, deadline)
    http_validator, https_validator, allow_https_proxy = _poster_policy(
        poster_url, ctl, stream_url=stream_url
    )

    resolved_cache_dir = _ensure_private_dir(cache_dir or _default_poster_cache_dir())
    key = poster_key(poster_url)
    cached = _lookup_cached_poster(
        resolved_cache_dir,
        key,
        max_bytes=max_bytes,
        max_dim=max_dim,
        max_pixels=max_pixels,
        max_decoded_bytes=max_decoded_bytes,
    )
    if cached is not None:
        return cached

    # Never attach Kodi Basic-auth credentials to poster requests.
    req = urllib.request.Request(
        poster_url,
        headers={"Accept": "image/jpeg,image/png,image/webp,image/gif"},
    )
    opener = _build_opener(
        req_deadline,
        http_ip_validator=http_validator,
        https_ip_validator=https_validator,
        ip_error_msg=_POSTER_DEST_MSG,
        allow_https_proxy=allow_https_proxy,
    )
    try:
        with opener.open(req, timeout=_remaining(req_deadline)) as r:
            if r.geturl() != poster_url:
                raise EndpointRefused("redirected")
            ct = (r.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ct and ct.startswith(_DISALLOWED_POSTER_CT_PREFIXES):
                raise EndpointRefused("unsupported poster format")
            raw = _read_bounded(r, max_bytes, req_deadline)
    except EndpointRefused:
        raise
    except urllib.error.HTTPError as e:
        code = e.code
        e.close()
        raise Unreachable("http %d" % code)
    except Exception as e:
        if _is_timeout_error(e):
            raise Unreachable("timed out")
        raise Unreachable("unreachable")

    ext, _w, _h = _validate_poster_image(
        raw,
        max_dim=max_dim,
        max_pixels=max_pixels,
        max_decoded_bytes=max_decoded_bytes,
    )

    dst_path = os.path.join(resolved_cache_dir, key + ext)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=resolved_cache_dir, prefix=".tmp-", delete=False
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(raw)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, dst_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    _prune_poster_cache(resolved_cache_dir)
    return pathlib.Path(dst_path).as_uri()


def active_players(ctl, timeout=POLL_TIMEOUT, deadline=None):
    return rpc(
        ctl, "Player.GetActivePlayers", timeout=timeout, deadline=deadline
    ).get("result") or []


def passthrough(ctl, timeout=POLL_TIMEOUT, deadline=None):
    """True when Kodi is bitstreaming audio to an external decoder.

    Unlike Player.GetProperties' `canseek`, which reports true even where seeking
    is ignored, this setting is authoritative: with passthrough on, Kodi hands
    the untouched bitstream to the amp/TV and cannot attenuate it. SetVolume
    still moves the reported number, so the only honest reading of "can I change
    the volume from here" is this flag.

    Returns False rather than raising if the setting cannot be read: a volume
    control that works is a better failure than one hidden by a transient error.
    """
    try:
        r = rpc(
            ctl,
            "Settings.GetSettingValue",
            {"setting": "audiooutput.passthrough"},
            timeout=timeout,
            deadline=deadline,
        ).get("result") or {}
        return bool(r.get("value"))
    except Exception:
        return False


def control(ctl, action, deadline=None):
    """Raises on failure. Returns nothing useful; the next poll is the truth."""
    req_deadline = (
        float(deadline) if deadline is not None else time.monotonic() + CONTROL_TOTAL_TIMEOUT
    )

    # Volume and mute go through Input.ExecuteAction, NOT Application.SetVolume.
    #
    # ExecuteAction is the user-level action — the same path a remote's volume
    # key takes — so Kodi routes it wherever that install sends volume. On this
    # box (CoreELEC/Amlogic, audiooutput.passthrough on) it is forwarded over
    # HDMI-CEC to the receiver, which is the only thing that can change the level
    # of a bitstream Kodi is not decoding. With passthrough off the same call
    # moves Kodi's own mixer. One API, correct in both configurations.
    #
    # Application.SetVolume is deliberately NOT used: under passthrough it moves
    # Kodi's reported number while nothing audible changes, and its documented
    # {"volume":"increment"}/{"decrement"} form is a silent no-op on this box —
    # it returns the UNCHANGED level and reports success. Verified by ear against
    # the receiver 2026-08-13: nine ExecuteAction steps audibly dropped the
    # volume while Application.GetProperties stayed pinned at 100.
    #
    # These are application-level and work with nothing playing, which is exactly
    # when you want to turn a too-loud Kodi down.
    if action == "volup":
        return rpc(ctl, "Input.ExecuteAction", {"action": "volumeup"}, deadline=req_deadline)
    if action == "voldown":
        return rpc(ctl, "Input.ExecuteAction", {"action": "volumedown"}, deadline=req_deadline)
    if action == "mute":
        return rpc(ctl, "Input.ExecuteAction", {"action": "mute"}, deadline=req_deadline)

    players = active_players(ctl, timeout=COMMAND_TIMEOUT, deadline=req_deadline)
    if not players:
        raise RuntimeError("nothing is playing")
    pid = players[0]["playerid"]

    if action == "playpause":
        return rpc(ctl, "Player.PlayPause", {"playerid": pid}, deadline=req_deadline)
    if action == "stop":
        return rpc(ctl, "Player.Stop", {"playerid": pid}, deadline=req_deadline)
    if action == "next":
        return rpc(ctl, "Player.GoTo", {"playerid": pid, "to": "next"}, deadline=req_deadline)
    if action == "previous":
        # Kodi's "previous" restarts the current item first, matching every other
        # player; a second press within a couple of seconds is what steps back.
        # That is Kodi's behaviour, not something to paper over here.
        return rpc(ctl, "Player.GoTo", {"playerid": pid, "to": "previous"}, deadline=req_deadline)
    if action == "back30":
        return rpc(
            ctl, "Player.Seek", {"playerid": pid, "value": {"seconds": -30}}, deadline=req_deadline
        )
    if action == "fwd30":
        return rpc(
            ctl, "Player.Seek", {"playerid": pid, "value": {"seconds": 30}}, deadline=req_deadline
        )

    raise ValueError("unknown action %r" % action)
