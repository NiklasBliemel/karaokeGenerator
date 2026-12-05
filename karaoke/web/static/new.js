"use strict";
const $ = id => document.getElementById(id);
// wie karaoke/lyrics.py: [Marker] immer, (Marker) nur mit typischem Abschnittswort
const SECTION_RE = new RegExp("^\\s*(\\[[^\\]]*\\]|\\(\\s*(refrain|chorus|hook|strophe|vers|verse|bridge|intro|outro|" +
  "pre-?chorus|post-?chorus|instrumental|instr\\.?|solo|zwischenspiel|interlude|break|pause|wiederholung|" +
  "repeat|\\d+\\s*x|x\\s*\\d+)\\b[^)]*\\))\\s*$", "i");
let uploadId = null, uploadedFile = null;   // bereits hochgeladene Datei (für „erneut versuchen“)
let bgId = null, bgUploaded = null;          // dasselbe für das Hintergrundbild

async function json(r) {
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch {}
    throw new Error(msg);
  }
  return r.json();
}

// ------------------------------------------------------------------ Formular
const kind = () => document.querySelector("input[name=kind]:checked").value;
for (const r of document.querySelectorAll("input[name=kind]")) {
  r.onchange = () => { $("src-url").hidden = kind() !== "url"; $("src-file").hidden = kind() !== "file"; };
}

// Titel/Interpret: Vorschläge überschreiben nur, was der Nutzer nicht selbst getippt hat
const touched = { title: false, artist: false, name: false };
for (const id of ["title", "artist", "name"]) $(id).addEventListener("input", () => { touched[id] = true; });
$("title").addEventListener("input", syncFolder);

const slug = t => t.trim().replace(/\.[^.\s]{2,4}$/, "").replace(/\s+/g, "_")
  .replace(/[^\p{L}\p{N}_-]+/gu, "").replace(/_+/g, "_").replace(/^[_-]+|[_-]+$/g, "").slice(0, 60);

function syncFolder() {
  if (!touched.name || !$("name").value.trim()) $("name").value = slug($("title").value);
}

function suggest(meta) {
  for (const k of ["title", "artist"]) {
    if (meta[k] && (!touched[k] || !$(k).value.trim())) { $(k).value = meta[k]; touched[k] = false; }
  }
  syncFolder();
}

// „Interpret - Titel.mp3“ → Vorschlag aus dem Dateinamen (Tags liest der Server beim Start)
$("file").onchange = () => {
  const f = $("file").files[0];
  if (!f) return;
  const base = f.name.replace(/\.[^.]+$/, "").replace(/_/g, " ");
  const m = base.split(/\s+[-–—]\s+/);
  suggest(m.length > 1 ? { artist: m[0], title: m.slice(1).join(" - ") } : { title: base });
};

// Hintergrundbild: Vorschau sofort im Browser, hochgeladen wird erst beim Start
const BG_RE = /\.(jpe?g|png|webp)$/i;
let bgUrl = null;
$("bg-file").onchange = () => {
  const f = $("bg-file").files[0];
  if (bgUrl) URL.revokeObjectURL(bgUrl);
  bgUrl = null;
  if (f && !BG_RE.test(f.name)) {
    alert("Bitte eine JPG-, PNG- oder WebP-Datei wählen."); $("bg-file").value = "";
  } else if (f) {
    bgUrl = URL.createObjectURL(f);
    $("bg-img").src = bgUrl;
  }
  $("bg-thumb").hidden = $("bg-clear").hidden = !bgUrl;
};
$("bg-clear").onclick = () => { $("bg-file").value = ""; $("bg-file").onchange(); };

