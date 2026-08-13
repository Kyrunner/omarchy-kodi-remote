// Owns the poll, the parsed state and the command queue. Knows nothing about
// how any of it is drawn.
import QtQuick
import Quickshell
import Quickshell.Io

Item {
  id: svc

  property int refreshIntervalSec: 5
  readonly property string pluginDir: Qt.resolvedUrl(".").toString().replace("file://", "")

  // ---- state the panel reads ----
  property bool ok: false
  property string error: "starting"
  property var players: []
  property int volume: 0
  property bool muted: false
  // Kodi is bitstreaming to an amp/TV and cannot attenuate. See kodi.passthrough().
  property bool passthrough: false
  property bool stale: false          // last poll failed but we still have old data

  // Set while a command is in flight, so every button can be disabled at once
  // rather than letting a second click race the first.
  property string busyKey: ""
  property string actionError: ""

  // True only once a failure has persisted past the grace window, or when the
  // problem is a configuration one, which is never transient. Panels render
  // errors from this, not from !ok, so a cold boot stays quiet.
  readonly property bool faulted: readiness.faulted
                                  || svc.error === "not configured"
                                  || svc.error === "bad config"

  // Seconds since the last AUTHORITATIVE poll. The panel adds this to a player's
  // position_sec so the readout advances every second instead of stepping by
  // refreshIntervalSec — the poll stays the source of truth and resets this to 0,
  // so drift can never accumulate past one interval.
  property int tick: 0
  readonly property int count: players ? players.length : 0
  readonly property var current: count > 0 ? players[0] : null
  readonly property bool paused: current ? !!current.paused : false

  readonly property string barSummary: {
    if (!ok) return error
    if (count === 0) return "nothing playing"
    return current.title + (svc.paused ? " (paused)" : "")
  }

  Process {
    id: poll
    command: ["bash", svc.pluginDir + "/backend.sh"]
    running: false
    stdout: StdioCollector {
      onStreamFinished: {
        var raw = this.text ? this.text.trim() : ""
        if (raw === "") { svc.stale = svc.count > 0; svc.ok = false; svc.error = "no output"; readiness.failed(); return }
        try {
          var d = JSON.parse(raw)
          svc.ok = !!d.ok
          svc.error = d.error ? String(d.error) : ""
          if (d.ok) {
            svc.players = d.players || []
            svc.volume = d.volume || 0
            svc.muted = !!d.muted
            svc.passthrough = !!d.passthrough
            svc.stale = false
            svc.tick = 0
            readiness.succeeded()
          } else {
            svc.stale = svc.count > 0   // keep last-known, mark it stale
            readiness.failed()
          }
        } catch (e) {
          svc.ok = false; svc.error = "unparseable"; svc.stale = svc.count > 0
          readiness.failed()
        }
      }
    }
  }

  Process {
    id: action
    running: false
    stdout: StdioCollector {
      onStreamFinished: {
        var raw = this.text ? this.text.trim() : ""
        var good = false, msg = "failed"
        try { var d = JSON.parse(raw); good = !!d.ok; msg = d.error || "failed" } catch (e) {}
        svc.actionError = good ? "" : String(msg)
        svc.busyKey = ""
        // Kodi is the authority on what happened; re-poll rather than guessing
        // the new state locally. A pause that Kodi refused must not render as
        // paused just because we asked for it.
        //
        // Deferred, not immediate: Kodi ACKs a command before it has applied it.
        // Polling straight away reads the PRE-command state, so a mute toggle
        // renders as "still unmuted" and the next poll flips it a beat later.
        // Measured on Kodi 21.3 (Amlogic) 2026-08-13.
        settle.restart()
      }
    }
  }

  // Gives Kodi time to actually apply a command before we ask what happened.
  // 400ms is comfortably past the observed lag and still reads as instant.
  Timer {
    id: settle
    interval: 400
    repeat: false
    onTriggered: svc.refresh()
  }

  function refresh() { if (!poll.running) poll.running = true }

  function control(act) {
    if (action.running || busyKey !== "") return
    busyKey = String(act)
    actionError = ""
    action.command = ["bash", pluginDir + "/backend.sh", "control", String(act)]
    action.running = true
  }

  // Owns the poll cadence. While a poll is failing it retries faster than the
  // configured interval and stays silent, so the gap between the bar appearing
  // and WiFi associating does not render as a fault. See Readiness.qml.
  Readiness {
    id: readiness
    refreshIntervalSec: Math.max(2, svc.refreshIntervalSec)
    onPoll: svc.refresh()
  }

  // 1 Hz clock for the live position. Gated on an actively playing player so an
  // idle or paused Kodi costs zero per-second wakeups on a laptop.
  Timer {
    interval: 1000
    running: svc.count > 0 && !svc.paused
    repeat: true
    onTriggered: svc.tick += 1
  }
}
