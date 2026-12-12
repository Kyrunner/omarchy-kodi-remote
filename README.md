# Kodi Remote — Omarchy bar widget

![Kodi Remote in the Omarchy bar](preview.png)

What is playing on Kodi, with transport, 30s seek and volume. Hidden while nothing is playing.

A *fault* stays visible and worded, because a hidden widget and a broken widget must not look the
same.

"Not yet" is not a fault. The bar starts about ten seconds before WiFi associates, so the first poll
of every boot fails. While a poll is failing the widget retries every **5s** and says nothing; it
reports a fault only after **45s of continuous failure**, and one success resets that clock. So a
boot is quiet, a network blip is quiet, and a genuinely dead Kodi still speaks up within a minute.

Click the Kodi logo in the popup header to open the Chorus2 web remote in your browser.
The shortcut appends `/#remote` to the configured Kodi URL. Sign in through the browser if prompted.

## Configure

`~/.config/omarchy-kodi/config.json`, mode 600:

```json
{ "url": "https://<kodi-host>:8443", "user": "<kodi user>", "password": "<kodi password>" }
```

On the Kodi box: **Settings → Services → Control → Allow remote control via HTTP**. Without it the
port still answers and every call returns 401, which surfaces here as `auth failed` rather than
`unreachable` — the widget names that distinction because the two have completely different fixes.

Because automatic polling transmits HTTP Basic credentials, any non-loopback endpoint with `user` or
`password` set requires verified `https://` (e.g., via a LAN-only TLS reverse proxy; plain `http://`
with credentials is permitted only on loopback `127.0.0.0/8` / `::1`). `user` and `password` may be
omitted on an unauthenticated RFC 1918 LAN / ULA Kodi host (`http://<kodi-host>:8080`), though leaving a
media box open on the LAN is worth a second thought.

Optional: add `"music_only": true` (default `false`) to ignore video and picture players so the bar
widget stays hidden while watching video and only appears for music playback.

## What it never sends

`Player.GetItem` returns the stream's `file` URL, and on a Kodi that plays from Jellyfin that URL
carries a live `ApiKey=` query parameter. **`poll.py` fetches that field and deliberately never
emits it** — only `host:port` survives into the widget's output, via `_source()`. Echoing it would
put a working credential into stdout, into any shell that runs `backend.sh` by hand, and into
whatever collects Quickshell's logs.

Credentials reach the Python helpers through the config file *path* (`OMARCHY_KODI_CONFIG`), never
through argv, so they never appear in `ps` for other users on the box. Config loading refuses
non-regular files (opened with `O_NONBLOCK`), files over 64 KiB, embedded credentials, query/fragment
parts, invalid ports, and control characters. When `user` or `password` credentials are configured,
plain `http://` is permitted **only** when the actual connected address is loopback (`127.0.0.0/8` or
`::1`) so automatic polling can never transmit Basic-auth credentials over cleartext to another
device after a Wi-Fi or VPN change; any non-loopback credentialed endpoint requires verified `https://`.
Without credentials, plain `http://` is restricted to RFC 1918 LAN, IPv6 ULA, or loopback addresses
— explicitly excluding link-local (`169.254.0.0/16`, `fe80::/10`) and CGNAT (`100.64.0.0/10`) ranges
— enforced on the socket before any request is sent; any other destination requires `https://`. Environment
proxies are disabled (`ProxyHandler({})`), redirects are never followed, JSON-RPC replies over
4 MiB are refused before parsing, every request enforces a single whole-request wall-clock deadline
covering **DNS resolution, TCP connect, TLS handshake, response headers, and body**, `backend.sh`
wraps each worker with a hard `timeout` ceiling (15s poll, 10s artwork, 20s control), and
`KodiService.qml` guards each child process with a slightly longer QML watchdog timer (20s poll,
15s artwork, 25s control) plus exit recovery.

## Backend, without the bar

The whole network surface is `backend.sh`, so it can be run and diffed over SSH — the widget itself
can only be checked by eye on the owner's screen.

```bash
./backend.sh                      # poll
./backend.sh artwork              # fetch/cache poster artwork for active players
./backend.sh control playpause    # playpause next previous stop back30 fwd30 volup voldown mute
```

```json
{"ok":true,"error":"","volume":100,"muted":false,"passthrough":false,"players":[
  {"playerid":1,"type":"video","title":"Bionic Beauty","subtitle":"The Bionic Woman · S01E07",
   "position_sec":393,"duration_sec":3009,"paused":false,"source":"media.example.lan:8096",
   "poster_url":"","poster_key":"","poster_pending":false}]}
```

Faults are distinct and each names its own fix: `not configured`, `bad config`, `auth failed`,
`unreachable`, `timed out`, `http <code>`, `bad response`, `nothing is playing`,
`command rejected`, `unknown action`, `redirected`, `response too large`, or a destination policy
refusal.

