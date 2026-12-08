/* USAID Atlas — front end. Plain JavaScript; map drawing by MapLibre (base map) + deck.gl (WebGL layers). */
"use strict";

// ------------------------------------------------------------------ state
const S = {
  boot: null, docById: new Map(), entById: new Map(), entByName: new Map(),
  selected: [],                 // entity ids (ctrl-click adds; intersection)
  entTab: "PERSON", entFilter: "",
  tl: { end: null, span: "all", playing: null, min: null, max: null, marks: [] },
  showWritten: true, showEvent: true, showRegions: true, showHQ: true,
  visibleArcs: [], winZ: 30, hoverArc: null,
};
const GRADE_RGB = { A_funded: [242, 177, 52], B_done: [60, 198, 176], C_proposed: [160, 140, 255], D_discussed: [127, 151, 184] };
const DAY = 86400000;
const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const api = async (p, body) => {
  const r = await fetch(p, body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {});
  const j = await r.json();
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
};
const fmtDate = iso => { if (!iso) return "undated"; const d = new Date(iso + "T12:00:00"); return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }); };
const toMs = iso => iso ? Date.parse(iso.slice(0, 10) + "T12:00:00") : null;
const gradeChip = (g, words) => `<span class="grade ${esc(g)}">${esc(words || S.boot.grades[g] || g)}</span>`;

// ------------------------------------------------------------------- boot
async function boot() {
  S.boot = await api("/api/bootstrap");
  S.docById = new Map(S.boot.docs.map(d => [d.id, d]));
  S.entById = new Map(S.boot.entities.map(e => [e.id, e]));
  S.entByName = new Map(S.boot.entities.map(e => [e.name.toLowerCase() + "|" + e.type, e]));
  S.eDocs = new Map(Object.entries(S.boot.e_docs).map(([k, v]) => [Number(k), new Set(v)]));
  for (const a of S.boot.arcs) { a.ms = toMs(a.t); a.path = arcPath(a.f, a.to); a.es = new Set(a.e); }
  setupTimelineData();
  renderEntList();
  renderSelection();
  updateMergeBadge(S.boot.pending_merges);
  if (!S.map) initMap(); else draw();
  if (S.boot.pending_merges > 0 && !sessionStorage.getItem("mergesLater")) openMerges();
}

// curved path between two lon/lat points (a gentle arc, drawn as a line so it can be dashed)
function arcPath(a, b) {
  const [x1, y1] = a, [x2, y2] = b, dx = x2 - x1, dy = y2 - y1, len = Math.hypot(dx, dy);
  const k = Math.min(0.25, 6 / Math.max(len, 1)) + 0.12;
  const cx = (x1 + x2) / 2 - dy * k, cy = (y1 + y2) / 2 + dx * k;
  const pts = [];
  for (let i = 0; i <= 28; i++) {
    const t = i / 28, u = 1 - t;
    pts.push([u * u * x1 + 2 * u * t * cx + t * t * x2, Math.max(-84, Math.min(84, u * u * y1 + 2 * u * t * cy + t * t * y2))]);
  }
  return pts;
}

// ------------------------------------------------------------------- map
function initMap() {
  S.map = new maplibregl.Map({
    container: "map",
    style: "https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json",
    center: [10, 25], zoom: 1.6, attributionControl: { compact: true }, renderWorldCopies: false,
  });
  S.map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
  S.overlay = new deck.MapboxOverlay({ interleaved: false, layers: [], getCursor: ({ isHovering }) => isHovering ? "pointer" : "grab" });
  S.map.addControl(S.overlay);
  S.map.on("moveend", updateInView);
  S.map.on("load", () => { draw(); });
}

function lit(a) {
  // an arc is lit when every selected entity is on it, or (for people) its document is one of theirs
  for (const id of S.selected) {
    if (a.es.has(id)) continue;
    const ds = S.eDocs.get(id);
    if (ds && ds.has(a.d) && S.entById.get(id)?.type === "PERSON") continue;
    return false;
  }
  return true;
}

function timeOK(a) {
  const isEvent = a.tk.startsWith("event");
  if (isEvent && !S.showEvent) return false;
  if (!isEvent && !S.showWritten) return false;
  if (S.tl.span === "all") return true;
  if (a.ms == null) return false;
  return a.ms <= S.tl.end && a.ms > S.tl.end - S.tl.span * DAY;
}

