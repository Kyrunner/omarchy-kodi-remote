#!/usr/bin/env python3
"""Kodi "what is playing" -> one compact JSON line on stdout.

  {"ok":true,"volume":42,"muted":false,"players":[{...}]}   idle -> players: []
  {"ok":false,"error":"not configured","players":[]}        and a non-zero exit

The `file` property is fetched but NEVER emitted. On this setup Kodi plays
Jellyfin streams whose file URL carries a live `ApiKey=` query parameter, so
echoing it would put a working credential into the widget's stdout, into any
shell that runs this by hand, and into whatever collects Quickshell's logs.
Only the host:port is kept, which is what "where is this coming from" actually
needs.
"""

import json
import sys
import time
from urllib.parse import unquote, urlsplit

import kodi

# 180px tall is ~2x the rendered thumbnail on a HiDPI bar. Kodi hands out art URLs
# with Format=original, which on this library is a 249KB poster; appending maxHeight
# gets the same image at 23KB and Jellyfin caches the scaled copy. Verified 2026-08-13.
POSTER_MAX_HEIGHT = 180

# Kodi reports -1 for "not applicable" on season/episode rather than omitting
# them, and 0 for an unknown year, so both need a sentinel check rather than a
# truthiness test.
UNSET = (-1, 0, None, "")


def _secs(t):
    """Kodi time object -> seconds. Missing pieces read as zero."""
    if not isinstance(t, dict):
        return 0
    return (
        int(t.get("hours") or 0) * 3600
        + int(t.get("minutes") or 0) * 60
        + int(t.get("seconds") or 0)
    )


def _source(file_url):
    """host:port of the stream, with every credential-bearing part discarded."""
    try:
        parts = urlsplit(str(file_url or ""))
    except Exception:
        return ""
    if not parts.netloc:
        return ""
    # netloc can carry user:pass@; hostname/port drop it along with the query.
    host = parts.hostname or ""
    return "%s:%d" % (host, parts.port) if parts.port else host


def _poster_url(item):
    """Unwrapped http(s) poster candidate URL from Kodi item art, or "".

    Kodi wraps every art path in its own `image://` proxy with the real location
    percent-encoded inside, e.g.
        image://http%3a%2f%2fhost%2fItems%2f<id>%2fImages%2fPrimary%2f0/
    so it has to be unwrapped before anything but Kodi can fetch it.

    `poster` is preferred over `thumb`: for an episode Kodi's `poster` is the SERIES
    poster while `thumb` is a still from that episode, and a series poster is what
    "poster artwork" means for TV — tall, recognisable, the same all season.

    Only http(s) survives. A Kodi playing local files reports art as `/storage/...`,
    `smb://` or a bare `DefaultVideo.png`; those return "" and the panel shows no
    thumbnail rather than a broken one.
    """
    art = item.get("art") or {}
    raw = art.get("poster") or art.get("thumb") or item.get("thumbnail") or ""
    url = str(raw).strip()

    if url.startswith("image://"):
        url = url[len("image://"):]
    # Trailing slash is Kodi's, added outside the encoding — strip before decoding
    # or it becomes part of the query string.
    url = unquote(url.rstrip("/")).strip()

    if not url.lower().startswith(("http://", "https://")):
        return ""

    # Jellyfin's image route honours maxHeight even alongside Format=original.
    # Guarded on the route so a non-Jellyfin source is left exactly as Kodi gave it.
    if "/Images/" in url and "maxHeight=" not in url:
        sep = "&" if "?" in url else "?"
        url = "%s%smaxHeight=%d" % (url, sep, POSTER_MAX_HEIGHT)

    return url


def _poster(ctl, item, deadline=None):
    """Validated, byte- and time-capped local file:/// poster URI, or "".

    Fetches the poster through kodi.fetch_poster() under the same destination,
    redirect, size, and whole-request deadline safeguards as JSON-RPC so Qt's
    Image loader never initiates arbitrary HTTP(S) requests. A refused, slow,
    oversized, or non-image poster degrades cleanly to "" without failing the
    rest of the poll.
    """
    url = _poster_url(item)
    if not url:
        return ""
    try:
        return kodi.fetch_poster(
            ctl,
            url,
            stream_url=item.get("file"),
            timeout=kodi.POSTER_TIMEOUT,
            deadline=deadline,
        )
    except Exception:
        return ""


