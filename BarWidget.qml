import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "I18n.js" as I18n

// Bar icon for Earth Radio Map (singleton GTK4 app via earth-radio-map-toggle):
// - Left click: show/hide Widget Player overlay (audio keeps streaming while hidden)
// - Right click: quick menu (Play/Pause, Stop, Schedule, Widget/Mini/Full views, Settings, Quit)
// - Middle click: open Settings
// Icon turns theme green while playing and accent while connecting/buffering.
// A scheduled start still to come (schedules.json, read directly: the app may be closed) tints the idle
// icon theme yellow and adds a small dot; the tooltip names the next start.
BarWidget {
  id: root

  moduleName: "ubruckhaus.earth-radio-map"

  readonly property string togglePath: decodeURIComponent(Qt.resolvedUrl("earth-radio-map-toggle").toString().replace(/^file:\/\//, ""))
  readonly property string home: Quickshell.env("HOME") || ""
  readonly property string rawRuntimeDir: Quickshell.env("XDG_RUNTIME_DIR") || ""
  readonly property string runtimeDir: rawRuntimeDir.startsWith("/") ? rawRuntimeDir : ""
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
  property string yellow: ""
  property int schedPending: 0
  property double schedNextEpoch: 0   // epoch seconds: past 2038 for an int
  property string schedNextName: ""
  property bool menuOpen: false

  readonly property bool opened: menuOpen
  function close() { menuOpen = false }

  function anchorArgs() {
    const args = []
    const edge = (root.bar && typeof root.bar.position === "string" && root.bar.position !== "")
      ? root.bar.position : "top"
    const pt = button.mapToItem(null, button.width / 2, button.height / 2)
    const coord = (edge === "left" || edge === "right") ? Math.round(pt.y) : Math.round(pt.x)
    if (Number.isFinite(coord) && coord >= 0) {
      args.push("--anchor", edge + ":" + String(coord))
    }
    const mon = (root.bar && root.bar.screen && typeof root.bar.screen.name === "string")
      ? root.bar.screen.name.trim() : ""
    if (mon !== "" && mon.length <= 64) {
      args.push("--monitor", mon)
    }
    return args
  }

  function runToggle(args, withAnchor) {
    const cmd = [root.togglePath].concat(args || [])
    if (withAnchor) {
      const a = root.anchorArgs()
      for (let i = 0; i < a.length; i++) cmd.push(a[i])
    }
    Quickshell.execDetached(cmd)
  }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  function cleanText(raw, limit) {
    if (typeof raw !== "string") return ""
    return raw.replace(/[<>&\u0000-\u001f\u007f-\u009f]/g, "").slice(0, limit)
  }

  function readStatus(text) {
    try {
      const raw = text || ""
      if (raw.length > 65536) throw new Error("status too large")
      const data = JSON.parse(raw || "{}")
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

  function readSchedules(text) {
    try {
      const raw = text || ""
      if (raw.length > 262144) throw new Error("schedules too large")
      const data = JSON.parse(raw || "{}")
      const now = Math.floor(Date.now() / 1000)
      const list = data && data.paused !== true && Array.isArray(data.entries) ? data.entries.slice(0, 100) : []
      let count = 0
      let best = null
      for (let i = 0; i < list.length; i++) {
        const e = list[i]
        if (!e || typeof e !== "object" || e.enabled !== true) continue
        const at = e.next_fire_epoch
        if (!Number.isInteger(at) || at <= now || at > 253402214399) continue
        count++
        if (best === null || at < best.next_fire_epoch) best = e
      }
      const st = best && best.station && typeof best.station === "object" ? best.station : {}
      root.schedPending = count
      root.schedNextEpoch = best ? best.next_fire_epoch : 0
      root.schedNextName = best ? (cleanText(st.custom_name, 80) || cleanText(st.name, 80)) : ""
    } catch (e) {
      root.schedPending = 0
      root.schedNextEpoch = 0
      root.schedNextName = ""
    }
  }

  function schedWhen(epoch) {
    if (!Number.isInteger(epoch) || epoch <= 0) return ""
    const d = new Date(epoch * 1000)
    const days = root.t("days").split(",")
    const hh = ("0" + d.getHours()).slice(-2)
    const mm = ("0" + d.getMinutes()).slice(-2)
    return (days[(d.getDay() + 6) % 7] || "") + " " + hh + ":" + mm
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
    id: schedulesFile
    path: root.configDir + "/schedules.json"
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: root.readSchedules(text())
    onLoadFailed: root.readSchedules("{}")
  }

  FileView {
    id: settingsFile
    path: root.configDir + "/settings.json"
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: {
      try {
        const raw = text() || ""
        if (raw.length > 65536) throw new Error("settings too large")
        const data = JSON.parse(raw || "{}")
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
      if (txt.length > 65536) return
      const gMatch = /^\s*green\s*=\s*"(#[0-9a-fA-F]{6})"/m.exec(txt)
      root.green = gMatch ? gMatch[1] : "#66c98b"
      const rMatch = /^\s*red\s*=\s*"(#[0-9a-fA-F]{6})"/m.exec(txt)
      root.red = rMatch ? rMatch[1] : "#e06c75"
      const yMatch = /^\s*yellow\s*=\s*"(#[0-9a-fA-F]{6})"/m.exec(txt)
      root.yellow = yMatch ? yMatch[1] : ""
    }
  }

  Timer {
    interval: 15000
    running: true
    repeat: true
    onTriggered: {
      statusFile.reload()
      settingsFile.reload()
      schedulesFile.reload()
      if (root.statusPid !== "") procFile.reload()
    }
  }

  readonly property string playingSummary: root.title !== "" && root.title !== root.station
                                           ? (root.station + " — " + root.title)
                                           : root.station

  readonly property bool busy: root.live && (root.playing || root.connecting || root.errored)
  readonly property bool scheduled: root.schedPending > 0 && root.schedNextEpoch > 0
  readonly property string waitColor: root.yellow !== "" ? root.yellow : Commons.Color.accent
  readonly property string schedLine: !root.scheduled ? ""
      : root.schedPending > 1
        ? root.t("nextMore", [root.schedNextName, root.schedWhen(root.schedNextEpoch), root.schedPending - 1])
        : root.t("next", [root.schedNextName, root.schedWhen(root.schedNextEpoch)])
  readonly property string baseTip: !root.live ? root.t("tip")
                 : root.playing ? root.t("playing", [root.playingSummary])
                 : root.connecting ? root.t("connecting", [root.station])
                 : root.errored ? root.t("error", [root.station])
                 : root.t("tip")

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    // U+F01E7: md-earth
    text: "\u{F01E7}"
    active: root.busy || root.scheduled
    activeColor: !root.busy ? root.waitColor
                 : root.playing ? root.green : root.errored ? root.red : Commons.Color.accent
    tooltipText: root.menuOpen ? "" : (root.schedLine !== "" ? root.baseTip + "\n" + root.schedLine : root.baseTip)

    onPressed: function(mouseButton) {
      if (!root.bar) return
      if (mouseButton === Qt.RightButton) {
        root.menuOpen = !root.menuOpen
      } else if (mouseButton === Qt.MiddleButton) {
        root.menuOpen = false
        root.runToggle(["--page", "settings"], false)
      } else {
        root.menuOpen = false
        root.runToggle(["--toggle", "--widget"], true)
      }
    }
  }

  PopupCard {
    id: contextMenu
    anchorItem: root
    bar: root.bar
    owner: root
    open: root.menuOpen
    contentWidth: contextMenu.fittedContentWidth(Style.space(230))
    contentHeight: contextMenu.fittedContentHeight(menuCol.implicitHeight)

    Column {
      id: menuCol
      width: parent.width
      spacing: Style.space(2)

      Text {
        visible: root.live && root.station !== "" && (root.playing || root.connecting)
        width: parent.width
        leftPadding: Style.spacing.controlPaddingX
        rightPadding: Style.spacing.controlPaddingX
        topPadding: Style.space(2)
        bottomPadding: Style.space(4)
        elide: Text.ElideRight
        textFormat: Text.PlainText
        text: (root.playing ? "♫ " : "⏸ ") + root.playingSummary
        color: root.playing ? root.green : Commons.Color.accent
        font.family: Style.font.family
        font.pixelSize: Style.font.caption
        font.bold: true
      }

      PopupMenuRow {
        text: (root.live && root.playing) ? ("⏸  " + root.t("pause")) : ("▶  " + root.t("play"))
        onTriggered: {
          root.menuOpen = false
          root.runToggle(["--toggle-play"], false)
        }
      }

      PopupMenuRow {
        visible: root.live && (root.playing || root.connecting)
        text: "■  " + root.t("stop")
        onTriggered: {
          root.menuOpen = false
          root.runToggle(["--stop"], false)
        }
      }

      Rectangle {
        width: parent.width
        height: 1
        color: Qt.rgba(Commons.Color.popups.text.r, Commons.Color.popups.text.g, Commons.Color.popups.text.b, 0.14)
      }

      Text {
        visible: root.schedLine !== ""
        width: parent.width
        leftPadding: Style.spacing.controlPaddingX
        rightPadding: Style.spacing.controlPaddingX
        topPadding: Style.space(4)
        bottomPadding: Style.space(2)
        elide: Text.ElideRight
        textFormat: Text.PlainText
        text: "⏰ " + root.schedLine
        color: Qt.darker(Commons.Color.popups.text, 1.45)
        font.family: Style.font.family
        font.pixelSize: Style.font.caption
      }

      PopupMenuRow {
        text: root.t("schedule")
        onTriggered: {
          root.menuOpen = false
          root.runToggle(["--page", "schedule"], false)
        }
      }

      PopupMenuRow {
        text: root.t("openWidget")
        onTriggered: {
          root.menuOpen = false
          root.runToggle(["--widget"], true)
        }
      }

      PopupMenuRow {
        text: root.t("openMini")
        onTriggered: {
          root.menuOpen = false
          root.runToggle(["--view", "small"], true)
        }
      }

      PopupMenuRow {
        text: root.t("openFull")
        onTriggered: {
          root.menuOpen = false
          root.runToggle(["--full"], false)
        }
      }

      PopupMenuRow {
        text: root.t("settings")
        onTriggered: {
          root.menuOpen = false
          root.runToggle(["--page", "settings"], false)
        }
      }

      Rectangle {
        width: parent.width
        height: 1
        color: Qt.rgba(Commons.Color.popups.text.r, Commons.Color.popups.text.g, Commons.Color.popups.text.b, 0.14)
      }

      PopupMenuRow {
        text: root.t("quit")
        onTriggered: {
          root.menuOpen = false
          root.runToggle(["--quit"], false)
        }
      }
    }
  }

  // small dot: a scheduled start is waiting (U+F0150 is too large at bar size)
  Rectangle {
    visible: root.scheduled
    width: 6
    height: 6
    radius: 3
    color: root.waitColor
    anchors.top: parent.top
    anchors.right: parent.right
    anchors.topMargin: 3
    anchors.rightMargin: 3
    z: 2
  }
}
