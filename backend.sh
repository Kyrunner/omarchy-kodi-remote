#!/usr/bin/env bash
# Kodi remote -> one compact JSON line on stdout.
#
# The ONLY entry point into this plugin's network surface. Kept as scripts, not
# QML, so the whole thing can be run and diffed over SSH — the widget itself can
# only be checked by eye on the owner's screen.
#
#   backend.sh                  poll; print players, volume and mute
#   backend.sh control <act>    playpause | next | previous | stop
#                               | back30 | fwd30 | volup | voldown | mute
#
#   {"ok":true,"volume":42,"muted":false,"players":[{...}]}
#   {"ok":false,"error":"not configured","players":[]}    and a non-zero exit
#
# Config: ~/.config/omarchy-kodi/config.json  (mode 600)
#   {"url":"http://<kodi-host>:8080","user":"...","password":"..."}
#
# Kodi's web server must have "Allow remote control via HTTP" enabled
# (Settings -> Services -> Control). Without it the port answers and every
# call returns 401, which surfaces here as "auth failed".
set -uo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CFG="${OMARCHY_KODI_CONFIG:-$HOME/.config/omarchy-kodi/config.json}"

[ -r "$CFG" ] || { printf '{"ok":false,"error":"not configured","players":[]}\n'; exit 1; }

# Credentials reach the helpers through the config file PATH rather than argv,
# so they never appear in `ps` for every other user on the box.
export OMARCHY_KODI_CONFIG="$CFG"

# Python resolves imports relative to the script's own directory, so kodi.py is
# importable without touching PYTHONPATH.
case "${1:-poll}" in
  poll)
    exec python3 "$DIR/poll.py"
    ;;
  control)
    [ $# -eq 2 ] || { printf '{"ok":false,"error":"usage: control <action>"}\n'; exit 1; }
    exec python3 "$DIR/control.py" "$2"
    ;;
  *)
    printf '{"ok":false,"error":"unknown command","players":[]}\n'
    exit 1
    ;;
esac
