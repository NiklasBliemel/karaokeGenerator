"use strict";
/* Editor für die Wortzeiten eines Songs.
   Zustand: S.words (Liste der Wörter mit start/end in s), S.lines (Zeilen als
   Index-Bereiche). Jede Änderung → Verlauf (Rückgängig) → automatisch speichern. */

const NAME = decodeURIComponent(location.pathname.split("/").pop());
const api = p => `/api/projects/${encodeURIComponent(NAME)}${p}`;
const $ = id => document.getElementById(id);
const json = async r => {
  if (!r.ok) { let d = ""; try { d = (await r.json()).detail; } catch {} throw new Error(d || `${r.status} ${r.statusText}`); }
  return r.json();
};
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

const MIN = 0.03;          // s: kürzeste erlaubte Wortlänge
const STEP = 0.05, FINE = 0.01;

const S = {
  words: [], lines: [], lineOf: [], sel: 0, duration: 0,
  levels: null, style: null,
  view: { t0: 0, pps: 120 },
  hist: [], fut: [],
  dirty: false, saving: false, saveAgain: false, saveTimer: null,
  tap: false, tapPrev: -1,
  warn: new Map(),
  drag: null, curLine: -1,
  ranges: [],               // Bereiche „rein instrumental“ [{a, b}]
  instMode: false,          // Ziehen in der Zeitleiste legt einen Bereich an
  packets: [],              // Gesangs-Pakete der Gesangsspur [{a, b}] – per Klick instrumental
  hoverPacket: null,
  pending: false,           // Ausrichtung steht noch aus (erst Bereiche markieren)
};

// --------------------------------------------------------------------------
// Audio: beide Spuren als AudioBuffer, gemeinsam gestartet → exakt synchron
// --------------------------------------------------------------------------
const Player = {
  ctx: null, buf: {}, gain: {}, src: [], playing: false,
  pos: 0, startedAt: 0, rate: 1, stopAt: null,

  async init(tracks) {
    this.ctx = new (window.AudioContext || window.webkitAudioContext)();
    await Promise.all(tracks.map(async t => {
      const data = await fetch(api(`/audio/${t}`)).then(r => {
        if (!r.ok) throw new Error(`${t}.wav: ${r.status}`); return r.arrayBuffer();
      });
      this.buf[t] = await this.ctx.decodeAudioData(data);
      this.gain[t] = this.ctx.createGain();
      this.gain[t].connect(this.ctx.destination);
    }));
    this.setMix("both");
  },
  duration() { return Math.max(0, ...Object.values(this.buf).map(b => b.duration)); },
  now() {
    return this.playing ? this.pos + (this.ctx.currentTime - this.startedAt) * this.rate : this.pos;
  },
  play(from, until = null) {
    this._stopSources();
    this.ctx.resume();
    this.pos = clamp(from, 0, S.duration);
    for (const [t, b] of Object.entries(this.buf)) {
      const s = this.ctx.createBufferSource();
      s.buffer = b; s.playbackRate.value = this.rate; s.connect(this.gain[t]);
      s.start(0, this.pos);
      this.src.push(s);
    }
    this.startedAt = this.ctx.currentTime;
    this.playing = true;
    this.stopAt = until;
    updatePlayButton();
  },
  pause() {
    if (!this.playing) return;
    this.pos = this.now();
    this._stopSources();
    this.playing = false; this.stopAt = null;
    updatePlayButton();
  },
  toggle() { this.playing ? this.pause() : this.play(this.pos); },
  seek(t) { this.playing ? this.play(t, this.stopAt) : (this.pos = clamp(t, 0, S.duration)); },
  setMix(mode) {
    this._want = null;
    if (this.gain.vocals) this.gain.vocals.gain.cancelScheduledValues(0);
    const v = { both: [1, 1], vocals: [1, 0], instrumental: [0, 1] }[mode];
    if (this.gain.vocals) this.gain.vocals.gain.value = v[0];
    if (this.gain.instrumental) this.gain.instrumental.gain.value = v[1];
  },
  setRate(r) { const t = this.now(); this.rate = r; if (this.playing) this.play(t, this.stopAt); },
  _stopSources() { for (const s of this.src) { try { s.stop(); } catch (_) {} } this.src = []; },
};

function updatePlayButton() {
  $("btn-play").textContent = Player.playing ? "❚❚ Pause" : "▶ Abspielen";
}

// --------------------------------------------------------------------------
// Laden
// --------------------------------------------------------------------------
async function load() {
  document.title = `${NAME} – Editor`;
  $("title").textContent = NAME;
  const [proj, style, levels] = await Promise.all([
    fetch(api("")).then(json),
    fetch("/api/style").then(json),
    fetch(api("/levels")).then(json).catch(() => null),
  ]);
  S.words = proj.words;
  S.ranges = (proj.instrumental_ranges || []).map(([a, b]) => ({ a, b }));
  S.meta = proj.meta;
  S.hasSource = !!proj.source;
  S.background = proj.background;
  showMeta();
  S.style = style;
  showBackground();
  S.levels = levels;
  S.pending = !!proj.alignment_pending;
  if (!S.words.length && !S.pending) throw new Error("Projekt enthält keine Wortzeiten");
  if (!proj.tracks.length) throw new Error("vocals.wav / instrumental.wav fehlen");
  if (S.pending) {
    $("loading").textContent = "Lade Audio …";
    await Player.init(proj.tracks);
    S.duration = Player.duration();
    computePackets();
    $("loading").hidden = true;
    $("main").hidden = false;
    resizeCanvas();
    setupPending(proj);
    requestAnimationFrame(tick);
    return;
  }
  buildLines();
  if (style.has_font) {
    try { const f = new FontFace("KaraokeFont", "url(/api/font)"); await f.load(); document.fonts.add(f); }
    catch (_) { /* Ersatzschrift */ }
  }
  $("loading").textContent = "Lade Audio …";
  await Player.init(proj.tracks);
  S.duration = Math.max(Player.duration(), S.words[S.words.length - 1].end + 1);
  computePackets();
  $("loading").hidden = true;
  $("main").hidden = false;
  if (proj.has_video) showDownload();
  if (proj.align_job) { showRealign(); followAlign({ id: proj.align_job, status: "running", progress: 0 }); }
  resizeCanvas();
  buildLyrics();
  buildPreview();
  computeWarnings();
  // beim ersten gesungenen Wort beginnen (nicht im Intro)
  Player.pos = S.lastPos = Math.max(0, S.words[0].start - 1);
  select(0, true);
  setStatus("Gespeichert", "muted");
  requestAnimationFrame(tick);
}

function buildLines() {
  S.lines = []; S.lineOf = [];
  let a = 0;
  S.words.forEach((w, i) => {
    S.lineOf[i] = S.lines.length;
    if (w.line_end || i === S.words.length - 1) {
      S.lines.push({ a, b: i, stanza: S.words[a].stanza });
      a = i + 1;
    }
  });
}
const lineStart = l => S.words[l.a].start;
const lineEnd = l => S.words[l.b].end;

