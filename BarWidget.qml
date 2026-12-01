import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "I18n.js" as I18n

// Bar icon for Earth Radio Map (singleton normal GTK4 window via earth-radio-map-toggle):
// - Left click: show/raise or hide window (audio keeps streaming while hidden)
// - Right click: toggle play / pause directly
// - Middle click: open Settings
// Icon turns theme green while playing and accent while connecting/buffering.
BarWidget {
  id: root

  moduleName: "ubruckhaus.earth-radio-map"

  readonly property string togglePath: decodeURIComponent(Qt.resolvedUrl("earth-radio-map-toggle").toString().replace(/^file:\/\//, ""))
  readonly property string home: Quickshell.env("HOME") || ""
  readonly property string runtimeDir: Quickshell.env("XDG_RUNTIME_DIR") || ""
  readonly property string configDir: (Quickshell.env("XDG_CONFIG_HOME") || (root.home + "/.config")) + "/omarchy/earth-radio-map"

  property string languageSetting: "auto"
  readonly property string systemLang: I18n.systemLanguage(Quickshell.env("LC_ALL"), Quickshell.env("LC_MESSAGES"), Quickshell.env("LANG"))
  readonly property string lang: I18n.resolve(languageSetting, systemLang)
  function t(key, args) { return I18n.tr(lang, key, args) }

  property bool playing: false
  property bool connecting: false
  property bool errored: false
  property string station: ""
  property string title: ""
  property string statusPid: ""
  property string statusStart: ""
  property bool processAlive: true
  property string green: "#66c98b"
  property string red: "#e06c75"

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  function cleanText(raw, limit) {
    if (typeof raw !== "string") return ""
    return raw.replace(/[<>&\u0000-\u001f\u007f-\u009f]/g, "").slice(0, limit)
  }

  function readStatus(text) {
    try {
      const data = JSON.parse(text || "{}")
      const on = data.running === true
      root.playing = on && data.playing === true
      root.connecting = on && data.connecting === true
      root.errored = on && data.error === true
      root.station = cleanText(data.station, 120)
      root.title = cleanText(data.title, 160)
      const pid = on && Number.isInteger(data.pid) && data.pid > 0 ? String(data.pid) : ""
      const start = on && typeof data.starttime === "string" && /^[0-9]{1,20}$/.test(data.starttime)
                    ? data.starttime : ""
      if (pid !== root.statusPid || start !== root.statusStart) root.processAlive = true
      root.statusPid = pid
      root.statusStart = start
      if (root.statusPid !== "") procFile.reload()
    } catch (e) {
      root.playing = false
      root.connecting = false
      root.errored = false
      root.station = ""
      root.title = ""
      root.statusPid = ""
      root.statusStart = ""
    }
  }

  function readProc(text) {
    const t = text || ""
    if (t === "" || root.statusStart === "") { root.processAlive = true; return }
    const fields = t.slice(t.lastIndexOf(")") + 2).split(" ")
    root.processAlive = fields.length > 19 ? fields[19] === root.statusStart : true
  }

  FileView {
    id: statusFile
    path: root.runtimeDir !== "" ? root.runtimeDir + "/earth-radio-map-status.json" : ""
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: root.readStatus(text())
    onLoadFailed: root.readStatus("{}")
  }

  FileView {
    id: procFile
    path: root.statusPid !== "" ? "/proc/" + root.statusPid + "/stat" : ""
    printErrors: false
    onLoaded: root.readProc(text())
    onLoadFailed: root.processAlive = false
  }

  readonly property bool live: root.statusPid === "" || root.processAlive

  FileView {
    id: settingsFile
    path: root.configDir + "/settings.json"
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: {
      try {
        const data = JSON.parse(text() || "{}")
        root.languageSetting = typeof data.language === "string" ? data.language : "auto"
      } catch (e) {
        root.languageSetting = "auto"
      }
    }
  }

  FileView {
    id: colorsFile
    path: root.home + "/.local/state/omarchy/current/theme/colors.toml"
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: {
      const txt = text() || ""
      const gMatch = /^\s*green\s*=\s*"(#[0-9a-fA-F]{6})"/m.exec(txt)
      root.green = gMatch ? gMatch[1] : "#66c98b"
      const rMatch = /^\s*red\s*=\s*"(#[0-9a-fA-F]{6})"/m.exec(txt)
      root.red = rMatch ? rMatch[1] : "#e06c75"
    }
  }

  Timer {
    interval: 15000
    running: true
    repeat: true
    onTriggered: {
      statusFile.reload()
      settingsFile.reload()
      if (root.statusPid !== "") procFile.reload()
    }
  }

  readonly property string playingSummary: root.title !== "" && root.title !== root.station
                                           ? (root.station + " — " + root.title)
                                           : root.station

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    // U+F01E7: md-earth
    text: "\u{F01E7}"
    active: root.live && (root.playing || root.connecting || root.errored)
    activeColor: root.playing ? root.green : root.errored ? root.red : Commons.Color.accent
    tooltipText: !root.live ? root.t("tip")
                 : root.playing ? root.t("playing", [root.playingSummary])
                 : root.connecting ? root.t("connecting", [root.station])
                 : root.errored ? root.t("error", [root.station])
                 : root.t("tip")

    onPressed: function(mouseButton) {
      if (!root.bar) return
      if (mouseButton === Qt.RightButton)
        Quickshell.execDetached([root.togglePath, "--toggle-play"])
      else if (mouseButton === Qt.MiddleButton)
        Quickshell.execDetached([root.togglePath, "--page", "settings"])
      else
        Quickshell.execDetached([root.togglePath])
    }
  }
}