let infoFor = "";
$("url").onchange = async () => {
  const url = $("url").value.trim();
  if (!/^https?:\/\//.test(url) || url === infoFor) return;
  infoFor = url;
  $("meta-hint").textContent = "Lese Angaben von YouTube …";
  try {
    const info = await fetch("/api/source-info?url=" + encodeURIComponent(url)).then(json);
    suggest(info);
    $("meta-hint").textContent = info.source_title
      ? `Vorschlag aus „${info.source_title}“ – bei Bedarf korrigieren.` : "";
  } catch (ex) { $("meta-hint").textContent = "Keine Angaben gefunden: " + ex.message; }
};

function lyricsStats() {
  let lines = 0, words = 0, stanzas = 0, gap = true;
  for (const raw of $("lyrics").value.split("\n")) {
    const l = raw.trim();
    if (!l || SECTION_RE.test(l)) { gap = true; continue; }
    if (gap) stanzas++;
    gap = false; lines++; words += l.split(/\s+/).length;
  }
  $("lyrics-stats").textContent = lines ? `${lines} Zeile${lines > 1 ? "n" : ""} · ${stanzas} Strophe${stanzas > 1 ? "n" : ""} · ${words} Wörter` : "";
}
$("lyrics").oninput = lyricsStats;

fetch("/api/lyrics").then(json).then(list => {
  for (const n of list) $("lyrics-file").append(new Option(n, n));
});
$("lyrics-file").onchange = async () => {
  const n = $("lyrics-file").value;
  if (!n) return;
  if ($("lyrics").value.trim() && !confirm("Aktuellen Lyrics-Text ersetzen?")) {
    $("lyrics-file").value = ""; return;
  }
  const { text } = await fetch("/api/lyrics/" + encodeURIComponent(n)).then(json);
  $("lyrics").value = text; lyricsStats();
  if (!$("title").value.trim()) { $("title").value = n.replace(/_/g, " "); touched.title = false; }
  if (!touched.name || !$("name").value.trim()) { $("name").value = n; touched.name = true; }
  $("lyrics-file").value = "";
};

function upload(file, what = "Datei") {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", "/api/uploads/" + encodeURIComponent(file.name));
    xhr.upload.onprogress = e => {
      if (e.lengthComputable) setProgress(e.loaded / e.total,
        `Lade ${what} hoch … ${(e.loaded / 1e6).toFixed(1)} / ${(e.total / 1e6).toFixed(1)} MB`);
    };
    xhr.onload = () => xhr.status < 300 ? resolve(JSON.parse(xhr.responseText))
      : reject(new Error(xhr.responseText || xhr.statusText));
    xhr.onerror = () => reject(new Error("Upload fehlgeschlagen"));
    xhr.send(file);
  });
}

$("form").onsubmit = async e => {
  e.preventDefault();
  const err = $("form-error");
  err.hidden = true;
  const body = {
    name: $("name").value, title: $("title").value, artist: $("artist").value,
    lyrics: $("lyrics").value,
    language: $("language").value.trim() || null, model: $("model").value,
    mark_first: $("mark-first").checked,
  };
  const file = $("file").files[0];
  const fail = msg => { err.textContent = msg; err.hidden = false; };
  if (kind() === "url" && !$("url").value.trim()) return fail("Bitte einen YouTube-Link eingeben.");
  if (kind() === "file" && !file) return fail("Bitte eine Video- oder Audiodatei wählen.");
  if (!body.title.trim()) return fail("Bitte einen Titel eingeben.");
  if (!$("lyrics").value.trim()) return fail("Bitte die Lyrics einfügen.");

  const bg = $("bg-file").files[0];
  showProgress(kind() === "file" || !!bg);
  try {
    if (bg) {
      if (bgUploaded !== bg) {
        markSteps(0);
        const res = await upload(bg, "Hintergrundbild");
        bgId = res.id; bgUploaded = bg;
      }
      body.background = bgId;
    }
    if (kind() === "file") {
      if (uploadedFile !== file) {
        markSteps(0);
        window.onbeforeunload = () => true;     // Upload nicht versehentlich abbrechen
        const res = await upload(file);
        window.onbeforeunload = null;
        uploadId = res.id; uploadedFile = file;
      }
      body.upload = uploadId;
    } else {
      body.url = $("url").value.trim();
    }
    const job = await fetch("/api/prepare", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }).then(json);
    history.replaceState(null, "", "/new?job=" + job.id);
    follow(job);
  } catch (ex) {
    window.onbeforeunload = null;
    showError(ex.message);
  }
};