// --------------------------------------------------------------------------
// Änderungen, Verlauf, Speichern
// --------------------------------------------------------------------------
function snapshot() {
  return JSON.stringify({ w: S.words.map(w => [w.text, w.start, w.end, w.line_end, w.stanza, w.backing || ""]),
                          r: S.ranges.map(r => [r.a, r.b]) });
}
function restore(snap) {
  const { w, r } = JSON.parse(snap);
  const same = w.length === S.words.length
    && w.every(([text, , , le, st], i) => S.words[i].text === text && S.words[i].line_end === le && S.words[i].stanza === st);
  const backChanged = same && w.some(([, , , , , bk], i) => (S.words[i].backing || "") !== bk);
  if (same) w.forEach(([text, start, end, , , backing], i) => Object.assign(S.words[i], { text, start, end, backing }));
  else S.words = w.map(([text, start, end, line_end, stanza, backing]) => ({ text, start, end, line_end, stanza, backing }));
  S.ranges = r.map(([a, b]) => ({ a, b }));
  if (!same || backChanged) rebuild();
}
/* Nach Änderungen an Wörtern/Zeilen: Zeilen, Lyrics und Vorschau neu aufbauen. */
function rebuild() {
  S.words[S.words.length - 1].line_end = true;
  // Hintergrundgesang gehört ans Zeilenende (z.B. nach dem Zusammenführen zweier Zeilen)
  let carry = "";
  for (const w of S.words) {
    if (w.backing && !w.line_end) { carry = [carry, w.backing].filter(Boolean).join(" / "); w.backing = ""; }
    else if (w.line_end && carry) { w.backing = [carry, w.backing].filter(Boolean).join(" / "); carry = ""; }
  }
  buildLines(); buildLyrics(); buildPreview();
  S.curLine = -1;
  S.sel = clamp(S.sel, 0, S.words.length - 1);
}
function pushHistory() {
  S.hist.push(snapshot());
  if (S.hist.length > 300) S.hist.shift();
  S.fut = [];
}
function undo() {
  if (!S.hist.length) return;
  S.fut.push(snapshot()); restore(S.hist.pop()); S._sched = null; changed();
}
function redo() {
  if (!S.fut.length) return;
  S.hist.push(snapshot()); restore(S.fut.pop()); S._sched = null; changed();
}

/* Reihenfolge erhalten: Nachbarn werden weggeschoben statt überlappt. */
function fixOrder(a, b) {
  const W = S.words;
  for (let k = b + 1; k < W.length; k++) {
    if (W[k].start >= W[k - 1].end - 1e-9) break;
    W[k].start = W[k - 1].end;
    if (W[k].end < W[k].start + MIN) W[k].end = W[k].start + MIN;
  }
  for (let k = a - 1; k >= 0; k--) {
    if (W[k].end <= W[k + 1].start + 1e-9) break;
    W[k].end = W[k + 1].start;
    if (W[k].end < W[k].start + MIN) W[k].start = Math.max(0, W[k].end - MIN);
  }
}

function changed() {
  S._sched = null;
  computeWarnings();
  updateInspector();
  updateLyricsClasses();
  S.dirty = true;
  setStatus("Ungespeichert …", "muted");
  clearTimeout(S.saveTimer);
  S.saveTimer = setTimeout(save, 700);
}

async function save() {
  if (S.aligning) return;                     // die Ausrichtung schreibt gleich neue Wortzeiten
  if (S.saving) { S.saveAgain = true; return; }
  if (!S.dirty) return;
  S.saving = true; S.dirty = false;
  setStatus("Speichere …", "muted");
  try {
    if (S.pending) await fetch(api("/ranges"), {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ instrumental_ranges: S.ranges.map(r => [r.a, r.b]) }),
    }).then(json);
    else await fetch(api("/words"), {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ words: S.words.map(w => ({ text: w.text, start: w.start, end: w.end,
                                                         line_end: !!w.line_end, stanza: w.stanza ?? 0,
                                                         backing: w.backing || "" })),
                             instrumental_ranges: S.ranges.map(r => [r.a, r.b]) }),
    }).then(json);
    setStatus("Gespeichert ✓", "muted");
  } catch (e) {
    S.dirty = true;
    setStatus("Speichern fehlgeschlagen: " + e.message, "warn-text");
  } finally {
    S.saving = false;
    if (S.saveAgain) { S.saveAgain = false; save(); }
  }
}
async function flushSave() {
  clearTimeout(S.saveTimer);
  while (S.saving) await new Promise(r => setTimeout(r, 50));
  if (S.dirty) await save();
}
function setStatus(text, cls) { const el = $("save-status"); el.textContent = text; el.className = cls; }
window.addEventListener("beforeunload", e => { if (S.dirty || S.saving) { e.preventDefault(); e.returnValue = ""; } });

// --------------------------------------------------------------------------
// Bearbeiten eines Worts
// --------------------------------------------------------------------------
function setStart(i, t) { const w = S.words[i]; w.start = clamp(t, 0, w.end - MIN); }
function setEnd(i, t) { const w = S.words[i]; w.end = clamp(t, w.start + MIN, S.duration); }
function shiftRange(a, b, dt) {
  dt = clamp(dt, -S.words[a].start, S.duration - S.words[b].end);
  for (let k = a; k <= b; k++) { S.words[k].start += dt; S.words[k].end += dt; }
}
function edit(fn, a, b = a) { pushHistory(); fn(); fixOrder(a, b); changed(); }

// --------------------------------------------------------------------------
// Warnungen: Stellen, an denen die Ausrichtung vermutlich danebenliegt
// --------------------------------------------------------------------------
function quietShare(t0, t1) {
  const L = S.levels; if (!L) return 0;
  const f0 = Math.floor(t0 / L.frame), f1 = Math.max(f0 + 1, Math.floor(t1 / L.frame));
  let q = 0, n = 0;
  for (let f = f0; f < f1 && f < L.db.length; f++, n++) if (L.db[f] < L.ref - 25) q++;
  return n ? q / n : 0;
}
function computeWarnings() {
  S.warn = new Map();
  S.words.forEach((w, i) => {
    const r = [], dur = w.end - w.start;
    if (dur < 0.08) r.push("sehr kurz");
    if (dur > 4) r.push("sehr lang");
    if (quietShare(w.start, w.end) > 0.7) r.push("liegt in Stille");
    if (i > 0 && !S.words[i - 1].line_end && w.start - S.words[i - 1].end > 1.0) r.push("lange Lücke davor");
    if (r.length) S.warn.set(i, r);
  });
  const n = S.warn.size;
  $("warn-info").textContent = n ? `${n} Warnung${n === 1 ? "" : "en"}` : "keine Warnungen";
  $("btn-next-warn").disabled = !n;
}
function nextWarning() {
  const keys = [...S.warn.keys()];
  if (!keys.length) return;
  const i = keys.find(k => k > S.sel) ?? keys[0];
  select(i, true);
  Player.seek(Math.max(0, S.words[i].start - 0.5));
}

// --------------------------------------------------------------------------
// Auswahl, Inspector, Lyrics
// --------------------------------------------------------------------------
function select(i, reveal = true) {
  if (!S.words.length) return;
  S.sel = clamp(i, 0, S.words.length - 1);
  updateInspector();
  updateLyricsClasses();
  if (reveal) revealTime(S.words[S.sel].start, S.words[S.sel].end);
}
function updateInspector() {
  const w = S.words[S.sel];
  if (!w) return;
  if (document.activeElement !== $("w-text")) $("w-text").value = w.text;
  if (document.activeElement !== $("w-start")) $("w-start").value = w.start.toFixed(2);
  if (document.activeElement !== $("w-end")) $("w-end").value = w.end.toFixed(2);
  $("w-warn").textContent = (S.warn.get(S.sel) || []).join(", ");
}
function buildLyrics() {
  const box = $("lyrics"); box.innerHTML = "";
  let st = null, stanzaDiv = null;
  S.lines.forEach((l, li) => {
    if (l.stanza !== st) { st = l.stanza; stanzaDiv = document.createElement("div"); stanzaDiv.className = "stanza"; box.append(stanzaDiv); }
    const div = document.createElement("div"); div.className = "line"; div.dataset.line = li;
    for (let i = l.a; i <= l.b; i++) {
      const sp = document.createElement("span"); sp.className = "w"; sp.dataset.i = i; sp.textContent = S.words[i].text;
      div.append(sp, " ");
    }
    if (S.words[l.b].backing) {
      const bk = document.createElement("span"); bk.className = "backing"; bk.dataset.backing = li;
      bk.textContent = `(${S.words[l.b].backing})`;
      bk.title = "Hintergrundgesang – wird nicht eingefärbt, im Video klein unter der Zeile. Doppelklick = ändern";
      div.append(bk);
    }
    stanzaDiv.append(div);
  });
}
$("lyrics").addEventListener("click", e => {
  const i = e.target.dataset?.i; if (i === undefined) return;
  select(+i); Player.seek(Math.max(0, S.words[+i].start - 0.3));
});
$("lyrics").addEventListener("dblclick", e => {
  if (e.target.dataset?.backing !== undefined) { editBacking(+e.target.dataset.backing); return; }
  const i = e.target.dataset?.i; if (i === undefined) return;
  const t = prompt("Wort ändern – mehrere Wörter mit Leerzeichen, leer = Wort löschen:", S.words[+i].text);
  if (t !== null) setWordText(+i, t);
});

