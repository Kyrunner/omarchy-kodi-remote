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
from urllib.parse import urlsplit

import kodi

POSTER_MAX_HEIGHT = kodi.POSTER_MAX_HEIGHT
MAX_PLAYERS = kodi.MAX_PLAYERS

# Kodi reports -1 for "not applicable" on season/episode rather than omitting
# them, and 0 for an unknown year, so both need a sentinel check rather than a
# truthiness test.
UNSET = (-1, 0, None, "")


def _safe_int(value, default=0):
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _clamp_int(value, lo, hi, default=0):
    n = _safe_int(value, default=default)
    if n < lo:
        return lo
    if n > hi:
        return hi
    return n


def _secs(t):
    """Kodi time object -> clamped seconds [0, MAX_DURATION_SECS]."""
    if not isinstance(t, dict):
        return 0
    total = (
        _safe_int(t.get("hours"), 0) * 3600
        + _safe_int(t.get("minutes"), 0) * 60
        + _safe_int(t.get("seconds"), 0)
    )
    if total < 0:
        return 0
    if total > kodi.MAX_DURATION_SECS:
        return kodi.MAX_DURATION_SECS
    return total


def _source(file_url):
    """host:port of the stream, with every credential-bearing part discarded."""
    if not isinstance(file_url, str) or not file_url:
        return ""
    try:
        parts = urlsplit(file_url)
        port = parts.port
    except Exception:
        return ""
    if not parts.netloc:
        return ""
    # netloc can carry user:pass@; hostname/port drop it along with the query.
    host = parts.hostname or ""
    if not host:
        return ""
    out = "%s:%d" % (host, port) if port else host
    return kodi._clean_text(out, kodi.MAX_SOURCE_LEN)


def _poster_url(item):
    """Unwrapped http(s) poster candidate URL from Kodi item art, or ""."""
    return kodi.poster_url_from_item(item)


def _poster_state(ctl, item):
    """Return (local_file_uri, poster_key, poster_pending) with zero network I/O.

    Poll publishes playback and volume state immediately rather than waiting on
    optional artwork downloads. Cached local posters are returned immediately;
    an uncached allowed candidate is marked pending for the separate bounded
    artwork worker (`artwork.py`), while disallowed or non-http(s) art degrades
    cleanly to empty.
    """
    if not isinstance(item, dict):
        return ("", "", False)
    url = _poster_url(item)
    if not url:
        return ("", "", False)
    stream_url = item.get("file") if isinstance(item.get("file"), str) else None
    try:
        key, cached_uri = kodi.cached_poster(
            ctl,
            url,
            stream_url=stream_url,
        )
    except Exception:
        return ("", "", False)
    if cached_uri:
        return (cached_uri, key, False)
    return ("", key, True)


def _subtitle(item):
    """The one line under the title: SxxEyy for TV, artist — album for music."""
    if not isinstance(item, dict):
        return ""
    show = kodi._clean_text(item.get("showtitle"), kodi.MAX_SUBTITLE_LEN)
    raw_season = item.get("season")
    raw_episode = item.get("episode")
    if show and raw_season not in UNSET and raw_episode not in UNSET:
        s_num = _safe_int(raw_season, default=-1)
        e_num = _safe_int(raw_episode, default=-1)
        if s_num >= 0 and e_num >= 0:
            s_num = min(s_num, 9999)
            e_num = min(e_num, 9999)
            return kodi._clean_text(
                "%s · S%02dE%02d" % (show, s_num, e_num),
                kodi.MAX_SUBTITLE_LEN,
            )
    if show:
        return show

    raw_artist = item.get("artist")
    if isinstance(raw_artist, list):
        parts = [
            kodi._clean_text(a, kodi.MAX_SUBTITLE_LEN)
            for a in raw_artist[: kodi.MAX_ARTISTS]
            if a is not None
        ]
        artist = ", ".join(p for p in parts if p)
    else:
        artist = kodi._clean_text(raw_artist, kodi.MAX_SUBTITLE_LEN)
    album = kodi._clean_text(item.get("album"), kodi.MAX_SUBTITLE_LEN)
    if artist and album:
        return kodi._clean_text("%s — %s" % (artist, album), kodi.MAX_SUBTITLE_LEN)
    if artist or album:
        return kodi._clean_text(artist or album, kodi.MAX_SUBTITLE_LEN)

    year = item.get("year")
    if year not in UNSET:
        y_num = _safe_int(year, default=-1)
        if 1 <= y_num <= 9999:
            return str(y_num)
    return ""


