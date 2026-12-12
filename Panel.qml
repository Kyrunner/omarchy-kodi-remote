// Bar button + popout. Presentation only: every value comes from KodiService.qml.
// Structure and property names follow ky.jellyfin-nowplaying, which is the
// working reference for Omarchy's bar-widget contract on this machine.
import QtQuick
import QtQuick.Layouts
import qs.Commons
import qs.Commons as Commons
import qs.Ui

Panel {
  id: root
  moduleName: "ky.kodi-remote"
  ipcTarget: "ky.kodi-remote"
  manageIpc: false

  // Bar orientation and geometry from PluginBarApi (Panel does not inherit BarWidget).
  property string fixedEdge: "center"
  readonly property bool vertical: bar ? bar.vertical : false
  readonly property int barSize: (bar && bar.barSize > 0)
    ? bar.barSize
    : (vertical ? Style.bar.sizeVertical : Style.bar.sizeHorizontal)

  readonly property bool hideWhenIdle: (root.settings && root.settings.hideWhenIdle !== undefined)
                                       ? root.settings.hideWhenIdle : true

  // ⛔ WITHOUT THESE THE WIDGET IS INVISIBLE. A Panel with no implicit size gets
  // allocated zero extent by the bar: it loads, runs, logs nothing fatal, and
  // simply never appears. Idle -> zero extent along the bar, which is how "quiet
  // when nothing is playing" is honestly expressed; a FAULT keeps its slot, so
  // broken never looks like idle. A poll that has failed but is not yet a fault
  // also stays hidden — that is the boot case, before WiFi associates.
  readonly property bool barButtonShown: !((root.hideWhenIdle && kodi.ok && kodi.count === 0)
                                           || (!kodi.ok && !kodi.faulted && kodi.count === 0))

  // Collapse along the bar's main axis (width on horizontal bars, height on
  // vertical bars) while keeping the cross-axis matched to root.barSize.
  implicitWidth: root.vertical
                 ? root.barSize
                 : (root.barButtonShown ? button.implicitWidth : 0)
  implicitHeight: root.vertical
                  ? (root.barButtonShown ? button.implicitHeight : 0)
                  : root.barSize

  readonly property color foreground: bar ? bar.foreground : Commons.Color.foreground
  readonly property color urgent: bar ? bar.urgent : Commons.Color.urgent
  // `bar` exposes foreground and urgent, but NOT accent — reading it off bar
  // yields undefined, which QML paints black. Same trap ky.navidrome-remote
  // documents at Panel.qml:34.
  readonly property color accent: Commons.Color.accent
  readonly property color dim: Qt.darker(foreground, 1.55)
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family

  // Live playback position: the polled value plus seconds elapsed since that
  // poll. Frozen while paused, and never allowed past the runtime — an item that
  // ends between polls would otherwise keep counting up.
  function livePos(p) {
    if (!p) return 0
    var v = p.position_sec + (p.paused ? 0 : kodi.tick)
    return (p.duration_sec > 0 && v > p.duration_sec) ? p.duration_sec : v
  }

  function fmtClock(s) {
    if (s < 0) s = 0
    var h = Math.floor(s / 3600)
    var m = Math.floor((s % 3600) / 60)
    var x = Math.floor(s % 60)
    var mm = (h > 0 && m < 10 ? "0" : "") + m
    return (h > 0 ? h + ":" : "") + mm + ":" + (x < 10 ? "0" : "") + x
  }

  // A runtime is read as hours+minutes, not as 103 minutes: 6159 -> "1h 43m".
  function fmtTotal(s) {
    var m = Math.round(s / 60)
    var h = Math.floor(m / 60)
    return h > 0 ? h + "h " + (m % 60) + "m" : m + "m"
  }

  // Posters are validated, sanitized, byte/time-capped, and cached locally by
  // the Python backend before reaching QML. Refuse any remote scheme, query,
  // fragment, traversal sequence, or unexpected filename here so Qt's Image
  // loader only opens verified local cache files.
  function safePosterUrl(u) {
    if (typeof u !== "string" || u.length > 4096) return ""
    if (!/^file:\/\/\/[^\x00-\x1f?#]+\/[0-9a-f]{32}\.(jpg|png|webp|gif)$/.test(u)) return ""
    var lower = u.toLowerCase()
    if (lower.indexOf("..") !== -1
        || lower.indexOf("%2e") !== -1
        || lower.indexOf("%2f") !== -1
        || lower.indexOf("%5c") !== -1
        || lower.indexOf("\\") !== -1) {
      return ""
    }
    return u
  }

  KodiService {
    id: kodi
    onRemoteOpened: root.close()
    refreshIntervalSec: (root.settings && root.settings.refreshIntervalSec) ? root.settings.refreshIntervalSec : 5
  }

  BarIconButton {
    id: button
    anchors.fill: parent
    // Omarchy 4.5+: a zero-extent Panel still paints its button over neighbours,
    // so idle must also hide the button itself.
    visible: root.barButtonShown
    bar: root.bar
    // BarIconButton renders `iconComponent` through a Loader and hides the glyph
    // Text when it is non-null (BarIconButton.qml:32), so `text` must stay empty
    // or both would count as content.
    text: ""
    iconComponent: Component {
      Item {
        Image {
          id: mark
          anchors.fill: parent
          source: Qt.resolvedUrl("kodi.png")
          // Render at 2x the slot and downscale: the mark is 512px, and letting
          // Image scale a large source directly leaves it soft on a HiDPI bar.
          sourceSize.width: 64
          sourceSize.height: 64
          fillMode: Image.PreserveAspectFit
          smooth: true
          opacity: (kodi.ok && kodi.count === 0) ? 0.55 : 1.0
        }
        // The logo alone cannot say whether playback is running, and that is the
        // one thing worth knowing without opening the popout. Badge only while
        // paused: playing is the unremarkable state and deserves no ink.
        Text {
          textFormat: Text.PlainText
          visible: kodi.count > 0 && kodi.paused
          anchors.right: parent.right
          anchors.bottom: parent.bottom
          text: "󰏤"
          color: root.urgent
          font.family: root.fontFamily
          font.pixelSize: Math.max(8, parent.height * 0.42)
        }
      }
    }
    // Quiet when Kodi is reachable and idle; a FAULT stays lit, because a hidden
    // widget and a broken widget must not look the same.
    dimmed: kodi.ok && kodi.count === 0
    tooltipText: "Kodi: " + kodi.barSummary
    onPressed: function(buttonCode) {
      if (buttonCode === Qt.MiddleButton) kodi.control("playpause")
      else root.toggle()
    }
  }

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: keyCatcher
    contentWidth: panel.fittedContentWidth(Style.space(400))
    contentHeight: panel.fittedContentHeight(column.implicitHeight, Style.space(520))

    PanelKeyCatcher {
      id: keyCatcher
      anchors.fill: parent
      onCloseRequested: root.close()
      onTextKey: function(t) {
        if (t === "r" || t === "R") kodi.refresh()
        if (t === " " && kodi.count > 0) kodi.control("playpause")
      }

      Flickable {
        anchors.fill: parent
        contentWidth: width
        contentHeight: column.implicitHeight
        clip: true

        ColumnLayout {
          id: column
          width: parent.width
          spacing: Style.space(10)

          RowLayout {
            Layout.fillWidth: true
            spacing: Style.space(6)
            // The bar gives each widget ONE fixed square slot, so the popup
            // header is where the mark gets to appear beside its name.
            Image {
              source: Qt.resolvedUrl("kodi.svg")
              Layout.preferredWidth: Style.space(20)
              Layout.preferredHeight: Style.space(20)
              sourceSize.width: 40
              sourceSize.height: 40
              fillMode: Image.PreserveAspectFit
              smooth: true

              MouseArea {
                id: remoteLink
                anchors.fill: parent
                enabled: kodi.canOpenRemote
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: kodi.openRemote()

                PanelToolTip {
                  visible: remoteLink.enabled && remoteLink.containsMouse
                  text: "Open Kodi web remote"
                }
              }
            }
            Text {
              textFormat: Text.PlainText
              text: "Kodi"
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.title
              font.bold: true
            }
            Item { Layout.fillWidth: true }
            Text {
              textFormat: Text.PlainText
              // Under passthrough Kodi's own volume number is meaningless — the
              // amp owns the level and does not report it back — so showing
              // "100%" would be a lie. The buttons still work; only the readout
              // is unavailable.
              text: kodi.passthrough ? "amp volume"
                                     : (kodi.muted ? "muted" : (kodi.volume + "%"))
              color: kodi.passthrough ? root.dim : (kodi.muted ? root.urgent : root.dim)
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
            }
          }

          // Fault state, worded.
          Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            visible: kodi.faulted
            text: "Not available — " + kodi.error + (kodi.stale ? " (showing last known)" : "")
            color: root.urgent
            font.family: root.fontFamily
            wrapMode: Text.WordWrap
          }

          // Both config faults get a next step. "bad config" means the file is
          // there but unusable, which is a different fix from "write one".
          Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            visible: kodi.faulted && (kodi.error === "not configured" || kodi.error === "bad config")
            text: kodi.error === "not configured"
                  ? "Create ~/.config/omarchy-kodi/config.json with url, user and password."
                  : "~/.config/omarchy-kodi/config.json needs at least a url. The field names "
                    + "must be exactly url, user and password — replace only the values."
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
          }

          // auth failed is the one fault with a cause that is not in the config
          // file at all, so it names the setting rather than the file.
          Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            visible: kodi.faulted && kodi.error === "auth failed"
            text: "Kodi refused the credentials. Check Settings → Services → Control: "
                  + "\"Allow remote control via HTTP\" must be on, and the username and "
                  + "password must match the config file."
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
          }

          Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            visible: kodi.ok && kodi.count === 0
            text: "Nothing playing."
            color: root.dim
            font.family: root.fontFamily
          }

          // Why a command did not take, stated rather than left to be guessed.
          Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            visible: kodi.actionError !== ""
            text: "Command failed — " + kodi.actionError
            color: root.urgent
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
          }

          Repeater {
            model: kodi.players
            delegate: RowLayout {
              required property var modelData
              Layout.fillWidth: true
              spacing: Style.space(10)

              // Series poster for episodes, the item's own for films — unwrapped,
              // destination-validated, byte/time/dimension-capped, and cached
              // locally by the backend so QML only ever loads a verified,
              // allocation-bounded local file:///.
              //
              // Do NOT gate `visible` on `status === Image.Ready`: an Image that
              // starts invisible at zero layout width is never driven to load, so the
              // status it waits for never arrives and the poster silently never
              // appears, with nothing in the logs.
              Image {
                readonly property string posterSource: root.safePosterUrl(modelData.poster_url)
                Layout.alignment: Qt.AlignTop
                visible: posterSource !== ""
                source: posterSource
                sourceSize.width: Style.space(120)   // 2x the slot: stays crisp on HiDPI
                sourceSize.height: Style.space(180)  // bound both axes while keeping aspect ratio
                Layout.preferredWidth: Style.space(60)
                Layout.preferredHeight: Style.space(90)   // posters are 2:3
                fillMode: Image.PreserveAspectFit
                smooth: true
                asynchronous: true                  // decode off the UI thread
              }

              ColumnLayout {
                Layout.fillWidth: true
                spacing: Style.space(3)

              Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                text: modelData.title || ""
                color: root.foreground
                font.family: root.fontFamily
                font.bold: true
                wrapMode: Text.WordWrap
              }
              Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                visible: !!modelData.subtitle
                text: modelData.subtitle || ""
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                wrapMode: Text.WordWrap
              }
              Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                visible: !!modelData.source
                // Host only. The backend never emits the stream URL: on this
                // setup it carries a live Jellyfin ApiKey query parameter.
                text: (modelData.type || "") + " · " + (modelData.source || "")
                elide: Text.ElideRight
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
              }

              // progress
              Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: Style.space(4)
                radius: height / 2
                color: Qt.darker(root.foreground, 3.0)
                Rectangle {
                  height: parent.height
                  radius: parent.radius
                  color: modelData.paused ? root.dim : root.foreground
                  width: modelData.duration_sec > 0
                         ? parent.width * Math.min(1, root.livePos(modelData) / modelData.duration_sec)
                         : 0
                  // Match the 1 Hz tick so the bar creeps instead of stepping.
                  Behavior on width { NumberAnimation { duration: Style.duration(900); easing.type: Easing.Linear } }
                }
              }

              Text {
                textFormat: Text.PlainText
                text: {
                  var d = modelData.duration_sec
                  var pos = root.livePos(modelData)
                  if (!d || d <= 0) return root.fmtClock(pos) + (modelData.paused ? "  (paused)" : "")
                  return root.fmtClock(pos) + " / " + root.fmtTotal(d)
                         + (modelData.paused ? "  (paused)" : "")
                }
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
              }
              }
            }
          }

          // Transport. Present whenever Kodi is reachable: volume and mute work
          // with nothing playing, which is exactly when a too-loud Kodi needs
          // turning down. The playback buttons disable themselves instead.
          RowLayout {
            Layout.fillWidth: true
            visible: kodi.ok
            spacing: Style.space(2)

            PanelActionButton {
              iconText: "󰒮"
              tooltipText: kodi.count > 0 ? "Previous" : "Nothing playing"
              foreground: kodi.count > 0 ? root.dim : Qt.darker(root.dim, 1.6)
              hoverColor: root.accent
              enabled: kodi.count > 0 && kodi.busyKey === ""
              onClicked: kodi.control("previous")
            }
            PanelActionButton {
              // Plain text, not a glyph: the nf-md rewind-30/fast-forward-30
              // codepoints are not verified present in this bar's font, and a
              // missing glyph renders as tofu with no way to tell from here.
              iconText: "−30"
              tooltipText: kodi.count > 0 ? "Back 30s" : "Nothing playing"
              foreground: kodi.count > 0 ? root.dim : Qt.darker(root.dim, 1.6)
              hoverColor: root.accent
              enabled: kodi.count > 0 && kodi.busyKey === ""
              onClicked: kodi.control("back30")
            }
            PanelActionButton {
              iconText: kodi.paused ? "󰐊" : "󰏤"
              tooltipText: kodi.count > 0 ? (kodi.paused ? "Play" : "Pause") : "Nothing playing"
              foreground: kodi.count > 0 ? root.foreground : Qt.darker(root.dim, 1.6)
              hoverColor: root.accent
              enabled: kodi.count > 0 && kodi.busyKey === ""
              onClicked: kodi.control("playpause")
            }
            PanelActionButton {
              iconText: "+30"
              tooltipText: kodi.count > 0 ? "Forward 30s" : "Nothing playing"
              foreground: kodi.count > 0 ? root.dim : Qt.darker(root.dim, 1.6)
              hoverColor: root.accent
              enabled: kodi.count > 0 && kodi.busyKey === ""
              onClicked: kodi.control("fwd30")
            }
            PanelActionButton {
              iconText: "󰒭"
              tooltipText: kodi.count > 0 ? "Next" : "Nothing playing"
              foreground: kodi.count > 0 ? root.dim : Qt.darker(root.dim, 1.6)
              hoverColor: root.accent
              enabled: kodi.count > 0 && kodi.busyKey === ""
              onClicked: kodi.control("next")
            }
            PanelActionButton {
              iconText: "󰓛"
              tooltipText: kodi.count > 0 ? "Stop" : "Nothing playing"
              foreground: kodi.count > 0 ? root.dim : Qt.darker(root.dim, 1.6)
              hoverColor: root.urgent
              enabled: kodi.count > 0 && kodi.busyKey === ""
              onClicked: kodi.control("stop")
            }

            Item { Layout.fillWidth: true }

            // These drive Input.ExecuteAction, so under passthrough they reach the
            // RECEIVER over HDMI-CEC and work normally. Passthrough only changes
            // what the buttons can promise: the amp's level is not readable from
            // here, so the tooltip says where the volume is going rather than
            // implying Kodi's own number means anything.
            readonly property string volNote: kodi.passthrough
                                              ? " (sent to your amp over HDMI-CEC)" : ""

            PanelActionButton {
              iconText: kodi.muted ? "󰝟" : "󰕾"
              tooltipText: (kodi.muted ? "Unmute" : "Mute") + parent.volNote
              foreground: kodi.muted ? root.urgent : root.dim
              hoverColor: root.accent
              enabled: kodi.busyKey === ""
              onClicked: kodi.control("mute")
            }
            PanelActionButton {
              iconText: "󰝞"
              tooltipText: "Volume down" + parent.volNote
              foreground: root.dim
              hoverColor: root.accent
              enabled: kodi.busyKey === ""
              onClicked: kodi.control("voldown")
            }
            PanelActionButton {
              iconText: "󰝝"
              tooltipText: "Volume up" + parent.volNote
              foreground: root.dim
              hoverColor: root.accent
              enabled: kodi.busyKey === ""
              onClicked: kodi.control("volup")
            }
          }
        }
      }
    }
  }
}