// --------------------------------------------------------------------------
// Wörter und Zeilen löschen / hinzufügen
// --------------------------------------------------------------------------
function structural(fn) { pushHistory(); fn(); rebuild(); S._sched = null; changed(); select(S.sel, true); }

/* Text eines Worts setzen: mehrere Wörter teilen sich seine Zeit, leer löscht es. */
function setWordText(i, text) {
  const parts = text.trim().split(/\s+/).filter(Boolean);
  if (!parts.length) return deleteWords(i, i);
  if (parts.length === 1) {
    if (parts[0] === S.words[i].text) return;
    edit(() => { S.words[i].text = parts[0]; }, i);
    buildLyrics(); buildPreview(); updateLyricsClasses();
    return;
  }
  structural(() => {
    const w = S.words[i], n = parts.length, d = (w.end - w.start) / n;
    const neu = parts.map((t, k) => ({ text: t, start: w.start + k * d, end: w.start + (k + 1) * d - (k < n - 1 ? 0.01 : 0),
                                       line_end: k === n - 1 && w.line_end, stanza: w.stanza }));
    S.words.splice(i, 1, ...neu);
    S.sel = i;
  });
}

function deleteWords(a, b) {
  if (b - a + 1 >= S.words.length) { alert("Mindestens ein Wort muss bleiben."); return; }
  structural(() => {
    const lastWasEnd = S.words[b].line_end;
    // letztes Wort einer Zeile weg → das Wort davor (gleiche Zeile) beendet die Zeile
    if (lastWasEnd && a > 0 && !S.words[a - 1].line_end) {
      S.words[a - 1].line_end = true;
      S.words[a - 1].backing = S.words[b].backing || "";   // Hintergrundgesang bleibt bei der Zeile
    }
    S.words.splice(a, b - a + 1);
    S.sel = Math.min(a, S.words.length - 1);
  });
}
function deleteWord() { deleteWords(S.sel, S.sel); }

/* Hintergrundgesang einer Zeile (steht in den Lyrics in runden Klammern) */
function editBacking(li) {
  if (S.pending || !S.lines[li]) return;
  const w = S.words[S.lines[li].b];
  const t = prompt("Hintergrundgesang zu dieser Zeile (wird nicht eingefärbt, im Video klein in Klammern " +
                   "unter der Zeile) – leer = entfernen:", w.backing || "");
  if (t === null) return;
  structural(() => { w.backing = t.replace(/[()]/g, "").replace(/\s+/g, " ").trim(); });
}
function deleteLine() {
  const l = S.lines[S.lineOf[S.sel]];
  const txt = S.words.slice(l.a, l.b + 1).map(w => w.text).join(" ");
  if (confirm(`Zeile löschen?\n\n${txt}`)) deleteWords(l.a, l.b);
}

/* Neue Wörter in die Lücke t0…t1 legen (anteilig nach Länge). */
function placeWords(parts, t0, t1, stanza) {
  const wts = parts.map(t => Math.max(2, t.length)), sum = wts.reduce((x, y) => x + y, 0);
  let c = 0;
  return parts.map((text, k) => {
    const a = t0 + (t1 - t0) * c / sum; c += wts[k];
    return { text, start: a, end: Math.max(a + MIN, t0 + (t1 - t0) * c / sum - 0.02), line_end: false, stanza };
  });
}
function askWords(msg) {
  const t = prompt(msg);
  return t === null ? null : t.trim().split(/\s+/).filter(Boolean);
}

/* Wörter hinter dem gewählten Wort in dieselbe Zeile einfügen. */
function addWord() {
  const parts = askWords("Neues Wort hinter „" + S.words[S.sel].text + "“ (mehrere mit Leerzeichen):");
  if (!parts || !parts.length) return;
  const i = S.sel, w = S.words[i], next = S.words[i + 1];
  let t0 = w.end + 0.02, t1 = Math.min(next ? next.start - 0.02 : S.duration, t0 + 0.5 * parts.length);
  if (t1 - t0 < 0.12 * parts.length) {         // keine Lücke: Zeit des Worts teilen
    const mid = w.start + (w.end - w.start) / (parts.length + 1);
    t0 = mid; t1 = w.end;
  }
  structural(() => {
    if (t0 < w.end) w.end = t0 - 0.01;
    const neu = placeWords(parts, t0, t1, w.stanza);
    neu[neu.length - 1].line_end = w.line_end;
    w.line_end = false;
    S.words.splice(i + 1, 0, ...neu);
    S.sel = i + 1;
  });
}

/* Neue Zeile hinter der aktuellen Zeile einfügen – in die Pause bis zur nächsten. */
function addLine() {
  const parts = askWords("Neue Zeile hinter der gewählten Zeile:");
  if (!parts || !parts.length) return;
  const l = S.lines[S.lineOf[S.sel]], next = S.words[l.b + 1];
  // liegt die Abspielposition in der Pause dahinter, beginnt die Zeile dort
  const gap0 = S.words[l.b].end + 0.05, gap1 = next ? next.start - 0.05 : S.duration;
  const now = Player.now();
  const t0 = now > gap0 && now < gap1 - 0.3 ? now : gap0;
  const t1 = Math.min(gap1, t0 + 0.5 * parts.length);
  structural(() => {
    const neu = placeWords(parts, t0, Math.max(t1, t0 + MIN * parts.length), S.words[l.b].stanza);
    neu[neu.length - 1].line_end = true;
    S.words.splice(l.b + 1, 0, ...neu);
    S.sel = l.b + 1;
  });
}

/* Zeilenumbruch hinter dem gewählten Wort setzen bzw. entfernen (Zeile teilen/zusammenführen). */
function toggleBreak() {
  const i = S.sel;
  if (i === S.words.length - 1) return;
  structural(() => {
    const w = S.words[i];
    if (w.line_end) {                        // mit der nächsten Zeile zusammenführen
      w.line_end = false;
      const st = S.words[i + 1].stanza;
      for (let k = i + 1; k < S.words.length && S.words[k].stanza === st; k++) {
        S.words[k].stanza = w.stanza;
        if (S.words[k].line_end) break;
      }
    } else w.line_end = true;
  });
}