def describe(ctl, player, deadline=None):
    pid = player.get("playerid")
    item_res = kodi.rpc(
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
    raw_item = item_res.get("item") if isinstance(item_res, dict) else None
    item = raw_item if isinstance(raw_item, dict) else {}

    props_res = kodi.rpc(
        ctl,
        "Player.GetProperties",
        {"playerid": pid, "properties": ["speed", "time", "totaltime"]},
        timeout=kodi.POLL_TIMEOUT,
        deadline=deadline,
    ).get("result")
    props = props_res if isinstance(props_res, dict) else {}

    # `title` is frequently empty for streamed items -- Kodi often returns
    # title:"" with the real name only in `label`. Falling back the other way
    # round would show nothing for exactly the common case.
    title = (
        kodi._clean_text(item.get("title"), kodi.MAX_TITLE_LEN)
        or kodi._clean_text(item.get("label"), kodi.MAX_TITLE_LEN)
    )

    poster_uri, poster_key, poster_pending = _poster_state(ctl, item)

    return {
        "playerid": pid,
        "type": kodi._clean_text(player.get("type"), kodi.MAX_TYPE_LEN),
        "title": title or "Unknown",
        "subtitle": _subtitle(item),
        "position_sec": _secs(props.get("time")),
        "duration_sec": _secs(props.get("totaltime")),
        # speed 0 is paused; it also goes negative while rewinding, which is not
        # paused and must not render as such.
        "paused": _safe_int(props.get("speed"), default=0) == 0,
        "source": _source(item.get("file")),
        "poster_url": poster_uri,
        "poster_key": poster_key,
        "poster_pending": poster_pending,
    }


def _emit_error(msg):
    clean = kodi._clean_text(msg, kodi.MAX_ERROR_LEN) or "bad response"
    print(json.dumps({"ok": False, "error": clean, "players": []}))


def main():
    try:
        ctl = kodi.load_config()
    except kodi.ConfigError as e:
        _emit_error(str(e))
        return 1

    deadline = time.monotonic() + kodi.POLL_TOTAL_TIMEOUT
    try:
        players = kodi.active_players(ctl, deadline=deadline)[:MAX_PLAYERS]
        app_res = kodi.rpc(
            ctl,
            "Application.GetProperties",
            {"properties": ["volume", "muted"]},
            timeout=kodi.POLL_TIMEOUT,
            deadline=deadline,
        ).get("result")
        app = app_res if isinstance(app_res, dict) else {}
        passthrough = kodi.passthrough(ctl, deadline=deadline)
        music_only = bool(ctl.get("music_only"))
        described = [
            describe(ctl, p, deadline=deadline)
            for p in players
            if p.get("playerid") is not None
            and (not music_only or p.get("type") == "audio")
        ]
    except kodi.AuthFailed:
        _emit_error("auth failed")
        return 1
    except kodi.EndpointRefused as e:
        _emit_error(str(e))
        return 1
    except kodi.Unreachable as e:
        _emit_error(str(e))
        return 1
    except Exception:
        _emit_error("bad response")
        return 1

    print(
        json.dumps(
            {
                "ok": True,
                "error": "",
                "volume": _clamp_int(app.get("volume"), 0, 100, default=0),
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
