"use strict";
const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const store = { get(k, d) { try { return JSON.parse(localStorage["cam." + k]) } catch { return d } }, set(k, v) { try { localStorage["cam." + k] = JSON.stringify(v) } catch {} } };
const ICONS = {
  bell: "M6 9a6 6 0 0 1 12 0c0 6 2 7 2 8H4c0-1 2-2 2-8M10 20a2 2 0 0 0 4 0", moon: "M20 14A8 8 0 1 1 10 4a6.5 6.5 0 0 0 10 10z",
  sun: "M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8M12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.5 1.5M17.5 17.5L19 19M19 5l-1.5 1.5M6.5 17.5L5 19",
  gear: "M4 7h9M17 7h3M4 17h3M11 17h9M15 5v4M9 15v4", back: "M19 12H5M11 6l-6 6 6 6", expand: "M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5",
  plus: "M12 5v14M5 12h14", close: "M6 6l12 12M18 6L6 18", off: "M4 4l16 16M10 5h4l2 3h4v9M6 8H4v11h13M9.5 12.5a3 3 0 0 0 4 4", photo: "M4 8h3l2-3h6l2 3h3v11H4zM12 10a3 3 0 1 0 0 6 3 3 0 0 0 0-6", mirror: "M12 3v18M9 7L3 17h6zM15 7l6 10h-6z",
  rotate: "M20 12a8 8 0 1 1-3-6.2M20 3v4h-4", rotateccw: "M4 12a8 8 0 1 0 3-6.2M4 3v4h4", film: "M4 5h16v14H4zM8 5v14M16 5v14M4 12h16", left: "M15 5l-7 7 7 7", right: "M9 5l7 7-7 7", person: "M12 4a4 4 0 1 0 0 8 4 4 0 0 0 0-8M4 20c0-4 4-6 8-6s8 2 8 6", down: "M6 9l6 6 6-6", update: "M12 4v11M7 10l5 5 5-5M5 20h14",
  box: "M4 8V4h4M20 8V4h-4M4 16v4h4M20 16v4h-4M9 9h6v6H9z" };
const turnButtons = () => `<div class="field"><div class="lab">Rotate</div><div class="turns">${[[-90, "rotateccw", "Rotate counterclockwise"], [90, "rotate", "Rotate clockwise"]].map(([d, i, t]) => `<button class="btn" data-turn="${d}" aria-label="${t}" title="${t}">${icon(i)}</button>`).join("")}</div></div>`;
// Mirror and flip apply after the rotation. With one of them on, the picture turns the other way round, so reverse the step.
const turned = (from, by, one) => (from + (one ? -by : +by) + 360) % 360;
const icon = n => `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${ICONS[n]}"/></svg>`;
// Makes an element. Text is always set as text, so it can't be read as HTML.
const el = (tag, { dataset, ...props } = {}, ...inside) => {
  const e = Object.assign(document.createElement(tag), props);
  Object.assign(e.dataset, dataset);
  e.append(...inside);
  return e;
};
const drawIcons = r => $$("i[data-i]", r).forEach(e => e.innerHTML = icon(e.dataset.i));
const NAMES = { brightness: "Brightness", contrast: "Contrast", saturation: "Saturation", warmth: "Warmth", tint: "Color", sharpness: "Sharpness", denoise: "Noise reduction" };
const PRESETS = [["Normal", {}], ["Dark", { brightness: -50, contrast: 50 }], ["Light", { brightness: 50 }], ["Vivid", { saturation: 50, contrast: 50 }], ["Warm", { warmth: 50 }], ["Cold", { warmth: -50 }],
  ["Cinematic", { contrast: 50, saturation: -50, warmth: 50 }], ["Mono", { saturation: -100 }]];
const LOOK = ["brightness", "contrast", "saturation", "warmth", "tint"];

let loaded = false, removed = [], cams = [], sys = {}, open = null, tab = "picture", failed = 0, dev = store.get("dev", false);
const pending = {};            // values just moved by the user, so a status poll can't pull a slider back

async function api(url, body) {
  const r = await fetch(url, body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : { cache: "no-store" });
  const x = await r.json().catch(() => ({}));
  if (!r.ok) throw Error(x.error || `the Pi answered ${r.status}`);
  return x;
}
const toasts = $("#toasts");
// An open sheet covers the page and blocks it, so the messages move into the sheet meanwhile.
function placeToasts(home) { const at = !home && $("#sheet").open ? $("#sheet") : document.body; if (toasts.parentNode !== at) at.append(toasts) }
function toast(text, click) {
  const e = document.createElement("button"); e.className = "toast"; e.textContent = text;
  e.onclick = () => { e.remove(); click?.() }; placeToasts(); toasts.append(e); setTimeout(() => e.remove(), 6000); return e;
}
const cam = id => cams.find(c => c.id === id);
const val = (c, k) => pending[c.id]?.[k] !== undefined ? pending[c.id][k] : c.values[k];
const src = (id, what, q) => `/cam/${id}/${what}?${new URLSearchParams(q)}`;

// ---------- live pictures. A stream is closed when its picture is not on screen, to spare the Pi. ----------
function play(img, url) {
  if (img.dataset.url === url) return;
  img.dataset.url = url;
  if (url) { img.src = url; img.onerror = () => setTimeout(() => { if (img.isConnected && img.dataset.url === url) img.src = url + "&t=" + Date.now() }, 3000) }
  else { img.onerror = null; img.removeAttribute("src") }
}

// ---------- home ----------
const ago = s => s == null ? "No picture yet" : s < 90 ? `Last picture ${Math.round(s)} s ago` : s < 5400 ? `Last picture ${Math.round(s / 60)} min ago` : `Last picture ${Math.round(s / 3600)} h ago`;
// What an offline camera needs. "Restart connection" (reach.py on the Pi) goes through these steps until there are pictures again.
const TRIES = { look: "Looking for the camera", away: "Waiting for the camera to report", stream: "Opening its picture stream again", wifi: "The camera joins the Wi-Fi again", restart: "The camera restarts" };
const NOT_BACK = { away: "The camera didn't answer for 3 minutes: it has no power, or no Wi-Fi reaches it. Check its plug and cable. It connects by itself as soon as it can.",
  silent: "The camera answers, but sends no pictures, not even after a restart. Unplug it, wait 5 seconds and plug it in again.",
  old: "The camera answers, but sends no pictures, and its firmware can't be restarted from here. Unplug it, wait 5 seconds and plug it in again.",
  refused: "The camera answers, but didn't take the restart. Try again in a minute.", update: "A firmware update has begun." };
const connecting = c => c.connect?.state === "running", stepNow = c => TRIES[c.connect.steps.at(-1)] || "Starting";
const notBack = c => c.connect?.state === "failed" && !c.online ? NOT_BACK[c.connect.why] || "Something went wrong on the Pi. Try again." : "";
const deadTitle = c => c.updating ? "Updating firmware" : connecting(c) ? "Restarting the connection" : c.restarting ? "Restarting" : c.answers ? "No picture" : "Camera is offline";
const deadText = (c, full) => c.updating ? STATES[c.updating] : connecting(c) ? (full ? "" : stepNow(c)) : c.restarting ? "The picture should be back within a minute" : ago(c.frame_age_s) + (!full ? c.answers === false ? ". It doesn't answer" : ""
  : notBack(c) ? ". " + notBack(c) : c.answers === false ? ". The camera doesn't answer. It may have no power or no Wi-Fi." : c.answers ? ". The camera answers, but no pictures arrive." : ".");
const whyNoRestart = c => c.answers === false ? "It can't be restarted now, because it doesn't answer." : c.can_restart ? "" : "Its firmware can't be restarted from here yet.";
const connectButton = `<button class="btn" data-a="connect">Restart connection</button>`;
const stepList = c => connecting(c) ? c.connect.steps.map((x, i, all) => `<li class="${i < all.length - 1 ? "ok" : "now"}">${TRIES[x] || ""}</li>`).join("") : "";
const label = c => c.sensor && !c.name.includes(c.sensor) ? c.sensor : c.board || (c.sensor ? "" : "Not identified yet");
// Signal strength: how good, in four steps, and in words.
const SIGNAL = [[-55, "Strong signal"], [-67, "Good signal"], [-75, "Fair signal"], [-999, "Weak signal"]];
const signal = r => { const i = SIGNAL.findIndex(([least]) => r >= least); return { bars: 4 - i, text: SIGNAL[i][1] } };
function bars(r) {
  const n = signal(r), b = el("span", { className: "bars", role: "img", title: `${n.text}, ${r} dBm` }, ...[1, 2, 3, 4].map(k => el("i", { className: k <= n.bars ? "on" : "" })));
  b.setAttribute("aria-label", n.text); b.dataset.n = n.bars; return b;
}
// A line of facts with the bars. In the enlarged view they come first, because a phone cuts off the end of the line.
const facts = (p, list, c, first) => { const b = c.online && c.rssi ? [bars(c.rssi)] : [], t = list.filter(Boolean).join(" · "); p.replaceChildren(...(first ? [...b, t] : [t, ...b])) };
// The button switches between On and Off, so that "off" always brings the colour back. Auto is chosen in the Position tab.
function toggleNight(c) {
  const was = val(c, "night");
  if (was !== "on") store.set("auto." + c.id, was === "auto");
  else if (store.get("auto." + c.id, false)) toast("Night mode is off. You can choose Auto again under Position.");
  return set(c.id, { night: was === "on" ? "off" : "on" });
}
const nightText = c => val(c, "night") !== "auto" ? "Night" : c.night_now ? "Night auto, on" : "Night auto";

function drawGrid() {
  const g = $("#grid");
  for (const e of $$(".card", g)) if (!cam(e.dataset.id)) e.remove();
  cams.forEach((c, i) => {
    let e = $(`.card[data-id="${c.id}"]`, g);
    if (!e) {
      e = document.createElement("article"); e.className = "card"; e.dataset.id = c.id;
      e.innerHTML = `<img alt=""><div class="fade"></div><button class="open"></button><div class="dead" hidden><strong></strong><span></span><div class="btns">${connectButton}</div></div><div class="tags"></div>
        <div class="meta"><div><h2></h2><p></p></div><button class="pill"><i data-i="moon"></i><span>Night</span></button></div>`;
      drawIcons(e); g.insertBefore(e, $("#btn-add"));
      $(".open", e).onclick = () => location.hash = c.id;
      $(".pill", e).onclick = () => toggleNight(cam(c.id)); $("[data-a=connect]", e).onclick = () => connectCam(cam(c.id));
    }
    const img = $("img", e), show = c.online && !open && !document.hidden;
    // A browser keeps at most six connections to one address: past four cameras, use stills.
    if (i < 4) play(img, show ? src(c.id, "stream", { w: 640, fps: 6 }) : "");
    else if (show && Date.now() - (img.last || 0) > 1500) { img.last = Date.now(); img.src = src(c.id, "preview.jpg", { w: 640, t: img.last }) }
    img.hidden = !c.online; $(".dead", e).hidden = c.online; $(".dead strong", e).textContent = deadTitle(c); $(".dead span", e).textContent = deadText(c); $(".dead .btns", e).hidden = !!(c.updating || c.restarting || connecting(c));
    $("h2", e).textContent = c.name; facts($(".meta p", e), [label(c), c.online && `${Math.round(c.fps)} fps`], c);
    $(".open", e).setAttribute("aria-label", `Open ${c.name}`);
    const n = $(".pill", e); n.setAttribute("aria-pressed", val(c, "night") === "on"); $("span", n).textContent = nightText(c);
    $(".tags", e).innerHTML = (c.online && !c.updating ? `<span class="tag live">Live</span>` : `<span class="tag">${c.updating ? "Updating" : "Offline"}</span>`) + (c.recording ? `<span class="tag recording">Rec</span>` : c.online && !c.updating ? `<span class="tag">Not recording</span>` : "") + (c.online && c.motion ? `<span class="tag move">Motion</span>` : "");
  });
  $("#btn-add").hidden = !loaded; $("#welcome").hidden = !loaded || cams.length > 0; drawBell(); g.classList.toggle("empty", !cams.length);
  const on = cams.filter(c => c.online).length;
  $("#summary").textContent = failed > 1 ? "The Pi is not answering. Trying again…" : !loaded ? "Connecting…" : !cams.length ? "No cameras yet" :
    `${on} of ${cams.length} live` + (sys.disk_free_gb ? ` · ${sys.disk_free_gb >= 1000 ? (sys.disk_free_gb / 1000).toFixed(1) + " TB" : sys.disk_free_gb + " GB"} free` : "");
}

// ---------- settings ----------
const timers = {};
function set(id, patch, delay = 0) {
  const p = pending[id] ??= {}; Object.assign(p, patch); syncViewer(); drawGrid();
  clearTimeout(timers[id]);
  return new Promise(done => timers[id] = setTimeout(async () => {
    const sent = { ...p };
    try {
      const r = await api(`/api/v2/cameras/${id}/settings`, sent);
      cams = cams.map(c => c.id === id ? r.camera : c);
      const e = Object.values(r.errors); if (e.length) toast(e[0]);
    } catch (e) { toast("Not saved: " + e.message) }
    for (const k in sent) if (p[k] === sent[k]) delete p[k];
    syncViewer(); drawGrid(); done();
  }, delay));
}