/* Ab der gewählten Zeile eine neue Strophe beginnen bzw. mit der vorigen verbinden. */
function toggleStanza() {
  const l = S.lines[S.lineOf[S.sel]];
  if (l.a === 0) return;
  structural(() => {
    const prev = S.words[l.a - 1].stanza, cur = S.words[l.a].stanza;
    const newSt = cur === prev ? prev + 0.5 : prev;  // neue Nummer zwischen den Strophen
    for (let k = l.a; k < S.words.length && S.words[k].stanza === cur; k++) S.words[k].stanza = newSt;
    // fortlaufend nummerieren
    const ids = new Map();
    for (const w of S.words) { if (!ids.has(w.stanza)) ids.set(w.stanza, ids.size); w.stanza = ids.get(w.stanza); }
  });
}
function updateLyricsClasses() {
  document.querySelectorAll("#lyrics .w").forEach(sp => {
    const i = +sp.dataset.i;
    sp.classList.toggle("sel", i === S.sel);
    sp.classList.toggle("warn", S.warn.has(i));
    sp.title = (S.warn.get(i) || []).join(", ");
  });
}
function markCurrentLine(t) {
  let cur = -1;
  for (let li = 0; li < S.lines.length; li++) {
    const l = S.lines[li];
    if (t >= lineStart(l) - 0.05 && t <= lineEnd(l) + 0.3) { cur = li; break; }
  }
  if (cur === S.curLine) return;
  document.querySelectorAll("#lyrics .line.current").forEach(d => d.classList.remove("current"));
  S.curLine = cur;
  if (cur >= 0) {
    const d = document.querySelector(`#lyrics .line[data-line="${cur}"]`);
    if (d) { d.classList.add("current"); if (Player.playing) scrollLyricsTo(d); }
  }
}

// Nur die Lyrics-Box scrollen – nicht die ganze Seite (scrollIntoView täte beides)
function scrollLyricsTo(el) {
  const box = $("lyrics");
  const top = el.getBoundingClientRect().top - box.getBoundingClientRect().top + box.scrollTop;
  const bottom = top + el.offsetHeight;
  const pad = 24;
  if (top - pad < box.scrollTop) box.scrollTo({ top: Math.max(0, top - pad), behavior: "smooth" });
  else if (bottom + pad > box.scrollTop + box.clientHeight)
    box.scrollTo({ top: bottom + pad - box.clientHeight, behavior: "smooth" });
}

// --------------------------------------------------------------------------
// Karaoke-Vorschau (gleiche Zeitlogik wie das Video)
// --------------------------------------------------------------------------
let PV = [];
function scheduleLines() {
  const T = S.style.timing, n = Math.max(1, Math.min(S.style.slots, 2));
  const L = S.lines.map(l => ({ l, start: lineStart(l), end: lineEnd(l), stanza: l.stanza }));
  const starts = L.map((x, i) => (i === 0 || x.stanza !== L[i - 1].stanza) ? i : -1).filter(i => i >= 0);
  L.forEach((x, i) => {
    x.pos = i - Math.max(...starts.filter(s => s <= i));
    x.nextStanza = starts.find(s => s > i);
  });
  L.forEach((x, i) => {
    const same = i + n < L.length && L[i + n].stanza === x.stanza;
    const repl = same ? L[i + n] : (x.nextStanza !== undefined ? L[x.nextStanza] : null);
    x.vanish = x.end + T.hold;
    if (repl) x.vanish = Math.max(x.end, Math.min(x.vanish, repl.start - T.lead));
  });
  L.forEach((x, i) => {
    x.appear = Math.max(0, x.start - T.lead);
    if (x.pos === 0) {
      for (let k = Math.max(0, i - n); k < i; k++) x.appear = Math.max(x.appear, L[k].vanish);
    } else {
      x.appear = Math.max(x.appear, L[i - x.pos].appear);
      if (x.pos >= n) x.appear = Math.max(x.appear, L[i - n].vanish);
    }
    x.slot = x.pos % n;
    x.countdown = x.start - (i > 0 ? L[i - 1].end : 0) >= T.countdown_gap;
  });
  return L;
}
function buildPreview() {
  const box = $("preview-inner"); box.innerHTML = "";
  const c = S.style.colors, pos = S.style.position;
  const accent = "#" + (c.text_accent || "000000");
  PV = S.lines.map(l => {
    const div = document.createElement("div"); div.className = "pv-line";
    const spans = [];
    for (let i = l.a; i <= l.b; i++) {
      const sp = document.createElement("span"); sp.className = "pv-word"; sp.textContent = S.words[i].text;
      sp.style.webkitTextStroke = `0.14em ${accent}`;   // Kontur wie im Video
      spans.push(sp); div.append(sp, " ");
    }
    const back = S.words[l.b].backing;
    if (back) {
      const bk = document.createElement("div"); bk.className = "pv-backing";
      bk.textContent = `(${back})`; bk.style.color = "#" + (c.text_main || "FFFFFF");
      bk.style.webkitTextStroke = `0.14em ${accent}`;
      div.append(bk);
    }
    div.style.display = "none";
    box.append(div);
    return { div, spans, l };
  });
  // wie im Video: mit Hintergrundgesang rückt die obere Zeile etwas nach oben
  const fs = parseFloat(getComputedStyle(box).getPropertyValue("--pv-size")) || 30;
  const lift = S.words.some(w => w.backing) ? (fs * 0.55 * 1.35) / Math.max(100, box.clientHeight || 220) : 0;
  box.dataset.y = JSON.stringify([pos.y1 + lift, pos.y2]);
  const dots = document.createElement("div"); dots.className = "pv-dots"; dots.id = "pv-dots";
  dots.style.color = "#" + (c.FX1 || "9B62FF"); dots.style.display = "none";
  box.append(dots);
}
function drawPreview(t) {
  if (!PV.length) return;
  const T = S.style.timing, c = S.style.colors, ys = JSON.parse($("preview-inner").dataset.y);
  const main = "#" + (c.text_main || "FFFFFF"), fill = "#" + (c.coloring || "FF2828");
  const L = S._sched || (S._sched = scheduleLines());
  let dotsShown = false;
  L.forEach((x, li) => {
    const pv = PV[li];
    const vis = t >= x.appear && t < x.vanish;
    if (x.countdown && t >= x.start - T.countdown_dots && t < x.start) {
      const n = Math.min(T.countdown_dots, Math.ceil(x.start - t));
      const d = $("pv-dots"); d.textContent = "●".repeat(n); d.style.display = "";
      d.style.bottom = `calc(${ys[x.slot] * 100}% + 26px)`; d.style.left = "50%"; d.style.transform = "translateX(-50%)";
      dotsShown = true;
    }
    if (!vis) { if (pv.div.style.display !== "none") pv.div.style.display = "none"; return; }
    pv.div.style.display = "";
    pv.div.style.bottom = ys[x.slot] * 100 + "%";
    pv.div.style.opacity = clamp(Math.min((t - x.appear) / T.fade, (x.vanish - t) / T.fade), 0, 1);
    pv.spans.forEach((sp, k) => {
      const w = S.words[pv.l.a + k];
      const p = clamp((t - w.start) / Math.max(0.01, w.end - w.start), 0, 1) * 100;
      sp.style.backgroundImage = `linear-gradient(90deg, ${fill} ${p}%, ${main} ${p}%)`;
    });
  });
  if (!dotsShown) $("pv-dots").style.display = "none";
}

// --------------------------------------------------------------------------
// Zeitleiste (Canvas): Lineal, Wörter, Wellenform der Gesangsspur
// --------------------------------------------------------------------------
const cv = $("timeline"), g = cv.getContext("2d");
const TL = { W: 0, H: 0, dpr: 1, rulerH: 18, wordY: 22, wordH: 34 };
TL.waveY = TL.wordY + TL.wordH + 8;

function resizeCanvas() {
  TL.dpr = window.devicePixelRatio || 1;
  TL.W = cv.clientWidth; TL.H = cv.clientHeight;
  cv.width = Math.round(TL.W * TL.dpr); cv.height = Math.round(TL.H * TL.dpr);
}
window.addEventListener("resize", resizeCanvas);
const t2x = t => (t - S.view.t0) * S.view.pps;
const x2t = x => S.view.t0 + x / S.view.pps;
const viewSpan = () => TL.W / S.view.pps;

