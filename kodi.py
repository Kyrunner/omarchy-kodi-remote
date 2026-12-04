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
import select
import socket
import ssl
import stat
import struct
import tempfile
import threading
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
MAX_CONFIG_BYTES = 64 * 1024

# Scaled posters are ~23 KiB (originals ~250 KiB); cap poster downloads,
# decoded raster geometry, and the local cache tightly before anything reaches
# Qt's image loader.
MAX_POSTER_BYTES = 1 * 1024 * 1024
MAX_POSTER_DIM = 2048
MAX_POSTER_DIMENSION = MAX_POSTER_DIM
MAX_POSTER_PIXELS = 4_194_304
MAX_POSTER_DECODED_BYTES = 16 * 1024 * 1024
POSTER_CACHE_TTL = 3600
MAX_CACHED_POSTERS = 16
MAX_POSTER_CACHE_BYTES = 8 * 1024 * 1024
MAX_JPEG_SCANS = 16

# Response/data bounds so a misbehaving server cannot flood the UI or logs.
MAX_PLAYERS = 4
MAX_TITLE_LEN = 200
MAX_SUBTITLE_LEN = 200
MAX_TYPE_LEN = 32
MAX_SOURCE_LEN = 128
MAX_ERROR_LEN = 160
MAX_ARTISTS = 8
MAX_POSTER_URL_LEN = 4096
MAX_DURATION_SECS = 86400 * 30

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


# Loopback, RFC 1918, and IPv6 ULA only. Spelled out rather than
# ipaddress.is_private, which also covers link-local metadata (169.254/16,
# fe80::/10), CGNAT (100.64/10), reserved, unspecified, and documentation ranges.
_LOOPBACK_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
)
_LAN_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)
_PRIVATE_NETS = _LOOPBACK_NETS + _LAN_NETS

_HTTP_PRIVATE_MSG = "url must be https unless it is a private or loopback address"
_HTTP_LOOPBACK_MSG = "url with credentials must be https unless it is a loopback address"
_POSTER_DEST_MSG = "poster destination is not allowed"

_DISALLOWED_POSTER_CT_PREFIXES = (
    "text/",
    "application/json",
    "application/xml",
    "application/javascript",
    "application/xhtml",
    "image/svg",
)


def _clean_text(value, max_len):
    """Strip ASCII control characters, normalize whitespace, and cap length."""
    if value is None:
        return ""
    s = str(value)
    cleaned = []
    for ch in s:
        code = ord(ch)
        if ch in ("\r", "\n", "\t"):
            cleaned.append(" ")
        elif code >= 0x20 and code != 0x7F:
            cleaned.append(ch)
    out = " ".join("".join(cleaned).split())
    if len(out) > max_len:
        out = out[:max_len]
    return out


def _has_control_chars(s):
    return any(ord(c) < 0x20 or ord(c) == 0x7F for c in s)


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
    """True when addr is an RFC 1918, IPv6 ULA, or loopback IP address."""
    return _in_nets(addr, _PRIVATE_NETS)


def _is_lan_ip(addr):
    """True when addr is an RFC 1918 or IPv6 ULA address (excludes loopback,
    link-local metadata, and CGNAT ranges)."""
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


def _resolve_with_deadline(host, port, deadline):
    """Resolve `host:port` bounded by `deadline`.

    Literal IP addresses take a synchronous `AI_NUMERICHOST` fast path with zero
    DNS blocking; hostnames run on a daemon thread joined against `_remaining()`.
    """
    rem = _remaining(deadline)
    if _parse_ip(host) is not None:
        return socket.getaddrinfo(
            host, port, 0, socket.SOCK_STREAM, 0, socket.AI_NUMERICHOST
        )

    result = []
    err = []

    def _worker():
        try:
            result.append(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM))
        except BaseException as exc:
            err.append(exc)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(timeout=rem)
    if t.is_alive():
        raise TimeoutError("request timed out")
    if err:
        raise err[0]
    return result[0] if result else []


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
    """Resolve once (bounded), validate every returned IP, connect directly to
    the verified sockaddr (no DNS-rebinding TOCTOU), verify getpeername(), and
    bound every attempt by `deadline`."""
    infos = _resolve_with_deadline(host, port, deadline)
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
    """HTTPS connection enforcing a single whole-request deadline (including
    DNS, TCP connect, and TLS handshake) and optional IP-boundary validation."""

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
        if self._tunnel_host:
            raise EndpointRefused("proxy tunnel is not allowed")
        raw_sock = _connect_with_deadline(
            self.host,
            self.port,
            self._deadline,
            source_address=self.source_address,
            ip_validator=self._ip_validator,
            ip_error_msg=self._ip_error_msg,
        )
        tls_sock = None
        try:
            raw_sock.settimeout(0.0)
            tls_sock = self._context.wrap_socket(
                raw_sock,
                server_hostname=self.host,
                do_handshake_on_connect=False,
            )
            while True:
                rem = _remaining(self._deadline)
                try:
                    tls_sock.do_handshake()
                    break
                except ssl.SSLWantReadError:
                    readable, _, _ = select.select([tls_sock], [], [], rem)
                    if not readable:
                        raise TimeoutError("request timed out")
                except ssl.SSLWantWriteError:
                    _, writable, _ = select.select([], [tls_sock], [], rem)
                    if not writable:
                        raise TimeoutError("request timed out")
            tls_sock.settimeout(_remaining(self._deadline))
            self.sock = _DeadlineSocket(tls_sock, self._deadline)
        except Exception:
            try:
                if tls_sock is not None:
                    tls_sock.close()
                else:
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
        if req.has_proxy():
            raise EndpointRefused("proxy is not allowed")
        return self.do_open(
            _DeadlineHTTPSConnection,
            req,
            context=self._context,
            deadline=self._deadline,
            ip_validator=self._ip_validator,
            ip_error_msg=self._ip_error_msg,
        )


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
):
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PrivateHTTPHandler(deadline, ip_validator=http_ip_validator, ip_error_msg=ip_error_msg),
        _DeadlineHTTPSHandler(deadline, ip_validator=https_ip_validator, ip_error_msg=ip_error_msg),
        _NoRedirects(),
    )


