"""Resolve the Chorus2 remote from the validated Kodi base URL."""

import kodi


if __name__ == "__main__":
    try:
        config = kodi.load_config()
    except kodi.ConfigError:
        raise SystemExit(1)
    print(config["url"] + "/#remote")