function setView(t0) {
  S.view.t0 = clamp(t0, 0, Math.max(0, S.duration - viewSpan()));
  const max = Math.max(0.001, S.duration - viewSpan());
  $("scroll").value = (S.view.t0 / max) * 1000;
}
function revealTime(a, b) {
  const span = viewSpan();
  if (a < S.view.t0 || b > S.view.t0 + span) setView(a - span * 0.3);
}
function setZoom(pps, anchorX = TL.W / 2) {
  const t = x2t(anchorX);
  S.view.pps = clamp(pps, 20, 600);
  $("zoom").value = S.view.pps;
  setView(t - anchorX / S.view.pps);
}

function drawTimeline(now) {
  const { W, H, dpr } = TL;
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, W, H);
  const ink = css("--ink"), muted = css("--muted"), line = css("--line");
  // Lineal
  const steps = [0.1, 0.2, 0.5, 1, 2, 5, 10, 30];
  const step = steps.find(s => s * S.view.pps >= 60) || 30;
  g.fillStyle = muted; g.strokeStyle = line; g.font = "11px system-ui"; g.textBaseline = "top";
  for (let t = Math.floor(S.view.t0 / step) * step; t < S.view.t0 + viewSpan(); t += step) {
    const x = t2x(t);
    g.beginPath(); g.moveTo(x, 0); g.lineTo(x, H); g.stroke();
    g.fillText(fmtTime(t, step < 1), x + 3, 3);
  }
  // Wellenform
  const L = S.levels;
  if (L) {
    const top = TL.waveY, h = H - top - 4, floor = L.ref - 50;
    for (let x = 0; x < W; x++) {
      const f0 = Math.floor(x2t(x) / L.frame), f1 = Math.max(f0 + 1, Math.floor(x2t(x + 1) / L.frame));
      let m = -999;
      for (let f = f0; f < f1 && f < L.db.length; f++) if (f >= 0 && L.db[f] > m) m = L.db[f];
      if (m === -999) continue;
      const v = clamp((m - floor) / 50, 0, 1) * h;
      g.fillStyle = m < L.ref - 25 ? css("--wave-quiet") : inRange(x2t(x + 0.5)) ? RANGE_EDGE : css("--wave");
      g.fillRect(x, top + (h - v) / 2, 1, Math.max(1, v));
    }
    // Gesangs-Pakete: anklickbar (blau = rein instrumental)
    for (const p of S.packets) {
      const x0 = t2x(p.a), x1 = t2x(p.b);
      if (x1 < 0 || x0 > W || x1 - x0 < 3) continue;
      const hov = p === S.hoverPacket;
      if (!hov && packetCovered(p)) continue;
      g.strokeStyle = hov ? RANGE_EDGE : line; g.lineWidth = hov ? 2 : 1;
      if (hov) { g.fillStyle = RANGE_FILL; g.fillRect(x0, top, x1 - x0, h); }
      g.strokeRect(x0 + .5, top + .5, x1 - x0 - 1, h - 1);
    }
  }
  // Bereiche „rein instrumental“
  g.font = "11px system-ui"; g.textBaseline = "top";
  for (const r of S.ranges) {
    const x0 = t2x(r.a), x1 = t2x(r.b);
    if (x1 < 0 || x0 > W) continue;
    g.fillStyle = RANGE_FILL; g.fillRect(x0, TL.rulerH, x1 - x0, H - TL.rulerH);
    g.strokeStyle = RANGE_EDGE; g.lineWidth = 2;
    g.beginPath(); g.moveTo(x0, TL.rulerH); g.lineTo(x0, H); g.moveTo(x1, TL.rulerH); g.lineTo(x1, H); g.stroke();
    g.fillStyle = RANGE_EDGE;
    if (x1 - x0 > 110) g.fillText("♪ rein instrumental", x0 + 6, TL.waveY + 3);
    if (x1 - x0 > 22) g.fillText("✕", x1 - 15, TL.waveY + 3);
  }
  // Wörter
  const colA = css("--word-a"), colB = css("--word-b"), sel = css("--sel"), warn = css("--warn");
  g.textBaseline = "middle"; g.font = "12px system-ui";
  S.words.forEach((w, i) => {
    const x0 = t2x(w.start), x1 = t2x(w.end);
    if (x1 < -50 || x0 > W + 50) return;
    const li = S.lineOf[i];
    const first = S.lines[li].a === i;
    if (first) {             // Zeilen-/Strophenanfang markieren
      const stanzaStart = li === 0 || S.lines[li - 1].stanza !== S.lines[li].stanza;
      g.strokeStyle = stanzaStart ? ink : muted; g.lineWidth = stanzaStart ? 2 : 1;
      g.setLineDash(stanzaStart ? [] : [3, 3]);
      g.beginPath(); g.moveTo(x0, TL.rulerH); g.lineTo(x0, H); g.stroke(); g.setLineDash([]);
    }
    g.fillStyle = li % 2 ? colB : colA;
    g.fillRect(x0, TL.wordY, Math.max(1, x1 - x0), TL.wordH);
    if (S.warn.has(i)) { g.fillStyle = warn; g.fillRect(x0, TL.wordY, Math.max(2, x1 - x0), 4); }
    if (i === S.sel) { g.strokeStyle = sel; g.lineWidth = 2; g.strokeRect(x0 + 1, TL.wordY + 1, Math.max(1, x1 - x0 - 2), TL.wordH - 2); }
    else { g.strokeStyle = line; g.lineWidth = 1; g.strokeRect(x0 + .5, TL.wordY + .5, Math.max(1, x1 - x0 - 1), TL.wordH - 1); }
    if (x1 - x0 > 14) {
      g.save(); g.beginPath(); g.rect(x0 + 3, TL.wordY, x1 - x0 - 6, TL.wordH); g.clip();
      g.fillStyle = ink; g.fillText(w.text, x0 + 4, TL.wordY + TL.wordH / 2 + 1);
      g.restore();
    }
  });
  // Abspielposition
  const px = t2x(now);
  g.strokeStyle = css("--accent"); g.lineWidth = 2;
  g.beginPath(); g.moveTo(px, 0); g.lineTo(px, H); g.stroke();
}

function hit(x, y) {
  if (y < TL.wordY || y > TL.wordY + TL.wordH) return null;
  let best = null;
  S.words.forEach((w, i) => {
    const x0 = t2x(w.start), x1 = t2x(w.end);
    if (x < x0 - 5 || x > x1 + 5) return;
    const narrow = x1 - x0 < 16, edge = narrow ? 3 : 6;
    let mode = null;
    if (Math.abs(x - x0) <= edge) mode = "start";
    else if (Math.abs(x - x1) <= edge) mode = "end";
    else if (x >= x0 && x <= x1) mode = "move";
    if (mode && (!best || (mode !== "move" && best.mode === "move"))) best = { i, mode };
  });
  return best;
}

const RANGE_FILL = "rgba(70, 150, 255, 0.16)", RANGE_EDGE = "rgb(70, 150, 255)";
function hitRange(x, y) {
  if (y < TL.waveY) return null;            // Bereiche greift man in der Wellenform
  for (const r of S.ranges) {
    const x0 = t2x(r.a), x1 = t2x(r.b);
    if (x1 - x0 > 22 && x >= x1 - 18 && x <= x1 - 2 && y <= TL.waveY + 18) return { r, mode: "del" };
    if (Math.abs(x - x0) <= 6) return { r, mode: "ra" };
    if (Math.abs(x - x1) <= 6) return { r, mode: "rb" };
  }
  return null;
}
function inRange(t) { return S.ranges.some(r => t >= r.a && t < r.b); }