function draw() {
  if (!S.overlay) return;
  const sel = S.selected.length > 0;
  const arcs = S.boot.arcs.filter(timeOK);
  const shown = [];
  for (const a of arcs) { a.lit = !sel || lit(a); if (a.lit || !sel) shown.push(a); }
  const dim = sel ? arcs.filter(a => !a.lit) : [];
  S.visibleArcs = sel ? shown : arcs;

  // pins: destinations counted from visible lit arcs; HQ origins
  const pins = new Map();
  const bump = (key, ll, name, kind, a) => {
    let p = pins.get(key);
    if (!p) pins.set(key, p = { ll, name, kind, n: 0, docs: new Set() });
    p.n++; p.docs.add(a.d);
  };
  for (const a of S.visibleArcs) {
    const ent = S.entByName.get(a.tn.toLowerCase() + "|PLACE");
    const kind = ent?.pk || "country";
    if (kind === "region" && !S.showRegions) continue;
    bump("d:" + a.tn, a.to, a.tn, kind, a);
    if (S.showHQ) bump("o:" + a.fn, a.f, a.fn, "hq", a);
  }
  const pinArr = [...pins.values()];
  const solid = S.visibleArcs.filter(a => (a.g === "A_funded" || a.g === "B_done") && (S.showRegions || kindOf(a) !== "region"));
  const dashed = S.visibleArcs.filter(a => !(a.g === "A_funded" || a.g === "B_done") && (S.showRegions || kindOf(a) !== "region"));
  const alpha = sel ? 210 : 120;
  const width = a => (S.hoverArc === a ? 4 : 1.6);

  const layers = [
    new deck.PathLayer({
      id: "dim", data: dim, getPath: a => a.path, getColor: [120, 130, 145, 18], widthUnits: "pixels", getWidth: 1,
    }),
    new deck.PathLayer({
      id: "solid", data: solid, getPath: a => a.path, getColor: a => [...GRADE_RGB[a.g], alpha],
      widthUnits: "pixels", getWidth: width, pickable: true, autoHighlight: true, highlightColor: [255, 255, 255, 230],
      updateTriggers: { getWidth: S.hoverArc, getColor: alpha },
    }),
    new deck.PathLayer({
      id: "dashed", data: dashed, getPath: a => a.path, getColor: a => [...GRADE_RGB[a.g], alpha],
      widthUnits: "pixels", getWidth: width, pickable: true, autoHighlight: true, highlightColor: [255, 255, 255, 230],
      getDashArray: [5, 4], dashJustified: true, extensions: [new deck.PathStyleExtension({ dash: true })],
      updateTriggers: { getWidth: S.hoverArc, getColor: alpha },
    }),
    new deck.ScatterplotLayer({
      id: "pins", data: pinArr, getPosition: p => p.ll, pickable: true, stroked: true, radiusUnits: "pixels",
      getRadius: p => p.kind === "region" ? Math.min(34, 10 + Math.sqrt(p.n) * 2) : p.kind === "hq" ? Math.min(14, 5 + Math.sqrt(p.n) * 0.35) : Math.min(16, 3 + Math.sqrt(p.n) * 1.4),
      getFillColor: p => p.kind === "hq" ? [233, 176, 74, 230] : p.kind === "region" ? [0, 0, 0, 0] : [230, 236, 245, 230],
      getLineColor: p => p.kind === "region" ? [200, 210, 225, 140] : [14, 17, 22, 255],
      lineWidthUnits: "pixels", getLineWidth: p => p.kind === "region" ? 1.5 : 1,
    }),
    new deck.TextLayer({
      id: "labels", data: pinArr.filter(p => p.n >= (sel ? 1 : 6) || p.kind === "hq"),
      getPosition: p => p.ll, getText: p => p.kind === "hq" ? p.name.split(",")[0] : p.name,
      getSize: 11, getColor: p => p.kind === "hq" ? [233, 176, 74, 255] : [215, 222, 232, 230],
      getPixelOffset: [0, -12], fontFamily: "Segoe UI, sans-serif", outlineWidth: 2, outlineColor: [14, 17, 22, 255],
      fontSettings: { sdf: true }, characterSet: "auto",
    }),
  ];
  S.overlay.setProps({ layers, onHover: onMapHover, onClick: onMapClick });
  $("#tlCount").textContent = `${S.visibleArcs.length.toLocaleString()} lines · ${new Set(S.visibleArcs.map(a => a.d)).size} documents`;
  updateInView();
  drawTimeline();
}
const kindOf = a => S.entByName.get(a.tn.toLowerCase() + "|PLACE")?.pk || "country";

function onMapHover(info) {
  const tip = $("#tip");
  if (!info.object) { tip.style.display = "none"; return; }
  const o = info.object;
  let h;
  if (o.path) {
    const d = S.docById.get(o.d);
    h = `<b>${esc(o.fn)} → ${esc(o.tn)}</b><br>${gradeChip(o.g)} ${esc(fmtDate(o.t))} <span class="sub">(${o.tk === "event-exact" ? "event date" : o.tk === "event-approx" ? "approximate event date" : "document date"})</span>
         <div class="lbl">document</div>${esc(d?.title)}<div class="sub">${esc(d?.about)}</div><div class="sub">click to open</div>`;
  } else {
    h = `<b>${esc(o.name)}</b> <span class="sub">${o.kind}</span><br>${o.n} lines · ${o.docs.size} documents<div class="sub">click to select</div>`;
  }
  tip.innerHTML = h;
  tip.style.display = "block";
  const x = info.x + $("#map").getBoundingClientRect().left, y = info.y + $("#map").getBoundingClientRect().top;
  tip.style.left = Math.min(x + 14, innerWidth - 400) + "px";
  tip.style.top = (y + 14) + "px";
}

function onMapClick(info, ev) {
  const o = info.object;
  if (!o) return;
  if (o.path) {
    const row = o.u;
    openDoc(o.d, { fromXY: [info.x, info.y], focusRow: row });
  } else {
    const typ = o.kind === "hq" ? null : "PLACE";
    let ent = typ ? S.entByName.get(o.name.toLowerCase() + "|PLACE") : S.boot.entities.find(e => e.type === "ORG" && e.ll && Math.abs(e.ll[0] - o.ll[0]) < .01 && Math.abs(e.ll[1] - o.ll[1]) < .01);
    if (ent) select(ent.id, ev?.srcEvent?.ctrlKey || ev?.srcEvent?.metaKey);
  }
}

// ------------------------------------------- documents in view (thumbnails)
function updateInView() {
  const box = $("#inView");
  if (!S.map || !S.visibleArcs) return;
  const b = S.map.getBounds();
  const inB = ll => b.contains(ll);
  const docs = new Set();
  for (const a of S.visibleArcs) if (inB(a.to) || (S.showHQ && inB(a.f) && S.map.getZoom() > 3)) docs.add(a.d);
  if (docs.size === 0) { box.innerHTML = ""; return; }
  const limit = S.map.getZoom() >= 5 ? 60 : 16;
  if (docs.size > limit) {
    box.innerHTML = `<div class="msg">${docs.size} documents in view — zoom in, narrow the time, or select a name to see them as cards</div>`;
    return;
  }
  const list = [...docs].map(id => S.docById.get(id)).filter(Boolean).sort((a, b) => (a.date || "").localeCompare(b.date || ""));
  const key = list.map(d => d.id).join(",");
  if (box.dataset.key === key) return;
  box.dataset.key = key;
  box.innerHTML = list.map(d => `<div class="thumb" data-id="${esc(d.id)}">
      ${d.thumb ? `<img src="/${esc(d.thumb)}" loading="lazy" alt="">` : `<img alt="" style="background:#2a313a">`}
      <div class="t">${esc(d.title)}</div><div class="d">${esc(d.type)} · ${esc(fmtDate(d.date))}</div></div>`).join("");
  box.querySelectorAll(".thumb").forEach(el => {
    const d = S.docById.get(el.dataset.id);
    el.addEventListener("mouseenter", e => showDocTip(d, el));
    el.addEventListener("mouseleave", () => $("#tip").style.display = "none");
    el.addEventListener("click", () => { $("#tip").style.display = "none"; openDoc(d.id, { fromEl: el }); });
  });
}

function showDocTip(d, el) {
  const r = el.getBoundingClientRect(), tip = $("#tip");
  tip.innerHTML = `<b>${esc(d.title)}</b><div class="sub">${esc(d.type)} · ${esc(fmtDate(d.date))} · ${d.rows} rows</div>
    <div class="lbl">index description (checked)</div>${esc(d.about)}
    ${d.summary ? `<div class="lbl">summary · written by ${esc(d.sm)}</div>${esc(d.summary)}` : ""}`;
  tip.style.display = "block";
  tip.style.left = Math.min(r.left, innerWidth - 400) + "px";
  tip.style.top = Math.max(10, r.top - tip.offsetHeight - 8) + "px";
}