// ---------- restart of the connection, and of the camera ----------
const asked = new Set();                       // cameras whose attempt was started on this page: it says how it ended
async function connectCam(c) {
  asked.add(c.id);
  try { const r = await api(`/api/v2/cameras/${c.id}/connect`, {}); cams = cams.map(x => x.id === c.id ? r.camera : x) } catch (e) { asked.delete(c.id); toast("Not started: " + e.message) }
  drawGrid(); syncViewer();
}
function tellConnected() {
  for (const c of cams) if (asked.has(c.id) && c.connect && !connecting(c)) { asked.delete(c.id); toast(c.connect.state === "ok" ? `${c.name} is connected again` : `${c.name}: ${NOT_BACK[c.connect.why] || "not connected again"}`) }
}
function askRestart(c) {
  sheet(`Restart ${esc(c.name)}?`, `<p>The camera starts again. Its picture and recording stop for about half a minute, and all settings stay.</p><div class="btns su-nav"><button class="btn" data-close>Cancel</button><button class="btn main" data-restart="${esc(c.id)}">Restart</button></div>`);
}
async function restartCam(id) {
  try { const r = await api(`/api/v2/cameras/${id}/restart`, {}); cams = cams.map(c => c.id === id ? r.camera : c); toast(`${r.camera.name} is restarting`) } catch (e) { toast("Not restarted: " + e.message) }
  drawGrid(); syncViewer();
}

// ---------- enlarged view ----------
function openCam(id) {
  const c = cam(id); if (!c) return;
  open = id; zoom.reset(); document.body.classList.add("locked");
  const v = $("#viewer"); v.hidden = false; v.scrollTop = 0;
  v.innerHTML = `<div class="vbar"><button class="round" data-a="back" aria-label="Back to all cameras"><i data-i="back"></i></button><div class="name"><h2></h2><p></p></div>
      <button class="round" data-a="prev" aria-label="Previous camera"><i data-i="left"></i></button><button class="round" data-a="next" aria-label="Next camera"><i data-i="right"></i></button></div>
    <div class="vbody"><aside class="panel"><div class="tabs" role="tablist"></div><div id="tab"></div></aside>
    <div class="stagecol"><div class="stage"><img alt="Live picture"><div class="dead" hidden><strong></strong><span></span><ol class="steps"></ol><div class="btns">${connectButton}</div></div><span class="tag zoomed" hidden></span><button class="round exit" data-a="full" aria-label="Leave full screen"><i data-i="close"></i></button></div>
    <div class="quick">${[["night", "moon", "Night"], ["mirror", "mirror", "Mirror"], ["rotate", "rotate", "Rotate"], ["photo", "photo", "Photo"], ["rec", "film", "Recordings"], ["full", "expand", "Full screen"]]
      .map(([a, i, t]) => `<button data-a="${a}"><span class="round"><i data-i="${i}"></i></span><span>${t}</span></button>`).join("")}</div><div class="presets" aria-label="Picture presets"></div></div></div>`;
  drawIcons(v); $$('[data-a=prev],[data-a=next]', v).forEach(b => b.hidden = cams.length < 2);
  zoom.bind($(".stage", v)); drawPresets(c); drawTab(); syncViewer(); drawGrid();
  $("[data-a=back]", v).focus({ preventScroll: true });
}
function closeCam() {
  if (!open) return; const last = open; open = null; clearInterval(devTimer);
  play($(".stage img"), ""); $("#viewer").hidden = true; $("#viewer").innerHTML = ""; document.body.classList.remove("locked"); drawGrid();
  $(`.card[data-id="${last}"] .open`)?.focus({ preventScroll: true });
}
function step(d) { const i = cams.findIndex(c => c.id === open); location.replace("#" + cams[(i + d + cams.length) % cams.length].id) }

const matchPreset = c => PRESETS.find(([, p]) => LOOK.every(k => (val(c, k) ?? 0) === (p[k] || 0)))?.[0];
function drawPresets(c) {
  const box = $(".presets"), url = c.online ? src(c.id, "preview.jpg", { w: 200, raw: 1, t: Date.now() }) : "";
  $("#filters").innerHTML = PRESETS.map(([n, p]) => `<filter id="p-${n}" color-interpolation-filters="sRGB"><feColorMatrix values="${matrix(p)}"/></filter>`).join("");
  box.innerHTML = PRESETS.map(([n]) => `<button data-preset="${n}">${url ? `<span class="ph"><img alt="" src="${url}" style="filter:url(#p-${n})"></span>` : `<span class="ph"></span>`}${n}</button>`).join("");
}
// Same colour maths as view.py on the Pi, so a thumbnail shows what the preset will do.
function matrix(p) {
  const [b, c, s, w, t] = LOOK.map(k => (p[k] || 0) / 100), L = [.299, .587, .114], g = 1 + .5 * c;
  return [1 + .25 * w + .07 * t, 1 - .2 * t, 1 - .25 * w + .07 * t].map((k, i) => [...L.map((l, j) => (g * k * ((i === j ? 1 + s : 0) - s * l)).toFixed(4)), 0, ((128 * (1 - g) + 60 * b) / 255).toFixed(4)].join(" ")).join(" ") + " 0 0 0 1 0";
}

const TABS = [["picture", "Picture"], ["view", "Position"], ["detect", "Detection"], ["info", "Details"]];
function drawTab() {
  const c = cam(open); if (!c) return;
  clearInterval(devTimer);
  $(".tabs").innerHTML = TABS.map(([k, t]) => `<button role="tab" data-tab="${k}" aria-selected="${k === tab}">${t}</button>`).join("");
  const t = $("#tab"), k = c.controls;
  if (tab === "picture") {
    t.innerHTML = Object.keys(NAMES).filter(n => k[n]).map(n => `<div class="field"><label class="lab" for="s-${n}">${NAMES[n]}<output></output></label><input type="range" id="s-${n}" data-k="${n}" min="${k[n].min}" max="${k[n].max}" step="${k[n].step}"><p class="err" hidden></p></div>`).join("")
      + `<div class="btns"><button class="btn" data-a="reset">Reset picture</button></div><p class="hint">Changes also apply to recordings.</p>`;
  } else if (tab === "view") {
    t.innerHTML = `${turnButtons()}
      <button class="sw" role="switch" data-sw="mirror"><span>Mirror<small>Swap left and right</small></span></button><button class="sw" role="switch" data-sw="flip"><span>Flip<small>Swap top and bottom</small></span></button>
      <p class="hint">Applies to the live view, photos and recordings. On a sideways camera, the camera's own person detection may miss more people.</p>
      <div class="field" style="margin-top:22px"><div class="lab">Night mode</div><div class="seg" data-seg="night">${["off", ...(k.night.auto ? ["auto"] : []), "on"].map(d => `<button data-v="${d}">${d[0].toUpperCase() + d.slice(1)}</button>`).join("")}</div>
      <p class="hint">${k.night.by === "camera" ? "Black and white, with more light from the sensor." : "Black and white, brightened by the Pi. This board can't raise its own light sensitivity from here yet."} In full darkness the room also needs an infrared lamp.</p></div>`;
  } else if (tab === "detect") {
    t.innerHTML = `<p class="soft">Loading…</p>`; drawDetect(c.id);
  } else {
    t.innerHTML = `<div class="field"><label class="lab" for="cam-name">Name</label><input type="text" id="cam-name" maxlength="40" value="${esc(c.name)}"></div>`
      + (c.push ? "" : `<button class="netrow" id="net" data-a="wifi"><span class="place"></span><span>Wi-Fi<small></small></span><i data-i="right"></i></button>`)
      + `<div class="field" id="fwbox"><div class="lab">Firmware</div><div id="fwb-now" aria-live="polite"><p class="soft">Loading…</p></div><details id="fwb-more" hidden><summary>Version history</summary><div id="fwb-list"></div></details></div>`
      + `<div class="field"><div class="lab">Pairing</div><p id="pairing" class="soft"></p></div><div class="field"><div class="lab">Connection</div><div class="btns">${connectButton}<button class="btn" data-a="restart">Restart camera</button></div><p class="hint" id="feed-hint"></p></div>`
      + (k.framesize ? `<div class="field"><label class="lab" for="f-size">Resolution</label><select id="f-size" data-sel="framesize">${k.framesize.options.map(o => `<option>${o}</option>`).join("")}</select><p class="hint">The new picture can take about 20 seconds to appear. The recording has a short gap meanwhile.</p><p class="err" hidden></p></div>` : "")
      + (k.quality ? `<div class="field"><label class="lab" for="f-q">Picture detail</label><select id="f-q" data-sel="quality"><option value="10">Best</option><option value="15">High</option><option value="25">Medium</option><option value="40">Low, smoothest on weak Wi-Fi</option></select></div>` : "")
      + (k.fps ? `<div class="field"><label class="lab" for="s-fps">Frame rate limit<output></output></label><input type="range" id="s-fps" data-k="fps" min="1" max="${k.fps.max}" step="1"></div>` : "")
      + `<div id="dev"></div><dl class="kv" id="kv"></dl><div class="btns" style="margin-top:20px"><button class="btn danger" data-a="remove">Remove from page</button></div>`;
    drawIcons(t); if (dev) startDev(c.id); drawFwBox(); loadFirmware();
  }
  syncViewer();
}
// A camera takes changes, updates and restarts only from the Pi it is paired with, and knows that Pi by its address.
function pairText(c) {
  const p = c.pairing, soon = "The Pi tries again every 30 seconds.", told = c.report_age_s == null ? "" : ` It last reported ${c.report_age_s < 90 ? c.report_age_s + " s" : Math.round(c.report_age_s / 60) + " min"} ago.`;
  if (c.push) return "This camera sends its pictures to the Pi by itself." + told;
  return !p?.state ? "Not known yet." : p.state === "ok" ? "Paired with this Pi." + told : p.state === "old" ? "This firmware remembers the Pi's address and can't be paired again. A newer version can."
    : p.state === "refused" ? `Paired with another device, which is still using it. ${soon} The camera changes over once the other one has been silent for a minute.`
    : c.online ? `The camera sends pictures but didn't answer when the Pi wanted to pair. ${soon}` : "The camera doesn't answer. The Pi pairs with it as soon as it's back.";
}
function syncViewer() {
  if (!open) return; const c = cam(open), v = $("#viewer"); if (!c || v.hidden) return;
  $(".vbar h2", v).textContent = c.name;
  facts($(".vbar p", v), [label(c), c.online ? `${Number(c.fps).toFixed(1)} fps` : "Offline", c.recording ? "Recording" : c.online && !c.updating && "Not recording", c.motion && "Motion"], c, true);
  const net = $("#net", v); if (net) { $("small", net).textContent = c.rssi ? `${signal(c.rssi).text}, ${c.rssi} dBm` : "Signal strength not known yet"; $(".place", net).replaceChildren(...(c.rssi ? [bars(c.rssi)] : [])) }
  const img = $(".stage img", v); play(img, c.online && !document.hidden ? src(c.id, "stream", { full: 1 }) : ""); img.hidden = !c.online;
  if (c.width) $(".stage", v).style.setProperty("--ar", `${c.width}/${c.height}`);
  $(".stage .dead", v).hidden = c.online; $(".stage .dead strong", v).textContent = deadTitle(c); $(".stage .dead span", v).textContent = deadText(c, true);
  const wait = !!(c.updating || c.restarting || connecting(c)), list = $(".stage .steps", v), html = stepList(c); $(".stage .dead .btns", v).hidden = wait;
  if (list.dataset.html !== html) { list.innerHTML = html; list.dataset.html = html } list.hidden = !html;
  $$("[data-a=connect]", v).forEach(b => b.disabled = wait); $$("[data-a=restart]", v).forEach(b => b.disabled = wait || !!whyNoRestart(c));
  if ($("#pairing", v)) $("#pairing", v).textContent = pairText(c);
  if ($("#feed-hint", v)) $("#feed-hint", v).textContent = c.restarting ? "Restarting…" : c.restart_error ? c.restart_error + "." : connecting(c) ? stepNow(c) + "…" : whyNoRestart(c) || "Restart connection tries one thing after the other until there are pictures: it finds the camera, opens its stream, has it join the Wi-Fi again, and restarts it if needed.";
  $("[data-a=night]", v).setAttribute("aria-pressed", val(c, "night") === "on"); $("[data-a=night] > span:last-child", v).textContent = nightText(c); $("[data-a=mirror]", v).setAttribute("aria-pressed", !!val(c, "mirror")); $("[data-a=photo]", v).disabled = !c.online;
  const p = matchPreset(c); $$("[data-preset]", v).forEach(b => b.setAttribute("aria-pressed", b.dataset.preset === p));
  $$("[data-k]", v).forEach(e => { const x = val(c, e.dataset.k) ?? 0; if (document.activeElement !== e || pending[c.id]?.[e.dataset.k] === undefined) e.value = x;
    const o = $("output", e.closest(".field")); if (o) o.textContent = e.dataset.k === "fps" ? x : x > 0 ? "+" + x : x; });
  $$("[data-seg]", v).forEach(s => $$("button", s).forEach(b => b.setAttribute("aria-pressed", b.dataset.v === String(val(c, s.dataset.seg)))));
  $$("[data-sw]", v).forEach(b => b.setAttribute("aria-checked", !!val(c, b.dataset.sw)));
  $$("[data-sel]", v).forEach(s => { if (document.activeElement === s) return; const x = val(c, s.dataset.sel); s.value = x; if (s.dataset.sel === "quality") s.value = [10, 15, 25, 40].reduce((a, b) => Math.abs(b - x) < Math.abs(a - x) ? b : a) });
  $$(".err", v).forEach(e => { const f = e.closest(".field").querySelector("[data-k],[data-sel]"), m = f && c.errors[f.dataset.k || f.dataset.sel]; if (!f) return; e.hidden = !m; e.textContent = m || "" });
  const kv = $("#kv", v);
  if (kv) kv.innerHTML = [["Camera ID", c.id], ...(c.push ? [["Wi-Fi", "Set over USB only"]] : []), ["Sensor", c.sensor || "Unknown"], ["Picture", c.width ? `${c.width} × ${c.height}` : "–"], ["Settings in step", c.errors.camera || c.errors.pi || (Object.keys(c.errors).length ? "Not all" : "Yes")],
    ...(dev ? [["Picture work on Pi", c.view_ms != null ? c.view_ms + " ms per frame" : "–"], ["Pi object check", c.pi_inference_ms ? Math.round(c.pi_inference_ms) + " ms" : "–"], ["Viewers", c.viewers ?? "–"], ["Pi processor", sys.cpu_pct != null ? sys.cpu_pct + " %" : "–"], ["Pi load", sys.load != null ? `${sys.load} on ${sys.cores} cores` : "–"], ["Pi temperature", sys.temp_c ? sys.temp_c + " °C" : "–"], ...boardRows] : [])]
    .map(([a, b]) => `<dt>${esc(a)}</dt><dd>${esc(b)}</dd>`).join("");
}

