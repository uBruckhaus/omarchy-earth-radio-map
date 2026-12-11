.pragma library

var SUPPORTED = ["en", "de", "fr", "es", "it", "pt", "nl", "pl"];

var STRINGS = {
  en: {
    tip: "Omarchy Audio Atlas — Click to open · Right-click to play/pause · Middle-click for settings",
    playing: "Playing: {0}",
    connecting: "Connecting: {0}",
    error: "Stream unavailable: {0}",
    next: "Next: {0} · {1}",
    nextMore: "Next: {0} · {1} (+{2})",
    days: "Mon,Tue,Wed,Thu,Fri,Sat,Sun"
  },
  de: {
    tip: "Omarchy Audio Atlas — Klicken zum Öffnen · Rechtsklick für Wiedergabe/Pause · Mittelklick für Einstellungen",
    playing: "Wiedergabe: {0}",
    connecting: "Verbinde: {0}",
    error: "Stream nicht erreichbar: {0}",
    next: "Als Nächstes: {0} · {1}",
    nextMore: "Als Nächstes: {0} · {1} (+{2})",
    days: "Mo,Di,Mi,Do,Fr,Sa,So"
  },
  fr: {
    tip: "Omarchy Audio Atlas — Cliquer pour ouvrir · Clic droit : lecture/pause · Clic milieu : paramètres",
    playing: "Lecture : {0}",
    connecting: "Connexion : {0}",
    error: "Flux indisponible : {0}",
    next: "Prochain : {0} · {1}",
    nextMore: "Prochain : {0} · {1} (+{2})",
    days: "lun.,mar.,mer.,jeu.,ven.,sam.,dim."
  },
  es: {
    tip: "Omarchy Audio Atlas — Clic para abrir · Clic derecho: reproducir/pausar · Clic central: ajustes",
    playing: "Reproduciendo: {0}",
    connecting: "Conectando: {0}",
    error: "Emisión no disponible: {0}",
    next: "Próximo: {0} · {1}",
    nextMore: "Próximo: {0} · {1} (+{2})",
    days: "lun,mar,mié,jue,vie,sáb,dom"
  },
  it: {
    tip: "Omarchy Audio Atlas — Clicca per aprire · Clic destro: riproduci/pausa · Clic centrale: impostazioni",
    playing: "In riproduzione: {0}",
    connecting: "Connessione: {0}",
    error: "Streaming non disponibile: {0}",
    next: "Prossimo: {0} · {1}",
    nextMore: "Prossimo: {0} · {1} (+{2})",
    days: "lun,mar,mer,gio,ven,sab,dom"
  },
  pt: {
    tip: "Omarchy Audio Atlas — Clique para abrir · Botão direito: tocar/pausar · Clique do meio: definições",
    playing: "Tocando: {0}",
    connecting: "Conectando: {0}",
    error: "Transmissão indisponível: {0}",
    next: "Próximo: {0} · {1}",
    nextMore: "Próximo: {0} · {1} (+{2})",
    days: "seg,ter,qua,qui,sex,sáb,dom"
  },
  nl: {
    tip: "Omarchy Audio Atlas — Klik om te openen · Rechtsklik: afspelen/pauzeren · Middelklik: instellingen",
    playing: "Speelt af: {0}",
    connecting: "Verbinden: {0}",
    error: "Stream niet beschikbaar: {0}",
    next: "Volgende: {0} · {1}",
    nextMore: "Volgende: {0} · {1} (+{2})",
    days: "ma,di,wo,do,vr,za,zo"
  },
  pl: {
    tip: "Omarchy Audio Atlas — Kliknij: otwórz · PPM: odtwarzaj/pauza · ŚPM: ustawienia",
    playing: "Odtwarzanie: {0}",
    connecting: "Łączenie: {0}",
    error: "Strumień niedostępny: {0}",
    next: "Następny: {0} · {1}",
    nextMore: "Następny: {0} · {1} (+{2})",
    days: "pon,wt,śr,czw,pt,sob,niedz"
  }
};

function systemLanguage(lcAll, lcMessages, lang) {
  var vals = [lcAll, lcMessages, lang];
  for (var i = 0; i < vals.length; i++) {
    var v = (vals[i] || "").trim();
    if (!v || v === "C" || v === "POSIX") continue;
    var code = v.split(".")[0].split("_")[0].split("-")[0].toLowerCase();
    if (SUPPORTED.indexOf(code) !== -1) return code;
  }
  return "en";
}

function resolve(setting, sysLang) {
  if (setting && SUPPORTED.indexOf(setting) !== -1) return setting;
  return sysLang || "en";
}

function tr(lang, key, args) {
  var table = STRINGS[lang] || STRINGS.en;
  var text = table[key] !== undefined ? table[key] : (STRINGS.en[key] || key);
  if (args && args.length) {
    for (var i = 0; i < args.length; i++) {
      text = text.split("{" + i + "}").join(String(args[i] || ""));
    }
  }
  return text;
}