// ------------------------------------------------------- master list
function renderEntList() {
  const f = S.entFilter.toLowerCase();
  const items = S.boot.entities.filter(e => e.type === S.entTab && (!f || e.name.toLowerCase().includes(f) || e.aliases.some(a => a.toLowerCase().includes(f))));
  const metric = e => S.entTab === "PERSON" ? `${e.msgs} msgs · ${e.docs} docs` : `${e.docs} docs`;
  $("#entList").innerHTML = items.slice(0, 400).map(e => `<div class="ent ${S.selected.includes(e.id) ? "on" : ""}" data-id="${e.id}" title="${esc(e.aliases.length ? "also: " + e.aliases.join(", ") : e.name)}">
      <span class="n">${esc(e.name)}${e.aliases.length ? ` <span class="al">+${e.aliases.length}</span>` : ""}</span><span class="c">${metric(e)}</span></div>`).join("")
    + (items.length > 400 ? `<div class="hint">${items.length - 400} more — type to filter</div>` : "");
  $("#selChips").innerHTML = S.selected.map(id => `<span class="chip" data-id="${id}">${esc(S.entById.get(id)?.name)}</span>`).join("");
}

function select(id, add) {
  if (add) {
    S.selected = S.selected.includes(id) ? S.selected.filter(x => x !== id) : [...S.selected, id];
  } else {
    S.selected = (S.selected.length === 1 && S.selected[0] === id) ? [] : [id];
  }
  renderEntList();
  renderSelection();
  draw();
  if (S.selected.length) {
    fitTo(S.visibleArcs);
    showPanel("sel");
  }
}

function fitTo(arcs) {
  if (!arcs.length || !S.map) return;
  let w = 180, e = -180, s = 85, n = -85;
  for (const a of arcs) for (const p of [a.f, a.to]) { w = Math.min(w, p[0]); e = Math.max(e, p[0]); s = Math.min(s, p[1]); n = Math.max(n, p[1]); }
  if (e - w < 2) { w -= 4; e += 4; s -= 3; n += 3; }
  S.map.fitBounds([[w, s], [e, n]], { padding: { top: 60, bottom: 200, left: 60, right: 60 }, duration: 900, maxZoom: 6 });
}

async function renderSelection() {
  const p = $("#p-sel");
  if (!S.selected.length) {
    p.innerHTML = `<div class="empty">Pick a person, organization, office or place on the left, or click a pin on the map.<br><br>
      ${S.boot.entities.length.toLocaleString()} names · ${S.boot.docs.length} documents · ${S.boot.arcs.length.toLocaleString()} map lines</div>`;
    return;
  }
  p.innerHTML = `<div class="spin">Loading…</div>`;
  const parts = await Promise.all(S.selected.map(id => api("/api/entity/" + id)));
  let html = "";
  if (parts.length > 1) {
    const sets = parts.map(x => new Set(x.docs.map(d => d.id)));
    const shared = [...sets[0]].filter(id => sets.every(s => s.has(id)));
    html += `<h3>Shared by ${parts.map(x => esc(x.entity.name)).join(" + ")}</h3><div class="sub">${shared.length} documents in common</div>`;
    html += shared.map(id => docLi(S.docById.get(id))).join("");
  }
  for (const x of parts) {
    const e = x.entity;
    html += `<h3 style="margin-top:14px">${esc(e.name)}</h3>
      <div class="sub">${esc(e.type.toLowerCase())}${e.cat ? " · " + esc(e.cat.replace(/_/g, " ")) : ""} · ${x.docs.length} documents · ${x.rows} rows</div>
      ${e.aliases.length ? `<div class="sub">also written as: ${e.aliases.map(esc).join(", ")}</div>` : ""}
      ${e.emails.length ? `<div class="sub">${e.emails.map(esc).join(", ")}</div>` : ""}`;
    if (x.threads.length) html += `<h4>Email & chat threads</h4>` + x.threads.slice(0, 12).map(t => `<div class="li" data-thread="${t.id}">${esc(t.subject)} <span class="meta">${t.n} msgs</span></div>`).join("");
    html += `<h4>Most connected</h4><div>` + x.connected.slice(0, 18).map(c => `<span class="li" style="display:inline-block" data-ent="${c.id}">${esc(c.name)} <span class="meta">${c.shared_docs}</span></span>`).join("") + `</div>`;
    if (parts.length === 1) html += `<h4>Documents (oldest first)</h4>` + x.docs.map(d => docLi(S.docById.get(d.id))).join("");
  }
  p.innerHTML = html;
}

const docLi = d => d ? `<div class="li" data-doc="${esc(d.id)}"><div>${esc(d.title)}</div><div class="meta">${esc(d.type)} · ${esc(fmtDate(d.date))} · ${esc(d.about)}</div></div>` : "";

// --------------------------------------------------------------- timeline
function setupTimelineData() {
  const ms = S.boot.arcs.map(a => a.ms).filter(Boolean).concat(S.boot.dates.map(d => toMs(d.iso)).filter(Boolean));
  const sorted = ms.filter(m => m > Date.parse("2015-01-01") && m < Date.now()).sort((a, b) => a - b);
  S.tl.min = sorted[Math.floor(sorted.length * 0.005)]; S.tl.max = sorted[sorted.length - 1];
  if (S.tl.end == null) S.tl.end = S.tl.max;
  S.tl.written = S.boot.dates.filter(d => d.kind === "written").map(d => toMs(d.iso));
  S.tl.events = S.boot.dates.filter(d => d.kind === "event" && d.certainty !== "text").map(d => toMs(d.iso));
}

function marks() {
  const m = [];
  if (S.showWritten) m.push(...S.tl.written);
  if (S.showEvent) m.push(...S.tl.events);
  return [...new Set(m.filter(x => x >= S.tl.min && x <= S.tl.max))].sort((a, b) => a - b);
}