def _subtitle(item):
    """The one line under the title: SxxEyy for TV, artist — album for music."""
    show = str(item.get("showtitle") or "").strip()
    season = item.get("season")
    episode = item.get("episode")
    if show and season not in UNSET and episode not in UNSET:
        return "%s · S%02dE%02d" % (show, int(season), int(episode))
    if show:
        return show

    artist = item.get("artist") or []
    if isinstance(artist, list):
        artist = ", ".join(str(a) for a in artist if a)
    artist = str(artist or "").strip()
    album = str(item.get("album") or "").strip()
    if artist and album:
        return "%s — %s" % (artist, album)
    if artist or album:
        return artist or album

    year = item.get("year")
    return str(year) if year not in UNSET else ""


def describe(ctl, player, deadline=None):
    pid = player.get("playerid")
    item = (
        kodi.rpc(
            ctl,
            "Player.GetItem",
            {
                "playerid": pid,
                "properties": [
                    "title", "showtitle", "season", "episode", "year",
                    "artist", "album", "file", "art", "thumbnail",
                ],
            },
            timeout=kodi.POLL_TIMEOUT,
            deadline=deadline,
        ).get("result")
        or {}
    ).get("item") or {}

    props = (
        kodi.rpc(
            ctl,
            "Player.GetProperties",
            {"playerid": pid, "properties": ["speed", "time", "totaltime"]},
            timeout=kodi.POLL_TIMEOUT,
            deadline=deadline,
        ).get("result")
        or {}
    )

    # `title` is frequently empty for streamed items -- the live Kodi on this
    # network returns title:"" with the real name only in `label`. Falling back
    # the other way round would show nothing for exactly the common case.
    title = str(item.get("title") or "").strip() or str(item.get("label") or "").strip()

    return {
        "playerid": pid,
        "type": str(player.get("type") or ""),
        "title": title or "Unknown",
        "subtitle": _subtitle(item),
        "position_sec": _secs(props.get("time")),
        "duration_sec": _secs(props.get("totaltime")),
        # speed 0 is paused; it also goes negative while rewinding, which is not
        # paused and must not render as such.
        "paused": int(props.get("speed") or 0) == 0,
        "source": _source(item.get("file")),
        "poster_url": _poster(ctl, item, deadline=deadline),
    }


def main():
    try:
        ctl = kodi.load_config()
    except kodi.ConfigError as e:
        print(json.dumps({"ok": False, "error": str(e), "players": []}))
        return 1

    deadline = time.monotonic() + kodi.POLL_TOTAL_TIMEOUT
    try:
        players = kodi.active_players(ctl, deadline=deadline)
        app = (
            kodi.rpc(
                ctl,
                "Application.GetProperties",
                {"properties": ["volume", "muted"]},
                timeout=kodi.POLL_TIMEOUT,
                deadline=deadline,
            ).get("result")
            or {}
        )
        passthrough = kodi.passthrough(ctl, deadline=deadline)
        described = [
            describe(ctl, p, deadline=deadline)
            for p in players
            if p.get("playerid") is not None
        ]
    except kodi.AuthFailed:
        print(json.dumps({"ok": False, "error": "auth failed", "players": []}))
        return 1
    except kodi.EndpointRefused as e:
        print(json.dumps({"ok": False, "error": str(e), "players": []}))
        return 1
    except kodi.Unreachable as e:
        print(json.dumps({"ok": False, "error": str(e), "players": []}))
        return 1
    except Exception:
        print(json.dumps({"ok": False, "error": "bad response", "players": []}))
        return 1

    print(
        json.dumps(
            {
                "ok": True,
                "error": "",
                "volume": int(app.get("volume") or 0),
                "muted": bool(app.get("muted")),
                # Kodi cannot attenuate a passthrough bitstream: SetVolume moves
                # the reported number and the actual loudness does not change,
                # because the amp/TV owns it. The panel disables its volume
                # controls on this rather than offering a knob to nowhere.
                "passthrough": passthrough,
                "players": described,
            },
            separators=(",", ":"),
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