// ---------- detection (kept by the hub on port 8080) ----------
const ENGINES = { esp32: ["On the camera", "Runs on the ESP32 board"], k210: ["On the MaixDuino", "20 kinds of object"], pi: ["On the Pi", "80 kinds of object, uses a lot of the Pi's power"] };
async function drawDetect(id) {
  let h; try { h = (await api("/api/v1/cameras")).cameras.find(x => x.id === id) } catch (e) { h = null }
  if (open !== id || tab !== "detect") return; const c = cam(id), t = $("#tab");
  if (!h) { t.innerHTML = `<p>Detection settings are not available right now, because the camera hub on the Pi didn't answer.</p><div class="btns" style="margin-top:14px"><button class="btn" data-tab="detect">Try again</button></div>`; return }
  const list = Object.keys(ENGINES).filter(k => k === "pi" || (k === "k210") === c.push);
  t.innerHTML = list.map(k => { const e = h.engines[k]; return `<div class="field" data-e="${k}"><button class="sw" role="switch" data-ai="enabled" aria-checked="${!!e.enabled}"><span>${ENGINES[k][0]}<small>${ENGINES[k][1]}</small></span></button>
    <button class="sw" role="switch" data-ai="overlay" aria-checked="${e.overlay !== false}"><span>Draw boxes on the picture</span></button>
    <label class="lab" for="c-${k}">How sure it must be<output>${Math.round(e.confidence * 100)} %</output></label><input type="range" id="c-${k}" data-ai="confidence" min="10" max="95" step="5" value="${Math.round(e.confidence * 100)}"></div>` }).join("");
  const save = async () => {
    const engines = { ...h.engines };
    for (const f of $$("[data-e]", t)) engines[f.dataset.e] = { ...pick(h.engines[f.dataset.e]), enabled: $("[data-ai=enabled]", f).getAttribute("aria-checked") === "true", overlay: $("[data-ai=overlay]", f).getAttribute("aria-checked") === "true", confidence: $("[data-ai=confidence]", f).value / 100 };
    for (const k in engines) engines[k] = pick(engines[k]);
    try { await api(`/api/v1/cameras/${id}/ai`, { engines }) } catch (e) { toast("Not saved: " + e.message); drawDetect(id) }
  };
  const pick = e => ({ enabled: !!e.enabled, overlay: e.overlay !== false, confidence: e.confidence, classes: e.classes || [] });
  $$("button[data-ai]", t).forEach(b => b.onclick = () => { b.setAttribute("aria-checked", b.getAttribute("aria-checked") !== "true"); save() });
  $$("input[data-ai]", t).forEach(i => { i.oninput = () => $("output", i.closest(".field")).textContent = i.value + " %"; i.onchange = save });
}

// ---------- developer mode ----------
let devTimer, boardRows = [];
function startDev(id) {
  boardRows = [];
  $("#dev").innerHTML = `<canvas class="hist" width="640" height="260" role="img" aria-label="Histogram of the current picture"></canvas><div class="legend"><span style="--c:var(--soft)">Brightness</span><span style="--c:#e5484d">Red</span><span style="--c:#30a46c">Green</span><span style="--c:#3e8bff">Blue</span></div>`;
  const small = document.createElement("canvas"); small.width = 160; small.height = 120; const cx = small.getContext("2d", { willReadFrequently: true });
  let busy = false, n = 0;
  const tick = async () => {
    if (busy || document.hidden || !cam(id)?.online) return; busy = true;
    try {
      const im = await createImageBitmap(await (await fetch(src(id, "preview.jpg", { w: 160, clean: 1 }), { cache: "no-store" })).blob());
      cx.drawImage(im, 0, 0, 160, 120); drawHist(cx.getImageData(0, 0, 160, 120).data);
      if (n++ % 4 === 0) { const b = cam(id).push ? {} : await api(`/cam/${id}/board-status`).catch(() => ({})); 
        const L = { fw: "Firmware", rssi: "Wi-Fi signal", fps_camera: "Sensor frame rate", fps_sent: "Sent frame rate", jpeg_kb: "Picture size", gain: "Sensor gain", light: "Light level", free_heap: "Free memory", uptime_s: "Running for", dropped: "Dropped pictures", board: "Board", chip: "Chip" };
        const U = { rssi: " dBm", jpeg_kb: " KB", uptime_s: " s", free_heap: " bytes" };
        boardRows = Object.keys(L).filter(k => b[k] !== undefined).map(k => [L[k], b[k] + (U[k] || "")]) }
    } catch {} finally { busy = false }
  };
  tick(); devTimer = setInterval(tick, 700);
}
function drawHist(d) {
  const cv = $("canvas.hist"); if (!cv) return; const g = cv.getContext("2d"), H = [0, 1, 2, 3].map(() => new Float32Array(64));
  for (let i = 0; i < d.length; i += 4) { H[0][(d[i] * .299 + d[i + 1] * .587 + d[i + 2] * .114) >> 2]++; for (let j = 0; j < 3; j++) H[j + 1][d[i + j] >> 2]++ }
  const top = Math.max(...H.flatMap(h => [...h].slice(1, 63)), 1), css = getComputedStyle(document.documentElement);
  g.clearRect(0, 0, 640, 260);
  H.forEach((h, i) => { g.beginPath(); g.moveTo(0, 260); h.forEach((v, x) => g.lineTo(x * 640 / 63, 256 - Math.min(1, v / top) * 236)); g.lineTo(640, 260);
    g.strokeStyle = g.fillStyle = i ? ["#e5484d", "#30a46c", "#3e8bff"][i - 1] : css.getPropertyValue("--soft"); g.globalAlpha = i ? .12 : .3; g.fill(); g.globalAlpha = 1; g.lineWidth = 3; if (i) g.stroke() });
}

// ---------- zoom and swipe on the enlarged picture ----------
const zoom = {
  s: 1, x: 0, y: 0, pts: new Map(),
  reset() { this.s = 1; this.x = this.y = 0; this.pts.clear() },
  show(el) { const r = el.getBoundingClientRect(); this.x = Math.min(0, Math.max(r.width * (1 - this.s), this.x)); this.y = Math.min(0, Math.max(r.height * (1 - this.s), this.y));
    $("img", el).style.transform = this.s > 1 ? `translate(${this.x}px,${this.y}px) scale(${this.s})` : ""; const t = $(".zoomed", el); t.hidden = this.s <= 1; t.textContent = this.s.toFixed(1) + "×"; el.style.touchAction = this.s > 1 ? "none" : "" },
  at(el, cx, cy, s) { const r = el.getBoundingClientRect(), px = cx - r.left, py = cy - r.top; s = Math.min(8, Math.max(1, s)); this.x = px - (px - this.x) * s / this.s; this.y = py - (py - this.y) * s / this.s; this.s = s; this.show(el) },
  bind(el) {
    el.addEventListener("wheel", e => { e.preventDefault(); this.at(el, e.clientX, e.clientY, this.s * Math.exp(-e.deltaY / 400)) }, { passive: false });
    el.addEventListener("dblclick", e => { if (!e.target.closest("button")) this.at(el, e.clientX, e.clientY, this.s > 1 ? 1 : 2.5) });
    let start;
    el.addEventListener("pointerdown", e => { if (e.target.closest("button")) return; el.setPointerCapture(e.pointerId); this.pts.set(e.pointerId, [e.clientX, e.clientY]); start = [e.clientX, e.clientY, this.pts.size, e.pointerType] });
    el.addEventListener("pointermove", e => {
      const o = this.pts.get(e.pointerId); if (!o) return; const n = [e.clientX, e.clientY], other = [...this.pts].find(([i]) => i !== e.pointerId)?.[1];
      if (other) { const d = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]) || 1; this.at(el, (n[0] + other[0]) / 2, (n[1] + other[1]) / 2, this.s * d(n, other) / d(o, other)) }
      else if (this.s > 1) { this.x += n[0] - o[0]; this.y += n[1] - o[1]; this.show(el) }
      this.pts.set(e.pointerId, n);
    });
    const up = e => { if (!this.pts.delete(e.pointerId)) return; if (e.type === "pointerup" && start?.[2] === 1 && start[3] === "touch" && this.s === 1 && cams.length > 1) { const dx = e.clientX - start[0]; if (Math.abs(dx) > 70 && Math.abs(dx) > 2 * Math.abs(e.clientY - start[1])) step(dx < 0 ? 1 : -1) } };
    el.addEventListener("pointerup", up); el.addEventListener("pointercancel", up);
  } };
function fullscreen() {
  const s = $(".stage"); zoom.reset(); zoom.show(s);
  if (document.fullscreenElement) return document.exitFullscreen();
  if (s.classList.toggle("fill") && s.requestFullscreen) s.requestFullscreen().catch(() => {});      // iPhones have no real full screen: .fill covers the page
}
document.addEventListener("fullscreenchange", () => { if (!document.fullscreenElement) $(".stage")?.classList.remove("fill") });

// ---------- sheets ----------
function sheet(title, html) { const d = $("#sheet"); placeToasts(true); d.innerHTML = `<header><h2>${title}</h2><button class="round" data-close aria-label="Close"><i data-i="close"></i></button></header>${html}`; drawIcons(d); if (!d.open) d.showModal(); placeToasts(); return d }
$("#sheet").addEventListener("close", () => placeToasts(true));
$("#sheet").onclick = e => { if (e.target === e.currentTarget || e.target.closest("[data-close]")) e.currentTarget.close() };
async function recordings(c) {
  const d = sheet("Recordings", `<p class="soft">Loading…</p>`);
  try {
    const l = await api(`/cam/${c.id}/recordings`);
    d.lastElementChild.outerHTML = l.length ? `<div>${l.map(r => `<a class="rec" download href="/cam/${c.id}${esc(r.url)}"><span>${esc(new Date(r.modified).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }))}</span><span class="soft">${(r.size / 1e6).toFixed(0)} MB</span></a>`).join("")}</div>` : `<p>No recordings yet.</p>`;
  } catch (e) { d.lastElementChild.textContent = "Recordings could not be loaded: " + e.message }
}
function setTheme(t) { document.documentElement.dataset.theme = t; try { localStorage.theme = t } catch {} paintTheme() }
function paintTheme() { const dark = document.documentElement.dataset.theme === "dark"; $("#btn-theme i").innerHTML = icon(dark ? "sun" : "moon"); $("meta[name=theme-color]").content = dark ? "#20242c" : "#e9ecf2" }
$("#btn-theme").onclick = () => setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
$("#btn-settings").onclick = () => {
  sheet("Page settings", `<button class="sw" role="switch" id="sw-dark"><span>Dark mode<small>Turn off for the light look</small></span></button>
    <button class="sw" role="switch" id="sw-dev"><span>Developer mode<small>Adds a histogram and technical readings under Details</small></span></button>
    <button class="sw" role="switch" id="sw-snd"><span>Sound for new alerts</span></button><div class="btns" style="margin-top:14px"><button class="btn" id="btn-fw">Camera firmware</button></div><p class="hint" id="pi-line"></p>`);
  $("#btn-fw").onclick = firmwareSheet;
  const paint = () => { $("#sw-dark").setAttribute("aria-checked", document.documentElement.dataset.theme === "dark"); $("#sw-dev").setAttribute("aria-checked", dev); $("#sw-snd").setAttribute("aria-checked", store.get("sound", true)) };
  $("#sw-dark").onclick = () => { $("#btn-theme").onclick(); paint() };
  $("#sw-dev").onclick = () => { dev = !dev; store.set("dev", dev); paint(); if (open && tab === "info") drawTab() };
  $("#sw-snd").onclick = () => { store.set("sound", !store.get("sound", true)); paint() };
  if (sys.load != null) $("#pi-line").textContent = `Raspberry Pi: ${[sys.cpu_pct != null && `processor ${sys.cpu_pct} %`, sys.temp_c && `${sys.temp_c} °C`, sys.disk_total_gb && `${sys.disk_free_gb} of ${sys.disk_total_gb} GB free`].filter(Boolean).join(", ")}`;
  paint();
};