function drawTimeline() {
  const c = $("#tlCanvas"), r = c.getBoundingClientRect(), dpr = devicePixelRatio || 1;
  c.width = r.width * dpr; c.height = r.height * dpr;
  const g = c.getContext("2d"); g.scale(dpr, dpr);
  const W = r.width, H = r.height, pad = 14;
  const X = ms => pad + (ms - S.tl.min) / (S.tl.max - S.tl.min) * (W - 2 * pad);
  g.clearRect(0, 0, W, H);
  // years
  g.fillStyle = "#5f6a77"; g.font = "10px Segoe UI"; g.strokeStyle = "#29313b";
  for (let y = new Date(S.tl.min).getFullYear(); y <= new Date(S.tl.max).getFullYear() + 1; y++) {
    const x = X(Date.parse(y + "-01-01T12:00:00"));
    if (x < pad || x > W - pad) continue;
    g.beginPath(); g.moveTo(x, 4); g.lineTo(x, H - 4); g.stroke(); g.fillText(y, x + 3, H - 5);
  }
  // window
  if (S.tl.span !== "all") {
    g.fillStyle = "rgba(233,176,74,.12)";
    const x0 = X(S.tl.end - S.tl.span * DAY), x1 = X(S.tl.end);
    g.fillRect(x0, 2, Math.max(2, x1 - x0), H - 16);
  }
  // ticks: written = hollow, event = solid
  const dayCount = (arr) => { const m = new Map(); for (const x of arr) m.set(x, (m.get(x) || 0) + 1); return m; };
  if (S.showWritten) {
    g.strokeStyle = "rgba(200,210,225,.55)";
    for (const [x, n] of dayCount(S.tl.written)) { const px = X(x); g.strokeRect(px - 1, H - 18 - Math.min(14, 2 + n * 1.5), 2, Math.min(14, 2 + n * 1.5)); }
  }
  if (S.showEvent) {
    g.fillStyle = "#e9b04a";
    for (const [x, n] of dayCount(S.tl.events)) { const px = X(x); const h = Math.min(18, 3 + n * 2); g.fillRect(px - 1, H - 18 - h - 16 + 14, 2, h); }
  }
  // handle
  const hx = X(S.tl.end);
  g.fillStyle = "#ff6b5b"; g.fillRect(hx - 1, 0, 2, H - 14);
  g.beginPath(); g.arc(hx, 6, 5, 0, 7); g.fill();
  $("#tlLabel").textContent = S.tl.span === "all" ? "All dates (undated lines included)" :
    `${fmtDate(new Date(S.tl.end - S.tl.span * DAY).toISOString().slice(0, 10))} – ${fmtDate(new Date(S.tl.end).toISOString().slice(0, 10))}`;
  S.tl.X = X; S.tl.W = W; S.tl.pad = pad;
}

function setEnd(ms, { fly } = {}) {
  S.tl.end = Math.max(S.tl.min, Math.min(S.tl.max, ms));
  if (S.tl.span === "all") { S.tl.span = 92; $("#tlSpan").value = "92"; }
  draw();
  renderDays();
  if (fly) fitTo(S.visibleArcs);
}

function jump(dir) {
  const m = marks();
  const cur = S.tl.end;
  const next = dir > 0 ? m.find(x => x > cur + 1) : [...m].reverse().find(x => x < cur - 1);
  if (next != null) setEnd(next);
}

function play() {
  if (S.tl.playing) { clearInterval(S.tl.playing); S.tl.playing = null; $("#tlPlay").textContent = "▶"; return; }
  if (S.tl.span === "all") { S.tl.span = 92; $("#tlSpan").value = "92"; }
  if (S.tl.end >= S.tl.max) S.tl.end = S.tl.min + S.tl.span * DAY;
  $("#tlPlay").textContent = "❚❚";
  S.tl.playing = setInterval(() => {
    if (S.tl.end >= S.tl.max) return play();
    S.tl.end += 7 * DAY;
    draw();
  }, 220);
}

// day rail (Google-Timeline style list of days around the current date)
function renderDays() {
  const p = $("#p-days");
  const lo = S.tl.span === "all" ? -Infinity : S.tl.end - S.tl.span * DAY, hi = S.tl.span === "all" ? Infinity : S.tl.end;
  const byDay = new Map();
  const add = (iso, item) => { if (!iso) return; const k = iso.slice(0, 10); if (!byDay.has(k)) byDay.set(k, { ev: [], wr: new Map() }); const d = byDay.get(k); item.ev ? d.ev.push(item) : d.wr.set(item.doc, item); };
  for (const a of S.visibleArcs) if (a.ms != null && a.ms > lo && a.ms <= hi) {
    if (a.tk.startsWith("event")) add(a.t, { ev: true, a });
    else add(a.t, { doc: a.d });
  }
  if (S.showWritten) for (const d of S.boot.dates) if (d.kind === "written") {
    const m = toMs(d.iso); if (m > lo && m <= hi && (!S.selected.length || S.selected.every(id => S.eDocs.get(id)?.has(d.doc_id)))) add(d.iso, { doc: d.doc_id });
  }
  const days = [...byDay.entries()].sort((a, b) => b[0].localeCompare(a[0]));
  if (!days.length) { p.innerHTML = `<div class="empty">Nothing dated in this window. Use ◀ ▶ or drag on the timeline.</div>`; return; }
  p.innerHTML = `<div class="sub" style="margin-bottom:8px">${days.length} days · newest first · click a day to go there</div>` + days.slice(0, 160).map(([k, d]) => {
    const evs = dedupe(d.ev.map(x => x.a), a => a.u);
    return `<div class="day ${evs.length ? "ev" : ""} ${Math.abs(toMs(k) - S.tl.end) < DAY ? "cur" : ""}" data-day="${k}">
      <div class="dh">${esc(fmtDate(k))}</div>
      ${evs.slice(0, 6).map(a => { const r = a; return `<div class="it" data-doc="${esc(a.d)}" data-row="${esc(a.u)}">${gradeChip(a.g)}${esc(a.tn)} · ${esc(S.docById.get(a.d)?.title?.slice(0, 70))}</div>`; }).join("")}
      ${[...d.wr.keys()].slice(0, 6).map(id => `<div class="it" data-doc="${esc(id)}">✉ ${esc(S.docById.get(id)?.title?.slice(0, 80))}</div>`).join("")}
      ${d.wr.size > 6 ? `<div class="it">+${d.wr.size - 6} more written that day</div>` : ""}
    </div>`;
  }).join("");
}
const dedupe = (arr, key) => { const s = new Set(); return arr.filter(x => { const k = key(x); if (s.has(k)) return false; s.add(k); return true; }); };