def _origin(url):
    """Normalized (scheme, hostname_lower, port) for an http(s) URL, or None.

    Rejects control characters, non-http(s) schemes, embedded credentials
    (user:pass@), missing hostnames, and invalid ports.
    """
    if not isinstance(url, str) or not url or len(url) > MAX_POSTER_URL_LEN:
        return None
    if _has_control_chars(url):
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
    elif not (1 <= port <= 65535):
        return None
    return (scheme, parts.hostname.lower(), port)


def _validate_url(url, *, require_loopback=False):
    ip_check = _is_loopback_ip if require_loopback else _is_private_ip
    err_msg = _HTTP_LOOPBACK_MSG if require_loopback else _HTTP_PRIVATE_MSG
    if not isinstance(url, str) or not url or len(url) > MAX_POSTER_URL_LEN:
        raise EndpointRefused(err_msg)
    if _has_control_chars(url):
        raise EndpointRefused(err_msg)
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        raise EndpointRefused(err_msg)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise EndpointRefused(err_msg)
    if parts.username is not None or parts.password is not None:
        raise EndpointRefused(err_msg)
    if parts.query or parts.fragment:
        raise EndpointRefused(err_msg)
    if port is not None and not (1 <= port <= 65535):
        raise EndpointRefused(err_msg)
    if scheme == "http":
        ip = _parse_ip(parts.hostname)
        if ip is not None and not ip_check(ip):
            raise EndpointRefused(err_msg)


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
    fd = -1
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_CONFIG_BYTES:
            raise ConfigError("bad config")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ConfigError("bad config")
        cfg = json.loads(raw.decode("utf-8"))
    except FileNotFoundError:
        raise ConfigError("not configured")
    except ConfigError:
        raise
    except Exception:
        raise ConfigError("bad config")
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    if not isinstance(cfg, dict):
        raise ConfigError("bad config")

    raw_url = cfg.get("url")
    if not isinstance(raw_url, str) or _has_control_chars(raw_url):
        raise ConfigError("bad config")
    # Stripped because a value pasted out of Kodi's settings screen often carries
    # trailing spaces, which would otherwise land in the URL verbatim.
    url = raw_url.strip().rstrip("/")
    if not url or _origin(url) is None:
        raise ConfigError("bad config")
    url_parts = urllib.parse.urlsplit(url)
    if url_parts.query or url_parts.fragment:
        raise ConfigError("bad config")

    raw_user = cfg.get("user")
    raw_password = cfg.get("password")
    if raw_user is not None and (not isinstance(raw_user, str) or _has_control_chars(raw_user)):
        raise ConfigError("bad config")
    if raw_password is not None and (
        not isinstance(raw_password, str) or _has_control_chars(raw_password)
    ):
        raise ConfigError("bad config")
    user = (raw_user or "").strip()
    password = (raw_password or "").strip()

    raw_origins = cfg.get("poster_origins")
    poster_origins = []
    if raw_origins is not None:
        if not isinstance(raw_origins, list) or len(raw_origins) > 32:
            raise ConfigError("bad config")
        for entry in raw_origins:
            if not isinstance(entry, str):
                raise ConfigError("bad config")
            cleaned_origin = entry.strip()
            if _origin(cleaned_origin) is None:
                raise ConfigError("bad config")
            orig_parts = urllib.parse.urlsplit(cleaned_origin)
            if orig_parts.query or orig_parts.fragment:
                raise ConfigError("bad config")
            poster_origins.append(cleaned_origin)

    raw_music_only = cfg.get("music_only")
    if raw_music_only is not None and not isinstance(raw_music_only, bool):
        raise ConfigError("bad config")

    return {
        "url": url,
        "user": user,
        "password": password,
        "poster_origins": poster_origins,
        "music_only": bool(raw_music_only),
    }


def rpc(ctl, method, params=None, timeout=COMMAND_TIMEOUT, deadline=None):
    req_deadline = _effective_deadline(timeout, deadline)
    user = (ctl.get("user") if isinstance(ctl, dict) else None) or ""
    password = (ctl.get("password") if isinstance(ctl, dict) else None) or ""
    if user or password:
        if (
            not isinstance(user, str)
            or not isinstance(password, str)
            or _has_control_chars(user)
            or _has_control_chars(password)
        ):
            raise EndpointRefused("invalid credentials")
    has_creds = bool(user or password)
    ip_check = _is_loopback_ip if has_creds else _is_private_ip
    err_msg = _HTTP_LOOPBACK_MSG if has_creds else _HTTP_PRIVATE_MSG

    base_url = ctl.get("url") if isinstance(ctl, dict) else ""
    if not isinstance(base_url, str) or not base_url:
        raise EndpointRefused(err_msg)
    url = base_url.rstrip("/") + "/jsonrpc"
    _validate_url(url, require_loopback=has_creds)

    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params:
        body["params"] = params
    headers = {"Content-Type": "application/json"}
    if has_creds:
        cred = "%s:%s" % (user, password)
        headers["Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()

    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers=headers,
    )
    opener = _build_opener(
        req_deadline,
        http_ip_validator=ip_check,
        ip_error_msg=err_msg,
    )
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

    if not isinstance(payload, dict):
        raise Unreachable("bad response")

    # A JSON-RPC error is a 200 with an `error` member, so it has to be checked
    # separately or a rejected method reads as success with no result.
    if "error" in payload and payload["error"] is not None:
        err_obj = payload["error"]
        if isinstance(err_obj, dict):
            raw_msg = err_obj.get("message")
        elif isinstance(err_obj, str):
            raw_msg = err_obj
        else:
            raw_msg = ""
        msg = _clean_text(raw_msg, MAX_ERROR_LEN).lower() or "rpc error"
        raise Unreachable(msg)

    if "result" not in payload:
        raise Unreachable("bad response")

    return payload