// ------------------------------------------------------------------ Fortschritt
function showProgress(withUpload) {
  $("form").hidden = true; $("progress").hidden = false;
  $("pg-error").hidden = true; $("pg-retry").hidden = true; $("pg-open").hidden = true;
  $("pg-note").hidden = false; $("pg-log").textContent = ""; $("pg-detail").textContent = "";
  document.querySelector('[data-step="0"]').classList.toggle("skip", !withUpload);
  setProgress(0, "Starte …");
  markSteps(withUpload ? 0 : 1);
}

function setProgress(f, msg) {
  $("pg-bar").style.width = (f * 100).toFixed(1) + "%";
  if (msg !== undefined) $("pg-msg").textContent = msg;
}

function markSteps(active, allDone = false) {
  for (const li of $("steps").children) {
    const s = +li.dataset.step;
    li.classList.toggle("done", allDone || s < active);
    li.classList.toggle("active", !allDone && s === active);
  }
}

function showError(msg) {
  $("pg-error").textContent = "Fehler: " + msg; $("pg-error").hidden = false;
  $("pg-retry").hidden = false; $("pg-note").hidden = true;
  $("pg-msg").textContent = "";
}

// Ablauf „erst markieren, dann ausrichten“ – Auswahl merken
const splitNote = () => {
  $("start-note").textContent = $("mark-first").checked
    ? "Download und Gesangstrennung – dauert je nach Rechner einige Minuten. Danach öffnet sich der Editor zum Markieren, dann folgt die Ausrichtung."
    : "Download, Gesangstrennung und Ausrichtung – dauert je nach Rechner einige Minuten. Danach öffnet sich der Editor.";
};
$("mark-first").checked = localStorage.getItem("mark-first") !== "0";
$("mark-first").onchange = () => { localStorage.setItem("mark-first", $("mark-first").checked ? "1" : "0"); splitNote(); };
splitNote();

async function follow(job) {
  const split = !!job.steps && !("3" in job.steps);
  $("step3").textContent = split ? "Instrumental-Bereiche markieren (im Editor), dann ausrichten" : "Wörter ausrichten";
  $("pg-title").textContent = "Vorbereitung: " + job.project;
  document.title = job.project + " – Vorbereitung";
  while (true) {
    const step = job.status === "waiting" ? 1 : Math.max(job.step, 1);
    markSteps(job.status === "done" && split ? 3 : step, job.status === "done" && !split);
    const msg = job.status === "waiting" ? "Wartet, bis eine andere Vorbereitung fertig ist …" : job.message;
    setProgress(job.progress, msg);
    $("pg-detail").textContent = job.detail || "";
    const log = $("pg-log"), atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 4;
    log.textContent = (job.log || []).join("\n");
    if (atEnd) log.scrollTop = log.scrollHeight;
    if (job.status === "done") return done(job);
    if (job.status === "error") return showError(job.error);
    await new Promise(r => setTimeout(r, 1000));
    try { job = await fetch("/api/jobs/" + job.id).then(json); }
    catch (ex) { return showError("Verbindung zum Server verloren (" + ex.message + ")"); }
  }
}

function done(job) {
  setProgress(1, job.pending ? "Gesang getrennt. Öffne den Editor zum Markieren der Instrumental-Bereiche …"
                            : `Fertig – ${job.words} Wörter ausgerichtet. Öffne den Editor …`);
  $("pg-detail").textContent = ""; $("pg-note").hidden = true;
  const a = $("pg-open");
  a.href = "/edit/" + encodeURIComponent(job.project); a.hidden = false;
  setTimeout(() => { location.href = a.href; }, 1200);
}

$("pg-retry").onclick = () => {
  history.replaceState(null, "", "/new");
  $("progress").hidden = true; $("form").hidden = false;
  // Formular ist nach einem Neuladen leer – dann zurück zur Startseite des Formulars
};

// Seite mit ?job=… (neu geladen oder aus der Song-Liste geöffnet)
const jobParam = new URLSearchParams(location.search).get("job");
if (jobParam) {
  fetch("/api/jobs/" + encodeURIComponent(jobParam)).then(json).then(job => {
    showProgress(false); follow(job);
  }).catch(() => history.replaceState(null, "", "/new"));
}
lyricsStats();