// ------------------------------------------------------ document windows
async function openDoc(id, opt = {}) {
  const d = S.docById.get(id);
  if (!d) return;
  const existing = document.querySelector(`.win[data-id="${CSS.escape(id)}"]`);
  if (existing) { existing.style.zIndex = ++S.winZ; if (opt.page) setTab(existing, "pdf", opt.page); return; }
  const w = document.createElement("div");
  w.className = "win"; w.dataset.id = id; w.style.zIndex = ++S.winZ;
  // grow from the thumbnail (or click point) into a window
  let r0 = opt.fromEl ? opt.fromEl.getBoundingClientRect() : null;
  if (!r0 && opt.fromXY) { const m = $("#map").getBoundingClientRect(); r0 = { left: m.left + opt.fromXY[0] - 40, top: m.top + opt.fromXY[1] - 50, width: 80, height: 100 }; }
  if (!r0) r0 = { left: innerWidth / 2 - 60, top: innerHeight / 2 - 80, width: 120, height: 160 };
  Object.assign(w.style, { left: r0.left + "px", top: r0.top + "px", width: r0.width + "px", height: r0.height + "px" });
  const n = document.querySelectorAll(".win").length;
  const target = { left: Math.min(innerWidth - 760, 300 + n * 28), top: 70 + n * 26, width: Math.min(720, innerWidth - 340), height: Math.min(innerHeight - 120, 760) };
  w.innerHTML = `<div class="wh"><span class="wt">${esc(d.title)}</span><span class="sub">${esc(d.type)} · ${esc(fmtDate(d.date))}</span>
      <button class="wb" data-act="min" title="Shrink">▁</button><button class="wb" data-act="close" title="Close">✕</button></div>
    <div class="tabs"><button data-tab="sum" class="on">Overview</button><button data-tab="pdf">Document</button><button data-tab="text">Text</button>
      <button data-tab="rel">Related</button><button data-tab="thread" style="display:none">Email chain</button></div>
    <div class="wc"><div class="spin">Loading…</div></div>`;
  $("#windows").appendChild(w);
  requestAnimationFrame(() => Object.assign(w.style, { left: target.left + "px", top: target.top + "px", width: target.width + "px", height: target.height + "px" }));
  setTimeout(() => w.classList.add("settled"), 320);
  makeDraggable(w);
  w.addEventListener("mousedown", () => w.style.zIndex = ++S.winZ);
  w.querySelector('[data-act="close"]').onclick = () => w.remove();
  w.querySelector('[data-act="min"]').onclick = () => w.classList.toggle("min");
  w.querySelectorAll(".tabs button").forEach(b => b.onclick = () => setTab(w, b.dataset.tab));
  w._data = await api("/api/doc/" + encodeURIComponent(id));
  if (w._data.threads.length) w.querySelector('[data-tab="thread"]').style.display = "";
  setTab(w, opt.page ? "pdf" : "sum", opt.page, opt.focusRow);
}

