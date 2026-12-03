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
import http.client
import ipaddress
import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request

# Short on purpose: a sleeping Kodi must not wedge the widget's poll. The bar
# polls every few seconds, so a long timeout would stack requests.
POLL_TIMEOUT = 4.0
COMMAND_TIMEOUT = 8.0

# A JSON-RPC reply is a few hundred bytes to a few KB; refuse anything larger
# before parsing so a hostile endpoint cannot exhaust memory.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024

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
_PRIVATE_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)

_HTTP_PRIVATE_MSG = "url must be https unless it is a private or loopback address"


def _is_private_ip(addr):
    """True when addr is a private, link-local, or loopback IP address."""
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0]) if isinstance(addr, str) else addr
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return any(ip.version == net.version and ip in net for net in _PRIVATE_NETS)


class _PrivateHTTPConnection(http.client.HTTPConnection):
    """Plain HTTP connection restricted to private or loopback IP addresses.

    Resolves the host once, requires every returned IP to be private/loopback,
    connects directly to that verified sockaddr (eliminating DNS-rebinding
    TOCTOU), and checks getpeername() before returning so Basic-auth credentials
    are never written to a public peer.
    """

    def connect(self):
        if self._tunnel_host:
            raise EndpointRefused("http proxy tunnel is not allowed")
        infos = socket.getaddrinfo(self.host, self.port, 0, socket.SOCK_STREAM)
        if not infos or not all(_is_private_ip(info[4][0]) for info in infos):
            raise EndpointRefused(_HTTP_PRIVATE_MSG)
        last_err = None
        for af, socktype, proto, _canonname, sockaddr in infos:
            sock = None
            try:
                sock = socket.socket(af, socktype, proto)
                if self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    sock.settimeout(self.timeout)
                if self.source_address:
                    sock.bind(self.source_address)
                sock.connect(sockaddr)
                if not _is_private_ip(sock.getpeername()[0]):
                    raise EndpointRefused(_HTTP_PRIVATE_MSG)
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                self.sock = sock
                return
            except EndpointRefused:
                if sock is not None:
                    sock.close()
                raise
            except OSError as e:
                last_err = e
                if sock is not None:
                    sock.close()
        if last_err is not None:
            raise last_err
        raise EndpointRefused(_HTTP_PRIVATE_MSG)


class _PrivateHTTPHandler(urllib.request.HTTPHandler):
    """Enforce the private-address boundary on every plain-HTTP connection."""

    def http_open(self, req):
        if req.has_proxy():
            raise EndpointRefused("http cannot use a proxy")
        return self.do_open(_PrivateHTTPConnection, req)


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
    3xx would replay Basic-auth credentials to wherever Location points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(
    _HttpsOnlyProxyHandler, _PrivateHTTPHandler, _NoRedirects
)


def _validate_url(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise EndpointRefused(_HTTP_PRIVATE_MSG)
    if parts.scheme == "http":
        try:
            ip = ipaddress.ip_address(parts.hostname.split("%", 1)[0])
        except ValueError:
            ip = None
        if ip is not None and not _is_private_ip(ip):
            raise EndpointRefused(_HTTP_PRIVATE_MSG)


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

    return {
        "url": url,
        "user": str(cfg.get("user") or "").strip(),
        "password": str(cfg.get("password") or "").strip(),
    }


def rpc(ctl, method, params=None, timeout=COMMAND_TIMEOUT):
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
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            if r.geturl() != url:
                raise EndpointRefused("redirected")
            raw = r.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise EndpointRefused("response too large")
            payload = json.loads(raw)
    except EndpointRefused:
        raise
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise AuthFailed("auth failed")
        raise Unreachable("http %d" % e.code)
    except Exception:
        raise Unreachable("unreachable")

    # A JSON-RPC error is a 200 with an `error` member, so it has to be checked
    # separately or a rejected method reads as success with no result.
    if isinstance(payload, dict) and payload.get("error"):
        msg = payload["error"].get("message") or "rpc error"
        raise Unreachable(str(msg).lower())

    return payload


def active_players(ctl, timeout=POLL_TIMEOUT):
    return rpc(ctl, "Player.GetActivePlayers", timeout=timeout).get("result") or []


def passthrough(ctl, timeout=POLL_TIMEOUT):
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
        ).get("result") or {}
        return bool(r.get("value"))
    except Exception:
        return False


def control(ctl, action):
    """Raises on failure. Returns nothing useful; the next poll is the truth."""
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
        return rpc(ctl, "Input.ExecuteAction", {"action": "volumeup"})
    if action == "voldown":
        return rpc(ctl, "Input.ExecuteAction", {"action": "volumedown"})
    if action == "mute":
        return rpc(ctl, "Input.ExecuteAction", {"action": "mute"})

    players = active_players(ctl, timeout=COMMAND_TIMEOUT)
    if not players:
        raise RuntimeError("nothing is playing")
    pid = players[0]["playerid"]

    if action == "playpause":
        return rpc(ctl, "Player.PlayPause", {"playerid": pid})
    if action == "stop":
        return rpc(ctl, "Player.Stop", {"playerid": pid})
    if action == "next":
        return rpc(ctl, "Player.GoTo", {"playerid": pid, "to": "next"})
    if action == "previous":
        # Kodi's "previous" restarts the current item first, matching every other
        # player; a second press within a couple of seconds is what steps back.
        # That is Kodi's behaviour, not something to paper over here.
        return rpc(ctl, "Player.GoTo", {"playerid": pid, "to": "previous"})
    if action == "back30":
        return rpc(ctl, "Player.Seek", {"playerid": pid, "value": {"seconds": -30}})
    if action == "fwd30":
        return rpc(ctl, "Player.Seek", {"playerid": pid, "value": {"seconds": 30}})

    raise ValueError("unknown action %r" % action)