## Install on a new machine

Requires Omarchy 4 ("Quattro", Quickshell bar).

```bash
# 1. Drop the plugin in place (dir name MUST be the manifest id)
mkdir -p ~/.config/omarchy/plugins
cp -r omarchy-kodi-remote ~/.config/omarchy/plugins/ky.kodi-remote

# 2. Config — mode 600, outside the plugin dir so credentials are never in the repo
mkdir -p ~/.config/omarchy-kodi
cat > ~/.config/omarchy-kodi/config.json <<'EOF'
{ "url": "https://<kodi-host>:8443", "user": "<user>", "password": "<password>" }
EOF
chmod 600 ~/.config/omarchy-kodi/config.json

# 3. Enable it
omarchy-plugin-enable ky.kodi-remote
```

## Poster artwork

Each player shows a poster: Kodi's `art.poster`, which for an episode is the **series** poster —
tall, recognisable, the same all season — falling back to `art.thumb` and then `thumbnail`.

Kodi wraps every art path in its own proxy scheme with the real location percent-encoded inside:

```
image://http%3a%2f%2fhost%2fItems%2f<id>%2fImages%2fPrimary%2f0%3fFormat%3doriginal/
```

so `_poster_url()` strips the `image://` prefix and Kodi's trailing slash (percent-decoding only
when `image://` was present), caps URL length at 4096 bytes, and keeps only `http(s)` results. That
last guard matters: a Kodi with a local library reports art as `/storage/…`, `smb://` or a bare
`DefaultVideo.png`, which yield no thumbnail rather than a broken one.

`maxHeight=180` is appended, guarded on the `/Images/` route so a non-Jellyfin source passes through
untouched. Kodi hands out `Format=original`, which on this library is a 249KB poster; the same image
with `maxHeight` is 23KB.

**Qt never fetches posters over the network, and polls never wait on optional artwork.** `poll.py`
publishes playback and volume state immediately using only local cache lookups (`kodi.cached_poster()`);
uncached allowed posters are marked pending for a separate bounded artwork worker
(`backend.sh artwork` / `artwork.py`), which validates, sanitizes, and downloads them independently
through `kodi.fetch_poster()`, caches up to 16 sanitized static images / 8 MiB total (`1h` TTL) in a
private `0700` runtime/cache directory (verified via `O_DIRECTORY | O_NOFOLLOW` + `fstat`/`fchmod`,
`0600` temp files via `fchmod`, sibling extension cleanup on replace), and merges local `file:///`
URIs into the active players without delaying or faulting control state (`Panel.qml` and
`PollState.js` only accept `/^file:\/\/\/[^\x00-\x1f?#]+\/[0-9a-f]{32}\.(jpg|png|webp|gif)$/` with
traversal sequences rejected):

- **Destination allowlist:** posters are fetched only from the configured Kodi origin, the active
  stream's origin when it resolves strictly to an RFC 1918 LAN or IPv6 ULA address (excluding
  link-local metadata `169.254.0.0/16`/`fe80::/10`, CGNAT `100.64.0.0/10`, and remote loopback), or
  optional explicit `"poster_origins": ["https://..."]` entries in `config.json`. Plain `http://`
  requires RFC 1918 / ULA / loopback addresses, and all proxies are disabled.
- **No credentials, no redirects:** Kodi Basic-auth headers are never sent on poster requests, URLs
  with embedded credentials are refused, and 3xx redirects are rejected.
- **Byte, dimension, time caps, and full static image sanitization:** downloads are capped at 1 MiB
  and a 3s whole-request deadline (6s total worker budget, 10s `backend.sh` wall-clock cap, 15s QML
  watchdog). Before caching — and again before serving any cached file to Qt (automatically evicting
  legacy unstripped or corrupt entries) — every poster is strictly validated and rebuilt as a clean
  **static** image bounded to `2048 px` per side, `4,194,304` pixels, and `16 MiB` decoded memory:
  - **PNG:** verifies CRC32 on every kept chunk, enforces valid `(color_type, bit_depth)` and
    `PLTE`/`tRNS` rules, rejects APNG (`acTL`/`fcTL`/`fdAT`), stream-decompresses contiguous `IDAT`
    bounded to the exact expected raw scanline size (non-interlaced and Adam7), requires `IEND` with
    no trailing bytes, and rebuilds with only `IHDR`/`PLTE`/`tRNS`/`IDAT`/`IEND` (stripping all
    `tEXt`/`zTXt`/`iTXt`/`iCCP`/`eXIf`/`pHYs` metadata).
  - **JPEG:** restricts SOF to 8-bit standard DCT (`SOF0`/`SOF1`/`SOF2`), walks every scan through
    `EOI` (max 16 scans, no `DNL`, no trailing bytes), strips all `APP*` and `COM` segments, and
    rebuilds clean JPEG bytes.
  - **WebP:** enforces exact RIFF length, rejects animated WebP (`VP8X` anim flag, `ANIM`, `ANMF`),
    verifies bitstream dimensions match `VP8X` canvas dimensions, strips all `ICCP`/`EXIF`/`XMP `/
    unknown chunks, and rebuilds a clean `VP8 `/`VP8L` or `VP8X(alpha-only)+ALPH+VP8 ` container.
  - **GIF:** rejects animated/multi-frame GIFs, validates `2 <= lzw_min_code <= 8`, strips all
    extensions except at most one 4-byte Graphic Control Extension (`0xF9`), requires `0x3B` with no
    trailing bytes, and rebuilds clean static GIF bytes.
  `Panel.qml` also caps both `sourceSize.width` and `sourceSize.height`.