/* Gesangs-Pakete: zusammenhängender Gesang in der Gesangsspur (wie bei der
   Ausrichtung: höchstens 25 dB unter dem lauten Gesang), kurze Lücken < 0,25 s
   zählen mit. Ein Klick macht ein Paket „rein instrumental“ (oder wieder nicht). */
const PACKET_DB = 25, PACKET_GAP = 0.25, PACKET_MIN = 0.1, PACKET_PAD = 0.05;
function computePackets() {
  const L = S.levels; S.packets = [];
  if (!L) return;
  let a = null, last = null;
  const flush = () => { if (a !== null && last - a >= PACKET_MIN) S.packets.push({ a, b: last }); };
  for (let f = 0; f < L.db.length; f++) {
    if (L.db[f] < L.ref - PACKET_DB) continue;
    const t = f * L.frame;
    if (a === null || t - last > PACKET_GAP) { flush(); a = t; }
    last = t + L.frame;
  }
  flush();
}
function packetAt(t) { return S.packets.find(p => t >= p.a && t <= p.b) || null; }
function packetCovered(p) { return S.ranges.some(r => r.a <= p.a + 1e-6 && r.b >= p.b - 1e-6); }
function packetBounds(p) {                    // mit kleinem Rand, aber nie ins Nachbarpaket
  const k = S.packets.indexOf(p), prev = S.packets[k - 1], next = S.packets[k + 1];
  return [Math.max(p.a - PACKET_PAD, prev ? (prev.b + p.a) / 2 : 0),
          Math.min(p.b + PACKET_PAD, next ? (p.b + next.a) / 2 : S.duration)];
}
function togglePacket(p) {
  pushHistory();
  const [lo, hi] = packetBounds(p);
  if (packetCovered(p)) {                     // aus den Bereichen herausschneiden
    const out = [];
    for (const r of S.ranges) {
      if (r.b <= lo || r.a >= hi) { out.push(r); continue; }
      if (lo - r.a >= 0.1) out.push({ a: r.a, b: lo });
      if (r.b - hi >= 0.1) out.push({ a: hi, b: r.b });
    }
    S.ranges = out;
  } else {
    S.ranges.push({ a: lo, b: hi });
  }
  tidyRanges();
  changed();
}
function tidyRanges() {
  S.ranges.sort((p, q) => p.a - q.a);
  const out = [];
  for (const r of S.ranges) {
    r.a = clamp(Math.min(r.a, r.b), 0, S.duration); r.b = clamp(Math.max(r.a, r.b), 0, S.duration);
    if (r.b - r.a < 0.1) continue;
    const last = out[out.length - 1];
    if (last && r.a <= last.b) last.b = Math.max(last.b, r.b); else out.push(r);
  }
  S.ranges = out;
}
function setInstMode(on) {
  S.instMode = on;
  $("btn-inst").classList.toggle("active", on);
  $("btn-inst").textContent = on ? "Bereich ziehen … (Esc)" : "＋ Instrumental";
}

function canvasXY(e) { const r = cv.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; }
cv.addEventListener("pointerdown", e => {
  const [x, y] = canvasXY(e);
  const h = hit(x, y), rh = hitRange(x, y);
  cv.setPointerCapture(e.pointerId);
  if (rh && rh.mode === "del") {
    pushHistory(); S.ranges = S.ranges.filter(r => r !== rh.r); changed();
    S.drag = null;
  } else if (rh) {
    S.drag = { mode: rh.mode, r: rh.r, x0: x, snap: snapshot(), moved: false };
  } else if (S.instMode) {
    const r = { a: x2t(x), b: x2t(x) };
    S.drag = { mode: "rb", r, x0: x, snap: snapshot(), moved: false, isNew: true };
    S.ranges.push(r);
  } else if (!h && y >= TL.waveY && packetAt(x2t(x))) {
    S.drag = { mode: "packet", p: packetAt(x2t(x)), x0: x, moved: false };
  } else if (h) {
    select(h.i, false);
    const l = S.lines[S.lineOf[h.i]];
    S.drag = { ...h, x0: x, snap: snapshot(), line: e.shiftKey && h.mode === "move" ? l : null, moved: false };
  } else {
    S.drag = { mode: "seek" };
    Player.seek(x2t(x));
  }
});
cv.addEventListener("pointermove", e => {
  const [x, y] = canvasXY(e);
  const d = S.drag;
  if (!d) {
    const h = hit(x, y), rh = hitRange(x, y);
    const pk = !rh && !h && !S.instMode && y >= TL.waveY ? packetAt(x2t(x)) : null;
    S.hoverPacket = pk;
    cv.title = pk ? (packetCovered(pk) ? "Klick: wieder als Gesang werten" : "Klick: als rein instrumental markieren") : "";
    cv.style.cursor = rh ? (rh.mode === "del" ? "pointer" : "ew-resize") : pk ? "pointer"
      : S.instMode ? "copy" : !h ? "crosshair" : h.mode === "move" ? "grab" : "ew-resize";
    return;
  }
  if (d.mode === "packet") {                  // gezogen statt geklickt: springen
    if (Math.abs(x - d.x0) < 4) return;
    S.drag = { mode: "seek" }; S.hoverPacket = null;
    Player.seek(x2t(x));
    return;
  }
  if (d.mode === "seek") { Player.seek(x2t(x)); return; }
  if (d.mode === "ra" || d.mode === "rb") {
    if (Math.abs(x - d.x0) < 2 && !d.moved) return;
    d.moved = true;
    d.r[d.mode === "ra" ? "a" : "b"] = clamp(x2t(x), 0, S.duration);
    return;
  }
  const dt = (x - d.x0) / S.view.pps;
  if (Math.abs(x - d.x0) < 2 && !d.moved) return;
  d.moved = true;
  restore(d.snap);
  const w = S.words[d.i];
  if (d.mode === "start") { setStart(d.i, w.start + dt); fixOrder(d.i, d.i); }
  else if (d.mode === "end") { setEnd(d.i, w.end + dt); fixOrder(d.i, d.i); }
  else if (d.line) { shiftRange(d.line.a, d.line.b, dt); fixOrder(d.line.a, d.line.b); }
  else { shiftRange(d.i, d.i, dt); fixOrder(d.i, d.i); }
  S._sched = null;
  updateInspector();
});
cv.addEventListener("pointerleave", () => { if (!S.drag) S.hoverPacket = null; });
cv.addEventListener("pointerup", () => {
  const d = S.drag; S.drag = null;
  if (d && d.mode === "packet") { togglePacket(d.p); return; }
  if (d && (d.mode === "ra" || d.mode === "rb")) {
    if (!d.moved) { if (d.isNew) S.ranges.pop(); else Player.seek(d.mode === "ra" ? d.r.a : d.r.b); return; }
    S.hist.push(d.snap); S.fut = [];
    tidyRanges();
    if (d.isNew) setInstMode(false);
    changed();
    return;
  }
  if (d && d.moved) {
    S.hist.push(d.snap); S.fut = [];
    if (S.hist.length > 300) S.hist.shift();
    changed();
  }
});
cv.addEventListener("wheel", e => {
  e.preventDefault();
  if (e.ctrlKey || e.metaKey) {
    const [x] = canvasXY(e);
    setZoom(S.view.pps * Math.exp(-e.deltaY * 0.01), x);
  } else {
    const d = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY;
    setView(S.view.t0 + d / S.view.pps);
  }
}, { passive: false });
$("scroll").addEventListener("input", e => {
  setView((e.target.value / 1000) * Math.max(0, S.duration - viewSpan()));
});
$("zoom").addEventListener("input", e => setZoom(+e.target.value));

