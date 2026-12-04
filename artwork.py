#!/usr/bin/env python3
"""Bounded poster artwork worker -> one compact JSON line on stdout.

  {"ok":true,"error":"","posters":{"<poster_key>":"file:///..."}}
  {"ok":false,"error":"...","posters":{}}

Runs independently of poll.py so slow, refused, or failing artwork fetches
never delay playback/volume state or post-control refreshes. Only verified
local file:/// URIs are ever emitted; stream URLs, credentials, and remote
poster URLs never appear on stdout.
"""

import json
import sys
import time

import kodi

# Bound how many active players one artwork run will inspect.
MAX_ARTWORK_PLAYERS = 4


def fetch_active_posters(ctl, deadline=None):
    """Fetch and cache posters for active players within `deadline`.

    Returns a dict mapping `poster_key -> local file:/// URI`. Individual
    refused, slow, oversized, or non-image posters degrade silently so one bad
    poster never breaks another player's artwork.
    """
    run_deadline = (
        float(deadline)
        if deadline is not None
        else time.monotonic() + kodi.POSTER_TOTAL_TIMEOUT
    )
    players = kodi.active_players(ctl, timeout=kodi.POLL_TIMEOUT, deadline=run_deadline)

    posters = {}
    seen_keys = set()
    for player in players[:MAX_ARTWORK_PLAYERS]:
        pid = player.get("playerid")
        if pid is None:
            continue
        if run_deadline - time.monotonic() <= 0:
            break
        try:
            item = (
                kodi.rpc(
                    ctl,
                    "Player.GetItem",
                    {
                        "playerid": pid,
                        "properties": ["file", "art", "thumbnail"],
                    },
                    timeout=kodi.POLL_TIMEOUT,
                    deadline=run_deadline,
                ).get("result")
                or {}
            ).get("item") or {}
        except Exception:
            continue

        url = kodi.poster_url_from_item(item)
        if not url:
            continue
        key = kodi.poster_key(url)
        if key in seen_keys:
            continue
        seen_keys.add(key)

        try:
            uri = kodi.fetch_poster(
                ctl,
                url,
                stream_url=item.get("file"),
                timeout=kodi.POSTER_TIMEOUT,
                deadline=run_deadline,
            )
        except Exception:
            continue
        if isinstance(uri, str) and uri.startswith("file:///"):
            posters[key] = uri

    return posters


def main():
    try:
        ctl = kodi.load_config()
    except kodi.ConfigError as e:
        print(json.dumps({"ok": False, "error": str(e), "posters": {}}))
        return 1

    deadline = time.monotonic() + kodi.POSTER_TOTAL_TIMEOUT
    try:
        posters = fetch_active_posters(ctl, deadline=deadline)
    except kodi.AuthFailed:
        print(json.dumps({"ok": False, "error": "auth failed", "posters": {}}))
        return 1
    except kodi.EndpointRefused as e:
        print(json.dumps({"ok": False, "error": str(e), "posters": {}}))
        return 1
    except kodi.Unreachable as e:
        print(json.dumps({"ok": False, "error": str(e), "posters": {}}))
        return 1
    except Exception:
        print(json.dumps({"ok": False, "error": "bad response", "posters": {}}))
        return 1

    print(
        json.dumps(
            {"ok": True, "error": "", "posters": posters},
            separators=(",", ":"),
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