def _poster_policy(poster_url, ctl, stream_url=None):
    """Validate that `poster_url` targets an allowed origin and return
    (http_ip_validator, https_ip_validator).

    Allowed destinations:
    1. Exact origin of the configured Kodi server (`ctl["url"]`).
    2. Exact origin of an entry in `ctl["poster_origins"]` (explicit opt-in).
       Plain `http://` in (1) and (2) still requires RFC 1918/ULA/loopback IPs.
    3. Exact origin of the currently playing stream (`stream_url`, e.g. a LAN
       media server), restricted to RFC 1918 / IPv6 ULA IPs (or loopback only
       when Kodi itself is configured on loopback) on BOTH http and https.
    All environment proxies are disabled.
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
            return (_is_private_ip, None)
        return (_is_private_ip, None)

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
        return (_stream_ip_allowed, _stream_ip_allowed)

    raise EndpointRefused(_POSTER_DEST_MSG)


_PNG_COLOR_BIT_DEPTHS = {
    0: (1, 2, 4, 8, 16),
    2: (8, 16),
    3: (1, 2, 4, 8),
    4: (8, 16),
    6: (8, 16),
}
_PNG_SAMPLES_PER_PIXEL = {
    0: 1,
    2: 3,
    3: 1,
    4: 2,
    6: 4,
}
_PNG_APNG_CHUNKS = frozenset((b"acTL", b"fcTL", b"fdAT"))
_ADAM7_PASSES = (
    (0, 8, 0, 8),
    (4, 8, 0, 8),
    (0, 4, 4, 8),
    (2, 4, 0, 4),
    (0, 2, 2, 4),
    (1, 2, 0, 2),
    (0, 1, 1, 2),
)
_JPEG_ALLOWED_SOF_MARKERS = frozenset((0xC0, 0xC1, 0xC2))
_JPEG_ALLOWED_TABLE_MARKERS = frozenset((0xC4, 0xDB, 0xDD))


def _detect_image_ext(data):
    """Identify supported raster image formats by magic bytes; refuse everything
    else (HTML, SVG/XML, JSON, scripts)."""
    if not isinstance(data, (bytes, bytearray)):
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def _check_image_bounds(width, height, bpp, max_dim, max_pixels, max_decoded_bytes):
    if width <= 0 or height <= 0:
        raise EndpointRefused("unsupported poster format")
    pixels = width * height
    if (
        width > max_dim
        or height > max_dim
        or pixels > max_pixels
        or pixels * bpp > max_decoded_bytes
    ):
        raise EndpointRefused("poster dimensions too large")


def _png_expected_raw_bytes(width, height, bit_depth, color_type, interlace):
    bits_per_pixel = _PNG_SAMPLES_PER_PIXEL[color_type] * bit_depth
    if interlace == 0:
        return height * (1 + (width * bits_per_pixel + 7) // 8)
    total = 0
    for x0, dx, y0, dy in _ADAM7_PASSES:
        pw = (width - x0 + dx - 1) // dx if width > x0 else 0
        ph = (height - y0 + dy - 1) // dy if height > y0 else 0
        if pw > 0 and ph > 0:
            total += ph * (1 + (pw * bits_per_pixel + 7) // 8)
    return total


def _verify_png_idat_stream(idat_payloads, expected_raw):
    """Stream-decompress concatenated IDAT chunks bounded to `expected_raw`
    bytes, requiring zlib EOF with no trailing unused data."""
    decomp = zlib.decompressobj()
    decompressed_len = 0
    step_limit = 65536
    for payload in idat_payloads:
        if decomp.eof:
            if payload:
                return False
            continue
        buf = payload
        while buf:
            remaining = expected_raw - decompressed_len
            limit = min(step_limit, remaining + 1)
            try:
                out = decomp.decompress(buf, limit)
            except zlib.error:
                return False
            decompressed_len += len(out)
            if decompressed_len > expected_raw:
                return False
            if decomp.eof:
                if decomp.unused_data:
                    return False
                buf = b""
            else:
                buf = decomp.unconsumed_tail
    if not decomp.eof:
        try:
            tail = decomp.flush(min(step_limit, expected_raw - decompressed_len + 1))
        except zlib.error:
            return False
        decompressed_len += len(tail)
    return bool(decomp.eof and not decomp.unused_data and decompressed_len == expected_raw)


def _sanitize_png_strict(data, max_dim, max_pixels, max_decoded_bytes):
    """Validate a static PNG, stream-verify IDAT against exact raw scanline size,
    strip all ancillary/metadata chunks except optional tRNS, and rebuild clean PNG."""
    n = len(data)
    if n < 33 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise EndpointRefused("unsupported poster format")
    ihdr_len = struct.unpack_from(">I", data, 8)[0]
    if ihdr_len != 13 or data[12:16] != b"IHDR":
        raise EndpointRefused("unsupported poster format")
    expected_ihdr_crc = zlib.crc32(data[12:29]) & 0xFFFFFFFF
    actual_ihdr_crc = struct.unpack_from(">I", data, 29)[0]
    if actual_ihdr_crc != expected_ihdr_crc:
        raise EndpointRefused("unsupported poster format")

    width, height, bit_depth, color_type, compression, filt, interlace = (
        struct.unpack_from(">IIBBBBB", data, 16)
    )
    if bit_depth not in _PNG_COLOR_BIT_DEPTHS.get(color_type, ()):
        raise EndpointRefused("unsupported poster format")
    if compression != 0 or filt != 0 or interlace not in (0, 1):
        raise EndpointRefused("unsupported poster format")
    bpp = 8 if bit_depth == 16 else 4
    _check_image_bounds(width, height, bpp, max_dim, max_pixels, max_decoded_bytes)

    ihdr_chunk = data[8:33]
    plte_chunk = None
    plte_entries = 0
    trns_chunk = None
    idat_chunks = []
    idat_payloads = []
    idat_started = False
    idat_finished = False
    iend_chunk = None

    pos = 33
    while pos + 12 <= n:
        chunk_len = struct.unpack_from(">I", data, pos)[0]
        chunk_type = data[pos + 4 : pos + 8]
        if not all((65 <= b <= 90) or (97 <= b <= 122) for b in chunk_type):
            raise EndpointRefused("unsupported poster format")
        chunk_end = pos + 12 + chunk_len
        if chunk_end > n:
            raise EndpointRefused("unsupported poster format")
        payload_start = pos + 8
        payload_end = payload_start + chunk_len
        chunk_raw = data[pos:chunk_end]
        pos = chunk_end

        if chunk_type == b"IHDR" or chunk_type in _PNG_APNG_CHUNKS:
            raise EndpointRefused("unsupported poster format")

        if chunk_type == b"IEND":
            if chunk_len != 0 or pos != n:
                raise EndpointRefused("unsupported poster format")
            expected_crc = zlib.crc32(chunk_type) & 0xFFFFFFFF
            actual_crc = struct.unpack_from(">I", chunk_raw, 8)[0]
            if actual_crc != expected_crc:
                raise EndpointRefused("unsupported poster format")
            iend_chunk = chunk_raw
            break

        if chunk_type == b"IDAT":
            if idat_finished:
                raise EndpointRefused("unsupported poster format")
            expected_crc = zlib.crc32(data[payload_start - 4 : payload_end]) & 0xFFFFFFFF
            actual_crc = struct.unpack_from(">I", data, payload_end)[0]
            if actual_crc != expected_crc:
                raise EndpointRefused("unsupported poster format")
            idat_started = True
            idat_chunks.append(chunk_raw)
            idat_payloads.append(data[payload_start:payload_end])
            continue

        if idat_started:
            idat_finished = True

        if chunk_type == b"PLTE":
            if (
                plte_chunk is not None
                or idat_started
                or trns_chunk is not None
                or color_type in (0, 4)
                or chunk_len == 0
                or (chunk_len % 3) != 0
                or chunk_len > 768
            ):
                raise EndpointRefused("unsupported poster format")
            entries = chunk_len // 3
            if color_type == 3 and entries > (1 << bit_depth):
                raise EndpointRefused("unsupported poster format")
            expected_crc = zlib.crc32(data[payload_start - 4 : payload_end]) & 0xFFFFFFFF
            actual_crc = struct.unpack_from(">I", data, payload_end)[0]
            if actual_crc != expected_crc:
                raise EndpointRefused("unsupported poster format")
            plte_chunk = chunk_raw
            plte_entries = entries
            continue

        if chunk_type == b"tRNS":
            if trns_chunk is not None or idat_started or color_type in (4, 6):
                raise EndpointRefused("unsupported poster format")
            if color_type == 0 and chunk_len != 2:
                raise EndpointRefused("unsupported poster format")
            if color_type == 2 and chunk_len != 6:
                raise EndpointRefused("unsupported poster format")
            if color_type == 3 and (plte_chunk is None or chunk_len == 0 or chunk_len > plte_entries):
                raise EndpointRefused("unsupported poster format")
            expected_crc = zlib.crc32(data[payload_start - 4 : payload_end]) & 0xFFFFFFFF
            actual_crc = struct.unpack_from(">I", data, payload_end)[0]
            if actual_crc != expected_crc:
                raise EndpointRefused("unsupported poster format")
            trns_chunk = chunk_raw
            continue

        # Any other critical chunk cannot be safely dropped.
        if (chunk_type[0] & 0x20) == 0:
            raise EndpointRefused("unsupported poster format")
        # Ancillary metadata chunks (tEXt, zTXt, iTXt, iCCP, eXIf, pHYs, ...) are stripped.

    if iend_chunk is None or not idat_chunks:
        raise EndpointRefused("unsupported poster format")
    if color_type == 3 and plte_chunk is None:
        raise EndpointRefused("unsupported poster format")

    expected_raw = _png_expected_raw_bytes(width, height, bit_depth, color_type, interlace)
    if not _verify_png_idat_stream(idat_payloads, expected_raw):
        raise EndpointRefused("unsupported poster format")

    parts = [b"\x89PNG\r\n\x1a\n", ihdr_chunk]
    if plte_chunk is not None:
        parts.append(plte_chunk)
    if trns_chunk is not None:
        parts.append(trns_chunk)
    parts.extend(idat_chunks)
    parts.append(iend_chunk)
    return (b"".join(parts), width, height)


def _sanitize_jpeg_strict(data, max_dim, max_pixels, max_decoded_bytes):
    """Validate a standard 8-bit DCT JPEG through EOI, strip ALL APP* and COM
    metadata segments, reject DNL / excessive scans / trailing bytes, and rebuild."""
    n = len(data)
    if n < 4 or not data.startswith(b"\xff\xd8"):
        raise EndpointRefused("unsupported poster format")

    pos = 2
    dims = None
    sof_components = 0
    sos_count = 0
    saw_eoi = False
    out = [b"\xff\xd8"]

    while pos < n:
        if data[pos] != 0xFF:
            raise EndpointRefused("unsupported poster format")
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            raise EndpointRefused("unsupported poster format")
        marker = data[pos]
        pos += 1

        if marker == 0xD9:  # EOI
            if pos != n:
                raise EndpointRefused("unsupported poster format")
            out.append(b"\xff\xd9")
            saw_eoi = True
            break

        # Disallow stuffed zero, nested SOI, TEM, standalone RST outside scans, DNL.
        if marker in (0x00, 0x01, 0xD8, 0xDC) or (0xD0 <= marker <= 0xD7):
            raise EndpointRefused("unsupported poster format")

        if pos + 2 > n:
            raise EndpointRefused("unsupported poster format")
        seg_len = struct.unpack_from(">H", data, pos)[0]
        if seg_len < 2 or pos + seg_len > n:
            raise EndpointRefused("unsupported poster format")
        seg_end = pos + seg_len

        # Strip ALL APP0..APP15 (0xE0-0xEF) and COM (0xFE) segments.
        if (0xE0 <= marker <= 0xEF) or marker == 0xFE:
            pos = seg_end
            continue

        if marker in _JPEG_ALLOWED_SOF_MARKERS:
            if dims is not None or sos_count > 0 or seg_len < 8:
                raise EndpointRefused("unsupported poster format")
            precision, height, width, components = struct.unpack_from(">BHHB", data, pos + 2)
            if (
                precision != 8
                or components not in (1, 3, 4)
                or seg_len != 8 + 3 * components
            ):
                raise EndpointRefused("unsupported poster format")
            _check_image_bounds(width, height, 4, max_dim, max_pixels, max_decoded_bytes)
            dims = (width, height)
            sof_components = components
            out.append(bytes((0xFF, marker)) + data[pos:seg_end])
            pos = seg_end
            continue

        if marker in _JPEG_ALLOWED_TABLE_MARKERS:
            if marker == 0xDD and seg_len != 4:
                raise EndpointRefused("unsupported poster format")
            if marker in (0xC4, 0xDB) and seg_len < 3:
                raise EndpointRefused("unsupported poster format")
            out.append(bytes((0xFF, marker)) + data[pos:seg_end])
            pos = seg_end
            continue

        if marker == 0xDA:  # SOS
            if dims is None or sos_count >= MAX_JPEG_SCANS or seg_len < 6:
                raise EndpointRefused("unsupported poster format")
            ns = data[pos + 2]
            if ns < 1 or ns > sof_components or seg_len != 6 + 2 * ns:
                raise EndpointRefused("unsupported poster format")
            sos_count += 1

            # Walk entropy-coded scan data handling 0xFF 0x00 stuffing and RST0-RST7.
            cur = seg_end
            next_marker_pos = None
            while cur < n:
                ff = data.find(b"\xff", cur)
                if ff == -1:
                    raise EndpointRefused("unsupported poster format")
                j = ff + 1
                while j < n and data[j] == 0xFF:
                    j += 1
                if j >= n:
                    raise EndpointRefused("unsupported poster format")
                nxt = data[j]
                if nxt == 0x00:
                    if j != ff + 1:
                        raise EndpointRefused("unsupported poster format")
                    cur = j + 1
                    continue
                if 0xD0 <= nxt <= 0xD7:
                    cur = j + 1
                    continue
                next_marker_pos = ff
                break
            if next_marker_pos is None:
                raise EndpointRefused("unsupported poster format")
            out.append(b"\xff\xda" + data[pos:next_marker_pos])
            pos = next_marker_pos
            continue

        # Reject all unsupported SOF variants (arithmetic/lossless/hierarchical) and unknown markers.
        raise EndpointRefused("unsupported poster format")

    if not saw_eoi or dims is None or sos_count < 1:
        raise EndpointRefused("unsupported poster format")
    return (b"".join(out), dims[0], dims[1])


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


def _sanitize_gif_strict(data, max_dim, max_pixels, max_decoded_bytes):
    """Validate a static single-frame GIF, strip all extensions except at most
    one 4-byte Graphic Control Extension (0xF9), require 0x3B trailer with no
    trailing bytes, and rebuild clean static GIF bytes."""
    n = len(data)
    if n < 13 or not data.startswith((b"GIF87a", b"GIF89a")):
        raise EndpointRefused("unsupported poster format")
    header = data[:6]
    ls_w, ls_h, packed = struct.unpack_from("<HHB", data, 6)
    _check_image_bounds(ls_w, ls_h, 4, max_dim, max_pixels, max_decoded_bytes)

    pos = 13
    if packed & 0x80:
        pos += 3 * (1 << ((packed & 0x07) + 1))
        if pos > n:
            raise EndpointRefused("unsupported poster format")
    lsd_and_gct = data[6:pos]

    max_w, max_h = ls_w, ls_h
    frames = 0
    gce_bytes = None
    frame_bytes = None
    saw_trailer = False

    while pos < n:
        sentinel = data[pos]
        pos += 1
        if sentinel == 0x3B:
            if pos != n:
                raise EndpointRefused("unsupported poster format")
            saw_trailer = True
            break
        if sentinel == 0x21:
            if pos >= n:
                raise EndpointRefused("unsupported poster format")
            label = data[pos]
            pos += 1
            sub_start = pos
            sub_end = _skip_gif_subblocks(data, pos)
            if sub_end is None:
                raise EndpointRefused("unsupported poster format")
            if label == 0xF9:
                # Graphic Control Extension must be exactly one 4-byte sub-block + 0x00.
                if (sub_end - sub_start) != 6 or data[sub_start] != 4 or data[sub_end - 1] != 0:
                    raise EndpointRefused("unsupported poster format")
                if frames == 0 and gce_bytes is None:
                    gce_bytes = b"\x21\xf9" + data[sub_start:sub_end]
            # All other extensions (Comment, Application/NETSCAPE/XMP, Plain Text) are stripped.
            pos = sub_end
        elif sentinel == 0x2C:
            frames += 1
            if frames > 1:
                raise EndpointRefused("unsupported poster format")
            frame_start = pos - 1
            if pos + 9 > n:
                raise EndpointRefused("unsupported poster format")
            left, top, iw, ih, ipacked = struct.unpack_from("<HHHHB", data, pos)
            pos += 9
            if iw <= 0 or ih <= 0:
                raise EndpointRefused("unsupported poster format")
            max_w = max(max_w, iw, left + iw)
            max_h = max(max_h, ih, top + ih)
            _check_image_bounds(max_w, max_h, 4, max_dim, max_pixels, max_decoded_bytes)
            if ipacked & 0x80:
                pos += 3 * (1 << ((ipacked & 0x07) + 1))
                if pos > n:
                    raise EndpointRefused("unsupported poster format")
            if pos >= n:
                raise EndpointRefused("unsupported poster format")
            lzw_min = data[pos]
            if not (2 <= lzw_min <= 8):
                raise EndpointRefused("unsupported poster format")
            pos += 1
            data_end = _skip_gif_subblocks(data, pos)
            if data_end is None or data_end <= pos + 1:
                raise EndpointRefused("unsupported poster format")
            frame_bytes = data[frame_start:data_end]
            pos = data_end
        else:
            raise EndpointRefused("unsupported poster format")

    if not saw_trailer or frames != 1 or frame_bytes is None:
        raise EndpointRefused("unsupported poster format")

    out_header = b"GIF89a" if gce_bytes is not None else header
    parts = [out_header, lsd_and_gct]
    if gce_bytes is not None:
        parts.append(gce_bytes)
    parts.append(frame_bytes)
    parts.append(b"\x3b")
    return (b"".join(parts), max_w, max_h)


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


def _webp_chunk(fourcc, payload):
    pad = b"\x00" if (len(payload) & 1) else b""
    return fourcc + struct.pack("<I", len(payload)) + payload + pad


def _sanitize_webp_strict(data, max_dim, max_pixels, max_decoded_bytes):
    """Validate a static WebP with exact RIFF length, reject animated WebP,
    verify bitstream dimensions match VP8X canvas, strip all ICCP/EXIF/XMP/unknown
    chunks, and rebuild a minimal clean RIFF/WEBP payload."""
    n = len(data)
    if n < 20 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise EndpointRefused("unsupported poster format")
    riff_size = struct.unpack_from("<I", data, 4)[0]
    if riff_size < 12 or 8 + riff_size != n:
        raise EndpointRefused("unsupported poster format")

    chunks = []
    pos = 12
    while pos < n:
        if pos + 8 > n:
            raise EndpointRefused("unsupported poster format")
        fourcc = data[pos : pos + 4]
        csize = struct.unpack_from("<I", data, pos + 4)[0]
        cstart = pos + 8
        cend = cstart + csize
        if cend > n:
            raise EndpointRefused("unsupported poster format")
        pad = csize & 1
        if cend + pad > n:
            raise EndpointRefused("unsupported poster format")
        if pad and data[cend] != 0:
            raise EndpointRefused("unsupported poster format")
        chunks.append((fourcc, data[cstart:cend]))
        pos = cend + pad

    if not chunks:
        raise EndpointRefused("unsupported poster format")

    first_fourcc, first_payload = chunks[0]
    if first_fourcc == b"VP8 ":
        if len(chunks) != 1:
            raise EndpointRefused("unsupported poster format")
        dims = _parse_vp8_dims(first_payload)
        if dims is None:
            raise EndpointRefused("unsupported poster format")
        _check_image_bounds(dims[0], dims[1], 4, max_dim, max_pixels, max_decoded_bytes)
        body = b"WEBP" + _webp_chunk(b"VP8 ", first_payload)
        return (b"RIFF" + struct.pack("<I", len(body)) + body, dims[0], dims[1])

    if first_fourcc == b"VP8L":
        if len(chunks) != 1:
            raise EndpointRefused("unsupported poster format")
        dims = _parse_vp8l_dims(first_payload)
        if dims is None:
            raise EndpointRefused("unsupported poster format")
        _check_image_bounds(dims[0], dims[1], 4, max_dim, max_pixels, max_decoded_bytes)
        body = b"WEBP" + _webp_chunk(b"VP8L", first_payload)
        return (b"RIFF" + struct.pack("<I", len(body)) + body, dims[0], dims[1])

    if first_fourcc != b"VP8X" or len(first_payload) != 10:
        raise EndpointRefused("unsupported poster format")

    flags = first_payload[0]
    # Reserved bits (7, 6, 0) and reserved bytes 1..3 must be zero; reject animation flag (0x02).
    if (flags & 0xC1) != 0 or (flags & 0x02) != 0 or first_payload[1:4] != b"\x00\x00\x00":
        raise EndpointRefused("unsupported poster format")

    canvas_w = 1 + (first_payload[4] | (first_payload[5] << 8) | (first_payload[6] << 16))
    canvas_h = 1 + (first_payload[7] | (first_payload[8] << 8) | (first_payload[9] << 16))
    _check_image_bounds(canvas_w, canvas_h, 4, max_dim, max_pixels, max_decoded_bytes)

    alph_payload = None
    image_fourcc = None
    image_payload = None

    for fourcc, payload in chunks[1:]:
        if fourcc in (b"VP8X", b"ANIM", b"ANMF"):
            raise EndpointRefused("unsupported poster format")
        if fourcc == b"ALPH":
            if alph_payload is not None or image_fourcc is not None or (flags & 0x10) == 0 or not payload:
                raise EndpointRefused("unsupported poster format")
            alph_payload = payload
            continue
        if fourcc == b"VP8 ":
            if image_fourcc is not None:
                raise EndpointRefused("unsupported poster format")
            dims = _parse_vp8_dims(payload)
            if dims is None:
                raise EndpointRefused("unsupported poster format")
            _check_image_bounds(dims[0], dims[1], 4, max_dim, max_pixels, max_decoded_bytes)
            if dims != (canvas_w, canvas_h):
                raise EndpointRefused("unsupported poster format")
            image_fourcc = fourcc
            image_payload = payload
            continue
        if fourcc == b"VP8L":
            if image_fourcc is not None or alph_payload is not None:
                raise EndpointRefused("unsupported poster format")
            dims = _parse_vp8l_dims(payload)
            if dims is None:
                raise EndpointRefused("unsupported poster format")
            _check_image_bounds(dims[0], dims[1], 4, max_dim, max_pixels, max_decoded_bytes)
            if dims != (canvas_w, canvas_h):
                raise EndpointRefused("unsupported poster format")
            image_fourcc = fourcc
            image_payload = payload
            continue
        # Strip ICCP, EXIF, XMP , and any unknown metadata chunks.

    if image_fourcc is None or image_payload is None:
        raise EndpointRefused("unsupported poster format")

    if alph_payload is not None:
        cw = canvas_w - 1
        ch = canvas_h - 1
        vp8x_clean = bytes((
            0x10, 0x00, 0x00, 0x00,
            cw & 0xFF, (cw >> 8) & 0xFF, (cw >> 16) & 0xFF,
            ch & 0xFF, (ch >> 8) & 0xFF, (ch >> 16) & 0xFF,
        ))
        body = (
            b"WEBP"
            + _webp_chunk(b"VP8X", vp8x_clean)
            + _webp_chunk(b"ALPH", alph_payload)
            + _webp_chunk(b"VP8 ", image_payload)
        )
    else:
        body = b"WEBP" + _webp_chunk(image_fourcc, image_payload)

    return (b"RIFF" + struct.pack("<I", len(body)) + body, canvas_w, canvas_h)


def _sanitize_poster_image_strict(
    raw,
    max_dim=MAX_POSTER_DIM,
    max_pixels=MAX_POSTER_PIXELS,
    max_decoded_bytes=MAX_POSTER_DECODED_BYTES,
):
    """Sanitize a static raster image across PNG/JPEG/WebP/GIF, stripping all
    non-essential metadata and enforcing strict format & allocation bounds.

    Returns `(ext, clean_bytes, width, height)` or raises `EndpointRefused`.
    """
    ext = _detect_image_ext(raw)
    if ext is None:
        raise EndpointRefused("unsupported poster format")
    if ext == ".png":
        clean, w, h = _sanitize_png_strict(raw, max_dim, max_pixels, max_decoded_bytes)
    elif ext == ".jpg":
        clean, w, h = _sanitize_jpeg_strict(raw, max_dim, max_pixels, max_decoded_bytes)
    elif ext == ".webp":
        clean, w, h = _sanitize_webp_strict(raw, max_dim, max_pixels, max_decoded_bytes)
    elif ext == ".gif":
        clean, w, h = _sanitize_gif_strict(raw, max_dim, max_pixels, max_decoded_bytes)
    else:
        raise EndpointRefused("unsupported poster format")
    return (ext, clean, w, h)


def _sanitize_poster_image(
    raw,
    max_dim=MAX_POSTER_DIM,
    max_pixels=MAX_POSTER_PIXELS,
    max_decoded_bytes=MAX_POSTER_DECODED_BYTES,
):
    """Return `(ext, clean_bytes)` for a valid, sanitized static poster, or `None`."""
    try:
        ext, clean, _w, _h = _sanitize_poster_image_strict(
            raw,
            max_dim=max_dim,
            max_pixels=max_pixels,
            max_decoded_bytes=max_decoded_bytes,
        )
    except EndpointRefused:
        return None
    return (ext, clean)


def _validate_poster_image(
    data,
    max_dim=MAX_POSTER_DIM,
    max_pixels=MAX_POSTER_PIXELS,
    max_decoded_bytes=MAX_POSTER_DECODED_BYTES,
):
    """Verify and sanitize raster format and decoded bounds; returns `(ext, width, height)`."""
    ext, _clean, w, h = _sanitize_poster_image_strict(
        data,
        max_dim=max_dim,
        max_pixels=max_pixels,
        max_decoded_bytes=max_decoded_bytes,
    )
    return (ext, w, h)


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


def _verify_private_dir_fd(path, uid, fix_mode=False):
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
            raise OSError("unsafe cache directory")
        if fix_mode and (st.st_mode & 0o077):
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def _ensure_private_dir(path):
    """Create `path` (and its immediate parent if needed) with 0700 permissions,
    using fd-based O_DIRECTORY|O_NOFOLLOW + fstat/fchmod to refuse symlinks or
    directories owned by another user."""
    uid = os.getuid()
    p = pathlib.Path(path)
    parent = p.parent
    if not parent.exists():
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    # Only enforce ownership on our own cache leaf (and parent if it's omarchy-kodi).
    if parent.name == "omarchy-kodi":
        _verify_private_dir_fd(str(parent), uid, fix_mode=True)

    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    _verify_private_dir_fd(path, uid, fix_mode=True)
    return str(p.resolve())


def _evict_file_quiet(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _lookup_cached_poster(
    cache_dir,
    key,
    max_bytes=MAX_POSTER_BYTES,
    max_dim=MAX_POSTER_DIM,
    max_pixels=MAX_POSTER_PIXELS,
    max_decoded_bytes=MAX_POSTER_DECODED_BYTES,
):
    uid = os.getuid()
    now = time.time()
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    for ext in (".jpg", ".png", ".webp", ".gif"):
        candidate = os.path.join(cache_dir, key + ext)
        fd = -1
        owned_regular = False
        try:
            fd = os.open(candidate, open_flags)
            st = os.fstat(fd)
            owned_regular = stat.S_ISREG(st.st_mode) and st.st_uid == uid
            if not owned_regular:
                continue
            if not (0 < st.st_size <= max_bytes and (now - st.st_mtime) < POSTER_CACHE_TTL):
                _evict_file_quiet(candidate)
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
            if owned_regular:
                _evict_file_quiet(candidate)
            continue
        sanitized = _sanitize_poster_image(
            raw,
            max_dim=max_dim,
            max_pixels=max_pixels,
            max_decoded_bytes=max_decoded_bytes,
        )
        if sanitized is None or sanitized[0] != ext or sanitized[1] != raw:
            # Evict corrupt, mismatched, or legacy unstripped cache entries.
            _evict_file_quiet(candidate)
            continue
        return pathlib.Path(candidate).as_uri()
    return None


def _prune_poster_cache(
    cache_dir,
    max_files=MAX_CACHED_POSTERS,
    max_bytes=MAX_POSTER_CACHE_BYTES,
    ttl=POSTER_CACHE_TTL,
):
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
                is_tmp = entry.name.startswith(".tmp-") or (
                    entry.name.startswith(".") and entry.name.endswith(".tmp")
                )
                if is_tmp:
                    if now - st.st_mtime > 60:
                        _evict_file_quiet(entry.path)
                    continue
                if (now - st.st_mtime) >= ttl:
                    _evict_file_quiet(entry.path)
                    continue
                entries.append((st.st_mtime, st.st_size, entry.path))
    except OSError:
        return
    entries.sort(reverse=True)
    kept_files = 0
    kept_bytes = 0
    for _mtime, size, path in entries:
        if kept_files < max_files and kept_bytes + size <= max_bytes:
            kept_files += 1
            kept_bytes += size
        else:
            _evict_file_quiet(path)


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
    if not isinstance(item, dict):
        return ""
    raw_art = item.get("art")
    art = raw_art if isinstance(raw_art, dict) else {}
    raw = ""
    for candidate in (art.get("poster"), art.get("thumb"), item.get("thumbnail")):
        if isinstance(candidate, str) and candidate.strip():
            raw = candidate
            break
    url = raw.strip()
    if not url or len(url) > MAX_POSTER_URL_LEN:
        return ""

    if url.startswith("image://"):
        url = url[len("image://") :]
        # Trailing slash is Kodi's, added outside the encoding — strip before
        # decoding or it becomes part of the query string.
        url = urllib.parse.unquote(url.rstrip("/")).strip()

    if not url or len(url) > MAX_POSTER_URL_LEN:
        return ""
    if _origin(url) is None:
        return ""

    # Media-server image routes honour maxHeight even alongside Format=original.
    # Guarded on /Images/ so non-matching sources pass through untouched.
    if "/Images/" in url and "maxHeight=" not in url:
        sep = "&" if "?" in url else "?"
        url = "%s%smaxHeight=%d" % (url, sep, POSTER_MAX_HEIGHT)
        if len(url) > MAX_POSTER_URL_LEN:
            return ""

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
    max_dim=MAX_POSTER_DIM,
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
            _verify_private_dir_fd(str(parent), uid, fix_mode=False)
        except OSError:
            return (key, "")
    try:
        _verify_private_dir_fd(target_dir, uid, fix_mode=False)
    except OSError:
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
    max_dim=MAX_POSTER_DIM,
    max_pixels=MAX_POSTER_PIXELS,
    max_decoded_bytes=MAX_POSTER_DECODED_BYTES,
):
    """Validate, download (with strict destination/byte/time caps), sanitize
    into a clean static raster image (stripping metadata and rejecting bombs),
    and locally cache a poster. Returns a local `file:///` URI."""
    req_deadline = _effective_deadline(timeout, deadline)
    http_validator, https_validator = _poster_policy(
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

    ext, clean_bytes, _w, _h = _sanitize_poster_image_strict(
        raw,
        max_dim=max_dim,
        max_pixels=max_pixels,
        max_decoded_bytes=max_decoded_bytes,
    )

    dst_path = os.path.join(resolved_cache_dir, key + ext)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=resolved_cache_dir, prefix=".", suffix=".tmp", delete=False
        ) as tmp:
            tmp_path = tmp.name
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(clean_bytes)
            tmp.flush()
        os.replace(tmp_path, dst_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            _evict_file_quiet(tmp_path)

    for other_ext in (".jpg", ".png", ".webp", ".gif"):
        if other_ext != ext:
            _evict_file_quiet(os.path.join(resolved_cache_dir, key + other_ext))

    _prune_poster_cache(resolved_cache_dir)
    return pathlib.Path(dst_path).as_uri()


def active_players(ctl, timeout=POLL_TIMEOUT, deadline=None):
    res = rpc(
        ctl, "Player.GetActivePlayers", timeout=timeout, deadline=deadline
    ).get("result")
    if not isinstance(res, list):
        raise Unreachable("bad response")
    out = []
    for entry in res:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("playerid")
        if isinstance(pid, bool) or not isinstance(pid, int):
            continue
        out.append(entry)
        if len(out) >= MAX_PLAYERS:
            break
    return out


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
        ).get("result")
        if not isinstance(r, dict):
            return False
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
    # key takes — so Kodi routes it wherever that install sends volume. On a
    # passthrough setup it is forwarded over HDMI-CEC to the receiver, which is
    # the only thing that can change the level of a bitstream Kodi is not
    # decoding. With passthrough off the same call moves Kodi's own mixer.
    #
    # These are application-level and work with nothing playing, which is exactly
    # when you want to turn a too-loud Kodi down.
    if action in ("volup", "voldown", "mute"):
        kodi_act = {"volup": "volumeup", "voldown": "volumedown", "mute": "mute"}[action]
        payload = rpc(ctl, "Input.ExecuteAction", {"action": kodi_act}, deadline=req_deadline)
        if payload.get("result") != "OK":
            raise RuntimeError("command rejected")
        return payload

    if action not in ("playpause", "stop", "next", "previous", "back30", "fwd30"):
        raise ValueError("unknown action")

    players = active_players(ctl, timeout=COMMAND_TIMEOUT, deadline=req_deadline)
    if not players:
        raise RuntimeError("nothing is playing")
    pid = players[0]["playerid"]

    if action == "playpause":
        payload = rpc(ctl, "Player.PlayPause", {"playerid": pid}, deadline=req_deadline)
        res = payload.get("result")
        if not isinstance(res, dict) or "speed" not in res:
            raise RuntimeError("command rejected")
        return payload
    if action == "stop":
        payload = rpc(ctl, "Player.Stop", {"playerid": pid}, deadline=req_deadline)
        if payload.get("result") != "OK":
            raise RuntimeError("command rejected")
        return payload
    if action in ("next", "previous"):
        # Kodi's "previous" restarts the current item first, matching every other
        # player; a second press within a couple of seconds is what steps back.
        # That is Kodi's behaviour, not something to paper over here.
        payload = rpc(ctl, "Player.GoTo", {"playerid": pid, "to": action}, deadline=req_deadline)
        if payload.get("result") != "OK":
            raise RuntimeError("command rejected")
        return payload
    if action in ("back30", "fwd30"):
        secs = -30 if action == "back30" else 30
        payload = rpc(
            ctl, "Player.Seek", {"playerid": pid, "value": {"seconds": secs}}, deadline=req_deadline
        )
        if not isinstance(payload.get("result"), dict):
            raise RuntimeError("command rejected")
        return payload

    raise ValueError("unknown action")