// --------------------------------------------------------------------------
// Antipp-Modus: beim Abspielen bei jedem Wortanfang die Leertaste drücken
// --------------------------------------------------------------------------
function startTap() {
  S.tap = true; S.tapPrev = -1;
  $("btn-tap").classList.add("active");
  $("btn-tap").textContent = "Antippen aktiv (Esc)";
  Player.play(Math.max(0, S.words[S.sel].start - 2));
}
function stopTap() {
  S.tap = false;
  $("btn-tap").classList.remove("active");
  $("btn-tap").textContent = "Antippen";
  Player.pause();
}
function tapNow() {
  const t = Player.now(), i = S.sel, w = S.words[i];
  pushHistory();
  const dur = Math.max(0.1, w.end - w.start);
  if (S.tapPrev === i - 1 && i > 0 && !S.words[i - 1].line_end) S.words[i - 1].end = Math.max(S.words[i - 1].start + MIN, t);
  w.start = t;
  w.end = Math.min(S.duration, t + dur);
  fixOrder(i, i);
  S.tapPrev = i;
  S._sched = null;
  changed();
  if (i + 1 < S.words.length) select(i + 1, false);
  else stopTap();
}

// --------------------------------------------------------------------------
// Tastatur
// --------------------------------------------------------------------------
function playWord() { Player.play(Math.max(0, S.words[S.sel].start - 1)); }
function playLine() {
  const l = S.lines[S.lineOf[S.sel]];
  Player.play(Math.max(0, lineStart(l) - 0.4), lineEnd(l) + 0.4);
}
document.addEventListener("keydown", e => {
  const typing = ["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement.tagName)
    && document.activeElement.type !== "range";
  if (typing) { if (e.key === "Escape") document.activeElement.blur(); return; }
  const mod = e.ctrlKey || e.metaKey, step = e.shiftKey ? FINE : STEP, i = S.sel;
  const k = e.key.toLowerCase();
  if (mod && k === "z") { e.preventDefault(); e.shiftKey ? redo() : undo(); return; }
  if (mod && k === "y") { e.preventDefault(); redo(); return; }
  if (mod) return;
  // vor der Ausrichtung gibt es keine Wörter: nur Abspielen, Zoom, Bereiche
  if (S.pending && !([" ", "Escape", "+", "=", "-"].includes(e.key) || k === "i")) return;
  let handled = true;
  switch (e.key) {
    case " ": S.tap ? tapNow() : Player.toggle(); break;
    case "Escape": if (S.instMode) setInstMode(false); else if (S.tap) stopTap(); else Player.pause(); break;
    case "Enter": playWord(); break;
    case "Delete": case "Backspace": e.shiftKey ? deleteLine() : deleteWord(); break;
    case "ArrowLeft":
      if (e.altKey) edit(() => shiftRange(i, i, -step), i);
      else { select(i - 1); if (!Player.playing) Player.seek(S.words[S.sel].start); }
      break;
    case "ArrowRight":
      if (e.altKey) edit(() => shiftRange(i, i, step), i);
      else { select(i + 1); if (!Player.playing) Player.seek(S.words[S.sel].start); }
      break;
    case "+": case "=": setZoom(S.view.pps * 1.25); break;
    case "-": setZoom(S.view.pps / 1.25); break;
    default:
      switch (k) {
        case "a": edit(() => setStart(i, S.words[i].start - step), i); break;
        case "s": edit(() => setStart(i, S.words[i].start + step), i); break;
        case "d": edit(() => setEnd(i, S.words[i].end - step), i); break;
        case "f": edit(() => setEnd(i, S.words[i].end + step), i); break;
        case "l": playLine(); break;
        case "t": S.tap ? stopTap() : startTap(); break;
        case "n": nextWarning(); break;
        case "i": setInstMode(!S.instMode); break;
        case "w": addWord(); break;
        case "z": addLine(); break;
        case "u": toggleBreak(); break;
        default: handled = false;
      }
  }
  if (handled) { e.preventDefault(); S._sched = null; }
});

// --------------------------------------------------------------------------
// Bedienelemente
// --------------------------------------------------------------------------
$("btn-play").onclick = () => Player.toggle();
$("btn-play-word").onclick = playWord;
$("btn-play-line").onclick = playLine;
$("btn-tap").onclick = () => (S.tap ? stopTap() : startTap());
$("btn-next-warn").onclick = nextWarning;
$("btn-inst").onclick = () => setInstMode(!S.instMode);
$("btn-undo").onclick = undo;
$("btn-redo").onclick = redo;
$("mix").onchange = e => { Player.mode = e.target.value; Player.setMix(e.target.value); };
$("rate").onchange = e => Player.setRate(+e.target.value);
$("w-start").onchange = e => { const v = parseFloat(e.target.value); if (!isNaN(v)) edit(() => setStart(S.sel, v), S.sel); };
$("w-end").onchange = e => { const v = parseFloat(e.target.value); if (!isNaN(v)) edit(() => setEnd(S.sel, v), S.sel); };
$("w-text").onchange = e => { setWordText(S.sel, e.target.value); e.target.value = S.words[S.sel].text; };
$("btn-del-word").onclick = deleteWord;
$("btn-del-line").onclick = deleteLine;
$("btn-add-word").onclick = addWord;
$("btn-add-line").onclick = addLine;
$("btn-break").onclick = toggleBreak;
$("btn-stanza").onclick = toggleStanza;
$("btn-backing").onclick = () => editBacking(S.lineOf[S.sel]);

// Rendern
$("btn-render").onclick = async () => {
  const btn = $("btn-render");
  btn.disabled = true;
  $("render-box").hidden = false; $("render-dl").hidden = true;
  $("render-msg").textContent = "Speichere …";
  try {
    await flushSave();
    let job = await fetch(api("/render"), { method: "POST" }).then(json);
    while (job.status === "running") {
      $("render-bar").style.width = (job.progress * 100).toFixed(0) + "%";
      $("render-msg").textContent = job.message;
      await new Promise(r => setTimeout(r, 1000));
      job = await fetch(`/api/jobs/${job.id}`).then(json);
    }
    if (job.status === "error") throw new Error(job.error);
    $("render-bar").style.width = "100%";
    $("render-msg").textContent = "Video fertig.";
    showDownload();
  } catch (e) {
    $("render-msg").textContent = "Fehler: " + e.message;
  } finally {
    btn.disabled = false;
  }
};
function showDownload() {
  $("render-box").hidden = false;
  const a = $("render-dl");
  a.href = api("/video") + "?t=" + Date.now(); a.download = fileName() + ".mp4"; a.hidden = false;
}

// --------------------------------------------------------------------------
// Vor der Ausrichtung: Bereiche markieren, dann „Lyrics ausrichten“
// --------------------------------------------------------------------------
function setupPending(proj) {
  document.body.classList.add("pending");
  $("align-box").hidden = false;
  const box = $("lyrics");
  box.classList.add("plain");
  box.textContent = proj.lyrics;
  Player.pos = S.lastPos = Math.max(0, (S.packets[0]?.a ?? 1) - 1);
  setStatus(S.ranges.length ? "Gespeichert" : "", "muted");
  if (proj.align_job) followAlign({ id: proj.align_job, status: "running", progress: 0, message: "Ausrichtung läuft …" });
}
$("btn-align").onclick = async () => {
  $("btn-align").disabled = true;
  try {
    await flushSave();                        // markierte Bereiche zuerst speichern
    const job = await fetch(api("/align"), {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
    }).then(json);
    followAlign(job);
  } catch (e) {
    $("align-progress").hidden = false;
    $("align-msg").textContent = "Fehler: " + e.message;
    $("btn-align").disabled = false;
  }
};
// Neu ausrichten (Song ist schon ausgerichtet)
function showRealign() {
  $("align-box").hidden = false;
  $("btn-align").hidden = true;
  $("btn-realign").disabled = true;
  $("align-title").textContent = "Lyrics werden neu ausgerichtet";
  $("align-text").textContent = "Die Ausrichtung läuft im Hintergrund (Bereiche „rein instrumental“ werden " +
    "ignoriert). Danach lädt der Editor die neuen Wortzeiten – Änderungen bis dahin werden nicht gespeichert.";
}
$("btn-realign").onclick = async () => {
  if (!confirm("Lyrics neu ausrichten?\n\nAlle Wortzeiten werden neu bestimmt, Handkorrekturen gehen verloren. " +
               "Die bisherige Fassung wird als project.vor-neuausrichtung.json im Song-Ordner gesichert.\n\n" +
               "Bereiche „rein instrumental“ werden dabei ignoriert.")) return;
  try {
    await flushSave();
    const job = await fetch(api("/align"), {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
    }).then(json);
    showRealign();
    followAlign(job);
  } catch (e) { alert("Neu ausrichten nicht möglich: " + e.message); }
};

async function followAlign(job) {
  $("btn-align").disabled = true;
  $("align-progress").hidden = false;
  S.aligning = true;
  try {
    while (job.status === "waiting" || job.status === "running") {
      $("align-bar").style.width = (job.progress * 100).toFixed(0) + "%";
      $("align-msg").textContent = job.status === "waiting"
        ? "Wartet, bis eine andere Vorbereitung fertig ist …"
        : (job.message || "Ausrichtung läuft …") + (job.detail ? " – " + job.detail : "");
      await new Promise(r => setTimeout(r, 1000));
      job = await fetch(`/api/jobs/${job.id}`).then(json);
    }
    if (job.status === "error") throw new Error(job.error);
    $("align-bar").style.width = "100%";
    $("align-msg").textContent = `Fertig – ${job.words} Wörter ausgerichtet. Lade den Editor …`;
    S.dirty = false; clearTimeout(S.saveTimer);
    setTimeout(() => location.reload(), 600);
  } catch (e) {
    S.aligning = false;
    $("align-msg").textContent = "Fehler bei der Ausrichtung: " + e.message;
    $("btn-align").disabled = false;
    $("btn-realign").disabled = false;
    if (S.dirty) save();
  }
}

// --------------------------------------------------------------------------
// Titel / Interpret
// --------------------------------------------------------------------------
function fileName() {
  const m = S.meta || {};
  return ((m.artist ? m.artist + " - " : "") + (m.title || NAME)).replace(/[\\/:*?"<>|]+/g, "").trim() || NAME;
}

function showMeta() {
  $("title").textContent = S.meta.title || NAME;
  $("artist").textContent = S.meta.artist ? "– " + S.meta.artist : "(Interpret fehlt)";
  document.title = `${S.meta.title || NAME} – Editor`;
  if (!$("render-dl").hidden) $("render-dl").download = fileName() + ".mp4";
}

const metaFields = ["title", "artist", "album", "year"];
$("btn-meta").onclick = () => {
  for (const k of metaFields) $("m-" + k).value = S.meta[k] || "";
  $("m-msg").textContent = "";
  $("m-suggest").hidden = !S.hasSource;
  $("meta-dlg").showModal();
};
$("m-cancel").onclick = () => $("meta-dlg").close();
$("m-suggest").onclick = async () => {
  $("m-msg").textContent = "Lese Angaben aus der Quelle …";
  try {
    const info = await fetch(api("/suggest-meta")).then(json);
    for (const k of metaFields) if (info[k]) $("m-" + k).value = info[k];
    $("m-msg").textContent = info.source_title ? `Vorschlag aus „${info.source_title}“` : "Übernommen";
  } catch (e) { $("m-msg").textContent = "Keine Angaben gefunden: " + e.message; }
};
$("meta-form").onsubmit = async e => {
  e.preventDefault();
  const body = Object.fromEntries(metaFields.map(k => [k, $("m-" + k).value]));
  try {
    S.meta = await fetch(api("/meta"), {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }).then(json);
    showMeta();
    $("meta-dlg").close();
  } catch (ex) { $("m-msg").textContent = "Fehler: " + ex.message; }
};

// --------------------------------------------------------------------------
// Hintergrundbild
// --------------------------------------------------------------------------
function showBackground() {
  const url = S.background ? api("/background") + "?t=" + Date.now() : "";
  const b = Math.min(1, Math.max(0, S.style?.brightness ?? 0.5));
  $("preview-bg").style.backgroundImage = url ? `url("${url}")` : "";
  $("preview-bg").style.filter = `brightness(${b})`;
  $("bg-img").hidden = !url; $("bg-none").hidden = !!url;
  if (url) $("bg-img").src = url;
  $("bg-remove").hidden = !url;
  $("btn-bg").textContent = url ? "Hintergrund: Bild" : "Hintergrund";
}
function bgChanged(msg) {
  showBackground();
  $("bg-msg").textContent = msg + ($("render-box").hidden ? "." : ". Zum Übernehmen das Video neu rendern.");
}
$("btn-bg").onclick = () => { $("bg-msg").textContent = ""; $("bg-dlg").showModal(); };
$("bg-file").onchange = async () => {
  const f = $("bg-file").files[0];
  $("bg-file").value = "";
  if (!f) return;
  $("bg-msg").textContent = "Lade Bild hoch …";
  try {
    const r = await fetch(api("/background/") + encodeURIComponent(f.name), { method: "PUT", body: f }).then(json);
    S.background = r.background;
    bgChanged("Bild gespeichert");
  } catch (ex) { $("bg-msg").textContent = "Fehler: " + ex.message; }
};
$("bg-remove").onclick = async () => {
  try {
    await fetch(api("/background"), { method: "DELETE" }).then(json);
    S.background = null;
    bgChanged("Bild entfernt – es wird wieder das Video der Quelle verwendet");
  } catch (ex) { $("bg-msg").textContent = "Fehler: " + ex.message; }
};

// --------------------------------------------------------------------------
// Hauptschleife
// --------------------------------------------------------------------------
function fmtTime(t, frac = true) {
  const m = Math.floor(t / 60), s = t - m * 60;
  return `${m}:${frac ? s.toFixed(2).padStart(5, "0") : String(Math.floor(s)).padStart(2, "0")}`;
}
function tick() {
  let t = Player.now();
  if (Player.playing && Player.stopAt !== null && t >= Player.stopAt) { Player.pause(); t = Player.now(); }
  if (Player.playing && t >= S.duration) { Player.pause(); Player.pos = 0; }
  if (!S.drag) {                               // Ansicht folgt der Abspielposition
    const span = viewSpan();
    if (Player.playing && (t > S.view.t0 + span * 0.85 || t < S.view.t0)) setView(t - span * 0.15);
    else if (!Player.playing && t !== S.lastPos && (t < S.view.t0 || t > S.view.t0 + span)) setView(t - span * 0.3);
  }
  S.lastPos = t;
  $("time").textContent = fmtTime(t);
  // „nur Musik“ klingt wie im Video: in Bereichen „rein instrumental“ ist die Gesangsspur dabei
  if (Player.mode === "instrumental" && Player.gain.vocals) {
    const want = inRange(t) ? 1 : 0, gv = Player.gain.vocals.gain;
    if (gv.value !== want && Player._want !== want) gv.setTargetAtTime(want, Player.ctx.currentTime, 0.02);
    Player._want = want;
  }
  drawTimeline(t);
  drawPreview(t);
  markCurrentLine(t);
  requestAnimationFrame(tick);
}

load().catch(e => { $("loading").textContent = "Fehler beim Laden: " + e.message; console.error(e); });