// ---------- camera firmware (fw_update.py on the Pi) ----------
let fw = null, fwTimer, fwBusy = "";
const STATES = { waiting: "Waiting", searching: "Looking for a finished firmware", building: "Building the firmware", pausing: "Pausing the recording", sending: "Sending", resuming: "Waiting for the picture", restarting: "Restarting", checking: "Testing the new version", done: "Updated", failed: "Failed", skipped: "Not updated" };
const stateText = j => [STATES[j.state] + (j.percent != null && ["building", "sending"].includes(j.state) ? ` ${j.percent} %` : ""), j.text].filter(Boolean).join(". ");
const fwOpen = () => $("#sheet").open && $("#fw"), newsOpen = () => $("#sheet").open && $("#notes");
const fwName = c => cam(c.id)?.name || c.name;
const fwOffers = () => (fw?.cameras || []).filter(c => cam(c.id) && c.can_update && c.update), fwKey = c => c.id + ":" + c.update.version;
const fwJob = c => { const j = fw.job?.cameras[c.id]; if (!j || fw.job.setup) return null; if (fw.job.state === "running") return j;
  return Date.now() / 1000 - fw.job.finished < (j.state === "done" ? 120 : 3600) && !(c.update && (j.state === "done" || c.update.version !== fw.job.file.version)) ? j : null };
const STEPS = [["pausing", "Pause the recording"], ["sending", "Send the new version"], ["restarting", "Restart and test it"], ["resuming", "Back in service"]];
function fwSteps(j) {
  const at = j.state === "done" ? 4 : j.state === "checking" ? 2 : STEPS.findIndex(s => s[0] === j.state);
  return `<ol class="steps">${STEPS.map(([k, t], i) => `<li class="${i < at ? "ok" : i === at ? "now" : ""}" ${i === at ? 'aria-current="step"' : ""}>${t}${i === at && k === "sending" ? ` <b>${j.percent || 0} %</b>` : ""}${i < at ? `<span class="vh"> (finished)</span>` : ""}</li>`).join("")}</ol>`;
}
function firmwareSheet() { sheet("Camera firmware", `<div id="fw"><p class="soft">Loading…</p></div>`); clearTimeout(fwTimer); loadFirmware() }
async function loadFirmware() {
  if (!loaded) { clearTimeout(fwTimer); fwTimer = setTimeout(loadFirmware, 1000); return }
  let error; try { fw = await api("/api/v1/firmware") } catch (e) { error = e.message }
  clearTimeout(fwTimer); fwTimer = setTimeout(loadFirmware, fw?.job?.state === "running" ? 1000 : fwOpen() || newsOpen() || $("#fwbox") ? 8000 : 60000);
  if (fw) fwNews();
  drawFwBox(error);
  if (!fwOpen()) return;
  if (error && !fw) $("#fw").innerHTML = `<p>Firmware information could not be loaded: ${esc(error)}</p>`; else drawFirmware();
}
let fwLast = null;       // the job as it was at the last look
function fwNews() {
  const told = store.get("fwtold", []), fresh = fwOffers().filter(c => !told.includes(fwKey(c)) && !dismissed.has(noteKey("fw", fwKey(c))));
  if (fresh.length) { store.set("fwtold", [...told, ...fresh.map(fwKey)].slice(-40)); if (!newsOpen()) toast(`New firmware for ${fwName(fresh[0])}. Tap to see it.`, notifications) }
  const j = fw.job;
  if (fwLast === "running" && j && j.state !== "running" && !j.setup && !newsOpen() && !fwOpen()) toast(j.state === "done" ? `${Object.keys(j.cameras).map(id => cam(id)?.name || id).join(", ")}: updated to ${j.file.version}` : "The firmware update failed. Tap to see why.", notifications);
  fwLast = j?.state; drawBell(); drawNotes();
}
// What the notifications say about one camera's firmware: a running or finished update, else a new version. Null: nothing.
function fwNote(c) {
  const run = fw.job?.state === "running", name = esc(fwName(c)); let j = fwJob(c);
  const going = j && run && !["done", "failed", "skipped"].includes(j.state), done = j && noteKey("fwjob", c.id, fw.job.file.version, Math.round(fw.job.finished || fw.job.started));
  if (j && !going && dismissed.has(done)) j = null;
  if (!j && !(c.can_update && c.update)) return null;
  const v = esc(j ? fw.job.file.version : c.update.version), again = !run && c.can_update && c.update && j?.state !== "done";
  const [head, text] = !j ? [`New firmware for ${name}`, `Version ${v} is ready. The camera runs ${esc(c.version)}.`]
    : j.state === "done" ? [`${name} is updated`, `It runs ${v} now. ${j.text ? esc(j.text) + "." : "The picture is back and recording goes on."}`]
    : j.state === "failed" ? [`${name} was not updated`, esc(j.text)]
    : j.state === "skipped" ? [`${name} was not updated`, "The update stopped at another camera."]
    : [`Updating ${name} to ${v}`, ["searching", "building"].includes(j.state) ? esc(stateText(j)) + ". Recording goes on meanwhile." : j.state === "waiting" ? "Waiting for the camera before it." : "Keep the camera powered. You can close this page."];
  return { key: going ? noteKey("fwrun", c.id) : j ? done : noteKey("fw", fwKey(c)), t: (j ? fw.job.finished || fw.job.started : 0) * 1000, fixed: !!going, fresh: !j && !store.get("fwseen", []).includes(fwKey(c)), label: head,
    html: `<div class="nbox"><strong>${head}</strong><span class="${j?.state === "failed" ? "err" : "soft"}">${text}</span>${going ? fwSteps(j) + (j.state === "sending" ? `<progress max="100" value="${j.percent || 0}" aria-label="Sent"></progress>` : "") : ""}
      ${again ? `<div class="btns"><button class="btn main" data-up="${esc(c.id)}" data-file="${esc(c.update.file)}" ${fwBusy ? "disabled" : ""}>${j ? "Try again" : "Update firmware"}</button></div>${j ? "" : `<p class="hint">${c.update.file.startsWith("build:") ? "The Pi may have to build it first, which can take 20 minutes. " : ""}Recording pauses while it installs, about a minute or two, and starts again by itself. If the new version doesn't work, the camera goes back to its old one.</p>`}` : ""}</div>` };
}
// ---------- one camera's versions, under Details ----------
const fwDay = t => new Date(t * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }), fwCheck = {};      // fwCheck: camera -> what the last check said
const HOW = { update: "Updated from this page", setup: "Installed when the camera was added", seen: "Found on the camera, not installed from this page" };
function drawFwBox(error) {
  const box = $("#fwbox"); if (!box) return; const c = fw?.cameras.find(x => x.id === open);
  if (!c) { if (fw || error) put($("#fwb-now"), `<p class="soft">${fw ? "Nothing known about this camera's firmware." : "Firmware information could not be loaded: " + esc(error)}</p>`); return }
  const run = fw.job?.state === "running", j = fwJob(c), mine = j && run && !["done", "failed", "skipped"].includes(j.state), k = fwCheck[c.id], lock = run || k?.busy ? "disabled" : "", u = !mine && c.can_update && c.update;
  put($("#fwb-now"), `<div class="fwver"><strong>${c.version ? "Version " + esc(c.version) : "Version unknown"}</strong><span class="soft">${esc([c.since && `On the camera since ${fwDay(c.since)}`, c.note].filter(Boolean).join(" · "))}</span></div>`
    + (mine ? `<div class="join"><strong>Updating to ${esc(fw.job.file.version)}</strong><span class="soft">${["searching", "building", "waiting"].includes(j.state) ? esc(stateText(j)) : "Keep the camera powered. You can close this page."}</span>${fwSteps(j)}${j.state === "sending" ? `<progress max="100" value="${j.percent || 0}" aria-label="Sent"></progress>` : ""}</div>`
      : j ? `<p class="${j.state === "failed" ? "err" : "soft"}">${j.state === "done" ? `Updated to ${esc(fw.job.file.version)}. ${j.text ? esc(j.text) + "." : ""}` : `Not updated to ${esc(fw.job.file.version)}: ${esc(j.text)}`}</p>` : "")
    + (c.can_update ? `<div class="btns"><button class="btn" data-check="${esc(c.id)}" ${lock}>${k?.busy ? `<span class="spin"></span>Checking…` : "Check for updates"}</button></div>` : "")
    + (k?.err ? `<p class="err">${esc(k.err)}</p>` : mine || !c.can_update || !(k?.text || c.checked) ? "" : `<p class="hint">${u ? "" : esc(k?.text || "No newer version found.")} ${c.checked ? `Last looked on GitHub ${fwDay(c.checked)}.` : ""}</p>`)
    + (u ? `<div class="join"><strong>Version ${esc(u.version)} is available</strong><span class="soft">${u.file.startsWith("build:") ? "The Pi may have to build it first, which can take 20 minutes. " : ""}Recording pauses while it installs, about a minute or two. If the new version doesn't work, the camera goes back to ${esc(c.version)}.</span><div class="btns"><button class="btn main" data-up="${esc(c.id)}" data-file="${esc(u.file)}" ${lock}>Update firmware</button></div></div>` : ""));
  const other = c.stored.filter(f => !f.running && f.file !== c.update?.file);
  $("#fwb-more").hidden = !c.history.length && !other.length;
  put($("#fwb-list"), (c.history.length ? `<ol class="fwhist">${c.history.map(h => `<li class="${h.how === "failed" ? "bad" : ""}"><strong>${esc(h.version)}</strong><span class="soft">${fwDay(h.at)}</span><span class="${h.how === "failed" ? "err" : "soft"}">${h.how === "failed" ? "Not installed" + (h.text ? ": " + esc(h.text) : "") : HOW[h.how] || ""}</span></li>`).join("")}</ol>` : "")
    + (other.length ? `<h3>Other versions kept on the Pi</h3>${other.map(f => `<div class="fwcam"><div><strong>${esc(f.version)}</strong><span class="soft">Kept since ${fwDay(f.added)}</span></div>${c.can_update ? `<button class="btn" data-up="${esc(c.id)}" data-file="${esc(f.file)}" data-ask="Tap again to install" ${lock}>Install</button>` : ""}</div>`).join("")}` : ""));
}
async function fwLook(id) {
  fwCheck[id] = { busy: true }; drawFwBox();
  try {
    const r = await fwPost("/check", { camera: id }); fw = r; const c = r.cameras.find(x => x.id === id);
    if (c.update) for (const k of ["fwtold", "fwseen"]) store.set(k, [...store.get(k, []), fwKey(c)].slice(-40));      // it is listed right here
    fwCheck[id] = r.github ? { text: c.update ? "" : `${c.version} is the newest version.` } : { err: `GitHub could not be reached. ${c.update ? "The Pi already has a newer version:" : `The Pi itself has nothing newer than ${c.version}.`}` };
  } catch (e) { fwCheck[id] = { err: e.message } }
  loadFirmware();
}
let fwFiles = false;       // is the list of files unfolded?
function drawFirmware() {
  const box = $("#fw"), run = fw.job?.state === "running", lock = run || fwBusy ? "disabled" : "";
  const newest = fw.files.filter(f => fw.cameras.filter(c => c.can_update && c.update?.file === f.id).length > 1);
  const place = f => { const on = fw.cameras.filter(c => c.build === f.build && c.board === f.board), to = fw.cameras.filter(c => c.update?.file === f.id), like = fw.cameras.some(c => c.board === f.board);
    return on.length ? "On " + on.map(fwName).join(", ") : to.length ? "Newer, for " + to.map(fwName).join(", ") : like ? "Older version" : "For other boards" };
  box.innerHTML = fw.cameras.map(c => {
    const j = fw.job?.cameras[c.id], show = j && (run || fwJob(c));
    return `<div class="fwcam"><div><strong>${esc(cam(c.id)?.name || c.name)}</strong><span class="soft">${esc([c.version && "Version " + c.version, c.note].filter(Boolean).join(" · ") || "Version unknown")}</span>
      ${show && run && STEPS.some(s => s[0] === j.state) || j?.state === "checking" ? fwSteps(j) : ""}${show ? `<span class="${j.state === "failed" ? "err" : "soft"}">${esc(stateText(j))}</span>${j.state === "sending" || j.state === "building" ? `<progress max="100" value="${j.percent || 0}"></progress>` : ""}` : ""}</div>
      ${c.can_update && c.update ? `<button class="btn main" data-up="${esc(c.id)}" data-file="${esc(c.update.file)}" ${lock}>Update to ${esc(c.update.version)}</button>` : ""}</div>` }).join("")
    + newest.map(f => `<div class="btns" style="margin:14px 0"><button class="btn main" data-up="all" data-file="${esc(f.id)}" ${lock}>Update all ${esc(f.board)} cameras to ${esc(f.version)}</button></div>`).join("")
    + `<details id="fw-files" ${fwFiles ? "open" : ""}><summary>Files kept on the Pi (${fw.files.length})</summary>${fw.files.map(f => `<div class="fwcam"><div><strong>${esc(f.version)}</strong><span>${esc(place(f))}</span><span class="soft">${f.made_for ? `Made for ${esc(f.made_for)}` : esc(f.board)} · ${(f.size / 1e6).toFixed(1)} MB · ${esc(new Date(f.added * 1000).toLocaleDateString([], { dateStyle: "medium" }))}</span></div><button class="btn" data-del="${esc(f.id)}" aria-label="Delete ${esc(f.version)}" ${lock}>Delete</button></div>`).join("") || `<p class="soft">None yet.</p>`}`
    + `<div class="btns" style="margin-top:14px"><label class="btn">${esc(fwBusy || "Add a .bin file")}<input type="file" id="fw-file" accept=".bin" class="hidden-file" ${lock}></label></div></details>`
    + `<p class="hint">Cameras update one at a time. Recording pauses meanwhile and starts again by itself. If a new version doesn't work, the camera goes back to its old one. Files stay on the Pi until you delete them. Each camera's history is under its Details.</p>`;
  $("#fw-files").ontoggle = e => fwFiles = e.target.open;
}
async function fwPost(path, body, raw, base = "/api/v1/firmware") {
  const r = await fetch(base + path, { method: "POST", headers: { "Content-Type": raw ? "application/octet-stream" : "application/json" }, body: raw ? body : JSON.stringify(body) });
  const x = await r.json().catch(() => ({}));
  if (!r.ok) throw Error(x.error || `the Pi answered ${r.status}`);
  return x;
}
$("#sheet").addEventListener("change", async e => {
  const f = e.target.id === "fw-file" && e.target.files[0]; if (!f) return;
  fwBusy = "Uploading…"; drawFirmware();
  try { const r = await fwPost("/files", f, true); toast(`Added ${r.file.version} for ${r.file.board}`) } catch (x) { toast("Not added: " + x.message) }
  fwBusy = ""; loadFirmware();
});
for (const area of ["#sheet", "#viewer"]) $(area).addEventListener("click", async e => {
  const b = e.target.closest("[data-up],[data-del],[data-check]"); if (!b || b.disabled) return;
  if (b.dataset.check) return fwLook(b.dataset.check);
  const ask = b.dataset.del ? "Tap again to delete" : b.dataset.ask;
  if (ask && !b.dataset.sure) { b.dataset.sure = 1; b.textContent = ask; return }
  b.disabled = true;
  try { await (b.dataset.del ? fwPost("/files/delete", { file: b.dataset.del }) : fwPost("/update", { file: b.dataset.file, cameras: b.dataset.up === "all" ? "all" : [b.dataset.up] })) } catch (x) { toast(x.message) }
  loadFirmware();
});