async function setTab(w, tab, page, focusRow) {
  w.querySelectorAll(".tabs button").forEach(b => b.classList.toggle("on", b.dataset.tab === tab));
  const c = w.querySelector(".wc"), x = w._data;
  if (!x) return;
  c.className = "wc" + (tab === "pdf" ? " pdf" : "");
  const d = x.doc;
  if (tab === "sum") {
    c.innerHTML = `<div class="sumcard"><div class="lbl">index description (checked against the page)</div>${esc(d.about)}</div>
      ${d.summary ? `<div class="sumcard"><div class="lbl">summary · written by ${esc(d.summary_model)} · may contain errors</div>${esc(d.summary)}</div>` : ""}
      <div class="sub">${esc(d.type)} · ${d.pages} pages · date: ${esc(fmtDate(d.doc_date))} (${esc(d.date_source || "none")}) · batch ${d.batch}
        · <a href="${esc(x.usaid_url)}" target="_blank" style="color:var(--dim)">on usaid.gov</a></div>
      <h4>What the document shows (${x.rows.length} rows)</h4>
      ${x.rows.map(r => `<div class="li" data-page="${r.page}" id="row-${esc(r.uid)}" style="${r.uid === focusRow ? "border-color:var(--accent)" : ""}">
        ${gradeChip(r.grade, r.grade_words)}<b>${esc(r.what)}</b>
        <blockquote>${esc(r.quote)}</blockquote>
        <div class="meta">page ${r.page}${r.counterpart ? " · with " + esc(r.counterpart) : ""}${r.country ? " · " + esc(r.country) : ""}${r.amount_printed ? " · " + esc(r.amount_printed) : ""}${r.period_printed ? " · " + esc(r.period_printed) : ""}</div></div>`).join("") || `<div class="sub">No rows were recorded for this document.</div>`}
      <h4>Names in this document</h4>
      <div>${x.entities.map(e => `<span class="li" style="display:inline-block" data-ent="${e.id}">${esc(e.name)}</span>`).join("")}</div>`;
    c.querySelectorAll("[data-page]").forEach(el => el.onclick = () => setTab(w, "pdf", el.dataset.page));
    if (focusRow) setTimeout(() => c.querySelector("#row-" + CSS.escape(focusRow))?.scrollIntoView({ block: "center" }), 50);
  } else if (tab === "pdf") {
    c.innerHTML = x.is_pdf ? `<iframe src="/file/${encodeURIComponent(d.id)}#page=${page || 1}&view=FitH"></iframe>`
      : `<div style="padding:12px">This is a spreadsheet. <a href="/file/${encodeURIComponent(d.id)}" style="color:var(--accent)">Download it</a>, or read its cells in the Text tab.</div>`;
  } else if (tab === "text") {
    c.innerHTML = `<div class="spin">Loading text…</div>`;
    const pages = await api(`/api/doc/${encodeURIComponent(d.id)}/text`);
    const names = S.selected.map(id => S.entById.get(id)).filter(Boolean).flatMap(e => [e.name, ...e.aliases]);
    const q = $("#q").value.trim();
    const terms = [...names, ...(q ? [q] : [])].filter(t => t.length > 2).map(t => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
    const re = terms.length ? new RegExp("(" + terms.join("|") + ")", "gi") : null;
    c.innerHTML = pages.map(pg => `<div class="pg" id="pg-${pg.page}"><div class="ph">page ${pg.page} · ${esc(pg.source)}</div>${re ? esc(pg.text).replace(re, "<mark>$1</mark>") : esc(pg.text)}</div>`).join("");
    if (page) c.querySelector("#pg-" + page)?.scrollIntoView();
  } else if (tab === "rel") {
    c.innerHTML = `<div class="sub">Documents whose wording is closest to this one (embedding similarity, not a claim that they are connected).</div>` +
      x.related.map(r => `<div class="li rel" data-doc="${esc(r.id)}">${r.thumb ? `<img src="/${esc(r.thumb)}" alt="">` : ""}<div><div>${esc(r.title)}</div>
        <div class="meta">${esc(r.type)} · ${esc(fmtDate(r.date))} · similarity ${r.score}</div></div></div>`).join("");
  } else if (tab === "thread") {
    c.innerHTML = `<div class="spin">Loading…</div>`;
    const ths = await Promise.all(x.threads.map(t => api("/api/thread/" + t)));
    c.innerHTML = ths.map(t => `<h4>${esc(t.thread?.subject)} — ${t.messages.length} messages, oldest first</h4>` + t.messages.map((m, i) => `
      <div class="li" data-doc="${esc(m.doc_id)}" data-pg="${m.page}">
        <div><b>${i + 1}.</b> ${esc(m.sent ? m.sent.replace("T", " ") : "no date")} · <b>${esc(m.from_raw)}</b></div>
        <div class="msg-h">to ${esc((m.to_raw || "").slice(0, 160))}${m.cc_raw ? " · cc " + esc(m.cc_raw.slice(0, 120)) : ""}</div>
        <div class="meta">${m.doc_id === d.id ? "this document" : "in: " + esc(S.docById.get(m.doc_id)?.title)} · page ${m.page}</div></div>`).join("")).join("");
  }
}

function makeDraggable(w) {
  const h = w.querySelector(".wh");
  h.addEventListener("mousedown", e => {
    if (e.target.closest("button")) return;
    const sx = e.clientX, sy = e.clientY, r = w.getBoundingClientRect();
    const move = ev => { w.style.left = r.left + ev.clientX - sx + "px"; w.style.top = Math.max(0, r.top + ev.clientY - sy) + "px"; };
    const up = () => { removeEventListener("mousemove", move); removeEventListener("mouseup", up); };
    addEventListener("mousemove", move); addEventListener("mouseup", up);
  });
}

// ----------------------------------------------------------- search & ask
async function doSearch(q) {
  showPanel("res");
  const p = $("#p-res");
  p.innerHTML = `<div class="spin">Searching…</div>`;
  const r = await api("/api/search?q=" + encodeURIComponent(q));
  const hl = s => esc(s).replace(/\[\[/g, "<mark>").replace(/\]\]/g, "</mark>");
  p.innerHTML = `<h3>“${esc(q)}”</h3>
    <h4>Rows — things the documents show (${r.rows.length})</h4>
    ${r.rows.slice(0, 40).map(x => `<div class="li" data-doc="${esc(x.doc_id)}" data-pg="${x.page}">${gradeChip(x.grade, x.grade_words)}<b>${esc(x.what)}</b>
       <blockquote>${esc(x.quote)}</blockquote><div class="meta">${esc(x.title)} · page ${x.page}</div></div>`).join("") || `<div class="sub">none</div>`}
    <h4>Exact words in the page text (${r.pages.length})</h4>
    ${r.pages.slice(0, 50).map(x => `<div class="li" data-doc="${esc(x.doc_id)}" data-pg="${x.page}" data-text="1"><div>${hl(x.snip)}</div><div class="meta">${esc(x.title)} · page ${x.page}</div></div>`).join("") || `<div class="sub">none</div>`}
    <h4>Similar meaning (${r.semantic.length})</h4>
    ${r.semantic_error ? `<div class="sub">${esc(r.semantic_error)}</div>` : ""}
    ${r.semantic.map(x => `<div class="li" data-doc="${esc(x.doc_id)}" data-pg="${x.page}" data-text="1"><div>${esc(x.text.slice(0, 240))}…</div><div class="meta">${esc(x.title)} · page ${x.page} · ${x.score}</div></div>`).join("")}`;
}

async function loadModels() {
  const m = await api("/api/models");
  const opts = m.models.filter(x => x.ref).map(x => `<option value="${esc(x.ref)}">${esc(x.ref)}${x.where ? " · " + x.where : ""}</option>`).join("");
  $("#askModel").innerHTML = opts;
  $("#askModel").value = m.current.ask;
  return m;
}

async function doAsk() {
  const q = $("#askQ").value.trim();
  if (!q) return;
  const out = $("#askOut");
  out.innerHTML = `<div class="spin">Finding passages and asking ${esc($("#askModel").value)}…</div>`;
  try {
    const r = await api("/api/ask", { q, model: $("#askModel").value });
    const ans = esc(r.answer).replace(/\[(S\d+)\]/g, (m, t) => `<span class="stag" data-tag="${t}">[${t}]</span>`);
    out.innerHTML = `<div class="answer">${ans}</div><div class="sub">${esc(r.model)} · ${r.seconds}s</div>
      <h4>Sources</h4>` + r.sources.map(s => `<div class="li" data-doc="${esc(s.doc_id)}" data-pg="${s.page}" data-text="1" id="src-${s.tag}">
        <b class="stag">[${s.tag}]</b> ${esc(s.title)} · page ${s.page} <span class="meta">${s.kind}</span><div class="meta">${esc(s.text.slice(0, 220))}</div></div>`).join("");
    out.querySelectorAll(".answer .stag").forEach(el => el.onclick = () => {
      const s = r.sources.find(x => x.tag === el.dataset.tag);
      if (s) openDoc(s.doc_id, { page: s.page, fromEl: el });
    });
  } catch (e) {
    out.innerHTML = `<div class="answer">Couldn't get an answer: ${esc(e.message)}</div>`;
  }
}

// ------------------------------------------------------------ merge popups
let mergeQueue = [], mergeIdx = 0, mergeDone = 0;
async function openMerges() {
  mergeQueue = await api("/api/merges/pending");
  mergeIdx = 0; mergeDone = 0;
  $("#modal").classList.remove("hidden");
  showMerge();
}
function showMerge() {
  const box = $("#mbox");
  if (mergeIdx >= mergeQueue.length) {
    box.innerHTML = `<h3>All done</h3><p>${mergeDone} decisions saved. They survive rebuilds; you can review again from the Merges button.</p>
      <div class="mbtns"><button class="btn" id="mClose">Close</button></div>`;
    $("#mClose").onclick = closeMerges;
    return;
  }
  const s = mergeQueue[mergeIdx];
  const side = x => `<div class="side"><div class="sub">${esc(x.type.toLowerCase())} · ${x.docs} docs</div><div class="nm">${esc(x.name)}</div>
      <div class="meta" style="margin-top:6px">${x.sample.map(t => "• " + esc(t)).join("<br>")}</div></div>`;
  const hi = mergeQueue.filter((x, i) => i >= mergeIdx && x.score >= 0.95).length;
  box.innerHTML = `<div class="sub">${mergeIdx + 1} of ${mergeQueue.length} suggested merges · ${esc(s.reason)} · confidence ${Math.round(s.score * 100)}%</div>
    <h3>Are these the same?</h3>
    <div class="pair">${side(s.keep)}<div class="arrow">⇐</div>${side(s.merge)}</div>
    <div class="sub">If they're the same, the right-hand name becomes an alias of the left-hand one everywhere.</div>
    <div class="mbtns">
      <button class="btn" data-d="merge">Same — merge <span class="kbd">M</span></button>
      <button class="btn ghost" data-d="keep_separate">Different <span class="kbd">D</span></button>
      <button class="btn ghost" data-d="skip">Skip <span class="kbd">S</span></button>
      <span style="flex:1"></span>
      ${hi > 1 ? `<button class="btn ghost" id="mAll">Merge all ${hi} at 95%+</button>` : ""}
      <button class="btn ghost" id="mLater">Later</button>
    </div>`;
  box.querySelectorAll("[data-d]").forEach(b => b.onclick = () => decideMerge(b.dataset.d));
  $("#mLater").onclick = () => { sessionStorage.setItem("mergesLater", "1"); closeMerges(); };
  if ($("#mAll")) $("#mAll").onclick = async () => {
    const batch = mergeQueue.filter((x, i) => i >= mergeIdx && x.score >= 0.95);
    const r = await api("/api/merges/decide", { decisions: batch.map(x => ({ id: x.id, decision: "merge" })) });
    mergeDone += batch.length;
    mergeQueue = mergeQueue.filter((x, i) => i < mergeIdx || x.score < 0.95);
    updateMergeBadge(r.pending);
    showMerge();
  };
}
async function decideMerge(dec) {
  const s = mergeQueue[mergeIdx];
  if (dec !== "skip") {
    const r = await api("/api/merges/decide", { decisions: [{ id: s.id, decision: dec }] });
    mergeDone++;
    updateMergeBadge(r.pending);
  }
  mergeIdx++;
  showMerge();
}
async function closeMerges() {
  $("#modal").classList.add("hidden");
  if (mergeDone) await boot();
}
function updateMergeBadge(n) { $("#mergeCount").textContent = n ? n : ""; }

// --------------------------------------------------------------- settings
async function openSettings() {
  const m = await loadModels();
  const opts = sel => m.models.filter(x => x.ref).map(x => `<option ${x.ref === sel ? "selected" : ""} value="${esc(x.ref)}">${esc(x.ref)} · ${esc(x.where)}</option>`).join("");
  const errs = m.models.filter(x => !x.ref).map(x => `<div class="sub">⚠ ${esc(x.name)}</div>`).join("");
  const byok = (m.providers || []).map(p => `
    <div class="byok" data-name="${esc(p.name)}">
      <label class="byok-on"><input type="checkbox" ${p.enabled ? "checked" : ""}> ${esc(p.label)}</label>
      <div class="row">
        <input type="password" autocomplete="off" spellcheck="false" placeholder="${p.key_saved ? "saved " + esc(p.key_saved) + " — paste to replace" : p.key_from_env ? "using " + esc(p.env) + " from your environment" : "paste API key"}">
        <button class="btn ghost byok-test">Test</button>
        ${p.key_saved ? `<button class="btn ghost byok-clear" title="Remove the saved key">Clear</button>` : ""}
      </div>
      <div class="sub byok-msg"></div>
    </div>`).join("");
  $("#mbox").innerHTML = `<h3>Models</h3>
    <div class="sub">Embeddings (search by meaning, related documents) always use local <b>${esc(m.embed)}</b>.</div>${errs}
    <h4>Ask box</h4><select id="setAsk" style="width:100%">${opts(m.current.ask)}</select>
    <h4>Summaries</h4><select id="setSum" style="width:100%">${opts(m.current.summary)}</select>
    <div class="sub" style="margin-top:6px">Changing the summary model affects the next run of <code>build\\enrich.py --redo-summaries</code>.</div>
    ${byok ? `<h4>Your own API keys (BYOK)</h4>
    <div class="sub">Optional. Tick a provider and paste its key to add its models to the lists above. Keys are saved only in <code>config.json</code> on this computer and are sent only to that provider. Document text you ask about is sent to the provider you pick.</div>
    ${byok}` : ""}
    <div class="mbtns"><button class="btn" id="setSave">Save</button><button class="btn ghost" id="setCancel">Cancel</button></div>`;
  $("#modal").classList.remove("hidden");
  $("#setCancel").onclick = () => $("#modal").classList.add("hidden");
  const byokState = () => [...document.querySelectorAll("#mbox .byok")].map(el => ({
    name: el.dataset.name, enabled: el.querySelector("input[type=checkbox]").checked,
    api_key: el.querySelector("input[type=password]").value.trim() || undefined }));
  const byokChanged = () => byokState().some((s, i) => s.api_key || s.enabled !== !!(m.providers[i] || {}).enabled);
  document.querySelectorAll("#mbox .byok").forEach(el => {
    const msg = el.querySelector(".byok-msg"), name = el.dataset.name;
    el.querySelector(".byok-test").onclick = async () => {
      msg.textContent = "Checking…";
      const one = byokState().find(s => s.name === name);
      if (one.api_key) await api("/api/providers", { providers: [one] });
      const r = await api("/api/providers/test", { name });
      msg.textContent = (r.ok ? "✓ " : "⚠ ") + r.message;
    };
    const clr = el.querySelector(".byok-clear");
    if (clr) clr.onclick = async () => {
      await api("/api/providers", { providers: [{ name, clear: true }] });
      openSettings();
    };
  });
  $("#setSave").onclick = async () => {
    if (byokChanged()) {                  // new keys / toggles: save, then reopen so their models appear
      const ask = $("#setAsk").value, summary = $("#setSum").value;
      await api("/api/providers", { providers: byokState() });
      await api("/api/models", { ask, summary });
      return openSettings();
    }
    await api("/api/models", { ask: $("#setAsk").value, summary: $("#setSum").value });
    $("#askModel").value = $("#setAsk").value;
    $("#modal").classList.add("hidden");
  };
}

// ------------------------------------------------------------------ wiring
function showPanel(p) {
  document.querySelectorAll("#rTabs button").forEach(b => b.classList.toggle("on", b.dataset.p === p));
  document.querySelectorAll("#right .panel").forEach(el => el.classList.toggle("on", el.id === "p-" + p));
  if (p === "days") renderDays();
}

function wire() {
  $("#searchForm").onsubmit = e => { e.preventDefault(); const q = $("#q").value.trim(); if (q) doSearch(q); };
  $("#askBtn").onclick = () => { showPanel("ask"); $("#askQ").focus(); };
  $("#askGo").onclick = doAsk;
  $("#askQ").addEventListener("keydown", e => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) doAsk(); });
  $("#mergeBtn").onclick = () => { sessionStorage.removeItem("mergesLater"); openMerges(); };
  $("#settingsBtn").onclick = openSettings;
  $("#entTabs").onclick = e => { const b = e.target.closest("button"); if (!b) return; S.entTab = b.dataset.t; document.querySelectorAll("#entTabs button").forEach(x => x.classList.toggle("on", x === b)); renderEntList(); };
  $("#entFilter").oninput = e => { S.entFilter = e.target.value; renderEntList(); };
  $("#entList").onclick = e => { const el = e.target.closest(".ent"); if (el) select(Number(el.dataset.id), e.ctrlKey || e.metaKey); };
  $("#selChips").onclick = e => { const el = e.target.closest(".chip"); if (el) select(Number(el.dataset.id), true); };
  $("#rTabs").onclick = e => { const b = e.target.closest("button"); if (b) showPanel(b.dataset.p); };
  // one click handler for every list item that points at a doc / entity / thread / day
  document.body.addEventListener("click", e => {
    const el = e.target.closest("[data-doc],[data-ent],[data-thread],[data-day]");
    if (!el || el.closest(".thumb") || e.target.closest(".stag")) return;
    if (el.dataset.day && e.target.closest(".dh")) { setEnd(toMs(el.dataset.day), { fly: true }); return; }
    if (el.dataset.doc) {
      const pg = el.dataset.pg && Number(el.dataset.pg);
      openDoc(el.dataset.doc, { fromEl: el, page: el.dataset.text ? null : pg, focusRow: el.dataset.row });
      if (el.dataset.text && pg) setTimeout(() => { const w = document.querySelector(`.win[data-id="${CSS.escape(el.dataset.doc)}"]`); if (w?._data) setTab(w, "text", pg); else setTimeout(() => { const w2 = document.querySelector(`.win[data-id="${CSS.escape(el.dataset.doc)}"]`); w2 && setTab(w2, "text", pg); }, 600); }, 300);
    } else if (el.dataset.ent) select(Number(el.dataset.ent), e.ctrlKey || e.metaKey);
    else if (el.dataset.thread) showThread(Number(el.dataset.thread));
  });
  // timeline
  const c = $("#tlCanvas");
  const setFromX = ev => { const r = c.getBoundingClientRect(); const t = (ev.clientX - r.left - S.tl.pad) / (r.width - 2 * S.tl.pad); setEnd(S.tl.min + Math.max(0, Math.min(1, t)) * (S.tl.max - S.tl.min)); };
  c.addEventListener("mousedown", ev => { setFromX(ev); const mv = e2 => setFromX(e2); const up = () => { removeEventListener("mousemove", mv); removeEventListener("mouseup", up); }; addEventListener("mousemove", mv); addEventListener("mouseup", up); });
  $("#tlPrev").onclick = () => jump(-1);
  $("#tlNext").onclick = () => jump(1);
  $("#tlPlay").onclick = play;
  $("#tlSpan").onchange = e => { S.tl.span = e.target.value === "all" ? "all" : Number(e.target.value); draw(); renderDays(); };
  $("#tkWritten").onchange = e => { S.showWritten = e.target.checked; draw(); renderDays(); };
  $("#tkEvent").onchange = e => { S.showEvent = e.target.checked; draw(); renderDays(); };
  $("#showRegions").onchange = e => { S.showRegions = e.target.checked; draw(); };
  $("#showHQ").onchange = e => { S.showHQ = e.target.checked; draw(); };
  addEventListener("keydown", e => {
    if (!$("#modal").classList.contains("hidden")) {
      const k = e.key.toLowerCase();
      if ($("#mbox [data-d]")) { if (k === "m") decideMerge("merge"); if (k === "d") decideMerge("keep_separate"); if (k === "s") decideMerge("skip"); }
      if (k === "escape") $("#modal").classList.add("hidden");
      return;
    }
    if (e.target.matches("input,textarea,select")) return;
    if (e.key === "ArrowLeft") jump(-1);
    if (e.key === "ArrowRight") jump(1);
    if (e.key === "Escape" && S.selected.length) { S.selected = []; renderEntList(); renderSelection(); draw(); }
  });
  addEventListener("resize", () => drawTimeline());
}

