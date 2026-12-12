// Owns the poll, the parsed state and the command queue. Knows nothing about
// how any of it is drawn.
import QtQuick
import Quickshell.Io
import "PollState.js" as PollState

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
  property bool actionStreamHandled: true

  // True only once a failure has persisted past the grace window, or when the
  // problem is a configuration one, which is never transient. Panels render
  // errors from this, not from !ok, so a cold boot stays quiet.
  readonly property bool faulted: readiness.faulted
                                  || svc.error === "not configured"
                                  || svc.error === "bad config"
                                  || svc.error.indexOf("must be https") >= 0

  // Seconds since the last AUTHORITATIVE poll. The panel adds this to a player's
  // position_sec so the readout advances every second instead of stepping by
  // refreshIntervalSec — the poll stays the source of truth and resets this to 0,
  // so drift can never accumulate past one interval.
  property int tick: 0
  readonly property int count: players ? players.length : 0
  readonly property var current: count > 0 ? players[0] : null
  readonly property bool paused: current ? !!current.paused : false

  readonly property string barSummary: {
    var raw = !ok
      ? error
      : (count === 0 ? "nothing playing" : ((current.title || "") + (svc.paused ? " (paused)" : "")))
    return String(raw || "").replace(/[<>]/g, "")
  }

  // Coordinates polls, post-control refreshes, and optional artwork fetches.
  // Named `coord`, NOT `state` (Item.state is a built-in QML property).
  property var coord: PollState.initialState()

  // Resolve the browser destination only on click, outside the playback poll.
  readonly property bool canOpenRemote: !remote.running && error !== "starting"
                                        && error !== "not configured" && error !== "bad config"
  signal remoteOpened()

  function openRemote() {
    if (!canOpenRemote) return
    actionError = ""
    remote.running = true
  }

  Process {
    id: remote
    command: ["python3", "-B", svc.pluginDir + "/remote.py"]
    stdout: StdioCollector {
      onStreamFinished: {
        const url = this.text.trim()
        if (/^https?:\/\//i.test(url) && Qt.openUrlExternally(url))
          svc.remoteOpened()
        else
          svc.actionError = "could not open Kodi web remote"
      }
    }
  }

  Process {
    id: poll
    command: ["bash", svc.pluginDir + "/backend.sh"]
    running: false
    onRunningChanged: {
      if (!running) {
        var res = PollState.pollExited(svc.coord, Date.now())
        svc.coord = res.state
        if (PollState.canStartPoll(svc.coord)) pollWatchdog.stop()
        if (res.startPoll) Qt.callLater(svc.launchPoll)
      }
    }
    stdout: StdioCollector {
      onStreamFinished: {
        var res = PollState.pollStreamFinished(svc.coord, this.text || "", Date.now())
        svc.coord = res.state
        if (PollState.canStartPoll(svc.coord)) pollWatchdog.stop()
        if (res.publish) {
          svc.ok = res.ok
          svc.error = res.error
          if (res.ok) {
            svc.players = res.players
            svc.volume = res.volume
            svc.muted = res.muted
            svc.passthrough = res.passthrough
            svc.stale = false
            svc.tick = 0
            readiness.succeeded()
          } else {
            svc.stale = svc.count > 0   // keep last-known, mark it stale
            readiness.failed()
          }
        }
        if (res.startArtwork) Qt.callLater(svc.launchArtwork)
        if (res.startPoll) Qt.callLater(svc.launchPoll)
      }
    }
  }

  // Bounded optional artwork worker: fetches and caches verified local poster
  // files independently of poll and control state so slow or failing artwork
  // never delays playback/volume updates or faults the widget.
  Process {
    id: artwork
    command: ["bash", svc.pluginDir + "/backend.sh", "artwork"]
    running: false
    onRunningChanged: {
      if (!running) {
        var res = PollState.artworkExited(svc.coord, svc.players, Date.now())
        svc.coord = res.state
        if (PollState.canStartArtwork(svc.coord)) artworkWatchdog.stop()
        if (res.startArtwork) Qt.callLater(svc.launchArtwork)
      }
    }
    stdout: StdioCollector {
      onStreamFinished: {
        var res = PollState.artworkStreamFinished(
          svc.coord, this.text || "", svc.players, Date.now()
        )
        svc.coord = res.state
        if (PollState.canStartArtwork(svc.coord)) artworkWatchdog.stop()
        if (res.playersChanged) {
          svc.players = res.players
        }
        if (res.startArtwork) Qt.callLater(svc.launchArtwork)
      }
    }
  }

  Process {
    id: action
    running: false
    onRunningChanged: {
      if (!running && !svc.actionStreamHandled) {
        actionExitRecovery.restart()
      }
    }
    stdout: StdioCollector {
      onStreamFinished: {
        if (svc.actionStreamHandled) return
        svc.actionStreamHandled = true
        actionWatchdog.stop()
        actionExitRecovery.stop()
        var raw = this.text ? this.text.trim() : ""
        var good = false, msg = "failed"
        try { let d = JSON.parse(raw); good = !!d.ok; msg = d.error || "failed" } catch (e) {}
        svc.actionError = good ? "" : String(msg)
        svc.busyKey = ""
        // Kodi is the authority on what happened; re-poll rather than guessing
        // the new state locally. A pause that Kodi refused must not render as
        // paused just because we asked for it.
        //
        // Deferred, not immediate: Kodi ACKs a command before it has applied it.
        // Polling straight away reads the PRE-command state, so a mute toggle
        // renders as "still unmuted" and the next poll flips it a beat later.
        var res = PollState.controlFinished(svc.coord)
        svc.coord = res.state
        if (res.restartSettle) settle.restart()
      }
    }
  }

  // Watchdogs set slightly above backend.sh's timeout ceilings (15s/10s/20s)
  // so a wedged child process or missed stream signal can never leave polling,
  // artwork fetching, or transport buttons permanently locked.
  Timer {
    id: pollWatchdog
    interval: 20000
    repeat: false
    onTriggered: {
      poll.running = false
      var res = PollState.pollTimedOut(svc.coord, Date.now())
      svc.coord = res.state
      if (res.publish) {
        svc.ok = false
        svc.error = res.error
        svc.stale = svc.count > 0
        readiness.failed()
      }
      if (res.startPoll) Qt.callLater(svc.launchPoll)
    }
  }

  Timer {
    id: artworkWatchdog
    interval: 15000
    repeat: false
    onTriggered: {
      artwork.running = false
      var res = PollState.artworkTimedOut(svc.coord, svc.players, Date.now())
      svc.coord = res.state
      if (res.startArtwork) Qt.callLater(svc.launchArtwork)
    }
  }

  Timer {
    id: actionWatchdog
    interval: 25000
    repeat: false
    onTriggered: {
      if (svc.actionStreamHandled && !action.running && svc.busyKey === "") return
      svc.actionStreamHandled = true
      actionExitRecovery.stop()
      action.running = false
      svc.busyKey = ""
      svc.actionError = "timed out"
      var res = PollState.controlTimedOut(svc.coord)
      svc.coord = res.state
      if (res.restartSettle) settle.restart()
    }
  }

  // Recovers if the action process exits without StdioCollector.onStreamFinished.
  Timer {
    id: actionExitRecovery
    interval: 250
    repeat: false
    onTriggered: {
      if (svc.actionStreamHandled) return
      svc.actionStreamHandled = true
      actionWatchdog.stop()
      svc.busyKey = ""
      svc.actionError = "failed"
      var res = PollState.controlFinished(svc.coord)
      svc.coord = res.state
      if (res.restartSettle) settle.restart()
    }
  }

  // Gives Kodi time to actually apply a command before we ask what happened.
  // 400ms is comfortably past the observed lag and still reads as instant.
  Timer {
    id: settle
    interval: 400
    repeat: false
    onTriggered: svc.requestPoll("settle")
  }

  function launchPoll() {
    if (!poll.running) {
      pollWatchdog.restart()
      poll.running = true
    }
  }

  function launchArtwork() {
    if (!artwork.running) {
      artworkWatchdog.restart()
      artwork.running = true
    }
  }

  function requestPoll(kind) {
    var res = PollState.requestRefresh(coord, Date.now(), kind)
    coord = res.state
    if (res.startPoll) launchPoll()
  }

  function refresh() { requestPoll("explicit") }

  function control(act) {
    if (action.running || busyKey !== "") return
    busyKey = String(act)
    actionError = ""
    actionStreamHandled = false
    actionExitRecovery.stop()
    var res = PollState.controlStarted(coord)
    coord = res.state
    if (res.stopSettle) settle.stop()
    action.command = ["bash", pluginDir + "/backend.sh", "control", String(act)]
    actionWatchdog.restart()
    action.running = true
  }

  // Owns the poll cadence. While a poll is failing it retries faster than the
  // configured interval and stays silent, so the gap between the bar appearing
  // and WiFi associating does not render as a fault. See Readiness.qml.
  Readiness {
    id: readiness
    refreshIntervalSec: Math.max(2, svc.refreshIntervalSec)
    onPoll: svc.requestPoll("periodic")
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