// ---------- set up a new camera (setup_camera.py on the Pi) ----------
// The board runs a small starter firmware and tells what hardware it has. Steps: 0 find, 1 hardware, 2 name and picture, 3 check and install.
let su = null, suTested = true, suStep = 0, suId = "", suPick = {}, suBusy = "", suError = "", suTimer;
const suOpen = () => $("#sheet").open && $("#su"), suBoard = () => su?.boards.find(b => b.id === suId);
const suPost = (path, body) => fwPost(path, body, false, "/api/v1/setup");
const options = (list, value) => list.map(o => `<option value="${esc(o.value)}" ${String(o.value) === String(value) ? "selected" : ""}>${esc(o.label)}${o.tried === false ? " (not tested yet)" : ""}</option>`).join("");
const seg = (k, list) => `<div class="seg">${list.map(([v, t]) => `<button data-su="${k}" data-v="${v}" aria-pressed="${String(suPick[k]) === String(v)}">${t}</button>`).join("")}</div>`;
const DETAIL = [{ value: 10, label: "Best" }, { value: 15, label: "High" }, { value: 25, label: "Medium" }, { value: 40, label: "Low, smoothest on weak Wi-Fi" }];
async function setupSheet() {
  suStep = 0; suId = suError = ""; sheet("Add camera assets", `<div id="su"></div>`); drawSetup();
  let job; try { ({ job } = await api("/api/v1/setup")) } catch {}
  if (!suOpen() || suStep) return;
  if (job?.state !== "running") return findBoards();
  // A build takes minutes and goes on when the page is closed, so show it again.
  const ids = Object.keys(job.cameras); suId = ids.find(i => !["done", "failed", "skipped", "waiting"].includes(job.cameras[i].state)) || ids[0];
  suPick = { name: job.cameras[suId]?.name || cam(suId)?.name || "" }; su = { boards: [], job }; suStep = 4; drawSetup(); watchSetup();
}
const pinList = b => { const p = b.wiring.pins || []; return Array.isArray(p) ? p : Object.entries(p).map(([name, value]) => ({ name, value })) };
function badPins(b) {
  const max = /S3/.test(b.facts[0]?.value) ? 48 : 39, used = {};
  for (const { name, label } of pinList(b)) {
    const v = suPick.pins[name], n = label || name.toUpperCase();
    if (!Number.isInteger(v) || v < -1 || v > max) return `${n}: enter a pin number from 0 to ${max}, or -1 if it is not connected`;
    if (v >= 0 && used[v]) return `${n} and ${used[v]} have the same pin number`;
    used[v] = n;
  }
}
const testWiring = body => suRun("Taking a test picture with this wiring. This can take 20 seconds.", async () => {
  const r = await suPost(`/${suId}/test`, body), n = r.board || r; su.boards = su.boards.map(x => x.id === suId ? n : x); suTested = true;
  // What fits can change with the test. Keep the person's own choice, else take what the Pi now recommends.
  if (!suPick.chose || !n.firmware.choices.some(o => o.value === suPick.firmware)) suPick.firmware = n.firmware.value;
});
async function suRun(text, job) {
  suBusy = text; suError = ""; drawSetup();
  try { await job() } catch (e) { suError = e.message }
  suBusy = ""; if (suOpen()) drawSetup();
}
const findBoards = () => suRun("Looking for new boards. This takes about 10 seconds.", async () => { su = await suPost("/scan", {}) });
function pickBoard(id) {
  suId = id; const b = suBoard(); suStep = 1; suError = ""; suTested = true;
  suPick = { pins: Object.fromEntries(pinList(b).map(p => [p.name, p.value])), wiring: b.wiring.value, firmware: b.firmware.value, name: cam(id)?.name || "", rotate: 0, mirror: false, flip: false, night: "auto", framesize: "XGA", quality: 10 };
}
const suImage = b => /^(\/|data:image\/)/.test(b.camera.picture || "") ? `<div class="su-pic"><img alt="Test picture from the new camera" src="${esc(b.camera.picture)}" style="transform:${suStep > 1 ? `scale(${suPick.mirror ? -1 : 1},${suPick.flip ? -1 : 1}) rotate(${suPick.rotate}deg)${suPick.rotate % 180 ? " scale(.75)" : ""}` : "none"}"></div>` : "";
function drawSetup() {
  const box = $("#su"); if (!box) return; const b = suBoard(), wait = suBusy ? "disabled" : "";
  const note = (suBusy ? `<p class="soft busy" role="status"><i class="spin" aria-hidden="true"></i>${esc(suBusy)}</p>` : "") + (suError ? `<p class="err" role="alert">${esc(suError)}</p>` : "");
  const nav = (next, ok = true) => `<div class="btns su-nav"><button class="btn" data-su-go="${suStep - 1}" ${wait}>Back</button><button class="btn main" data-su-go="${suStep + 1}" ${wait || (ok ? "" : "disabled")}>${next}</button></div>`;
  const head = suStep ? `<p class="su-step">Step ${suStep} of 3</p>` : "";
  if (suStep === 4) return drawSetupJob(box);
  if (!suStep || !b) {
    suStep = 0;
    // While a search runs, nothing from the search before is shown.
    const found = suBusy ? [] : su?.boards || [], gone = suBusy ? [] : removed.filter(x => !found.some(f => f.id === x.id));
    const no = suBusy ? [] : refused.filter(x => !found.some(f => f.id === x.camera));
    const last = !suBusy && su?.job?.state !== "running" && Date.now() / 1000 - su?.job?.finished < 3600 ? Object.entries(su.job.cameras).filter(([, j]) => j.state === "failed") : [];
    const row = (name, info) => el("div", {}, el("strong", {}, name), el("span", { className: "soft" }, info));
    const button = (text, data, more) => el("button", { className: "btn", ...more, dataset: data }, text);
    box.replaceChildren(
      ...(suBusy ? [el("p", { className: "soft busy", role: "status" }, el("i", { className: "spin", ariaHidden: "true" }), suBusy)] : []),
      ...(suError ? [el("p", { className: "err", role: "alert" }, suError)] : []),
      ...last.map(([id, j]) => el("p", { className: "err" }, `${cam(id)?.name || j.name || id}: ${stateText(j)}`)),
      ...found.map(x => el("button", { className: "fwcam su-board", dataset: { board: x.id } },
        row(cam(x.id)?.name || x.id, [x.facts[0]?.value, x.camera.sensor, x.address].filter(Boolean).join(" · ")), el("i", { dataset: { i: "right" } }))),
      ...(su && !found.length && !suBusy ? [el("p", {}, "No new board found.")] : []),
      ...(gone.length ? [el("h3", {}, "Removed from this page")] : []),
      ...gone.map(x => el("div", { className: "fwcam" },
        row(x.name, !x.online ? "Offline, no picture" : x.recording ? "Still recording on the Pi" : "Not recording"), button("Put back", { restore: x.id }))),
      ...(no.length ? [el("h3", {}, "Refused earlier")] : []),
      ...no.map(x => el("div", { className: "fwcam" }, row(x.camera, `Last seen at ${x.ip}`), button("Allow", { pair: x.camera, d: "approved" }))),
      el("h3", {}, "Your camera is not listed?"),
      el("ol", { className: "su-list" },
        el("li", {}, "Put the starter firmware on it once by USB."),
        el("li", {}, "Join its Wi-Fi network ", el("strong", {}, "ESP32CAM-Setup"), " with your phone and choose your home Wi-Fi. It then shows you its own address."),
        el("li", {}, "Come back here and search again.")),
      el("div", { className: "btns" }, button("Search again", { suScan: "" }, { disabled: !!suBusy })));
    drawIcons(box);
  } else if (suStep === 1) {
    const own = suPick.wiring === "custom", f = b.firmware.choices.find(o => o.value === suPick.firmware);
    box.innerHTML = `${head}<h3>Check the hardware</h3>${suImage(b)}${b.camera.problem ? `<p class="err">${esc(b.camera.problem)}</p>` : ""}${b.problem ? `<p class="err">${esc(b.problem)}</p>` : ""}
      <dl class="kv">${b.address ? `<dt>Address</dt><dd><a href="http://${esc(b.address)}/" target="_blank" rel="noopener">${esc(b.address)}</a></dd>` : ""}${b.facts.map(f => `<dt>${esc(f.label)}</dt><dd>${esc(f.value)}</dd>`).join("")}</dl>
      <div class="field"><label class="lab" for="su-w">Board wiring</label><select id="su-w" data-su-sel="wiring" ${wait}>${options(b.wiring.choices, suPick.wiring)}</select><p class="hint">${own ? "You find the numbers in the pin table of your board's maker. Enter -1 for a pin that is not connected." : "Choosing another one takes a new test picture."}</p></div>
      ${own ? `<div class="su-pins">${pinList(b).map(p => `<label>${esc(p.label || p.name.toUpperCase())}<input type="number" inputmode="text" min="-1" max="48" data-pin="${esc(p.name)}" value="${esc(suPick.pins[p.name] ?? "")}" ${wait}></label>`).join("")}</div><div class="btns" style="margin:12px 0 20px"><button class="btn" data-su-pins ${wait}>Take a test picture</button></div>` : ""}
      <div class="field"><label class="lab" for="su-f">Firmware</label><select id="su-f" data-su-sel="firmware" ${wait}>${options(b.firmware.choices, suPick.firmware)}</select>${f?.note ? `<p class="hint">${esc(f.note)}</p>` : ""}</div>${note}${nav("Next", b.ready && suTested)}`;
  } else if (suStep === 2) {
    box.innerHTML = `${head}<h3>Name and picture</h3>${suImage(b)}
      <div class="field"><label class="lab" for="su-n">Camera name</label><input type="text" id="su-n" maxlength="40" value="${esc(suPick.name)}" placeholder="For example Front door"></div>
      ${turnButtons()}
      <button class="sw" role="switch" data-su="mirror" aria-checked="${suPick.mirror}"><span>Mirror<small>Swap left and right</small></span></button><button class="sw" role="switch" data-su="flip" aria-checked="${suPick.flip}"><span>Flip<small>Swap top and bottom</small></span></button>
      <div class="field"><div class="lab">Night mode</div>${seg("night", [["off", "Off"], ["auto", "Auto"], ["on", "On"]])}</div>
      <div class="field"><label class="lab" for="su-r">Resolution</label><select id="su-r" data-su-sel="framesize">${options([["VGA", "640 × 480"], ["SVGA", "800 × 600"], ["XGA", "1024 × 768 (recommended)"], ["HD", "1280 × 720"], ["SXGA", "1280 × 1024"], ["UXGA", "1600 × 1200"]].map(([value, label]) => ({ value, label })), suPick.framesize)}</select></div>
      <div class="field"><label class="lab" for="su-q">Picture detail</label><select id="su-q" data-su-sel="quality">${options(DETAIL, suPick.quality)}</select><p class="hint">You can change all of this later.</p></div>${note}${nav("Next")}`;
  } else {
    const of = (l, v) => l.find(o => String(o.value) === String(v))?.label || "–";
    box.innerHTML = `${head}<h3>Install the firmware</h3><dl class="kv">${[["Name", suPick.name.trim() || b.id], ["Board wiring", of(b.wiring.choices, suPick.wiring)], ["Camera module", b.camera.sensor || "Unknown"], ["Firmware", of(b.firmware.choices, suPick.firmware)],
        ["Position", [{ 90: "Turned right", 180: "Upside down", 270: "Turned left" }[turned(0, suPick.rotate, suPick.mirror !== suPick.flip)], suPick.mirror && "mirrored", suPick.flip && "flipped"].filter(Boolean).join(", ") || "As it is"], ["Night mode", suPick.night[0].toUpperCase() + suPick.night.slice(1)], ["Picture", `${suPick.framesize}, ${of(DETAIL, suPick.quality).split(",")[0].toLowerCase()} detail`]].map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("")}</dl>
      <p class="hint">${suPick.firmware === "build" ? "Keep the board powered. If the Pi has to build the firmware first, it can take up to 20 minutes. You can close this page and come back." : "Keep the board powered. It takes about a minute and restarts by itself."}</p>${note}${nav("Update firmware")}`;
  }
}
function drawSetupJob(box) {
  const j = su?.job?.cameras[suId], run = su?.job?.state === "running";
  const lost = !j && su && su.job !== undefined && !run, moving = !j || ["searching", "restarting", "checking"].includes(j.state) || (j.state === "building" && j.percent == null);
  const text = j ? stateText(j) : lost ? "This setup is not running any more. The Pi may have restarted. Search again to repeat it." : "Starting";
  box.innerHTML = `<h3>${esc(suPick.name.trim() || suId)}</h3><p role="status" class="${j?.state === "failed" ? "err" : ""}">${esc(text)}</p><progress max="100" ${moving ? "" : `value="${j.state === "done" ? 100 : j.percent || 0}"`} ${j?.state === "failed" || lost ? "hidden" : ""}></progress>
    ${j?.state === "searching" || j?.state === "building" ? `<p class="hint">You can close this page. The Pi carries on, and "Add camera assets" shows the progress again.</p>` : ""}
    ${j?.state === "done" ? `<p>The camera is ready. It appears on the home page within about a minute.</p>` : ""}${suError ? `<p class="err">${esc(suError)}</p>` : ""}
    ${!run && (j || lost) ? `<div class="btns su-nav">${j?.state === "done" ? `<button class="btn main" data-close>Done</button>` : `<button class="btn" data-su-scan>Search again</button>`}</div>` : ""}`;
}
async function watchSetup() {
  clearTimeout(suTimer); if (!suOpen() || suStep !== 4) return;
  try { su = await api("/api/v1/setup"); suError = "" } catch (e) { suError = e.message }
  drawSetup(); if (su?.job?.state === "running" || suError) suTimer = setTimeout(watchSetup, 1000);
}
async function suGo(n) {
  if (n < 4) { suStep = n; suError = ""; drawSetup(); $("#sheet").scrollTop = 0; return }
  let ok = false;
  await suRun("Starting…", async () => {
    const { wiring, pins, firmware, name, chose, ...settings } = suPick;
    await suPost(`/${suId}/install`, { wiring, ...(wiring === "custom" ? { pins } : {}), firmware, name: name.trim(), settings }); ok = true;
  });
  if (ok) { suStep = 4; su.job = undefined; drawSetup(); watchSetup() }
}
$("#btn-add").onclick = setupSheet;
$("#sheet").addEventListener("click", async e => {
  const again = e.target.closest("[data-restart]"); if (again) { $("#sheet").close(); return restartCam(again.dataset.restart) }
  const b = e.target.closest("[data-remove],[data-restore]"); if (!b) return; b.disabled = true;
  try { await api(`/api/v2/cameras/${b.dataset.remove || b.dataset.restore}/removed`, { removed: !!b.dataset.remove }); $("#sheet").close(); if (b.dataset.remove) location.hash = ""; await poll() } catch (x) { toast("Not changed: " + x.message); b.disabled = false }
});
$("#sheet").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b || !$("#su")) return; const d = b.dataset;
  if (d.board) { pickBoard(d.board); drawSetup() }
  else if (d.suScan !== undefined) { suStep = 0; findBoards() }
  else if (d.suGo) suGo(+d.suGo);
  else if (d.suPins !== undefined) { suError = badPins(suBoard()) || ""; if (suError) drawSetup(); else testWiring({ wiring: "custom", pins: suPick.pins }) }
  else if (d.turn) { suPick.rotate = turned(suPick.rotate, d.turn, suPick.mirror !== suPick.flip); const top = $("#sheet").scrollTop; drawSetup(); $("#sheet").scrollTop = top; $(`#su [data-turn="${d.turn}"]`).focus({ preventScroll: true }) }
  else if (d.su) { suPick[d.su] = d.v === undefined ? !suPick[d.su] : d.v; const top = $("#sheet").scrollTop; drawSetup(); $("#sheet").scrollTop = top; $(`[data-su="${d.su}"]${d.v === undefined ? "" : `[data-v="${d.v}"]`}`).focus({ preventScroll: true }) }
});
$("#sheet").addEventListener("input", e => { if (e.target.id === "su-n") suPick.name = e.target.value;
  const pin = e.target.dataset.pin; if (!pin) return;
  suPick.pins[pin] = e.target.value === "" ? null : +e.target.value; suTested = false; $('#su [data-su-go="2"]').disabled = true;      // a changed pin needs a new test picture
});
$("#sheet").addEventListener("change", e => {
  const k = e.target.dataset.suSel; if (!k) return;
  const list = k === "wiring" || k === "firmware" ? suBoard()[k].choices : null, v = list ? list.find(o => String(o.value) === e.target.value).value : k === "quality" ? +e.target.value : e.target.value;
  suPick[k] = v;
  if (k === "firmware") { suPick.chose = true; drawSetup() }
  if (k !== "wiring") return;
  if (v === "custom") { suTested = false; suError = ""; drawSetup() } else testWiring({ wiring: v });
});

