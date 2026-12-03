#!/usr/bin/env python3
"""Send one transport command to Kodi. Prints {"ok":true} or {"ok":false,"error":...}.

Never prints the new state: the command is fire-and-confirm, and the next poll
is the authority on what actually happened. A command that reported its own idea
of the result would disagree with the bar the moment Kodi did something else.
"""

import json
import sys
import time

import kodi


def main(argv):
    if len(argv) != 1:
        print(json.dumps({"ok": False, "error": "usage: control.py <action>"}))
        return 1

    action = argv[0]

    try:
        ctl = kodi.load_config()
    except kodi.ConfigError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1

    deadline = time.monotonic() + kodi.CONTROL_TOTAL_TIMEOUT
    try:
        kodi.control(ctl, action, deadline=deadline)
    except kodi.AuthFailed:
        print(json.dumps({"ok": False, "error": "auth failed"}))
        return 1
    except kodi.EndpointRefused as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1
    except kodi.Unreachable as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1
    except (RuntimeError, ValueError) as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1
    except Exception:
        print(json.dumps({"ok": False, "error": "command failed"}))
        return 1

    print(json.dumps({"ok": True, "error": ""}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
