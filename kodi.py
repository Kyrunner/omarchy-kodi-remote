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
import json
import os
import urllib.error
import urllib.request

# Short on purpose: a sleeping Kodi must not wedge the widget's poll. The bar
# polls every few seconds, so a long timeout would stack requests.
POLL_TIMEOUT = 4.0
COMMAND_TIMEOUT = 8.0

CONFIG_PATH = os.environ.get(
    "OMARCHY_KODI_CONFIG", os.path.expanduser("~/.config/omarchy-kodi/config.json")
)


class ConfigError(Exception):
    """The config file is missing, unreadable, or missing a required field."""


class Unreachable(Exception):
    """Kodi did not answer. Never the same as 'nothing is playing'."""


class AuthFailed(Exception):
    """Kodi answered, and refused the credentials."""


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
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params:
        body["params"] = params
    headers = {"Content-Type": "application/json"}
    if ctl.get("user") or ctl.get("password"):
        cred = "%s:%s" % (ctl.get("user", ""), ctl.get("password", ""))
        headers["Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()

    req = urllib.request.Request(
        ctl["url"].rstrip("/") + "/jsonrpc",
        data=json.dumps(body).encode(),
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.loads(r.read())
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