// ---------- Wi-Fi of a camera (wifi_networks.py on the Pi; the camera keeps the networks) ----------
let wf = null, wfTimer, wfBusy = false;        // wf: { id, data }
const WF_WHY = { password: "The password was not accepted.", missing: "The camera could not find this network. It uses 2.4 GHz networks only.", no_address: "The network gave the camera no address.",
  no_pi: "The Pi could not reach the camera there. Both must be on the same home network.", failed: "The connection did not hold.", lost: "The camera has not come back yet. It keeps trying its saved networks by itself." };
const WF_LAST = { ok: "Worked last time", new: "Not tried yet", password: "Password not accepted", missing: "Not found last time", no_address: "Gave no address", no_pi: "Pi not reachable from there", failed: "Connection did not hold" };
const WF_STEP = { ok: "ok", running: "now", failed: "bad", skipped: "bad", waiting: "" };
const WF_SKIP = { unsaved: "This network is not saved on it yet. Add it below with “Also save it on”.", away: "Doesn't answer, left as it is", old: "Its firmware can't change networks yet", stopped: "Left as it is, because the camera before it didn't get there" };
const wfOpen = () => $("#sheet").open && $("#wf") && wf;
const wfUrl = () => `/api/v2/cameras/${wf.id}/wifi`;
function put(box, html) { if (box.dataset.html !== html) { box.innerHTML = html; box.dataset.html = html; $$("[data-rssi]", box).forEach(e => e.replaceWith(bars(+e.dataset.rssi))) } }
const barsAt = r => r ? `<span data-rssi="${Number(r)}"></span>` : "";
function wifiSheet(c) {
  wf = { id: c.id, data: null };
  const others = cams.filter(x => x.id !== c.id && !x.push);
  sheet(`Wi-Fi of ${esc(c.name)}`, `<div id="wf"><div id="wf-now"><p class="soft">Loading…</p></div><div id="wf-move" aria-live="polite"></div><div id="wf-all" aria-live="polite"></div><div id="wf-list"></div>
    <form id="wf-add" hidden autocomplete="off"><h3>Add a network</h3><div id="wf-found"></div>
      <div class="field"><label class="lab" for="wf-ssid">Network name</label><input type="text" id="wf-ssid" maxlength="32" autocapitalize="off" autocorrect="off" spellcheck="false" required></div>
      <div class="field"><label class="lab" for="wf-pass">Password</label><input type="password" id="wf-pass" maxlength="63" autocomplete="new-password"><p class="hint">Leave it empty for an open network. The password goes to the camera and is not kept on the Pi. It can't be shown again.</p></div>
      ${others.length ? `<fieldset><legend>Also save it on</legend>${others.map(x => `<label class="tick"><input type="checkbox" value="${esc(x.id)}"><span>${esc(x.name)}</span></label>`).join("")}</fieldset>` : ""}
      <p class="err" id="wf-err" role="alert" hidden></p><div class="btns"><button class="btn main" name="use">Save and use now</button><button class="btn" name="save">Save only</button></div></form></div>`);
  $("#wf-add").onsubmit = wfAdd; loadWifi();
}
async function loadWifi() {
  clearTimeout(wfTimer); if (!wfOpen()) return;
  const id = wf.id;
  try { const x = await api(wfUrl()); if (wfOpen() && wf.id === id) { wf.data = x; wf.error = "" } } catch (e) { if (wf) wf.error = e.message }
  if (wfOpen()) { drawWifi(); clearTimeout(wfTimer); wfTimer = setTimeout(loadWifi, 2000) }
}
function drawWifi() {
  const d = wf.data, m = d?.move, run = m?.state === "running", lock = run || wfBusy || d?.all?.running ? "disabled" : "", more = cams.filter(x => !x.push).length > 1;
  if (!d || d.loading) return put($("#wf-now"), `<p class="${wf.error ? "err" : "soft"}">${wf.error ? "Not available: " + esc(wf.error) : "Asking the camera…"}</p>`);
  const s = d.rssi && signal(d.rssi);
  put($("#wf-now"), `<div class="netnow">${barsAt(d.rssi)}<div><strong>${esc(d.network || (s ? s.text : "Not connected"))}</strong><span class="soft">${s ? `${d.network ? s.text + ", " : ""}${d.rssi} dBm${d.channel ? `, channel ${Number(d.channel)}` : ""}` : run ? "The camera is changing its network" : "The camera does not answer right now"}</span></div></div>`
    + (s?.bars === 1 ? `<p class="hint">With a weak signal the picture gets slower. Move the camera nearer to the router, or add a network that is closer to it.</p>` : "")
    + (d.problem ? `<p class="err">${esc(d.problem)}</p>` : "")
    + (d.needs ? `<p style="margin-top:14px">Changing the Wi-Fi from here needs firmware ${esc(d.needs)}. This camera runs ${esc(d.version || "an older version")}. When the new version is ready, it is offered under Notifications.</p>` : ""));
  const to = esc(m?.to);
  put($("#wf-move"), !m || (m.state !== "running" && m.ago > 600) ? "" : run ? `<div class="join"><div class="busy"><span class="spin"></span><div><strong>Changing to ${to}</strong><span class="soft" style="margin-bottom:0">This takes up to 3 minutes. If it doesn't work, the camera goes back to its old network by itself. Keep it powered.</span></div></div></div>`
    : m.state === "ok" ? `<div class="join"><strong>The camera now uses ${to}</strong><span class="soft" style="margin-bottom:0">The Pi reaches it there. The picture may need up to a minute to come back.</span></div>`
    : `<div class="join"><strong>Not changed to ${to}</strong><span class="err">${WF_WHY[m.why] || WF_WHY.failed}</span>${m.why === "lost" ? "" : `<span class="soft" style="margin-bottom:0">The camera is back on ${esc(d.network || "its old network")}.</span>`}</div>`);
  const done = d.all && !d.all.running;
  put($("#wf-all"), !d.all || (done && d.all.ago > 600) ? "" : `<div class="join"><strong>${done ? (d.all.cameras.every(x => x.state === "ok") ? "All cameras now use" : "Not all cameras use") : "All cameras change to"} ${esc(d.all.to)}</strong>
    <ol class="steps">${d.all.cameras.map(x => `<li class="${WF_STEP[x.state] || ""}"><span>${esc(cam(x.id)?.name || x.id)}${x.state === "ok" ? "" : `<small>${esc(x.state === "waiting" ? "Waits for its turn" : x.state === "running" ? "Changing, up to 3 minutes" : WF_SKIP[x.why] || WF_WHY[x.why] || x.why)}</small>`}</span></li>`).join("")}</ol></div>`);
  const near = Object.fromEntries((d.found || []).map(f => [f.ssid, f.rssi]));
  put($("#wf-list"), !d.saved ? "" : `<button class="sw" role="switch" data-wf="auto" aria-checked="${!!d.auto}" ${lock}><span>Choose the network by itself<small>${d.auto ? "Changes to a saved network that is clearly stronger" : `Stays on ${esc(d.fixed)} while it works`}</small></span></button>
    <h3>Saved networks</h3>${d.saved.map(n => { const here = n.ssid === d.network, r = here ? d.rssi : near[n.ssid];
      return `<div class="fwcam">${barsAt(r)}<div><strong>${esc(n.ssid)}</strong><span class="soft">${here ? "In use" : WF_LAST[n.last] || ""}${n.open ? ", no password" : ""}</span></div>${here ? "" : `<button class="btn main" data-wf="use" data-ssid="${esc(n.ssid)}" ${lock}>Use now</button><button class="btn" data-wf="forget" data-ssid="${esc(n.ssid)}" ${lock}>Delete</button>`}</div>` }).join("")}
    ${more ? `<h3>All cameras</h3><div class="btns wfall">${d.saved.map(n => `<button class="btn" data-wf="use" data-all="1" data-ssid="${esc(n.ssid)}" ${lock}>All use ${esc(n.ssid)}</button>`).join("")}<button class="btn" data-wf="auto" data-all="1" ${lock}>Each chooses by itself</button></div><p class="hint">They change one after the other. If one doesn't get there, the rest stay where they are.</p>` : ""}`);
  $("#wf-add").hidden = !d.saved || run;
  if (!d.saved) return;
  const fresh = (d.found || []).filter(f => !d.saved.some(n => n.ssid === f.ssid)).sort((a, b) => b.rssi - a.rssi);
  put($("#wf-found"), (fresh.length ? `<div class="nets">${fresh.map(f => `<button type="button" class="net" data-pick="${esc(f.ssid)}">${barsAt(f.rssi)}<span>${esc(f.ssid)}</span>${f.open ? `<small>Open</small>` : ""}</button>`).join("")}</div>` : d.scan_age_s >= 0 && !d.scanning ? `<p class="soft">The camera sees no other network here.</p>` : "")
    + `<div class="btns" style="margin:10px 0 18px"><button type="button" class="btn" data-wf="scan" ${d.scanning ? "disabled" : lock}>${d.scanning ? "Looking…" : "Look for networks"}</button></div>`);
  $$("button[name]", $("#wf-add")).forEach(b => b.disabled = wfBusy);
}
async function wfSend(body) {
  wfBusy = true; drawWifi();
  try { const r = await api(wfUrl(), body); if (wfOpen()) wf.data = r.wifi; return r } finally { wfBusy = false; if (wfOpen()) { drawWifi(); clearTimeout(wfTimer); wfTimer = setTimeout(loadWifi, 2000) } }
}
async function wfAdd(e) {
  e.preventDefault();
  const use = e.submitter?.name !== "save", err = $("#wf-err"), pass = $("#wf-pass"), ssid = $("#wf-ssid").value; err.hidden = true;
  try {
    const r = await wfSend({ do: "add", ssid, password: pass.value, use, cameras: $$("#wf-add input:checked").map(x => x.value) });
    const bad = Object.entries(r.others).filter(([, t]) => t);
    if (!use) toast(`${ssid} is saved`);
    bad.forEach(([id, t]) => toast(`Not saved on ${cam(id)?.name || id}: ${t}`));
    if (!wfOpen()) return;
    pass.value = ""; $("#wf-ssid").value = ""; $$("#wf-add input:checked").forEach(x => x.checked = false);
    if (use) $("#sheet").scrollTop = 0;
  } catch (x) { err.textContent = x.message; err.hidden = false }
}
$("#sheet").addEventListener("click", async e => {
  const b = e.target.closest("[data-wf],[data-pick]"); if (!b || !wf || b.disabled) return;
  if (b.dataset.pick !== undefined) { $("#wf-ssid").value = b.dataset.pick; return $("#wf-pass").focus() }
  const k = b.dataset.wf, ssid = b.dataset.ssid;
  if (k === "forget" && !b.dataset.sure) { b.dataset.sure = 1; b.textContent = "Tap again"; return }
  if (b.dataset.all) {
    try {
      const r = await wfSend({ do: k, all: true, ...(ssid && { ssid }) }), bad = Object.entries(r.others).filter(([, t]) => t);
      bad.forEach(([id, t]) => toast(`${cam(id)?.name || id}: ${t}`));
      if (k === "use") $("#sheet").scrollTop = 0; else if (!bad.length) toast("Every camera chooses its network by itself");
    } catch (x) { toast(x.message) }
    return;
  }
  try { await wfSend(k === "auto" && wf.data.auto ? { do: "use", ssid: wf.data.network } : { do: k, ...(ssid && { ssid }) }); if (k === "use") $("#sheet").scrollTop = 0 } catch (x) { toast(x.message) }
});

// ---------- alerts and new cameras (from the hub) ----------
let alerts = [], lastAlert = null;
// Cameras that sent no pictures for two minutes: one entry each, which says so when the camera is back.
// "recordings" stands for the Pi's disk: the cameras deliver, but at least one recording has stopped growing.
let outages = null;
const outKey = o => o.id + (o.to ? "back" : "off"), outWhen = o => o.to || o.from;
const outName = o => cam(o.camera)?.name || o.camera, unsaved = o => o.camera === "recordings",
  outTitle = o => unsaved(o) ? (o.to ? "Recordings are saved again" : "Recordings are not being saved") : `${outName(o)} is ${o.to ? "back" : "offline"}`;
const lasted = s => s < 5400 ? `${Math.max(1, Math.round(s / 60))} min` : s < 172800 ? `${Math.floor(s / 3600)} h ${Math.floor(s % 3600 / 60)} min` : `${Math.round(s / 86400)} days`;
const outText = o => {
  const what = unsaved(o) ? "Not saved" : "No pictures", at = t => shortTime(t * 1000), hour = t => new Date(t * 1000).toLocaleTimeString([], { timeStyle: "short" });
  return o.to ? `${what} for ${lasted(o.to - o.from)}, ${at(o.from)} to ${dayName(o.from * 1000) === dayName(o.to * 1000) ? hour(o.to) : at(o.to)}` : `${what} since ${at(o.from).replace("today ", "")}${unsaved(o) ? ". Check the recordings disk and its USB cable." : ""}`;
};
function takeOutages(list) {
  const fresh = outages && list.filter(o => !outages.some(x => outKey(x) === outKey(o)));
  outages = list;
  if (fresh?.length && !newsOpen()) toast(outTitle(fresh.at(-1)), notifications);
}
const alertCam = a => cam(a.camera)?.name || a.camera;
// "today", "yesterday", else the date; with the year only when it is another one.
const dayName = t => { const d = new Date(t), n = new Date(), ago = Math.round((new Date(n).setHours(0, 0, 0, 0) - new Date(d).setHours(0, 0, 0, 0)) / 864e5);
  return ago === 0 ? "today" : ago === 1 ? "yesterday" : d.toLocaleDateString([], { day: "numeric", month: "short", ...(d.getFullYear() !== n.getFullYear() ? { year: "numeric" } : {}) }) };
const shortTime = t => `${dayName(t)} ${new Date(t).toLocaleTimeString([], { timeStyle: "short" })}`, upper = s => s[0].toUpperCase() + s.slice(1);
let pairAt = 0, joining = null, coming = [], refused = [];      // joining: cameras that wait for "Allow", null: not asked yet; coming: allowed, not here yet
function drawBell() {
  const n = notes().filter(x => x.fresh).length, b = $("#alert-count");
  b.hidden = !n; b.textContent = n > 9 ? "9+" : n; $("#btn-alerts").setAttribute("aria-label", n ? `Notifications, ${n} new` : "Notifications");
  $("#btn-alerts").hidden = loaded && !cams.length && !joining?.length;
}
async function pollHub() {
  if (document.hidden) return;
  try {
    const r = await api("/api/v1/doorbell/alerts"); alerts = (r.alerts || r || []).slice(-50).reverse();
    const newest = alerts[0]?.t || "";
    if (lastAlert !== null && newest > lastAlert) { const a = alerts[0]; toast(`Person seen: ${alertCam(a)}`, () => location.hash = a.camera); if (store.get("sound", true)) beep() }
    lastAlert = newest; drawBell();
  } catch {}
  if (Date.now() - pairAt < 20000) return;   // the hub reads these from its database, so ask rarely
  pairAt = Date.now();
  try {
    const before = joining || [], all = await api("/api/v1/pair-requests"), here = x => cam(x.camera) || removed.some(r => r.id === x.camera);
    joining = all.filter(x => x.status === "pending"); refused = all.filter(x => x.status === "rejected" && !here(x));
    coming = all.filter(x => x.status === "approved" && !here(x) && Date.now() / 1000 - x.updated < 600); drawBell(); drawNotes();
    const fresh = joining.filter(x => !before.some(y => y.camera === x.camera) && !dismissed.has(joinKey(x))); if (fresh.length) toast(`${fresh[0].camera} wants to join. Tap to answer.`, notifications);
  } catch {}
}
// ---------- the notifications: in groups, each with a cross; on a touch screen they can also be swiped away ----------
// Dismissing hides an entry, on every device. It deletes nothing, and the last ones can be brought back.
const GROUPS = { join: ["New cameras", "plus"], firmware: ["Firmware", "update"], trouble: ["Camera status", "off"], people: ["People", "person"] }, FOLDED = 2;
const noteKey = (...p) => p.join(":").replace(/[^\w.:+-]/g, "_");
const joinKey = x => noteKey("join", x.camera, new Date().toLocaleDateString("sv"));      // until tomorrow: the camera still waits for an answer
let dismissed = new Set(), dismissedRev = null, sending = 0, unfolded = new Set(), marked = new Set(), leaving = 0, swipe = null, undo = null;
function notes() {
  const out = [], add = (group, list) => list.forEach(x => x && !dismissed.has(x.key) && out.push({ group, ...x }));
  const line = (href, pic, head, text) => `<a class="alert" ${href}>${pic}<span><strong>${head}</strong><span class="soft">${text}</span></span></a>`;
  add("join", (joining || []).map(x => ({ key: joinKey(x), fresh: true, label: `${x.camera} wants to join`, html: `<div class="nbox"><strong>New camera wants to join</strong><span class="soft">${esc(x.camera)} at ${esc(x.ip)}</span><div class="btns"><button class="btn main" data-pair="${esc(x.camera)}" data-d="approved">Allow</button><button class="btn" data-pair="${esc(x.camera)}" data-d="rejected">Refuse</button></div></div>` })));
  add("join", coming.map(x => ({ key: noteKey("coming", x.camera, Math.round(x.requested)), label: `${x.camera} is allowed`, html: `<div class="nbox"><strong>${esc(x.camera)} is allowed</strong><span class="soft">The Pi is setting up its recording. The picture appears here in about a minute.</span></div>` })));
  add("firmware", (fw?.cameras || []).filter(c => cam(c.id)).map(fwNote).sort((a, b) => (b?.t || 0) - (a?.t || 0)));
  add("trouble", (outages || []).map(o => ({ key: noteKey("out", o.camera, Math.round(o.from), o.to ? "back" : "off"), t: outWhen(o), fresh: !store.get("outseen", []).includes(outKey(o)), label: outTitle(o),
    html: line(`href="#${unsaved(o) ? "" : esc(o.camera)}" data-close`, `<span class="pic ${o.to ? "ok" : "bad"}">${icon(o.to ? "photo" : "off")}</span>`, esc(outTitle(o)), esc(outText(o))) })).sort((a, b) => b.t - a.t));
  add("people", alerts.map(a => { const url = a.photo && `/api/v1/doorbell/photo/${esc(a.camera)}/${esc(a.photo)}`;
    return { key: noteKey("person", a.camera, a.t), fresh: a.t > store.get("seen", ""), label: `Person at ${alertCam(a)}, ${shortTime(a.t)}`,
      html: line(url ? `href="${url}" target="_blank"` : `href="#${esc(a.camera)}" data-close`, url ? `<img alt="" loading="lazy" draggable="false" src="${url}">` : `<span class="pic">${icon("person")}</span>`, `Person at ${esc(alertCam(a))}`, esc(upper(shortTime(a.t)))) } }));
  return out;
}
// Keeps the elements that stay, so that pictures don't load again and the focus isn't lost.
function keep(box, list, make, fill) {
  const old = new Map([...box.children].map(e => [e.dataset.key, e])), want = new Set(list.map(x => x.key));
  old.forEach((e, k) => want.has(k) || e.remove());
  list.forEach((x, i) => { let e = old.get(x.key); if (!e) { e = make(x); e.dataset.key = x.key } fill(e, x); if (box.children[i] !== e) box.insertBefore(e, box.children[i] || null) });
}
function drawNotes() {
  const box = newsOpen(); if (!box || swipe || leaving) return;
  if (alerts[0]) store.set("seen", alerts[0].t); store.set("fwseen", fwOffers().map(fwKey)); store.set("outseen", (outages || []).map(outKey));
  const all = notes(), groups = Object.keys(GROUPS).map(key => ({ key, list: all.filter(x => x.group === key) })).filter(g => g.list.length);
  keep(box, groups, g => {
    const [name, pic] = GROUPS[g.key], e = el("section", { className: "ngroup" }); e.setAttribute("aria-label", name);
    e.innerHTML = `<div class="nhead"><button class="nfold" data-fold="${g.key}"><i>${icon(pic)}</i><strong>${name}</strong><span class="ncount"></span><i class="turn">${icon("down")}</i></button><button class="nclear" data-clear="${g.key}">Clear</button></div><div class="nlist"></div><button class="nmore" data-fold="${g.key}"></button>`;
    return e;
  }, (e, g) => {
    const n = g.list.length, more = n > FOLDED, full = !more || unfolded.has(g.key), fold = $(".nfold", e), rest = $(".nmore", e);
    $(".ncount", e).textContent = n > 1 ? n : ""; fold.disabled = !more; $(".turn", e).hidden = !more; if (more) fold.setAttribute("aria-expanded", full); else fold.removeAttribute("aria-expanded");
    $(".nclear", e).hidden = g.list.filter(x => !x.fixed).length < 2; $(".nclear", e).setAttribute("aria-label", `Clear ${GROUPS[g.key][0]}`);
    rest.hidden = !more; rest.textContent = full ? "Show less" : `${n - FOLDED} more`;
    keep($(".nlist", e), full ? g.list : g.list.slice(0, FOLDED), x => {
      const i = el("div", { className: "note" }, el("div", { className: "nbody" })); if (!x.fixed) { const b = el("button", { className: "nx", title: "Dismiss" }); b.innerHTML = icon("close"); i.append(b) } return i;
    }, (i, x) => { put(i.firstChild, x.html); i.classList.toggle("box", x.html.startsWith(`<div class="nbox"`)); i.classList.toggle("fixed", !!x.fixed); i.classList.toggle("new", marked.has(x.key)); $(".nx", i)?.setAttribute("aria-label", `Dismiss: ${x.label}`) });
  });
  $("#no-news").hidden = all.length > 0; $("#clear-all").hidden = groups.length < 2 || all.filter(x => !x.fixed).length < 2;
}
function notifications() {
  marked = new Set(notes().filter(x => x.fresh).map(x => x.key)); unfolded.clear(); toasts.replaceChildren();
  sheet("Notifications", `<div id="notes"></div><p id="no-news" hidden>Nothing new. You'll see people spotted by the cameras, cameras that stop sending pictures, recordings that are not being saved, new cameras and new firmware here.</p><div class="btns su-nav nend"><button class="btn" id="clear-all" data-clear="" hidden>Clear all</button></div>`);
  drawNotes(); drawBell(); loadFirmware();
}
async function loadDismissed() { try { const r = await api("/api/v2/dismissed"); if (!sending) { dismissed = new Set(r.keys); dismissedRev = r.rev; drawNotes(); drawBell() } } catch {} }
async function dismiss(keys, back) {
  const mark = away => keys.forEach(k => away ? dismissed.add(k) : dismissed.delete(k));
  mark(!back); drawNotes(); drawBell(); sending++;
  try { await api("/api/v2/dismissed", { keys, back: !!back }) } catch (x) { mark(back); toast(`${back ? "Not brought back" : "Not dismissed"}: ${x.message}`) }
  if (!--sending) loadDismissed();
}
// Takes these entries off the list: they slide out, the ones below move up, and a message offers to bring them back.
async function clearNotes(items, side = 1) {
  items = items.filter(e => !e.classList.contains("fixed")); if (!items.length) return;
  const keys = items.map(e => e.dataset.key), all = $$("#notes .note"), next = all.slice(all.indexOf(items.at(-1)) + 1).find(e => !items.includes(e))?.dataset.key, focus = items.some(e => e.contains(document.activeElement));
  if (!matchMedia("(prefers-reduced-motion:reduce)").matches) {
    leaving++;
    await Promise.allSettled(items.map(async e => { const h = e.offsetHeight, from = { transform: e.style.transform || "none", opacity: e.style.opacity || 1 };
      await e.animate([from, { transform: `translateX(${side * 100}%)`, opacity: 0 }], { duration: 170, easing: "ease-in", fill: "forwards" }).finished;
      await e.animate([{ height: h + "px" }, { height: 0 }], { duration: 130, easing: "ease-out", fill: "forwards" }).finished }));
    leaving--;
  }
  takeAway(keys);
  if (focus) ($$("#notes .note").find(e => e.dataset.key === next)?.querySelector(".nx") || $("#sheet [data-close]"))?.focus();
}
function takeAway(keys) {
  const all = undo?.box.isConnected ? [...undo.keys, ...keys] : keys; undo?.box.remove();
  undo = { keys: all, box: toast(all.length > 1 ? `${all.length} notifications dismissed. Tap to undo.` : all[0].startsWith("join:") ? "Hidden until tomorrow. The camera still waits for your answer. Tap to undo." : "Notification dismissed. Tap to undo.", () => dismiss(all, true)) };
  dismiss(keys);
}
$("#btn-alerts").onclick = notifications;
$("#sheet").addEventListener("click", e => {
  const b = e.target.closest(".nx,[data-fold],[data-clear]"); if (!b || leaving) return; const d = b.dataset;
  if (d.fold) { unfolded.has(d.fold) ? unfolded.delete(d.fold) : unfolded.add(d.fold); drawNotes(); return }
  if (d.clear === undefined) return clearNotes([b.closest(".note")]);
  // Also those that are folded away. They have no element, so they go without sliding out.
  const shown = $$("#notes .note").filter(n => !d.clear || n.closest(".ngroup").dataset.key === d.clear), keys = shown.map(n => n.dataset.key), rest = notes().filter(x => !x.fixed && (!d.clear || x.group === d.clear) && !keys.includes(x.key)).map(x => x.key);
  clearNotes(shown).then(() => rest.length && takeAway(rest));
});
// Swiping: up and down still scrolls, sideways moves the entry. Far or fast enough, and it goes; otherwise it slides back.
const swiper = $("#sheet");
swiper.addEventListener("pointerdown", e => { const n = e.target.closest(".note"); if (n && e.isPrimary && e.pointerType !== "mouse" && !swipe && !leaving) swipe = { n, id: e.pointerId, x: e.clientX, y: e.clientY, dx: 0, path: [] } });
swiper.addEventListener("pointermove", e => {
  if (e.pointerId !== swipe?.id) return; const s = swipe, dx = e.clientX - s.x;
  if (!s.on) { if (Math.hypot(dx, e.clientY - s.y) < 10) return; if (Math.abs(dx) < Math.abs(e.clientY - s.y)) { swipe = null; return } s.on = true; s.n.setPointerCapture(s.id); s.n.classList.add("held") }
  s.path = [...s.path.filter(q => e.timeStamp - q.t < 100), { x: dx, t: e.timeStamp }];
  s.dx = s.n.classList.contains("fixed") ? dx / 6 : dx; s.n.style.transform = `translateX(${s.dx}px)`; s.n.style.opacity = Math.max(.25, 1 - Math.abs(s.dx) / s.n.offsetWidth);
});
for (const type of ["pointerup", "pointercancel"]) swiper.addEventListener(type, e => {
  if (e.pointerId !== swipe?.id) return; const { n, dx, path: [from], on } = swipe; swipe = null; if (!on) return drawNotes();
  n.classList.remove("held"); swipedAt = e.timeStamp; const far = Math.abs(dx), speed = from && (dx - from.x) / Math.max(16, e.timeStamp - from.t) * Math.sign(dx);      // pixels per millisecond at the end
  if (type === "pointerup" && !n.classList.contains("fixed") && (far > n.offsetWidth * .35 || far > 30 && speed > .3)) return clearNotes([n], Math.sign(dx));
  n.style.transform = n.style.opacity = ""; drawNotes();
});
let swipedAt = -1e4; swiper.addEventListener("click", e => { if (e.timeStamp - swipedAt < 350 && e.target.closest(".note")) { e.preventDefault(); e.stopPropagation() } }, true);
$("#sheet").addEventListener("click", async e => {
  const b = e.target.closest("[data-pair]"); if (!b) return; const id = b.dataset.pair, yes = b.dataset.d === "approved"; $$(`[data-pair="${id}"]`).forEach(x => x.disabled = true);
  try {
    await api("/api/v1/pair-requests/" + id, { status: b.dataset.d }); toast(yes ? `${id} is allowed` : `${id} is refused. You can still allow it under "Add camera assets".`);
    const x = [...joining || [], ...refused].find(x => x.camera === id); joining = (joining || []).filter(x => x.camera !== id); refused = refused.filter(x => x.camera !== id);
    if (x) (yes ? coming : refused).push(x); pairAt = 0; drawBell();
  } catch (x) { toast("Not changed: " + x.message); $$(`[data-pair="${id}"]`).forEach(x => x.disabled = false) }
  drawNotes(); if ($("#su")) drawSetup();
});
let audio; addEventListener("pointerdown", () => audio ??= window.AudioContext && new AudioContext(), { once: true });
function beep() { if (!audio) return; const o = audio.createOscillator(), g = audio.createGain(); o.connect(g).connect(audio.destination); o.frequency.value = 880; g.gain.setValueAtTime(.15, audio.currentTime); g.gain.exponentialRampToValueAtTime(.001, audio.currentTime + .5); o.start(); o.stop(audio.currentTime + .5) }

// ---------- events ----------
const v = $("#viewer");
v.addEventListener("click", async e => {
  const b = e.target.closest("button"), c = cam(open); if (!b || !c) return; const d = b.dataset;
  if (d.tab) { tab = d.tab; drawTab() }
  else if (d.preset) set(c.id, { ...Object.fromEntries(LOOK.map(k => [k, 0])), ...PRESETS.find(p => p[0] === d.preset)[1] });
  else if (d.sw) set(c.id, { [d.sw]: !val(c, d.sw) });
  else if (d.v !== undefined) { const k = b.parentElement.dataset.seg; set(c.id, { [k]: d.v }) }
  else if (d.turn) set(c.id, { rotate: turned(val(c, "rotate"), d.turn, !!val(c, "mirror") !== !!val(c, "flip")) });
  else if (d.a === "back") location.hash = "";
  else if (d.a === "prev") step(-1); else if (d.a === "next") step(1); else if (d.a === "full") fullscreen();
  else if (d.a === "night") toggleNight(c); else if (d.a === "mirror") set(c.id, { mirror: !val(c, "mirror") }); else if (d.a === "rotate") set(c.id, { rotate: turned(val(c, "rotate"), 90, !!val(c, "mirror") !== !!val(c, "flip")) });
  else if (d.a === "reset") set(c.id, Object.fromEntries(Object.keys(NAMES).filter(k => c.controls[k]).map(k => [k, 0])));
  else if (d.a === "remove") sheet(`Remove ${esc(c.name)}?`, `<p>It disappears from this page. The Pi keeps recording it, and nothing is deleted. You can add it again with “Add camera assets”.</p><div class="btns su-nav"><button class="btn" data-close>Cancel</button><button class="btn danger" data-remove="${esc(c.id)}">Remove</button></div>`);
  else if (d.a === "wifi") wifiSheet(c);
  else if (d.a === "connect") connectCam(c); else if (d.a === "restart") askRestart(c);
  else if (d.a === "rec") recordings(c);
  else if (d.a === "photo") { const a = document.createElement("a"); a.href = `/cam/${c.id}/snapshot.jpg`; a.download = `${c.id}-${new Date().toISOString().slice(0, 19).replace(/:/g, "-")}.jpg`; a.click() }
});
v.addEventListener("input", e => { const k = e.target.dataset.k; if (k) set(open, { [k]: +e.target.value }, 180) });
v.addEventListener("change", async e => {
  const s = e.target.dataset.sel; if (s) set(open, { [s]: s === "quality" ? +e.target.value : e.target.value });
  if (e.target.id === "cam-name") try { const r = await api(`/api/v2/cameras/${open}/name`, { name: e.target.value }); cams = cams.map(c => c.id === r.camera.id ? r.camera : c); syncViewer(); drawGrid() } catch (x) { toast("Not saved: " + x.message) }
});
addEventListener("keydown", e => { if (!open || $("#sheet").open || e.target.matches("input,select")) return; if (e.key === "Escape" && !document.fullscreenElement) $(".stage.fill") ? fullscreen() : location.hash = ""; if (e.key === "ArrowLeft") step(-1); if (e.key === "ArrowRight") step(1); if (e.key === "f") fullscreen() });
function route() { const id = decodeURIComponent(location.hash.slice(1)); if (cam(id)) { if (open !== id) openCam(id) } else closeCam() }
addEventListener("hashchange", route);

let polling = false;
async function poll() {
  if (polling || document.hidden) return; polling = true;
  try { const r = await api("/api/v2/cameras"), first = !cams.length; cams = r.cameras; removed = r.removed || []; sys = r.system; failed = 0; loaded = true; takeOutages(r.outages || []); if (r.dismissed !== dismissedRev && !sending) loadDismissed(); if (first) route(); tellConnected() } catch { failed++ }
  polling = false; drawGrid(); syncViewer();
}
document.addEventListener("visibilitychange", () => { drawGrid(); syncViewer(); poll() });
drawIcons(document); paintTheme(); poll(); pollHub(); setTimeout(loadFirmware, 1500); setInterval(poll, 2000); setInterval(pollHub, 4000);