> **Editing `Panel.qml` requires `omarchy-restart-shell`.** Plugin hot-reload picks up `backend.sh`
> and the Python helpers but keeps serving a cached compile of the QML — the edit appears to do
> nothing, and errors report against line numbers from the old file. Do not gate the poster's
> `visible` on `status === Image.Ready` either: an Image that starts invisible at zero layout width
> is never driven to load, so the status it waits for never arrives.

## Verified behaviour on this hardware

Kodi 21.3 (Amlogic), library served entirely through `plugin.video.jellyfin`. Tested 2026-08-13:

| Command | Result |
|---|---|
| `playpause`, `stop` | work |
| `back30`, `fwd30` | work — **but only once playback has actually started** |
| `next`, `previous` | accepted; no-op without a playlist |
| `volup`, `voldown`, `mute` | work — forwarded to the **receiver** over HDMI-CEC |

Three quirks cost a debugging round each and are worth knowing before "fixing" them:

- **Seek is ignored while a stream is still starting.** For the first ~30s of a
  `plugin.video.jellyfin` item, `Player.Seek` is ACKed and does nothing, in every documented form
  (`seconds`, `step`, `percentage`, absolute `time`). Once playback is genuinely advancing all of them
  work. `canseek` reports `true` throughout, so it cannot be used to tell the two apart — do not
  conclude from one early test that seek is unsupported.
- **Volume uses `Input.ExecuteAction`, never `Application.SetVolume`.** This is the whole trick.
  `Application.SetVolume` drives Kodi's own mixer, which under `audiooutput.passthrough` is bypassed:
  it moves the *reported* number while nothing audible changes, so the buttons look like they work.
  Its documented `{"volume":"increment"}` / `{"decrement"}` form is a silent no-op on this box on top
  of that. `Input.ExecuteAction` is the *user-level* action — the path a remote's volume key takes —
  so Kodi forwards it over HDMI-CEC to the receiver when bitstreaming, and moves its own mixer when
  not. One API, correct in both configurations. Verified by ear 2026-08-13: nine ExecuteAction steps
  audibly dropped the receiver while `Application.GetProperties` stayed pinned at 100.
- **The amp's level cannot be read back.** CEC is write-only here, so under passthrough the header
  reads `amp volume` rather than a percentage. The buttons work; only the readout is unavailable.
- **Kodi ACKs a command before applying it.** Polling immediately reads the pre-command state, so
  `KodiService.qml` waits 400ms before its confirming poll. If a poll is already in flight when the
  settle timer fires, `PollState.js` queues the confirming poll to run immediately once the active
  poll finishes and ignores the superseded pre-command result.

## Notes

- **Previous restarts the current item first.** That is Kodi's behaviour, matching every other
  player; a second press within a couple of seconds is what steps back. Not papered over here.
- **Volume and mute work with nothing playing.** They are application-level, and a too-loud Kodi
  with nothing playing is exactly when you want them. The playback buttons disable themselves
  instead.
- **Commands never report their own result.** The next poll is the authority — a pause Kodi refused
  must not render as paused just because it was asked for.
- `kodi.py` is deliberately a self-contained copy rather than an import from `ky.navidrome-remote`.
  Plugins are installed and updated independently, so a cross-plugin import turns uninstalling one
  into a silent break of the other.

## Preview image

`preview.png` shows *Night of the Living Dead* (1968), which is in the public domain in the US — its
original release prints omitted the copyright notice, so neither the film nor its artwork is under
copyright. The host in it is a placeholder. No studio artwork and no real library metadata is
reproduced anywhere in this repository.

## Credits and trademarks

Icon from [dashboard-icons](https://github.com/homarr-labs/dashboard-icons) (`kodi.svg`, `kodi.png`),
licensed **Apache-2.0** (see `LICENSE-APACHE-2.0`). The Kodi name and logo are trademarks of the **XBMC Foundation**, used here
for identification only. This plugin is not affiliated with or endorsed by the XBMC Foundation.

Plugin code is MIT — see `LICENSE`.