async function showThread(tid) {
  const t = await api("/api/thread/" + tid);
  showPanel("sel");
  const p = $("#p-sel");
  const docs = dedupe(t.messages.map(m => m.doc_id), x => x);
  p.innerHTML = `<div class="li" id="backSel">← back</div><h3>${esc(t.thread?.subject)}</h3>
    <div class="sub">${t.messages.length} messages in ${docs.length} document(s), oldest first</div>` +
    t.messages.map((m, i) => `<div class="li" data-doc="${esc(m.doc_id)}" data-pg="${m.page}" data-text="1">
      <div><b>${i + 1}.</b> ${esc(m.sent ? fmtDate(m.sent.slice(0, 10)) + " " + m.sent.slice(11) : "no date")}</div>
      <div>${m.people.filter(x => x.role === "from").map(x => "<b>" + esc(x.name) + "</b>").join(", ") || esc(m.from_raw)}
        → ${m.people.filter(x => x.role === "to").map(x => esc(x.name)).join(", ") || esc((m.to_raw || "").slice(0, 80))}</div>
      ${m.people.some(x => x.role === "cc") ? `<div class="meta">cc ${m.people.filter(x => x.role === "cc").map(x => esc(x.name)).join(", ")}</div>` : ""}</div>`).join("");
  $("#backSel").onclick = renderSelection;
  const first = t.messages.find(m => m.sent);
  if (first) setEnd(toMs(first.sent.slice(0, 10)));
}

wire();
boot().catch(e => { document.body.insertAdjacentHTML("beforeend", `<div style="position:fixed;top:60px;left:300px;background:#400;padding:10px;z-index:99">Failed to load: ${esc(e.message)}</div>`); });
